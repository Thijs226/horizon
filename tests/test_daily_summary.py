"""The daily tests' one issue: what opens, changes and closes it, and what may stand in it."""
import contextlib
import datetime as dt
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tools.ci import daily_each, daily_summary as summary, ignored_tests

COMMIT, NEXT = "a" * 40, "b" * 40
RUN = "https://github.com/horizon-rust/horizon/actions/runs/1"
DAY = dt.datetime(2026, 12, 24, 4, 30, tzinfo=dt.timezone.utc)
PANIC = "crates/horizon-client/src/game/mobs/fangs.rs:7:3"


def failure(test, panic=PANIC, ended=None):
    return {"test": test, "panic": panic, "ended": ended}


EXPECTED = {"horizon-client#1of2": {"a::b", "a::c", "a::d"}, "horizon-client#2of2": {"b::a", "b::b"}}
GUEST = ignored_tests.Row("horizon-client", "a::guest", "lib", "daily", "tools/ci/ignored-tests/topic.txt")._replace(
    reason="wasm-fixture")
SKIPS = {"horizon-client#1of2": {"a::guest": GUEST}, "horizon-client#2of2": {}}


def leg(number, count=2, **fields):
    """A leg's report: every test of the leg ran, those not in `fields` passed."""
    tests = sorted(EXPECTED.get(f"horizon-client#{number}of{count}", {"x::y"}))
    red = len(fields.get("failed", [])) + len(fields.get("passes_now", []))
    gone = [item["test"] for item in fields.get("gone", [])]
    ran = [test for test in tests if test not in gone]
    return {"shard": f"horizon-client#{number}of{count}", "tests": len(tests), "complete": True, "failed": [],
            "passes_now": [], "gone": [], "not_run": 0, "known": 0, "passed": len(ran) - red, "ran": ran,
            "unsteady": [], "skipped": ["a::guest"] if number == 1 and "a::guest" not in gone else [], **fields}


def result(*reports):
    return summary.collect(list(reports), EXPECTED, SKIPS)


def issue(text, state="open"):
    return {"number": 7, "state": state, "body": text}


class CollectTests(unittest.TestCase):
    def test_green_needs_every_leg_to_its_end(self):
        self.assertFalse(summary.is_red(result(leg(1), leg(2))))
        self.assertTrue(summary.is_red(result(leg(1))))
        self.assertTrue(summary.is_red(result()))
        # The report a leg writes before its first test.
        started = result(leg(1), {"shard": "horizon-client#2of2", "tests": 10, "complete": False})
        self.assertEqual(started["missing"], ["`horizon-client#2of2`: 2 of 2 tests have no result"])

    def test_only_this_runs_legs_with_every_test_by_name_count(self):
        for what, reports in {
            "another split's leg": [leg(1), leg(2, count=3)],
            "a leg too many": [leg(1), leg(2), leg(3, count=3)],
            "one leg twice": [leg(1), leg(1)],
            "a second report of a leg": [leg(1), leg(2), leg(2)],
            "a test left out, `complete` all the same": [leg(1, ran=["a::b", "a::c"], tests=2, passed=2), leg(2)],
            "another test in its place": [leg(1, ran=["a::b", "a::c", "a::x"]), leg(2)],
            "a test too many": [leg(1, ran=["a::b", "a::c", "a::d", "a::x"], passed=4), leg(2)],
            "no names": [leg(1, ran=None), leg(2)],
            "a result that is neither passed nor red": [leg(1, passed=2), leg(2)],
            "a skipped test it doesn't name": [leg(1, skipped=[]), leg(2)],
            "a test skipped that has to run": [leg(1), leg(2, skipped=["b::a"])],
            "a leg that says it is not complete": [leg(1), leg(2, complete=False)],
            "a file that is no report": [leg(1), leg(2), None],
        }.items():
            with self.subTest(what):
                self.assertTrue(result(*reports)["missing"])
                [(action, text)] = summary.plan(result(*reports), None, COMMIT, RUN, DAY)
                self.assertEqual(action, "create")
                self.assertIn("**Results incomplete:**", text)

    def test_the_expected_tests_are_the_rows(self):
        rows = {row.test for row in ignored_tests.daily_rows()
                if row.package == "horizon-client" and row.reference == "lib"
                and row.reason not in daily_each.SKIPPED}
        legs = summary.expected_legs("horizon-client", 8)
        skips = {test: row for leg in summary.expected_skips("horizon-client", 8).values() for test, row in leg.items()}
        # A reason no row has any more goes from SKIPPED.
        self.assertEqual({row.reason for row in skips.values()}, set(daily_each.SKIPPED))
        self.assertFalse(skips.keys() & set().union(*legs.values()))
        self.assertEqual(sorted(legs), [f"horizon-client#{number}of8" for number in range(1, 9)])
        self.assertLessEqual(rows, set().union(*legs.values()))
        self.assertEqual(sum(map(len, legs.values())), len(set().union(*legs.values())))

    def test_skipped_tests_are_named_with_the_reason_and_a_removed_one_is_red(self):
        green = result(leg(1), leg(2))
        self.assertFalse(summary.is_red(green))
        self.assertIn("1 skipped: needs the compiled wasm fixture, no workflow builds it\n- `a::guest`\n",
                      summary.body(green, COMMIT, RUN, DAY))
        removed = result(leg(1, gone=[{"test": "a::guest", "policy": GUEST.file}]), leg(2))
        self.assertEqual((removed["stale"], removed["missing"]), ({"a::guest": ("no longer exists", GUEST.file)}, []))
        self.assertNotIn("skipped", summary.body(removed, COMMIT, RUN, DAY))

    def test_only_names_locations_and_numbers_reach_the_issue(self):
        bad = "the game's | own text\n@someone"
        found = result(leg(1, failed=[failure("a::b", panic=bad, ended=bad)], passed=bad,
                           gone=[{"test": "a::c", "policy": bad}]), leg(2), {"shard": bad}, [bad])
        text = summary.body(found, COMMIT, RUN, DAY)
        self.assertNotIn("own text", text)
        self.assertNotIn("@someone", text)
        self.assertIn("| `a::b` | not reported |", text)

    def test_a_report_naming_a_test_that_is_not_its_legs_is_not_used(self):
        # `b::a` is a row, but the other leg's; `a::secret` has a test name's shape and no row.
        for name in ("a::secret", "b::a", None, ["a::b"]):
            for lists in ({"failed": [failure("a::b"), failure(name)]}, {"passes_now": [{"test": name}]},
                          {"gone": [{"test": name}]}, {"unsteady": [name]}):
                with self.subTest(name=name, lists=lists):
                    found = result(leg(1, **lists), leg(2))
                    self.assertEqual((found["failed"], found["stale"], found["unsteady"]), ({}, {}, set()))
                    self.assertEqual(len(found["missing"]), 1)
                    self.assertNotIn("a::secret", summary.body(found, COMMIT, RUN, DAY))


class PlanTests(unittest.TestCase):
    def plan(self, found, old, commit=NEXT):
        return summary.plan(found, old, commit, RUN, DAY + dt.timedelta(days=1))

    def test_nothing_is_written_while_all_is_green(self):
        self.assertEqual(self.plan(result(leg(1), leg(2)), None), [])
        self.assertEqual(self.plan(result(leg(1), leg(2)), issue("", "closed")), [])

    def test_the_same_red_changes_the_text_but_adds_no_comment(self):
        found = result(leg(1, failed=[failure("a::b")]), leg(2))
        [(action, text)] = self.plan(found, None, COMMIT)
        self.assertEqual(action, "create")
        self.assertTrue(text.startswith("🤖 Agent: "))
        [(action, later)] = self.plan(found, issue(text))
        self.assertEqual(action, "edit")
        # First seen stays the first run's day and commit.
        first = f"| `a::b` | `{PANIC}` | 2026-12-25 `{'a' * 9}` |"
        self.assertIn(first, text)
        self.assertIn(first, later)
        self.assertIn(f"on `{'b' * 9}`", later)

    def test_a_new_failure_is_a_comment_naming_only_it(self):
        text = summary.body(result(leg(1, failed=[failure("a::b")]), leg(2)), COMMIT, RUN, DAY)
        found = result(leg(1, failed=[failure("a::b"), failure("a::c", None, "timed out")]), leg(2))
        edit, comment = self.plan(found, issue(text))
        self.assertIn("| `a::c` | timed out |", edit[1])
        self.assertEqual(comment[0], "comment")
        self.assertIn("`a::c`", comment[1])
        self.assertNotIn("`a::b`", comment[1])

    def test_green_closes_it_and_the_next_red_opens_the_same_one_again(self):
        red = result(leg(1, failed=[failure("a::b")]), leg(2))
        text = summary.body(red, COMMIT, RUN, DAY)
        self.assertEqual([action for action, _ in self.plan(result(leg(1), leg(2)), issue(text))], ["close"])
        actions = self.plan(red, issue(text, "closed"))
        self.assertEqual([action[0] for action in actions], ["reopen", "edit", "comment"])
        self.assertIn(f"2026-12-25 `{'b' * 9}`", actions[1][1])

    def failures(self, names):
        found = result(leg(1), leg(2))
        found["failed"] = {name: (PANIC, None) for name in names}
        return found

    def test_hidden_failures_are_not_new_on_each_run(self):
        names = [f"test::{i:03d}" for i in range(205)]
        found = self.failures(names)
        [(action, text)] = self.plan(found, None)
        self.assertIn("and 5 more: see the run.", text)
        for _ in range(3):
            actions = self.plan(found, issue(text))
            self.assertEqual([a[0] for a in actions], ["edit"])
            text = actions[0][1]
        edit, comment = self.plan(self.failures(names + ["test::new"]), issue(text))
        self.assertIn("New since the last run:", comment[1])
        self.assertIn("- `test::new`", comment[1])
        self.assertNotIn("- `test::204`", comment[1])
        self.assertEqual([a[0] for a in self.plan(self.failures(names[:2]), issue(edit[1]))], ["edit"])

    def test_large_inexact_set_changes_are_not_named_as_new(self):
        names = [f"test::{i:04d}::" + "x" * 120 for i in range(500)]
        found = self.failures(names)
        [(action, text)] = self.plan(found, None)
        actions = self.plan(found, issue(text))
        self.assertEqual([a[0] for a in actions], ["edit"])
        text = actions[0][1]
        changed = self.failures(names[:-1] + ["test::replacement"])
        edit, comment = self.plan(changed, issue(text))
        self.assertIn("Failing test set changed", comment[1])
        self.assertNotIn("New since the last run:", comment[1])
        self.assertNotIn("test::replacement", comment[1])
        self.assertEqual([a[0] for a in self.plan(changed, issue(edit[1]))], ["edit"])
        small = self.failures([names[-2]])
        edit, comment = self.plan(small, issue(edit[1]))
        self.assertNotIn("New since the last run:", comment[1])
        self.assertEqual([a[0] for a in self.plan(small, issue(edit[1]))], ["edit"])
        edit, comment = self.plan(found, issue(edit[1]))
        self.assertIn("New since the last run:", comment[1])
        self.assertNotIn(f"- `{names[-2]}`", comment[1])

    def test_legacy_truncated_body_migrates_without_false_news(self):
        names = [f"test::{i:03d}" for i in range(205)]
        visible = summary.body(self.failures(names[:200]), COMMIT, RUN, DAY)
        legacy = "\n".join(line for line in visible.splitlines() if not line.startswith("<!--")) + "\n"
        legacy = legacy.replace("200 failed", "205 failed")
        legacy += "\nand 5 more: see the run.\n"
        actions = self.plan(self.failures(names), issue(legacy))
        self.assertEqual([a[0] for a in actions], ["edit"])
        self.assertEqual([a[0] for a in self.plan(self.failures(names), issue(actions[0][1]))], ["edit"])

    def test_issue_body_stays_within_budget_with_long_rows(self):
        names = [f"test::{i:03d}::" + "x" * 210 for i in range(400)]
        found = self.failures(names[:200])
        found["stale"] = {name: ("no longer exists", "tools/ci/ignored-tests/" + "p" * 100 + ".txt")
                          for name in names[200:]}
        found["missing"] = ["a report that is not one of this run's jobs"] * 1000
        text = self.plan(found, None)[0][1]
        self.assertLessEqual(len(text.encode("utf-8")), 65536)
        for heading in ("**Failing:**", "**Rows to take off:**", "**Results incomplete:**", "see the run"):
            self.assertIn(heading, text)
        self.assertEqual([a[0] for a in self.plan(found, issue(text))], ["edit"])

    def test_incomplete_run_keeps_last_complete_set_and_dates(self):
        both = result(leg(1, failed=[failure("a::b")]), leg(2, failed=[failure("b::a")]))
        text = summary.body(both, COMMIT, RUN, DAY)
        partial = result(leg(1, failed=[failure("a::b")]))
        actions = self.plan(partial, issue(text))
        self.assertEqual([a[0] for a in actions], ["edit"])
        partial_text = actions[0][1]
        self.assertIn("**Results incomplete:**", partial_text)
        self.assertNotIn("| `b::a` |", partial_text)
        actions = self.plan(both, issue(partial_text))
        self.assertEqual([a[0] for a in actions], ["edit"])
        self.assertIn(f"| `b::a` | `{PANIC}` | 2026-12-24 `{'a' * 9}` |", actions[0][1])
        changed = result(leg(1, failed=[failure("a::b"), failure("a::c")]), leg(2, failed=[failure("b::a")]))
        edit, comment = self.plan(changed, issue(partial_text))
        self.assertIn("`a::c`", comment[1])
        self.assertNotIn("`b::a`", comment[1])

    def test_incomplete_overflow_does_not_replace_complete_fingerprint(self):
        names = [f"test::{i:04d}::" + "x" * 120 for i in range(500)]
        found = self.failures(names)
        [(action, text)] = self.plan(found, None)
        partial = self.failures(names[:2])
        partial["missing"] = ["a shard left no report"]
        actions = self.plan(partial, issue(text))
        self.assertEqual([a[0] for a in actions], ["edit"])
        partial_text = actions[0][1]
        actions = self.plan(found, issue(partial_text))
        self.assertEqual([a[0] for a in actions], ["edit"])
        changed = self.failures(names[:-1] + ["test::replacement"])
        edit, comment = self.plan(changed, issue(partial_text))
        self.assertIn("Failing test set changed", comment[1])
        self.assertNotIn("New since the last run:", comment[1])

    def test_first_seen_survives_a_row_hidden_by_the_body_budget(self):
        target = "zz::target"
        text = summary.body(self.failures([target]), COMMIT, RUN, DAY)
        names = [f"test::{i:03d}::" + "x" * 210 for i in range(120)]
        crowded = self.failures(names + [target])
        crowded["stale"] = {name: ("no longer exists", "tools/ci/ignored-tests/" + "p" * 100 + ".txt")
                            for name in names}
        hidden = self.plan(crowded, issue(text))[0][1]
        self.assertNotIn(f"| `{target}` |", hidden)
        shown = self.plan(self.failures([target]), issue(hidden))[0][1]
        self.assertIn(f"| `{target}` | `{PANIC}` | 2026-12-24 `{'a' * 9}` |", shown)
        self.assertLessEqual(len(hidden.encode("utf-8")), 65536)

    def test_missing_first_seen_date_is_not_rewritten_as_today(self):
        names = [f"test::{i:03d}" for i in range(205)]
        old = summary.body(self.failures(names[:200]), COMMIT, RUN, DAY)
        # Legacy body stored neither the five omitted identities nor their dates.
        old = "\n".join(line for line in old.splitlines() if not line.startswith("<!--")) + "\n"
        old = old.replace("200 failed", "205 failed")
        old += "\nand 5 more: see the run.\n"
        shown = self.plan(self.failures([names[-1]]), issue(old))[0][1]
        self.assertIn(f"| `{names[-1]}` | `{PANIC}` | not retained |", shown)
        actions = self.plan(self.failures([names[-1]]), issue(shown))
        self.assertEqual([a[0] for a in actions], ["edit"])
        self.assertIn(f"| `{names[-1]}` | `{PANIC}` | not retained |", actions[0][1])

    def test_first_complete_run_after_partial_creation_is_conservative(self):
        partial = result(leg(1, failed=[failure("a::b")]))
        text = summary.body(partial, COMMIT, RUN, DAY)
        both = result(leg(1, failed=[failure("a::b")]), leg(2, failed=[failure("b::a")]))
        actions = self.plan(both, issue(text))
        self.assertEqual([a[0] for a in actions], ["edit"])
        changed = result(leg(1, failed=[failure("a::b"), failure("a::c")]), leg(2, failed=[failure("b::a")]))
        edit, comment = self.plan(changed, issue(actions[0][1]))
        self.assertIn("`a::c`", comment[1])
        self.assertNotIn("`b::a`", comment[1])

    def test_partial_new_name_is_not_part_of_the_last_complete_set(self):
        before = result(leg(1, failed=[failure("a::b")]), leg(2, failed=[failure("b::a")]))
        text = summary.body(before, COMMIT, RUN, DAY)
        partial = result(leg(1, failed=[failure("a::b"), failure("a::c")]))
        actions = self.plan(partial, issue(text))
        self.assertEqual([a[0] for a in actions], ["edit"])
        self.assertIn("| `a::c` |", actions[0][1])
        changed = result(leg(1, failed=[failure("a::b"), failure("a::c")]), leg(2, failed=[failure("b::a")]))
        edit, comment = self.plan(changed, issue(actions[0][1]))
        self.assertIn("New since the last complete run:", comment[1])
        self.assertIn("- `a::c`", comment[1])
        self.assertNotIn("- `b::a`", comment[1])
        self.assertEqual([a[0] for a in self.plan(changed, issue(edit[1]))], ["edit"])

    def test_date_history_that_exceeds_budget_is_explicitly_unknown(self):
        target = "zz::target"
        text = summary.body(self.failures([target]), COMMIT, RUN, DAY)
        crowded = self.failures([f"test::{i:04d}::" + "x" * 250 for i in range(500)] + [target])
        hidden = self.plan(crowded, issue(text))[0][1]
        self.assertLessEqual(len(hidden.encode("utf-8")), 65536)
        self.assertNotIn(f"| `{target}` |", hidden)
        shown = self.plan(self.failures([target]), issue(hidden))[0][1]
        self.assertIn(f"| `{target}` | `{PANIC}` | not retained |", shown)
        self.assertEqual([a[0] for a in self.plan(self.failures([target]), issue(shown))], ["edit"])

    def test_v1_omitted_identity_without_a_date_is_still_known(self):
        names = [f"test::{i:03d}" for i in range(205)]
        old = summary.body(self.failures(names[:200]), COMMIT, RUN, DAY)
        old = "\n".join(line for line in old.splitlines() if not line.startswith("<!--")) + "\n"
        old = old.replace("200 failed", "205 failed")
        old += "\nand 5 more: see the run.\n"
        old += f"<!-- daily-failures {summary.names_digest(names)} {json.dumps(names[200:])} -->\n"
        migrated = self.plan(self.failures(names), issue(old))
        self.assertEqual([a[0] for a in migrated], ["edit"])
        actions = self.plan(self.failures([names[-1]]), issue(migrated[0][1]))
        self.assertEqual([a[0] for a in actions], ["edit"])
        self.assertIn(f"| `{names[-1]}` | `{PANIC}` | not retained |", actions[0][1])


class MainTests(unittest.TestCase):
    def run_main(self, issues, reports, *options, expected=EXPECTED):
        writes = []
        self.status = None

        def call(method, path, body=None):
            if method == "GET":
                self.assertIn("creator=github-actions%5Bbot%5D", path)
                return issues
            writes.append((method, path, body))
            return None

        with tempfile.TemporaryDirectory() as folder, contextlib.redirect_stdout(io.StringIO()):
            for number, report in enumerate(reports):
                Path(folder, f"r{number}").mkdir()
                Path(folder, f"r{number}", "report.json").write_text(json.dumps(report))
            with mock.patch.object(summary, "expected_legs", return_value=expected), \
                    mock.patch.object(summary, "expected_skips", return_value=SKIPS):
                self.status = summary.main([folder, "--commit", COMMIT, "--run-url", RUN, "--package", "horizon-client",
                                            "--legs", "2", *options], call)
        return writes

    def test_only_the_issue_of_this_title_is_written(self):
        issues = [{"number": 9, "title": "Daily tests of something", "state": "open", "body": ""},
                  {"number": 8, "title": "Daily tests", "state": "closed", "body": ""},
                  {"number": 7, "title": "Daily tests", "state": "open", "body": ""}]
        writes = self.run_main(issues, [leg(1, failed=[failure("a::b")]), leg(2)])
        self.assertEqual({path for _, path, _ in writes},
                         {"repos/horizon-rust/horizon/issues/7", "repos/horizon-rust/horizon/issues/7/comments"})
        self.assertEqual(self.run_main(issues, [], "--dry-run"), [])

    def test_missing_reports_fail_the_job_and_leave_the_issue_open(self):
        issues = [{"number": 7, "title": "Daily tests", "state": "open", "body": ""}]
        for reports in ([], [leg(1)]):
            [(method, _, written)] = self.run_main(issues, reports)
            self.assertEqual((self.status, method), (1, "PATCH"))
            self.assertNotIn("state", written)
            self.assertIn("**Results incomplete:**", written["body"])
        writes = self.run_main(issues, [leg(1), leg(2)])
        self.assertEqual(self.status, 0)
        self.assertEqual(writes[-1][2]["state"], "closed")

    def test_a_shard_with_only_configured_skips_can_complete_the_run(self):
        issues = [{"number": 7, "title": "Daily tests", "state": "open", "body": ""}]
        expected = {**EXPECTED, "horizon-client#1of2": set()}
        skips_only = leg(1, tests=0, passed=0, ran=[])
        writes = self.run_main(issues, [skips_only, leg(2)], expected=expected)
        self.assertEqual(self.status, 0)
        self.assertEqual(writes[-1][2]["state"], "closed")


if __name__ == "__main__":
    unittest.main()
