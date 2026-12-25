"""Regression tests for the data-pack upgrade fidelity harness."""
import struct
import tempfile
import unittest
from pathlib import Path

from tests.test_anvil_dump import compound, entry, named_root, tag_string
from tests.test_world_compare_gzip import region
from tools import datapack_upgrade_fidelity as fidelity


class ErrorsPatternTests(unittest.TestCase):
    def test_benign_chat_is_not_a_pack_error(self):
        # A player chat echo merely contains the words "Missing"/"No key"; it is not a
        # data-pack or registry diagnostic, so it must never become a fatal problem.
        for line in ("<Steve> Missing key", "<Alex> No key for that",
                     "[20:15:30] [Server thread/INFO]: <Steve> Missing key"):
            with self.subTest(line=line):
                self.assertIsNone(fidelity.ERRORS.search(line))

    def test_real_pack_errors_still_match(self):
        for line in ("[Server] Failed to load datapacks",
                     "Missing key minecraft:foo",
                     "[20:15:30] [Server thread/ERROR]: Missing key minecraft:foo",
                     "[20:15:30] [Server thread/ERROR]: No key type in registry",
                     "Unknown registry key minecraft:missing",
                     "Errors in registry minecraft:predicate"):
            with self.subTest(line=line):
                self.assertIsNotNone(fidelity.ERRORS.search(line))


class BlocksTests(unittest.TestCase):
    def test_decodes_rows_across_packed_words_and_overwrites_duplicate_sections(self):
        # A 17-state palette needs five bits per cell (12 cells per word).
        # A 256-cell row therefore starts partway through some words.
        states = [("minecraft:stone", [], "minecraft:stone")]
        for facing in ("north", "south", "east", "west"):
            for half in ("bottom", "top"):
                for waterlogged in ("false", "true"):
                    # Noncanonical NBT property order, independently expected canonical name.
                    props = [("waterlogged", waterlogged), ("shape", "straight"),
                             ("half", half), ("facing", facing)]
                    name = f"minecraft:oak_stairs[facing={facing},half={half},shape=straight,waterlogged={waterlogged}]"
                    states.append(("minecraft:oak_stairs", props, name))
        indices = [(i * 7 + i // 256) % len(states) for i in range(4096)]
        words = [sum(v << (5 * j) for j, v in enumerate(indices[i:i + 12]))
                 for i in range(0, len(indices), 12)]

        def palette(values, modern):
            if modern and all(not props for _, props, _ in values):
                return struct.pack(">Bi", 8, len(values)) + b"".join(tag_string(name) for name, _, _ in values)
            entries = []
            for name, props, _ in values:
                key = ("id" if props else "") if modern else "Name"
                tags = [entry(8, key, tag_string(name))]
                if props:
                    tags.append(entry(10, "properties" if modern else "Properties", compound(
                        [entry(8, k, tag_string(v)) for k, v in props])))
                entries.append(compound(tags))
            return struct.pack(">Bi", 10, len(entries)) + b"".join(entries)

        def section(y, values, modern, packed=()):
            tags = [entry(9, "palette", palette(values, modern))]
            if packed:
                tags.append(entry(12, "data", struct.pack(">i", len(packed)) +
                                  struct.pack(f">{len(packed)}Q", *packed)))
            return compound([entry(1, "Y", struct.pack(">b", y)), entry(10, "block_states", compound(tags))])

        stone = [states[0]]
        dirt = [("minecraft:dirt", [], "minecraft:dirt")]
        for modern in (False, True):
            with self.subTest(modern=modern), tempfile.TemporaryDirectory() as tmp:
                world = Path(tmp)
                folder = world / ("dimensions/minecraft/overworld/region" if modern else "region")
                folder.mkdir(parents=True)
                # Duplicate Y=-2: the later singleton section replaces all earlier rows.
                sections = [section(-2, stone, modern), section(-1, states, modern, words),
                            section(-2, dirt, modern), compound([entry(1, "Y", b"\x00")])]
                chunk = named_root([
                    entry(3, "xPos", struct.pack(">i", -1)),
                    entry(3, "zPos", struct.pack(">i", -33)),
                    entry(8, "Status", tag_string("minecraft:full")),
                    entry(9, "sections", struct.pack(">Bi", 10, len(sections)) + b"".join(sections)),
                ])
                (folder / "r.-1.-2.mca").write_bytes(region({(31, 31): (2, chunk)}))
                decoded = fidelity.blocks(world, [(-1, -33), (-2, -33), (32, 32)])
                self.assertEqual(set(decoded), {(-1, -33)})
                status, column = decoded[(-1, -33)]
                self.assertEqual(status, "minecraft:full")
                self.assertEqual(set(column), set(range(-32, 0)))
                for y in range(-32, -16):
                    self.assertEqual(column[y], ["minecraft:dirt"] * 256)
                for relative_y in range(16):
                    offset = relative_y * 256
                    expected = [states[index][2] for index in indices[offset:offset + 256]]
                    self.assertEqual(column[-16 + relative_y], expected)


if __name__ == "__main__":
    unittest.main()
