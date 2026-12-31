import hashlib
import os
import shutil
import subprocess
import sys
import tempfile
import tomllib
import unittest
from pathlib import Path
from unittest.mock import patch
from zipfile import ZipFile

from tools.release import (
    DEMO,
    FILES,
    HOOK,
    SCREENSHOTS,
    checked,
    staged_files,
    validate,
    working_files,
    write_zip,
)


class ReleaseTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        for name, data in working_files():
            path = self.root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
        (self.root / HOOK).chmod(0o755)

    def test_project_identity_and_version_match_in_sources_and_cli(self):
        project = tomllib.loads((self.root / "pyproject.toml").read_text())["project"]
        self.assertEqual(project["name"], "lesorub")
        packages = tomllib.loads((self.root / "uv.lock").read_text())["package"]
        versions = [pkg["version"] for pkg in packages if pkg["name"] == project["name"]]
        self.assertEqual(versions, [project["version"]])
        expected = f"Lesorub {project['version']}"
        self.assertIn(f"**{expected}**", (self.root / "README.md").read_text(encoding="utf-8"))
        changes = (self.root / "CHANGELOG.md").read_text(encoding="utf-8")
        latest = next(line for line in changes.splitlines() if line.startswith("## "))
        self.assertEqual(latest, f"## {project['version']}")
        db = self.root / "unused.sqlite3"
        output = subprocess.check_output(
            [sys.executable, "-B", "-m", "calllog", "--version"],
            cwd=self.root,
            env={**os.environ, "CDR_DB": str(db)},
            text=True,
        )
        self.assertEqual(output.strip(), expected)
        self.assertFalse(db.exists())

    def test_only_reviewed_files_and_no_platform_metadata(self):
        private_marker = os.urandom(32)
        for name in (".env", "calls.sqlite3", "cdr_office", "examples/cmr_real", "tests/data.csv"):
            (self.root / name).write_bytes(private_marker)
        files = checked(working_files(self.root))
        out = self.root / "source.zip"
        write_zip(files, out)
        with ZipFile(out) as archive:
            self.assertEqual(set(archive.namelist()), {"Lesorub/" + name for name in FILES})
            for entry in archive.infolist():
                self.assertFalse(entry.extra)
                self.assertNotIn(private_marker, archive.read(entry))
                self.assertEqual(archive.read(entry), files[entry.filename.split("/", 1)[1]])
        with self.assertRaises(FileExistsError):
            write_zip(files, out)

    def test_only_reviewed_demo_screenshots_are_allowed(self):
        self.assertEqual(set(SCREENSHOTS), {"docs/screenshots/journal.png", "docs/screenshots/call-10.png"})
        readme = (self.root / "README.md").read_text(encoding="utf-8")
        for name in SCREENSHOTS:
            self.assertIn(f"]({name})", readme)
            data = (self.root / name).read_bytes()
            validate(name, data)
            for path, content in (
                (name, data + b"hidden metadata"),
                ("docs/screenshots/extra.png", data),
                ("README.md", data),
            ):
                with self.subTest(path=path), self.assertRaises(ValueError):
                    validate(path, content)
            with (
                patch.dict(SCREENSHOTS, {name: hashlib.sha256(b"text").hexdigest()}),
                self.assertRaises(ValueError),
            ):
                validate(name, b"text")

    def test_reject_modified_examples_links_and_private_values(self):
        for name in DEMO:
            with self.assertRaises(ValueError):
                validate(name, (self.root / name).read_bytes() + b"\n")
        for value in (b"\x00", b"/" + b"Users/example/file", b"ghp_" + b"A" * 32, b"+7" + b"1" * 10):
            with self.assertRaises(ValueError):
                validate("README.md", value)
        (self.root / "README.md").unlink()
        (self.root / "README.md").symlink_to(self.root / "LICENSE")
        with self.assertRaises(ValueError):
            checked(working_files(self.root))

    @unittest.skipUnless(shutil.which("git"), "requires Git")
    def test_index_check_sees_forced_files_and_staged_only_secrets(self):
        clean = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        clean["GIT_CONFIG_GLOBAL"] = os.devnull
        with patch.dict(os.environ, clean, clear=True):

            def git(*args):
                subprocess.run(["git", *args], cwd=self.root, check=True, capture_output=True)

            git("init", "--quiet")
            for name in (
                "local.xlsx",
                ".env",
                "examples/cdr_Extra",
                "tests/notes.py",
                "calllog/debug.log",
                "docs/screenshots/private.png",
            ):
                (self.root / name).write_bytes(b"local only")
            git("add", ".")
            self.assertEqual(checked(staged_files(self.root)), checked(working_files(self.root)))
            original = (self.root / "README.md").read_bytes()
            (self.root / "README.md").write_bytes(b"ghp_" + b"Z" * 30)
            git("add", "README.md")
            (self.root / "README.md").write_bytes(original)
            with self.assertRaises(ValueError):
                checked(staged_files(self.root))
            git("add", "README.md")
            git("add", "-f", ".env")
            with self.assertRaises(ValueError):
                checked(staged_files(self.root))
