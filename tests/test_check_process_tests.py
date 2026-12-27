"""tools/ci/check_process_tests.py: an unignored test may not start a child process."""
import subprocess
import sys
import textwrap
import unittest
from pathlib import Path

from tools.ci import check_process_tests as check

ROOT = Path(__file__).resolve().parents[1]


def names(source, listed=()):
    return [(function.name, chain) for function, chain in check.offenders_in(textwrap.dedent(source), list(listed))]


class ProcessTests(unittest.TestCase):
    def test_a_test_that_runs_a_command_or_reaches_one_through_a_helper_is_named(self):
        source = """\
            use std::process::Command;
            fn tool() -> Command { Command::new(env!("CARGO_BIN_EXE_tool")) }
            fn run(args: &[&str]) -> String { String::from_utf8(tool().args(args).output().unwrap().stdout).unwrap() }
            struct Scene;
            impl Scene { fn start() -> Self { let _ = std::process::Command::new("sh").spawn(); Scene } }
            #[test] fn direct() { assert!(Command::new("true").status().unwrap().success()); }
            #[test] fn helper() { run(&["new"]); }
            #[test] fn through_a_type() { Scene::start(); }
            #[test] fn builds_only() { let _ = tool(); }
            #[test] #[ignore = "daily"] fn moved() { run(&[]); }
            #[cfg(windows)] #[test] fn windows_only() { run(&[]); }
            #[cfg(target_os = "windows")] #[test] fn windows_by_name() { run(&[]); }
            """
        self.assertEqual(names(source), [("direct", "runs a Command"), ("helper", "run -> runs a Command"),
                                         ("through_a_type", "start -> runs a Command")])

    def test_command_parameter_and_bare_builder_call_launch(self):
        source = """\
            use std::process::Command;
            fn succeeds(command: &mut Command) { command.output().unwrap(); }
            fn finish(mut check: std::process::Command) { check.status().unwrap(); }
            fn stage(root: &Path) -> Command { Command::new(root) }
            #[test] fn from_parameter() { succeeds(&mut stage(root())); }
            #[test] fn by_value() { finish(stage(root())); }
            #[test] fn direct_builder() { stage(root()).output().unwrap(); }
            #[test] fn ignored_builder() { stage(root()); }
            #[test] #[ignore = "daily"] fn moved_builder() { stage(root()).status().unwrap(); }
            """
        self.assertEqual(names(source), [
            ("from_parameter", "succeeds -> runs a Command"),
            ("by_value", "finish -> runs a Command"),
            ("direct_builder", "runs a Command"),
        ])

    def test_command_type_without_direct_launch_is_not_a_process(self):
        source = """\
            use std::process::Command;
            fn not_a_launch(command: &Command, effect: Effect) { effect.status(); }
            fn stage(root: &Path) -> Command { Command::new(root) }
            fn answer() -> Effect { Effect::default() }
            #[test] fn unrelated_receiver() { not_a_launch(&stage(root()), effect()); }
            #[test] fn unrelated_status() { answer().status(); }
            #[test] fn other_module() { other::stage(root()).output(); }
            #[test] fn other_method() { other.stage(root()).output(); }
            #[test] fn other_module_spaced() { other :: stage(root()).output(); }
            #[test] fn other_method_spaced() { other . stage(root()).output(); }
            #[test] fn builds_only() { stage(root()); }
            """
        self.assertEqual(names(source), [])

    def test_only_outer_command_parameters_are_used(self):
        source = """\
            use std::process::Command;
            fn check(_factory: fn(command: Command), command: Effect) { command.status(); }
            fn finish<F: Fn((u8, u8)) -> Command>(_factory: F, command: &mut std::process::Command) {
                command.status();
            }
            #[test] fn callback_parameter() { check(factory, effect()); }
            #[test] fn real_parameter() { finish(factory, command()); }
            """
        self.assertEqual(names(source), [("real_parameter", "finish -> runs a Command")])

    def test_only_the_outer_return_type_marks_a_command_builder(self):
        source = """\
            use std::process::Command;
            fn make() -> Command { Command::new("x") }
            fn inspect<F>(_: F) -> Effect where F: Fn() -> Command { Effect }
            fn builder<F: Fn() -> Effect>(_: F) -> Command where F: Clone { Command::new("x") }
            #[test] fn callback_return() { inspect(make).status(); }
            #[test] fn real_return() { builder(effect).status(); }
            """
        self.assertEqual(names(source), [("real_return", "runs a Command")])

    def test_a_turbofish_call_to_a_command_builder_can_launch(self):
        source = """\
            use std::process::Command;
            fn builder<T>() -> Command { Command::new("x") }
            #[test] fn launches() { builder::<Vec<u8>>().status(); }
            #[test] fn spaced() { builder :: <u8> ().output(); }
            #[test] fn builds_only() { builder::<u8>(); }
            #[test] fn unrelated() { other::builder::<u8>().status(); }
            #[test] fn unrelated_spaced() { other . builder::<u8>().status(); }
            """
        self.assertEqual(names(source), [("launches", "runs a Command"), ("spaced", "runs a Command")])

    def test_threads_and_other_status_methods_are_not_processes(self):
        source = """\
            fn spawn() -> u8 { let _ = std::process::Command::new("x").spawn(); 1 }
            #[test] fn a_thread() { std::thread::spawn(move || 1).join().unwrap(); }
            #[test] fn a_builder_thread() { std::thread::Builder::new().spawn(|| 1).unwrap(); }
            #[test] fn an_effect() { let effects = Effects::default(); assert!(effects.status().is_empty()); }
            """
        self.assertEqual(names(source), [])

    def test_a_command_in_a_comment_or_string_is_not_a_process(self):
        # `Command` in a comment or a string is not a constructed process; a `.status()`/`.arg()` on another
        # type must not turn such a mention into a "runs a Command" verdict (the false positive of finding t04).
        source = """\
            #[test] fn only_in_a_comment() {
                // Command is only mentioned here; this test never constructs one.
                let resp = client.get("/");
                assert_eq!(resp.status(), 200);
                parser.arg("ignored");
            }
            #[test] fn only_in_a_string() {
                let text = "Command is just a word in this string";
                assert_eq!(client.get("/").status(), 200);
                parser.args(&["ignored"]);
            }
            """
        self.assertEqual(names(source), [])

    def test_a_listed_helper_and_its_alias_start_a_process(self):
        source = """\
            use crate::runtime_leases::isolated_test as isolated;
            #[test] fn by_alias() { if isolated() { return; } }
            #[test] fn by_path() { horizon_mod_wasm::fixture::cached_answer(&root, exe, &bytes); }
            #[test] fn unrelated() { other::answer(); }
            """
        self.assertEqual(names(source, ["isolated_test", "fixture::cached_answer"]),
                         [("by_alias", "isolated"), ("by_path", "fixture::cached_answer")])

    def test_a_prefix_alias_of_a_listed_helper_starts_a_process(self):
        source = """\
            use crate::Hardware as Hw;
            use crate::fixture as f;
            use crate::{Report as Rep, other};
            use crate::engine as eng;
            use crate::NotHardware as Nope;
            #[test] fn by_type_alias() { Hw::detect(); }
            #[test] fn by_module_alias() { f::cached_answer(); }
            #[test] fn by_grouped_alias() { Rep::new(); }
            #[test] fn by_engine_alias() { eng::spawn(); }
            #[test] fn unrelated_alias() { Nope::detect(); }
            #[test] fn alias_of_another_function() { Hw::other(); }
            """
        self.assertEqual(names(source, ["Hardware::detect", "fixture::cached_answer", "Report::new",
                                        "engine::spawn"]),
                         [("by_type_alias", "Hw::detect"), ("by_module_alias", "f::cached_answer"),
                          ("by_grouped_alias", "Rep::new"), ("by_engine_alias", "eng::spawn")])
        # Only a `use` declaration aliases: a cast, a comment or a string mentioning one does not.
        self.assertEqual(names("#[test] fn t() { let _ = Hardware as Hw; Hw::detect(); }", ["Hardware::detect"]), [])
        self.assertEqual(names("// use crate::Hardware as Hw\n#[test] fn t() { Hw::detect(); }",
                               ["Hardware::detect"]), [])
        self.assertEqual(names('use crate::Hardware::{self as Hw};\n#[test] fn t() { Hw::detect(); }',
                               ["Hardware::detect"]), [("t", "Hw::detect")])

    def test_a_let_bound_command_builder_launches(self):
        source = """\
            use std::process::Command;
            fn make() -> Command { Command::new("x") }
            #[test] fn let_bound() { let mut c = make(); c.output().unwrap(); }
            #[test] fn let_bound_status() { let mut c = make(); c.status().unwrap(); }
            #[test] fn moved() { let mut c = make(); let mut d = c; d.output().unwrap(); }
            #[test] fn assigned() { let mut c; c = make(); c.output().unwrap(); }
            #[test] fn annotated() { let mut c: Command = other(); c.output().unwrap(); }
            #[test] fn builds_only() { let mut c = make(); }
            #[test] fn unrelated_local() { let mut c = effect(); c.output(); }
            #[test] fn module_builder() { let mut c = other::make(); c.output(); }
            """
        self.assertEqual(names(source), [("let_bound", "runs a Command"), ("let_bound_status", "runs a Command"),
                                         ("moved", "runs a Command"), ("assigned", "runs a Command"),
                                         ("annotated", "runs a Command")])

    def test_a_ufcs_command_finish_launches(self):
        source = """\
            use std::process::Command;
            fn make() -> Command { Command::new("x") }
            fn finish(c: &mut Command) { Command::output(c).unwrap(); }
            #[test] fn ufcs_output() { let mut c = Command::new("x"); Command::output(&mut c).unwrap(); }
            #[test] fn ufcs_status() { let mut c = make(); std::process::Command::status(&mut c).unwrap(); }
            #[test] fn ufcs_spawn() { let mut c = make(); Command::spawn(&mut c).unwrap(); }
            #[test] fn ufcs_parameter() { finish(&mut make()); }
            #[test] fn other_modules_command() { other::Command::output(&mut c).unwrap(); }
            """
        self.assertEqual(names(source), [("ufcs_output", "runs a Command"), ("ufcs_status", "runs a Command"),
                                         ("ufcs_spawn", "runs a Command"),
                                         ("ufcs_parameter", "finish -> runs a Command")])

    def test_shadowing_a_tracked_local_is_not_a_process(self):
        source = """\
            use std::process::Command;
            fn make() -> Command { Command::new("x") }
            fn finish(mut command: Command) { let command = effect(); command.output(); }
            #[test] fn shadowed() { let mut c = make(); let c = effect(); c.output(); }
            #[test] fn shadowed_in_a_block() {
                let mut c = make(); { let c = effect(); c.output(); } c.output().unwrap();
            }
            #[test] fn closure_parameter() { let mut c = make(); let f = |c: Effect| c.output(); }
            #[test] fn for_binding() { let mut c = make(); for c in effects { c.output(); } }
            #[test] fn match_binding() { let mut c = make(); match effect() { c => c.output(), _ => {} } }
            #[test] fn nested_fn_parameter() { let mut c = make(); fn inner(c: Effect) { c.output(); } }
            #[test] fn parameter_shadowed() { finish(make()); }
            #[test] fn builder_shadowed() { let make = effect(); make().output(); }
            #[test] fn shadowed_by_a_builder() { let c = effect(); let mut c = make(); c.output().unwrap(); }
            #[test] fn reassigned() { let mut c = make(); c = other(); c.output().unwrap(); }
            """
        # A reassignment cannot change the local's type, so `reassigned` still runs its Command.
        self.assertEqual(names(source), [("shadowed_in_a_block", "runs a Command"),
                                         ("shadowed_by_a_builder", "runs a Command"),
                                         ("reassigned", "runs a Command")])

    def test_the_committed_tree_has_no_process_starting_unit_test(self):
        result = subprocess.run([sys.executable, str(ROOT / "tools/ci/check_process_tests.py")],
                                capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stdout[-2000:])
        self.assertIn("0 unignored tests start a process", result.stdout)


if __name__ == "__main__":
    unittest.main()
