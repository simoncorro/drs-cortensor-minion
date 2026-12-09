import contextlib
import io
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock
from pathlib import Path

import new_track

HERE = Path(__file__).resolve().parent.parent


class Track(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dest = Path(tmp.name)

    def make(self, name="mi-track"):
        return new_track.create(name, self.dest)


class Creation(Track):
    def test_creates_a_self_contained_folder_ready_to_configure(self):
        root = self.make()
        self.assertEqual(root, self.dest / "mi-track")
        for part in ("core/runner.py", "core/guard.py", "core/schema.py", "config/settings.py",
                     "scripts/start_daemons.ps1", "scripts/healthcheck.py", "tests/test_guard.py",
                     ".env.example", ".gitignore", "TRACK.md"):
            self.assertTrue((root / part).is_file(), part)

    def test_state_folders_exist_empty_and_are_isolated_from_the_template(self):
        root = self.make()
        for folder in ("data", "logs", "inbox", "candidates"):
            self.assertEqual(list((root / folder).iterdir()), [], folder)
        other = new_track.create("otro", self.dest)
        self.assertNotEqual(root / "data", other / "data")

    def test_it_never_copies_secrets_state_or_caches(self):
        root = self.make()
        names = {p.name for p in root.rglob("*")}
        self.assertNotIn(".env", names)
        self.assertNotIn("__pycache__", names)
        self.assertNotIn("test_new_track.py", names)  # it imports new_track.py, which is not copied
        self.assertFalse([p for p in root.rglob("*") if p.suffix in (".pyc", ".db", ".bak")])

    def test_env_example_carries_the_track_name(self):
        text = (self.make("hack-26") / ".env.example").read_text("utf-8")
        self.assertTrue(text.startswith("# Track: hack-26"))
        self.assertIn("API_KEY=change-me", text)

    def test_guide_names_exactly_three_files_to_edit(self):
        guide = (self.make() / "TRACK.md").read_text("utf-8")
        for part in (".env", "core/guard.py", "core/runner.py", "--dry-run", "mi-track"):
            self.assertIn(part, guide)
        section = guide.split("## ")[[s.split("\n")[0] for s in guide.split("## ")].index("Los 3 archivos a tocar")]
        self.assertEqual(section.count("\n1. ") + section.count("\n2. ") + section.count("\n3. "), 3)


class Safety(Track):
    def test_bad_names_are_rejected_before_touching_the_disk(self):
        for bad in ("", "../x", "a/b", "a\b", "A B", "-x", ".", "..", "x" * 41, "con:"):
            with self.subTest(name=bad), self.assertRaises(ValueError):
                new_track.create(bad, self.dest)
        self.assertEqual(list(self.dest.iterdir()), [])

    def test_an_existing_folder_is_never_overwritten(self):
        keep = self.dest / "mi-track" / ".env"
        keep.parent.mkdir()
        keep.write_text("API_KEY=real", "utf-8")
        with self.assertRaises(FileExistsError):
            self.make()
        self.assertEqual(keep.read_text("utf-8"), "API_KEY=real")

    def test_a_failed_copy_leaves_no_half_built_folder(self):
        real = shutil.copytree

        def boom(*a, **k):
            real(*a, **k)
            raise OSError("disk full")
        with mock.patch.object(new_track.shutil, "copytree", boom):
            with self.assertRaises(OSError):
                self.make()
        self.assertFalse((self.dest / "mi-track").exists())


class Cli(Track):
    def run_cli(self, *argv):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = new_track.main([*argv, "--dest", str(self.dest)])
        return code, out.getvalue()

    def test_prints_the_next_steps(self):
        code, out = self.run_cli("mi-track")
        self.assertEqual(code, 0)
        self.assertIn("TRACK.md", out)
        self.assertIn("--dry-run", out)

    def test_invalid_name_exits_with_an_error_and_creates_nothing(self):
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as ctx:
            self.run_cli("../evil")
        self.assertNotEqual(ctx.exception.code, 0)
        self.assertEqual(list(self.dest.iterdir()), [])


class GeneratedTrackWorks(Track):
    def test_it_imports_from_its_own_folder(self):
        root = self.make()
        code = "import core.runner, core.watcher, scripts.healthcheck, core; print(core.__file__)"
        shown = subprocess.run([sys.executable, "-c", code], cwd=root, capture_output=True, text=True,
                               check=True).stdout
        self.assertTrue(Path(shown.strip()).resolve().is_relative_to(root.resolve()))


class StartScript(unittest.TestCase):
    """Static check: starting PowerShell costs ~15 s here. The real behaviour was verified by hand."""

    def setUp(self):
        self.text = (HERE / "scripts" / "start_daemons.ps1").read_text("utf-8")

    def test_skip_tests_switch_has_a_fast_alias(self):
        self.assertRegex(self.text, r"(?m)^param\(\[Alias\('Fast'\)\]\[switch\]\$SkipTests\)")

    def test_tests_run_only_when_not_skipped_and_the_config_is_always_checked(self):
        before_tests = self.text[:self.text.index("python -m unittest")]
        self.assertIn("if ($SkipTests)", before_tests)
        self.assertIn("else {", before_tests)
        self.assertLess(self.text.index("python -m unittest"), self.text.index("--check-config"))
        self.assertEqual(self.text.count("--check-config"), 1)
        self.assertNotIn("if ($SkipTests)", self.text[self.text.index("--check-config") - 200:])


if __name__ == "__main__":
    unittest.main()
