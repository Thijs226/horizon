import json
import os
import struct
import subprocess
import sys
import tempfile
import unittest
import uuid
from pathlib import Path
from unittest.mock import patch

from tools import world_players as wp


def player_file(pos, dimension, marker):
    """A saved player: Pos, Dimension, a UUID and a string only a copy of this file can have."""
    double = lambda v: struct.pack('>d', v)
    string = lambda t: struct.pack('>H', len(t)) + t.encode()
    items = [
        (9, b'Pos', ('list', 6, [double(v) for v in pos])),
        (8, b'Dimension', string(dimension)),
        (8, b'Marker', string(marker)),
        (11, b'UUID', struct.pack('>i', 4) + struct.pack('>4i', 1, 2, 3, 4)),
    ]
    return wp.write_nbt(b'', ('compound', items))


class WorldPlayersTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.world = Path(self.tmp.name) / 'world'
        for sub in ('data', 'advancements', 'stats'):
            (self.world / 'players' / sub).mkdir(parents=True)
        self.players = []
        # Oldest first: p0 is the least recently active.
        for i, (pos, dim) in enumerate([((10, 64, 10), 'minecraft:overworld'), ((0, 70, 0), 'minecraft:the_end'),
                                        ((5, 80, 5), 'minecraft:overworld'), ((1, 2, 3), 'minecraft:the_nether'),
                                        ((7, 65, 9), 'minecraft:overworld')]):
            u = str(uuid.UUID(int=0x1000 + i))
            path = self.world / 'players' / 'data' / f'{u}.dat'
            path.write_bytes(player_file(pos, dim, f'marker{i}'))
            os.utime(path, (1000 + i, 1000 + i))
            (self.world / 'players' / 'stats' / f'{u}.json').write_text(json.dumps({'who': i}))
            self.players.append(u)

    def saved(self, name):
        data = (self.world / 'players' / 'data' / f'{wp.offline_uuid(name)}.dat').read_bytes()
        return wp.read_nbt(data)[1]

    def test_the_most_recent_players_go_to_the_bots_in_order(self):
        result = wp.assign(self.world, 3)
        self.assertEqual([result[f'Bot{i}']['source'] for i in range(3)],
                         [self.players[4], self.players[3], self.players[2]])
        self.assertEqual(result['Bot1']['dim'], 'minecraft:the_nether')
        self.assertEqual(result['Bot0']['pos'], (7, 65, 9))
        root = self.saved('Bot0')
        self.assertEqual(wp.describe(root), ((7, 65, 9), 'minecraft:overworld'))
        # What the bot holds is the player's: the marker is copied, the UUID is the bot's own.
        self.assertEqual(wp.field(root, 'Marker')[1][2:], b'marker4')
        ints = struct.unpack('>4i', wp.field(root, 'UUID')[1][4:])
        self.assertEqual(struct.pack('>4i', *ints), wp.offline_uuid('Bot0').bytes)
        stats = self.world / 'players' / 'stats' / f'{wp.offline_uuid("Bot0")}.json'
        self.assertEqual(json.loads(stats.read_text()), {'who': 4})

    def test_an_extra_takes_the_most_recent_player_in_its_dimension_before_the_bots(self):
        result = wp.assign(self.world, 2, extras=[('Tester', 'minecraft:the_end')])
        self.assertEqual(result['Tester']['source'], self.players[1])
        self.assertEqual(result['Tester']['dim'], 'minecraft:the_end')
        # The bots take the most recent of the rest.
        self.assertEqual([result['Bot0']['source'], result['Bot1']['source']], [self.players[4], self.players[3]])

    def test_duplicate_destinations_fail_before_writing_clones(self):
        original_files = sorted(p.relative_to(self.world) for p in self.world.rglob('*') if p.is_file())
        target = self.world.parent / 'bot-sources.json'
        for name, options in (
            ('Clone0', ['--prefix', 'Clone', '--extra', 'Clone0=minecraft:the_end']),
            ('Tester', ['--extra', 'Tester=minecraft:the_end', '--extra', 'Tester=minecraft:overworld']),
        ):
            with self.subTest(name=name):
                result = subprocess.run(
                    [sys.executable, str(wp.ROOT / 'tools' / 'world_players.py'), str(self.world), '1', *options],
                    capture_output=True, text=True,
                )
                self.assertEqual(result.returncode, 1)
                self.assertIn(f'duplicate destination name: {name}', result.stderr)
                self.assertEqual(sorted(p.relative_to(self.world) for p in self.world.rglob('*') if p.is_file()),
                                 original_files)
                self.assertFalse(target.exists())

    def test_a_second_run_copies_players_not_bots(self):
        wp.assign(self.world, 2)
        again = wp.assign(self.world, 2)
        self.assertEqual({e['source'] for e in again.values()}, {self.players[4], self.players[3]})

    def test_reruns_with_fewer_bots_and_new_prefix_exclude_all_prior_clones(self):
        originals = {p: p.read_bytes() for p in (self.world / 'players').rglob('*') if p.is_file()}
        first = wp.assign(self.world, 3)
        self.assertEqual([first[f'Bot{i}']['source'] for i in range(3)],
                         [self.players[4], self.players[3], self.players[2]])
        smaller = wp.assign(self.world, 1)
        self.assertEqual(smaller['Bot0']['source'], self.players[4])
        renamed = wp.assign(self.world, 3, prefix='Clone')
        self.assertEqual([renamed[f'Clone{i}']['source'] for i in range(3)],
                         [self.players[4], self.players[3], self.players[2]])
        # Shrinking did not discard old destinations from provenance or from disk.
        history = self.world / '.horizon-bot-uuids.json'
        self.assertTrue(history.is_file())
        expected = {entry['uuid'] for entry in first.values()} | {entry['uuid'] for entry in renamed.values()}
        self.assertEqual(set(json.loads(history.read_text())), expected)
        if os.name == 'posix':
            self.assertEqual(history.stat().st_mode & 0o777, 0o600)
        self.assertTrue((self.world / 'players' / 'data' / f"{first['Bot2']['uuid']}.dat").is_file())
        self.assertEqual({p: p.read_bytes() for p in originals}, originals)
        self.assertEqual(wp.field(self.saved('Clone0'), 'Marker')[1][2:], b'marker4')

    def test_cli_removed_extra_and_different_map_keep_original_players(self):
        first_map = self.world.parent / 'first-map.json'
        second_map = self.world.parent / 'second-map.json'
        for target, opts in (
            (first_map, ['--extra', 'Tester=minecraft:the_end']),
            (second_map, []),
        ):
            result = subprocess.run(
                [sys.executable, str(wp.ROOT / 'tools' / 'world_players.py'), str(self.world),
                 '1', '--map', str(target), *opts],
                capture_output=True, text=True, timeout=15,
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            mapping = json.loads(target.read_text())
            self.assertEqual(mapping['Bot0']['source'], self.players[4])
            self.assertEqual(set(mapping), {'Tester', 'Bot0'} if opts else {'Bot0'})
        history = self.world / '.horizon-bot-uuids.json'
        self.assertEqual(set(json.loads(history.read_text())),
                         {str(wp.offline_uuid('Tester')), str(wp.offline_uuid('Bot0'))})
        self.assertEqual(wp.field(self.saved('Bot0'), 'Marker')[1][2:], b'marker4')

    def test_map_cannot_overwrite_reserved_history_on_a_fresh_copy(self):
        target = self.world / '.horizon-bot-uuids.json'
        originals = {p: p.read_bytes() for p in (self.world / 'players').rglob('*') if p.is_file()}
        result = subprocess.run(
            [sys.executable, str(wp.ROOT / 'tools' / 'world_players.py'), str(self.world),
             '1', '--map', str(target)],
            capture_output=True, text=True, timeout=15,
        )
        self.assertEqual(result.returncode, 1)
        self.assertIn('reserved bot UUID history', result.stderr)
        self.assertFalse(target.exists())
        self.assertEqual({p: p.read_bytes() for p in (self.world / 'players').rglob('*')
                          if p.is_file()}, originals)

    def test_relative_map_cannot_overwrite_existing_history(self):
        wp.assign(self.world, 1)
        history = self.world / '.horizon-bot-uuids.json'
        previous = history.read_bytes()
        originals = {p: p.read_bytes() for p in (self.world / 'players').rglob('*') if p.is_file()}
        result = subprocess.run(
            [sys.executable, str(wp.ROOT / 'tools' / 'world_players.py'), str(self.world),
             '2', '--map', str(history.relative_to(self.world.parent))],
            cwd=self.world.parent, capture_output=True, text=True, timeout=15,
        )
        self.assertEqual(result.returncode, 1)
        self.assertIn('reserved bot UUID history', result.stderr)
        self.assertEqual(history.read_bytes(), previous)
        self.assertEqual({p: p.read_bytes() for p in (self.world / 'players').rglob('*')
                          if p.is_file()}, originals)

    def test_map_symlink_cannot_overwrite_existing_history(self):
        wp.assign(self.world, 1)
        history = self.world / '.horizon-bot-uuids.json'
        previous = history.read_bytes()
        originals = {p: p.read_bytes() for p in (self.world / 'players').rglob('*') if p.is_file()}
        alias = self.world.parent / 'same-history.json'
        try:
            alias.symlink_to(history)
        except (OSError, NotImplementedError):
            self.skipTest('file symlinks unavailable')
        result = subprocess.run(
            [sys.executable, str(wp.ROOT / 'tools' / 'world_players.py'), str(self.world),
             '2', '--map', str(alias)],
            capture_output=True, text=True, timeout=15,
        )
        self.assertEqual(result.returncode, 1)
        self.assertIn('reserved bot UUID history', result.stderr)
        self.assertTrue(alias.is_symlink())
        self.assertEqual(history.read_bytes(), previous)
        self.assertEqual({p: p.read_bytes() for p in (self.world / 'players').rglob('*')
                          if p.is_file()}, originals)

    def test_world_local_history_does_not_exclude_a_sibling_offline_player(self):
        script = str(wp.ROOT / 'tools' / 'world_players.py')
        first = subprocess.run([sys.executable, script, str(self.world), '2'],
                               capture_output=True, text=True, timeout=15)
        self.assertEqual(first.returncode, 0, first.stderr)
        first_map = json.loads((self.world.parent / 'bot-sources.json').read_text())
        previous_bot = first_map['Bot1']['uuid']
        # A distinct world copy may legitimately have a player using the same offline UUID.
        # Neither the shared default-map filename nor a guessed Bot prefix identifies it as a clone.
        other = self.world.parent / 'sibling'
        (other / 'players' / 'data').mkdir(parents=True)
        (other / 'players' / 'data' / f'{previous_bot}.dat').write_bytes(
            player_file((3, 64, 4), 'minecraft:overworld', 'real offline profile'))
        second = subprocess.run([sys.executable, script, str(other), '1', '--prefix', 'Clone'],
                                capture_output=True, text=True, timeout=15)
        self.assertEqual(second.returncode, 0, second.stderr)
        candidate = json.loads((self.world.parent / 'bot-sources.json').read_text())['Clone0']
        self.assertEqual(candidate['source'], previous_bot)
        self.assertEqual(candidate['pos'], [3, 64, 4])
        history = other / '.horizon-bot-uuids.json'
        self.assertTrue(history.is_file())
        self.assertEqual(json.loads(history.read_text()), [candidate['uuid']])

    def test_offline_profile_with_matching_prefix_is_not_guessed_to_be_a_clone(self):
        u = str(wp.offline_uuid('Bot99'))
        path = self.world / 'players' / 'data' / f'{u}.dat'
        path.write_bytes(player_file((11, 64, 12), 'minecraft:overworld', 'offline player'))
        os.utime(path, (5000, 5000))
        result = wp.assign(self.world, 1)
        self.assertEqual(result['Bot0']['source'], u)

    def test_partial_preparation_failure_records_successful_clones_only(self):
        history = self.world / '.horizon-bot-uuids.json'
        # The second clone cannot be prepared because its stats destination is not a file.
        failed_uuid = str(wp.offline_uuid('Bot1'))
        failed_path = self.world / 'players' / 'stats' / f'{failed_uuid}.json'
        failed_path.mkdir()
        with self.assertRaises(RuntimeError):
            wp.assign(self.world, 2)
        self.assertTrue(history.is_file())
        self.assertEqual(json.loads(history.read_text()), [str(wp.offline_uuid('Bot0'))])
        self.assertFalse((self.world / 'players' / 'data' / f'{failed_uuid}.dat').exists())
        # The successful earlier clone is not a player source on retry under a new name.
        again = wp.assign(self.world, 1, prefix='Clone')
        self.assertEqual(again['Clone0']['source'], self.players[4])
        self.assertEqual(set(json.loads(history.read_text())),
                         {str(wp.offline_uuid('Bot0')), str(wp.offline_uuid('Clone0'))})

    def test_invalid_prior_bot_history_fails_before_preparing_players(self):
        history = self.world / '.horizon-bot-uuids.json'
        originals = {p: p.read_bytes() for p in (self.world / 'players').rglob('*') if p.is_file()}
        for invalid in ('not JSON', '{}', '[1]', '["not-a-uuid"]',
                        '["EE2337BD-EF1B-3585-94AD-53FCD1977DD2"]',
                        '["00000000-0000-4000-8000-000000000001"]'):
            with self.subTest(invalid=invalid):
                history.write_text(invalid)
                result = subprocess.run(
                    [sys.executable, str(wp.ROOT / 'tools' / 'world_players.py'), str(self.world), '1'],
                    capture_output=True, text=True, timeout=15,
                )
                self.assertEqual(result.returncode, 1)
                self.assertIn('bot UUID history', result.stderr)
                self.assertEqual(history.read_text(), invalid)
                self.assertEqual({p: p.read_bytes() for p in (self.world / 'players').rglob('*')
                                  if p.is_file()}, originals)
                self.assertFalse((self.world.parent / 'bot-sources.json').exists())

    def test_nonfile_and_linked_prior_bot_history_are_refused(self):
        history = self.world / '.horizon-bot-uuids.json'
        history.mkdir()
        with self.assertRaisesRegex(RuntimeError, 'bot UUID history'):
            wp.assign(self.world, 1)
        history.rmdir()
        external = self.world.parent / 'synthetic-history.json'
        external.write_text('[]')
        try:
            history.symlink_to(external)
        except (OSError, NotImplementedError):
            self.skipTest('file symlinks unavailable')
        with self.assertRaisesRegex(RuntimeError, 'bot UUID history'):
            wp.assign(self.world, 1)
        self.assertTrue(history.is_symlink())
        self.assertEqual(external.read_text(), '[]')
        self.assertFalse((self.world / 'players' / 'data' / f"{wp.offline_uuid('Bot0')}.dat").exists())

    def test_history_replace_failure_leaves_previous_history_intact(self):
        wp.assign(self.world, 1)
        history = self.world / '.horizon-bot-uuids.json'
        self.assertTrue(history.is_file())
        previous = history.read_bytes()
        replace = os.replace

        def denied(src, dest):
            if Path(dest) == history:
                raise PermissionError('synthetic history write failure')
            return replace(src, dest)

        with patch.object(os, 'replace', denied):
            with self.assertRaisesRegex(RuntimeError, 'bot UUID history.*fresh world copy'):
                wp.assign(self.world, 1, prefix='Clone')
        self.assertEqual(history.read_bytes(), previous)
        self.assertEqual({p.name for p in self.world.iterdir()}, {'players', history.name})

    def test_reassigning_a_bot_synchronizes_each_optional_sidecar(self):
        old, new = self.players[4], self.players[3]
        bot = 'ee2337bd-ef1b-3585-94ad-53fcd1977dd2'  # Java OfflinePlayer:Bot0
        unrelated = str(wp.offline_uuid('Bot99'))
        folders = {sub: self.world / 'players' / sub for sub in ('stats', 'advancements')}
        old_records = {
            'stats': {'stats': {'minecraft:custom': {'minecraft:jump': 41}}, 'DataVersion': 5141},
            'advancements': {'minecraft:story/mine_stone': {'criteria': {'get_stone': '2026-01-01 00:00:00 +0000'},
                                                          'done': True}, 'DataVersion': 5141},
        }
        new_records = {
            'stats': {'stats': {'minecraft:custom': {'minecraft:jump': 7}}, 'DataVersion': 5141},
            'advancements': {'minecraft:story/mine_stone': {'criteria': {}, 'done': False}, 'DataVersion': 5141},
        }
        for sub, folder in folders.items():
            (folder / f'{old}.json').write_text(json.dumps(old_records[sub]))
            (folder / f'{unrelated}.json').write_text(json.dumps(old_records[sub]))

        def run_cli(expected_source):
            result = subprocess.run(
                [sys.executable, str(wp.ROOT / 'tools' / 'world_players.py'), str(self.world), '1'],
                capture_output=True, text=True, timeout=15,
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            mapping = json.loads((self.world.parent / 'bot-sources.json').read_text())
            self.assertEqual(mapping['Bot0']['source'], expected_source)
            self.assertEqual(mapping['Bot0']['uuid'], bot)
            _, saved = wp.read_nbt((self.world / 'players' / 'data' / f'{bot}.dat').read_bytes())
            self.assertEqual(wp.field(saved, 'Marker')[1][2:],
                             b'marker4' if expected_source == old else b'marker3')
            self.assertEqual(wp.field(saved, 'UUID')[1][4:], uuid.UUID(bot).bytes)

        for present in ((), ('stats',), ('advancements',), ('stats', 'advancements')):
            with self.subTest(present=present):
                for sub, folder in folders.items():
                    source = folder / f'{new}.json'
                    if sub in present:
                        source.write_text(json.dumps(new_records[sub]))
                    else:
                        source.unlink(missing_ok=True)
                protected = {p: p.read_bytes() for p in (self.world / 'players').rglob('*')
                             if p.is_file() and p.stem != bot}
                os.utime(self.world / 'players' / 'data' / f'{old}.dat', (3000, 3000))
                os.utime(self.world / 'players' / 'data' / f'{new}.dat', (2000, 2000))
                run_cli(old)
                for sub, folder in folders.items():
                    self.assertEqual((folder / f'{bot}.json').read_bytes(),
                                     (folder / f'{old}.json').read_bytes())

                os.utime(self.world / 'players' / 'data' / f'{new}.dat', (4000, 4000))
                for _ in range(2):  # Reassign and then repeat with the same source.
                    run_cli(new)
                    for sub, folder in folders.items():
                        destination = folder / f'{bot}.json'
                        source = folder / f'{new}.json'
                        if sub in present:
                            self.assertEqual(destination.read_bytes(), source.read_bytes())
                        else:
                            self.assertFalse(destination.exists(), sub)
                    self.assertEqual({p: p.read_bytes() for p in (self.world / 'players').rglob('*')
                                      if p.is_file() and p.stem != bot}, protected)

    def test_linked_sidecar_directory_cannot_delete_external_bot_file(self):
        bot = 'ee2337bd-ef1b-3585-94ad-53fcd1977dd2'
        stats = self.world / 'players' / 'stats'
        external = self.world.parent / 'synthetic-original-stats'
        stats.rename(external)
        try:
            stats.symlink_to(external, target_is_directory=True)
        except (OSError, NotImplementedError):
            self.skipTest('directory symlinks unavailable')
        (external / f'{self.players[4]}.json').unlink()
        sentinel = external / f'{bot}.json'
        sentinel.write_text('external sentinel')
        before = {p.name: p.read_bytes() for p in external.iterdir()}
        result = subprocess.run(
            [sys.executable, str(wp.ROOT / 'tools' / 'world_players.py'), str(self.world), '1'],
            capture_output=True, text=True, timeout=15,
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('outside the world copy', result.stderr)
        self.assertEqual({p.name: p.read_bytes() for p in external.iterdir()}, before)
        self.assertFalse((self.world / 'players' / 'data' / f'{bot}.dat').exists())
        self.assertFalse((self.world.parent / 'bot-sources.json').exists())

    def test_external_sidecar_file_links_are_rejected_before_clone(self):
        bot = 'ee2337bd-ef1b-3585-94ad-53fcd1977dd2'
        stats = self.world / 'players' / 'stats'
        source = stats / f'{self.players[4]}.json'
        destination = stats / f'{bot}.json'
        original = self.world.parent / 'synthetic-external.json'
        original.write_text('external sentinel')
        source_bytes = source.read_bytes()
        for link in (source, destination):
            with self.subTest(link=link.name):
                link.unlink(missing_ok=True)
                try:
                    link.symlink_to(original)
                except (OSError, NotImplementedError):
                    self.skipTest('file symlinks unavailable')
                result = subprocess.run(
                    [sys.executable, str(wp.ROOT / 'tools' / 'world_players.py'), str(self.world), '1'],
                    capture_output=True, text=True, timeout=15,
                )
                self.assertNotEqual(result.returncode, 0)
                self.assertIn('outside the world copy', result.stderr)
                self.assertEqual(original.read_text(), 'external sentinel')
                self.assertTrue(link.is_symlink())
                self.assertFalse((self.world / 'players' / 'data' / f'{bot}.dat').exists())
                self.assertFalse((self.world.parent / 'bot-sources.json').exists())
                link.unlink()
                source.write_bytes(source_bytes)

    def test_stale_sidecar_cleanup_failure_stops_preparation(self):
        bot = 'ee2337bd-ef1b-3585-94ad-53fcd1977dd2'
        stats = self.world / 'players' / 'stats'
        (stats / f'{self.players[4]}.json').unlink()
        # A non-file stale destination cannot be unlinked, even under root.
        (stats / f'{bot}.json').mkdir()
        result = subprocess.run(
            [sys.executable, str(wp.ROOT / 'tools' / 'world_players.py'), str(self.world), '1'],
            capture_output=True, text=True, timeout=15,
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('could not prepare', result.stderr)
        self.assertFalse((self.world.parent / 'bot-sources.json').exists())

    def test_cleanup_oserror_is_not_silently_skipped(self):
        bot = 'ee2337bd-ef1b-3585-94ad-53fcd1977dd2'
        wp.assign(self.world, 1)
        data = self.world / 'players' / 'data' / f'{bot}.dat'
        previous = data.read_bytes()
        newest = self.players[3]
        os.utime(self.world / 'players' / 'data' / f'{newest}.dat', (3000, 3000))
        stats = self.world / 'players' / 'stats'
        (stats / f'{newest}.json').unlink()
        stale = stats / f'{bot}.json'
        unlink = Path.unlink

        def denied(path, *, missing_ok=False):
            if path == stale:
                raise PermissionError('synthetic read-only stale file')
            return unlink(path, missing_ok=missing_ok)

        with patch.object(Path, 'unlink', denied):
            with self.assertRaisesRegex(RuntimeError, 'could not prepare'):
                wp.assign(self.world, 1)
        self.assertEqual(data.read_bytes(), previous)
        self.assertTrue(stale.is_file())

    def test_a_profile_without_a_saved_position_is_not_used_as_a_spawn(self):
        newest = self.world / 'players' / 'data' / f'{self.players[4]}.dat'
        name, root = wp.read_nbt(newest.read_bytes())
        root[1][:] = [field for field in root[1] if field[1] != b'Pos']
        newest.write_bytes(wp.write_nbt(name, root))
        self.assertEqual(wp.assign(self.world, 1)['Bot0']['source'], self.players[3])

    def test_a_damaged_file_is_skipped(self):
        newest = self.world / 'players' / 'data' / f'{self.players[4]}.dat'
        newest.write_bytes(b'not gzip')
        os.utime(newest, (5000, 5000))
        result = wp.assign(self.world, 2)
        self.assertEqual([result['Bot0']['source'], result['Bot1']['source']], [self.players[3], self.players[2]])

    def test_a_world_inside_the_repository_is_refused(self):
        self.assertTrue(wp.in_repository(wp.ROOT / 'tools' / 'not-ignored-world'))
        self.assertFalse(wp.in_repository(self.world))


if __name__ == '__main__':
    unittest.main()
