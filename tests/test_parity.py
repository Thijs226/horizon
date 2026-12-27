import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tools import parity


class _FakeExecutor:
    """Scripted executor: returns a canned status for each (label, reuse) pair."""
    dead = False
    max_peak = None
    name = 'fake'

    def __init__(self, plan):
        self.plan = plan
        self.pending = []
        self.submits = []

    def free(self):
        return 8

    def accepts(self, name):
        return True

    def fits(self, expected, only_here=True):
        return True

    def start(self, name, script, reuse, expected, shard=None):
        self.submits.append((name, reuse))
        self.pending.append((name, reuse))
        return True

    def poll(self):
        finished = [(label, {'status': self.plan[(label, reuse)],
                             'seconds': 1, 'dependencies': []})
                    for label, reuse in self.pending]
        self.pending.clear()
        return finished


def _drive(rounds, plan):
    ex = _FakeExecutor(plan)
    state = {'harnesses': {'h': {'seconds': 1, 'oracle_reuse': True, 'status': 'pass'}}}
    with mock.patch.object(parity, 'save_state'), mock.patch.object(parity, 'publish'):
        results, _ = parity.run(
            {'h': 'tools/test_h_parity.py'}, state,
            hasher=None, environment_digest='env', executors=[ex],
            reuse_oracles=True, rounds=rounds, known_flaky={},
        )
    return results['h'], ex.submits


class ParityRetryTests(unittest.TestCase):
    def test_reused_oracle_marker_survives_multi_round_retry(self):
        # One-round control: a fresh diagnostic retry after a reused-oracle failure stays failed and keeps the marker.
        one, _ = _drive({'h': 1}, {('h', True): 'fail', ('h', False): 'pass'})
        self.assertEqual(one.get('status'), 'fail')
        self.assertIs(one.get('oracle_reuse'), False)
        self.assertEqual(one.get('retried'), 'reused oracle results')
        self.assertEqual(one.get('retry_status'), 'pass')

        # Two rounds: round 1 is retried fresh as a diagnostic, so the final round's label is 'h~2'.
        two, submits = _drive(
            {'h': 2},
            {('h', True): 'fail', ('h', False): 'pass', ('h~2', True): 'pass'},
        )
        self.assertIn(('h', False), submits, 'round 1 must have been retried fresh')
        self.assertEqual(two.get('status'), 'fail')
        self.assertIs(two.get('oracle_reuse'), False)
        self.assertEqual(two.get('retried'), 'reused oracle results')
        self.assertEqual(two.get('retry_status'), 'pass')



class NarrowRustSourcesTests(unittest.TestCase):
    """A scope is closed only if grouped imports and #[path] modules stay inside it (#29877)."""

    def narrow(self, a_rs, scope):
        files = {
            'crates/demo/Cargo.toml': '[package]\nname = "demo"\n',
            'crates/demo/src/lib.rs': 'pub mod a;\npub mod b;\n',
            'crates/demo/src/a.rs': a_rs,
            'crates/demo/src/b.rs': 'pub fn h() {}\n',
        }
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for relative, text in files.items():
                path = root / relative
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(text)
            sources = sorted(relative for relative in files if relative.endswith('.rs'))
            with mock.patch.object(parity, 'ROOT', root):
                return parity.narrow_rust_sources(sources, scope)

    def test_grouped_import_of_outside_module_rejects_scope(self):
        kept, reason = self.narrow('use crate::{b::h};\npub fn f() { h(); }\n',
                                   ['crates/demo/src/a.rs'])
        self.assertIn('crate::b::h', reason)
        self.assertIn('crates/demo/src/b.rs', kept)  # nothing dropped: the scope isn't closed

    def test_grouped_import_inside_scope_narrows(self):
        kept, reason = self.narrow('use crate::{b::h};\npub fn f() { h(); }\n',
                                   ['crates/demo/src/a.rs', 'crates/demo/src/b.rs'])
        self.assertIsNone(reason)
        self.assertIn('crates/demo/src/b.rs', kept)

    def test_path_module_outside_scope_rejects_scope(self):
        kept, reason = self.narrow('#[path = "b.rs"]\nmod b;\npub fn f() { b::h(); }\n',
                                   ['crates/demo/src/a.rs'])
        self.assertIn('declares module b outside the scope', reason)
        self.assertIn('crates/demo/src/b.rs', kept)

    def test_path_module_inside_scope_narrows(self):
        kept, reason = self.narrow('#[path = "b.rs"]\nmod b;\npub fn f() { b::h(); }\n',
                                   ['crates/demo/src/a.rs', 'crates/demo/src/b.rs'])
        self.assertIsNone(reason)
        self.assertIn('crates/demo/src/b.rs', kept)


if __name__ == '__main__':
    unittest.main()
