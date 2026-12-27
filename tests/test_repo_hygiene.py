#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-or-later
"""Repository hygiene tests: recipes, CLI help, ignore rules, secrets, SPDX."""

import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.dont_write_bytecode = True

REPO = Path(__file__).resolve().parents[1]
HARNESS = REPO / "kernel-harness.py"

EXPECTED_SUBCOMMANDS = {
    "list", "fetch", "pin", "unpin", "prune", "clean", "recipe", "build",
    "test", "userland", "shell", "run", "qga", "stop",
}

SPDX_TARGETS = (
    "kernel-harness.py",
    "tests/test_kernel_harness.py",
    "tests/test_recipes.py",
    "tests/test_flavors.py",
    "tests/test_arches.py",
    "tests/test_repo_hygiene.py",
    "recipes/example-kbuild/src/Makefile",
    "recipes/example-kbuild/src/example_kbuild.c",
    "Makefile",
)

REQUIRED_IGNORE_PATTERNS = (
    "data/",
    "harness.local.json",
    "*.local.json",
    "__pycache__/",
    ".pytest_cache/",
    ".ruff_cache/",
    ".venv/",
    "venv/",
    "*.egg-info/",
    ".coverage",
    ".idea/",
    ".vscode/",
    "*.orig",
    "*.rej",
)

SECRET_PATTERNS = (
    re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----"),
    re.compile(r"\b(?:gho|ghp|ghu|ghs|ghr)_[A-Za-z0-9]{20,}\b"),
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}\b"),
    re.compile(r"\bsk-[A-Za-z0-9]{20,}\b"),
)
PERSONAL_HOME_RE = re.compile(r"/home/[A-Za-z0-9._-]+/")


class RepoHygieneTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="kh-hygiene-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        env = os.environ.copy()
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        for key in ("KERNEL_HARNESS_DIR", "KERNEL_HARNESS_RECIPE",
                    "KERNEL_HARNESS_TEST_PAYLOAD"):
            env.pop(key, None)
        self.env = env

    def run_kh(self, *args):
        cmd = [sys.executable, "-B", str(HARNESS)]
        cmd.extend(str(a) for a in args)
        cmd.extend(["--data-dir", str(self.tmp / "data")])
        return subprocess.run(
            cmd, text=True, capture_output=True, env=self.env,
            cwd=str(self.tmp), timeout=60)

    def git(self, *args):
        return subprocess.run(
            ["git", "-C", str(REPO)] + list(args),
            text=True, capture_output=True, timeout=30)

    def tracked_files(self):
        if not (REPO / ".git").exists() or shutil.which("git") is None:
            self.skipTest("git worktree not available")
        proc = self.git("ls-files", "-z")
        if proc.returncode != 0:
            self.skipTest("git ls-files unavailable")
        return [name for name in proc.stdout.split("\0") if name]

    def test_shipped_recipes_validate(self):
        proc = self.run_kh("recipe", "validate")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        out = proc.stdout + proc.stderr
        recipes = sorted(p for p in (REPO / "recipes").iterdir() if p.is_dir())
        self.assertTrue(recipes, "no shipped recipe directories found")
        self.assertIn("example-kbuild", [p.name for p in recipes])
        self.assertIn("openzfs", [p.name for p in recipes])
        for rdir in recipes:
            self.assertTrue((rdir / "recipe.json").is_file(), rdir)
            self.assertIn(f"valid: {rdir.name}", out)

    def test_cli_help_lists_expected_subcommands(self):
        proc = subprocess.run(
            [sys.executable, "-B", str(HARNESS), "--help"],
            text=True, capture_output=True, env=self.env,
            cwd=str(self.tmp), timeout=60)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        out = proc.stdout + proc.stderr
        match = re.search(r"\{([a-zA-Z0-9_,-]+)\}", out)
        self.assertIsNotNone(match, out)
        self.assertEqual(set(match.group(1).split(",")), EXPECTED_SUBCOMMANDS)
        self.assertNotIn("OpenZFS", out)

    def test_gitignore_covers_runtime_and_local_config(self):
        text = (REPO / ".gitignore").read_text()
        patterns = {
            line.strip() for line in text.splitlines()
            if line.strip() and not line.strip().startswith("#")
        }
        for pattern in REQUIRED_IGNORE_PATTERNS:
            self.assertIn(pattern, patterns)
        if (REPO / ".git").exists() and shutil.which("git") is not None:
            for rel in ("data/kernels/x", "harness.local.json",
                        "local.local.json", "__pycache__/x.pyc",
                        ".pytest_cache/x", ".ruff_cache/x", ".venv/x",
                        "venv/x", "x.egg-info/METADATA", ".idea/x",
                        ".vscode/x", "x.orig", "x.rej", ".coverage",
                        "x.log"):
                proc = self.git("check-ignore", "--no-index", "-q", rel)
                self.assertEqual(
                    proc.returncode, 0, f"{rel} should be ignored")
            for rel in ("kernel-harness.py", "README.md", "CONTRIBUTING.md",
                        "LICENSE", "Makefile", "docs/recipe-authoring.md",
                        "recipes/openzfs/recipe.json",
                        "recipes/example-kbuild/src/example_kbuild.c",
                        "tests/test_repo_hygiene.py"):
                proc = self.git("check-ignore", "--no-index", "-q", rel)
                self.assertNotEqual(
                    proc.returncode, 0, f"{rel} should not be ignored")

    def test_tracked_files_exclude_runtime_config_and_secrets(self):
        tracked = self.tracked_files()
        self.assertTrue(tracked, "no tracked files")
        self.assertIn("kernel-harness.py", tracked)
        self.assertIn("README.md", tracked)
        for rel in tracked:
            self.assertNotEqual(rel, "harness.local.json")
            self.assertFalse(rel.endswith(".local.json"), rel)
            self.assertFalse(rel.startswith("data/"), rel)
            self.assertNotIn("__pycache__/", rel)
            self.assertFalse(rel.endswith((".pyc", ".pyo")), rel)
        for rel in tracked:
            text = (REPO / rel).read_bytes().decode("utf-8", "replace")
            for pattern in SECRET_PATTERNS:
                self.assertIsNone(
                    pattern.search(text),
                    f"{rel} matches secret pattern {pattern.pattern}")
            self.assertIsNone(
                PERSONAL_HOME_RE.search(text),
                f"{rel} contains a personal /home/<user>/ path")

    def test_source_and_test_files_have_spdx_headers(self):
        for rel in SPDX_TARGETS:
            path = REPO / rel
            self.assertTrue(path.is_file(), rel)
            lines = path.read_text().splitlines()[:5]
            self.assertTrue(
                any("SPDX-License-Identifier: GPL-2.0-or-later" in line
                    for line in lines),
                f"{rel} lacks SPDX GPL-2.0-or-later header")
        if (REPO / ".git").exists() and shutil.which("git") is not None:
            proc = self.git("ls-files", "-z")
            if proc.returncode == 0:
                for rel in (n for n in proc.stdout.split("\0") if n):
                    if rel.endswith((".py", ".c", ".h", ".sh")) or \
                            Path(rel).name == "Makefile":
                        text = (REPO / rel).read_text(
                            errors="replace").splitlines()[:5]
                        self.assertTrue(
                            any("SPDX-License-Identifier: "
                                "GPL-2.0-or-later" in line for line in text),
                            f"tracked code file {rel} lacks SPDX header")

    def test_docs_cover_license_contributing_and_limitations(self):
        readme = (REPO / "README.md").read_text()
        for needle in (
            "GPL-2.0-or-later",
            "LICENSE",
            "CONTRIBUTING.md",
            "docs/recipe-authoring.md",
            "make check",
            "Known limitations and deferred work",
        ):
            self.assertIn(needle, readme)
        contributing = (REPO / "CONTRIBUTING.md").read_text()
        for needle in ("GPL-2.0-or-later", "make check", "recipe validate",
                       "temp", "OpenZFS", "SPDX"):
            self.assertIn(needle, contributing)
        recipe_doc = (REPO / "docs" / "recipe-authoring.md").read_text()
        for needle in ("example-kbuild", "recipe validate", "README.md",
                       "GPL-2.0-or-later"):
            self.assertIn(needle, recipe_doc)
        license_text = (REPO / "LICENSE").read_text()
        self.assertIn("GNU GENERAL PUBLIC LICENSE", license_text)
        self.assertIn("Version 2, June 1991", license_text)

    def test_readme_has_no_stale_migration_phase_labels(self):
        readme = (REPO / "README.md").read_text()
        self.assertIsNone(re.search(r"\bPhase [A-F]\b", readme))
        self.assertNotIn("not a symlink", readme)
        self.assertNotIn("in this phase", readme)


if __name__ == "__main__":
    unittest.main()
