"""Preparation cache keys follow working-tree inputs, and both producers agree."""
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from tools import lab, pr_ready
from tools.ci import prepare_key as prepare_key_mod

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "tools/ci/vanilla-data.sh"
BASH = shutil.which("bash")
POSIX = os.name == "posix" and BASH is not None


def git(root, *arguments):
    return subprocess.run(["git", *arguments], cwd=root, capture_output=True, text=True,
                          encoding="utf-8", check=True).stdout


def index_key(root):
    listing = git(root, "ls-files", "-s", "--", *prepare_key_mod.PATHS)
    return hashlib.sha256(listing.encode("utf-8")).hexdigest()[:16]


class PrepareKeyRepo:
    def __init__(self, root):
        self.root = Path(root)
        git(self.root, "init")
        for key, value in (("core.quotePath", "true"), ("core.autocrlf", "false"),
                           ("core.hooksPath", str(self.root / "no-hooks")),
                           ("commit.gpgsign", "false"), ("user.name", "Test"),
                           ("user.email", "test@example.invalid")):
            git(self.root, "config", key, value)
        self.write_inputs()
        git(self.root, "add", ".")
        git(self.root, "commit", "-m", "base")

    def write(self, path, text, mode=0o644):
        destination = self.root / path
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_text(text, encoding="utf-8", newline="\n")
        destination.chmod(mode)

    def write_inputs(self):
        self.write("research-lock.json", json.dumps({"version": lab.VERSION}) + "\n")
        self.write("crates/horizon-prepare/input.txt", "v1\n")
        self.write("mods/horizon/src/test/java/Oracle.java", "class Oracle {}\n")
        for relative in prepare_key_mod.PATHS:
            source = ROOT / relative
            destination = self.root / relative
            if destination.exists() or source.is_dir() or not source.is_file():
                continue
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, destination)


class PrepareKeyTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.repo = PrepareKeyRepo(directory.name)
        self.root = self.repo.root

    def key(self):
        return prepare_key_mod.prepare_key(self.root)

    def test_clean_checkout_matches_the_index_listing(self):
        self.assertEqual(self.key(), index_key(self.root))
        self.assertEqual(prepare_key_mod.prepare_listing(self.root),
                         git(self.root, "ls-files", "-s", "--", *prepare_key_mod.PATHS))

    def test_unstaged_edit_changes_the_key(self):
        clean = self.key()
        self.repo.write("crates/horizon-prepare/input.txt", "v2\n")
        dirty = self.key()
        self.assertNotEqual(dirty, clean)
        self.assertEqual(index_key(self.root), clean)
        self.repo.write("crates/horizon-prepare/input.txt", "v1\n")
        self.assertEqual(self.key(), clean)

    def test_staged_edit_changes_the_key_and_matches_the_new_index(self):
        clean = self.key()
        self.repo.write("crates/horizon-prepare/input.txt", "v2\n")
        git(self.root, "add", "crates/horizon-prepare/input.txt")
        staged = self.key()
        self.assertNotEqual(staged, clean)
        self.assertEqual(staged, index_key(self.root))

    def test_untracked_source_changes_the_key(self):
        clean = self.key()
        self.repo.write("crates/horizon-prepare/extra.txt", "new\n")
        self.assertNotEqual(self.key(), clean)
        self.assertEqual(index_key(self.root), clean)

    def test_deleted_tracked_source_changes_the_key(self):
        clean = self.key()
        (self.root / "crates/horizon-prepare/input.txt").unlink()
        self.assertNotEqual(self.key(), clean)
        self.assertEqual(index_key(self.root), clean)

    def test_python_producers_agree(self):
        script = subprocess.check_output([sys.executable, "tools/ci/prepare_key.py"],
                                         cwd=self.root, text=True).strip()
        with mock.patch.object(pr_ready, "ROOT", self.root):
            ready = pr_ready.prepare_key()
        self.assertEqual(self.key(), script)
        self.assertEqual(self.key(), ready)
        self.repo.write("crates/horizon-prepare/input.txt", "v2\n")
        dirty = subprocess.check_output([sys.executable, "tools/ci/prepare_key.py"],
                                        cwd=self.root, text=True).strip()
        with mock.patch.object(pr_ready, "ROOT", self.root):
            self.assertEqual(pr_ready.prepare_key(), dirty)
        self.assertNotEqual(dirty, script)


@unittest.skipUnless(POSIX, "runs the POSIX preparation script")
class PrepareKeyShellTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.repo = PrepareKeyRepo(self.root)
        self.source = self.root / "source"
        self.cache = self.root / "cache"
        version = lab.VERSION
        (self.source / "minecraft" / version).mkdir(parents=True)
        (self.source / "minecraft" / version / "prepared.json").write_text("{}\n")
        (self.source / "minecraft" / version / "manifest.json").write_text(json.dumps({
            "assetIndex": {"id": "34", "sha1": "0" * 40, "url": "https://example.invalid/index"},
        }))
        (self.source / "horizon-client" / version / "assets/minecraft/sounds").mkdir(parents=True)
        (self.source / "horizon-client" / version / "assets/minecraft/lang").mkdir(parents=True)
        (self.source / "horizon-client" / version / "assets/minecraft/sounds.json").write_text("{}\n")
        (self.source / "horizon-client" / version / "assets/minecraft/sounds/fixture.ogg").write_text("sound\n")
        (self.source / "horizon-client" / version / "assets/minecraft/lang/en_us.json").write_text("{}\n")
        (self.source / "horizon-client" / version / "assets/pack.mcmeta").write_text("pack\n")
        (self.source / "tools").mkdir()
        extras = self.cache / "launcher-assets" / version / "assets"
        (extras / "indexes").mkdir(parents=True)
        sound = b"sound fixture"
        language = b"language fixture"
        pack = b"pack fixture"
        objects = {
            "minecraft/sounds.json": sound,
            "minecraft/sounds/fixture.ogg": sound,
            "minecraft/lang/en_us.json": language,
            "pack.mcmeta": pack,
        }
        index = json.dumps({"objects": {name: {"hash": hashlib.sha1(data).hexdigest()}
                                        for name, data in objects.items()}}).encode()
        (self.source / "minecraft" / version / "manifest.json").write_text(json.dumps({
            "assetIndex": {"id": "34", "sha1": hashlib.sha1(index).hexdigest(),
                           "url": "https://example.invalid/index"},
        }))
        (extras / "indexes/34.json").write_bytes(index)
        for data in objects.values():
            digest = hashlib.sha1(data).hexdigest()
            destination = extras / "objects" / digest[:2] / digest
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_bytes(data)
        target = self.root / "target/release"
        target.mkdir(parents=True)
        preparer = target / "horizon-prepare"
        preparer.write_text(
            "#!/bin/sh\n"
            f"mkdir -p .local/horizon-client/{version} .local/datagen\n"
            "cat crates/horizon-prepare/input.txt > .local/horizon-client/"
            f"{version}/generated\n"
            "printf '{}' > .local/horizon-client/"
            f"{version}/horizon-resources.json\n"
            "if [ \"$1\" = sounds ]; then\n"
            f"  mkdir -p .local/horizon-client/{version}/assets/minecraft/sounds\n"
            f"  printf '{{}}' > .local/horizon-client/{version}/assets/minecraft/sounds.json\n"
            f"  printf 'sound fixture' > .local/horizon-client/{version}/assets/minecraft/sounds/fixture.ogg\n"
            "fi\n"
            "if [ \"$1\" = languages ]; then\n"
            f"  mkdir -p .local/horizon-client/{version}/assets/minecraft/lang\n"
            f"  printf 'pack fixture' > .local/horizon-client/{version}/assets/pack.mcmeta\n"
            f"  printf 'language fixture' > .local/horizon-client/{version}/assets/minecraft/lang/en_us.json\n"
            "fi\n"
        )
        preparer.chmod(0o755)
        cargo = self.root / "bin/cargo"
        cargo.parent.mkdir()
        cargo.write_text("#!/bin/sh\nexit 0\n")
        cargo.chmod(0o755)
        self.env = dict(os.environ, PATH=str(self.root / "bin") + os.pathsep + os.environ["PATH"],
                        HORIZON_PERSISTENT_CACHE="true", HORIZON_PREPARED_CACHE=str(self.cache),
                        HORIZON_SHARED_SOURCE=str(self.source), RUNNER_TEMP=str(self.root / "tmp"),
                        CARGO_TARGET_DIR=str(self.root / "target"))
        (self.root / "tmp").mkdir()
        git(self.root, "add", ".")
        git(self.root, "commit", "-m", "fixture")

    def run_prepare(self):
        result = subprocess.run([BASH, "tools/ci/vanilla-data.sh"], cwd=self.root, env=self.env,
                                capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return result.stdout

    def generated(self):
        return (self.root / ".local/horizon-client" / lab.VERSION / "generated").read_text()

    def test_shell_key_matches_python_on_clean_and_dirty_trees(self):
        clean = prepare_key_mod.prepare_key(self.root)
        output = self.run_prepare()
        self.assertIn(f"prepared key {clean} ", output)
        self.repo.write("crates/horizon-prepare/input.txt", "v2\n")
        dirty = prepare_key_mod.prepare_key(self.root)
        self.assertNotEqual(dirty, clean)
        output = self.run_prepare()
        self.assertIn(f"prepared key {dirty} ", output)
        self.assertNotIn(f"prepared key {clean} fresh", output)

    def test_unstaged_edit_does_not_reuse_stale_prepared_output(self):
        first = self.run_prepare()
        clean = prepare_key_mod.prepare_key(self.root)
        self.assertIn(f"prepared key {clean} ", first)
        self.assertEqual(self.generated(), "v1\n")
        self.assertIn("fresh", self.run_prepare())
        self.repo.write("crates/horizon-prepare/input.txt", "v2\n")
        dirty = self.run_prepare()
        self.assertNotIn(f"prepared key {clean} fresh", dirty)
        self.assertEqual(self.generated(), "v2\n")
        self.assertIn(f"prepared key {prepare_key_mod.prepare_key(self.root)} ", dirty)

    def test_untracked_and_deleted_sources_do_not_reuse_the_clean_key(self):
        self.run_prepare()
        clean = prepare_key_mod.prepare_key(self.root)
        self.repo.write("crates/horizon-prepare/extra.txt", "new\n")
        untracked = self.run_prepare()
        self.assertNotIn(f"prepared key {clean} fresh", untracked)
        (self.root / "crates/horizon-prepare/extra.txt").unlink()
        (self.root / "crates/horizon-prepare/input.txt").unlink()
        deleted = self.run_prepare()
        self.assertNotIn(f"prepared key {clean} fresh", deleted)


if __name__ == "__main__":
    unittest.main()
