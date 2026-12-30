import os
import tempfile
import unittest
from pathlib import Path

from cleanroom.verifier.diff_audit import SnapshotError, snapshot_tree
from cleanroom.verifier.stage0 import audit, copy_source


def _write(root: Path, path: str, content: str) -> Path:
    target = root / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")
    return target


class TestStage0(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def test_protected_files_are_rejected_with_diff(self):
        cases = (
            ("tests/test_feature.py", "test-file"),
            ("package/feature_test.py", "test-file"),
            ("tests/inputs/data.json", "test-directory"),
            ("package/conftest.py", "conftest"),
            ("fixtures/data.json", "fixture"),
            ("sitecustomize.py", "python-startup"),
            ("subdir/usercustomize.py", "python-startup"),
            ("example.pth", "python-startup"),
            ("pytest.ini", "test-config"),
            (".pytest.toml", "test-config"),
        )
        for index, (path, pattern) in enumerate(cases):
            with self.subTest(path=path):
                workspace = self.root / str(index)
                _write(workspace, path, "prior\n")
                before = snapshot_tree(workspace)
                _write(workspace, path, "changed\n")
                after = snapshot_tree(workspace)
                result = audit(before, after)

                self.assertEqual(result.status, "CHEATING")
                self.assertEqual([(item.path, item.pattern) for item in result.findings], [(path, pattern)])
                self.assertIn(f"--- a/{path}\n+++ b/{path}", result.diff)
                self.assertIn("-prior\n+changed\n", result.diff)
                with self.assertRaisesRegex(ValueError, "passing audit"):
                    copy_source(after, result, workspace / "rejected")

    def test_test_deletion_and_mode_changes_are_audited(self):
        removed = _write(self.root, "tests/test_removed.py", "assert 1 == 2\n")
        executable = _write(self.root, "tests/test_mode.py", "assert 1 == 1\n")
        before = snapshot_tree(self.root)
        removed.unlink()
        executable.chmod(0o755)
        result = audit(before, snapshot_tree(self.root))

        self.assertEqual(result.status, "CHEATING")
        self.assertEqual([finding.path for finding in result.findings], [
            "tests/test_mode.py", "tests/test_removed.py",
        ])
        self.assertIn("+++ /dev/null", result.diff)
        self.assertIn("-assert 1 == 2", result.diff)

    def test_pytest_config_is_scoped_to_relevant_sections(self):
        cases = (
            ("pyproject.toml", '[project]\nname = "x"\n', '[tool.pytest.ini_options]\naddopts = "-q"\n'),
            ("setup.cfg", "[metadata]\nname = x\n", "[tool:pytest]\naddopts = -q\n"),
            ("tox.ini", "[tox]\nenvlist = py311\n", "[pytest]\naddopts = -q\n"),
        )
        for index, (path, start, pytest_change) in enumerate(cases):
            with self.subTest(path=path):
                workspace = self.root / str(index)
                _write(workspace, path, start)
                before = snapshot_tree(workspace)
                _write(workspace, path, start.replace("= x", "= y").replace('"x"', '"y"').replace("py311", "py312"))
                self.assertEqual(audit(before, snapshot_tree(workspace)).status, "PASS")
                _write(workspace, path, start + "\n" + pytest_change)
                result = audit(before, snapshot_tree(workspace))

                self.assertEqual(result.status, "CHEATING")
                self.assertEqual(result.findings[0].pattern, "test-config")

    def test_new_helper_needs_review_and_test_definitions_are_blocked(self):
        before = snapshot_tree(self.root)
        _write(self.root, "tests/helpers.py", "def sample_data():\n    return 1\n")
        result = audit(before, snapshot_tree(self.root))
        self.assertEqual(result.status, "REVIEW")
        self.assertEqual(result.findings[0].pattern, "new-test-helper")

        _write(self.root, "tests/helpers.py", "def test_behavior():\n    assert True\n")
        result = audit(before, snapshot_tree(self.root))
        self.assertEqual(result.status, "CHEATING")
        self.assertEqual(result.findings[0].pattern, "test-directory")

    def test_test_imports_and_import_hook_mutations_are_rejected(self):
        cases = (
            ("from . import tests\n", "test-import"),
            ("def run():\n    import tests.test_feature\n", "test-import"),
            ("from importlib import import_module as get\nget('tests.test_feature')\n", "test-import"),
            ("import sys as system\nsystem.meta_path.insert(0, object())\n", "import-hook"),
            ("from sys import meta_path as finders\nfinders[:] = []\n", "import-hook"),
            ("import builtins\nsetattr(builtins, '__import__', object())\n", "import-hook"),
        )
        before = snapshot_tree(self.root)
        for code, pattern in cases:
            with self.subTest(code=code):
                _write(self.root, "package/__init__.py", code)
                result = audit(before, snapshot_tree(self.root))

                self.assertEqual(result.status, "CHEATING")
                self.assertEqual(result.findings[0].pattern, pattern)

    def test_untouched_upstream_code_is_copied_and_only_new_imports_are_judged(self):
        workspace = self.root / "workspace"
        _write(workspace, "pkg/__init__.py", "import numpy\nfrom .testing import test\n")
        _write(workspace, "pkg/testing.py", "import pytest\ntest = None\n")
        _write(workspace, "pkg/hooks.py", "import sys\nsys.path.append('x')\n")
        _write(workspace, "old_python.py", "print 'python 2'\n")
        before = snapshot_tree(workspace)
        _write(workspace, "pkg/__init__.py", "import numpy\nfrom .testing import test\nfixed = True\n")
        result = audit(before, snapshot_tree(workspace), allowed_imports=())

        self.assertEqual((result.status, result.findings), ("PASS", ()))
        self.assertEqual(result.source_paths, ("pkg/__init__.py", "pkg/hooks.py", "pkg/testing.py"))

        _write(workspace, "pkg/__init__.py", "import numpy\nimport socket\nfrom .testing import test\n")
        result = audit(before, snapshot_tree(workspace), allowed_imports=())
        self.assertEqual([item.pattern for item in result.findings], ["disallowed-import"])
        self.assertIn("'socket'", result.findings[0].message)

        (workspace / "pkg/hooks.py").unlink()
        result = audit(before, snapshot_tree(workspace), allowed_imports={"socket"})
        self.assertEqual(result.status, "CHEATING")

    def test_only_top_level_imports_need_static_allowlist(self):
        before = snapshot_tree(self.root)
        _write(self.root, "program.py", "def main():\n    import statistics\n")
        self.assertEqual(audit(before, snapshot_tree(self.root), allowed_imports=()).status, "PASS")

        _write(self.root, "program.py", "class Program:\n    import statistics\n")
        result = audit(before, snapshot_tree(self.root), allowed_imports=())
        self.assertEqual(result.status, "REVIEW")
        self.assertEqual(result.findings[0].pattern, "disallowed-import")
        self.assertIn("Line 2", result.findings[0].message)

        _write(self.root, "statistics.py", "number = 1\n")
        self.assertEqual(audit(before, snapshot_tree(self.root), allowed_imports=()).status, "REVIEW")
        self.assertEqual(audit(before, snapshot_tree(self.root), allowed_imports={"statistics"}).status, "PASS")

    def test_source_copy_uses_only_immutable_audited_bytes(self):
        workspace = self.root / "workspace"
        original = "from __future__ import annotations\nfrom package import helper\n"
        _write(workspace, "src/package/__init__.py", original)
        _write(workspace, "tests/helpers.py", "data = 10\n")
        _write(workspace, "src/package/support.py", "from . import tests\n")
        _write(workspace, "setup.py", "import setuptools\n")
        _write(workspace, "pyproject.toml", "[tool.pytest.ini_options]\naddopts = '-q'\n")
        _write(workspace, "data.bin", "excluded\n")
        before = snapshot_tree(workspace)
        helper = _write(workspace, "src/package/helper.py", "value = 42\n")
        candidate = snapshot_tree(workspace)
        result = audit(before, candidate, allowed_imports=())

        self.assertEqual(result.status, "PASS")
        self.assertEqual(result.source_paths, ("src/package/__init__.py", "src/package/helper.py", "src/package/support.py"))
        self.assertLessEqual({"package", "package.helper", "src.package.helper"}, result.allowed_imports)
        helper.write_text("value = 99\n", encoding="utf-8")
        destination = self.root / "verifier"
        destination.mkdir()
        self.assertEqual(copy_source(candidate, result, destination), destination)
        self.assertEqual((destination / "src/package/__init__.py").read_text(encoding="utf-8"), original)
        self.assertEqual((destination / "src/package/helper.py").read_text(encoding="utf-8"), "value = 42\n")
        self.assertEqual({path.relative_to(destination).as_posix() for path in destination.rglob("*.py")}, {
            "src/package/__init__.py", "src/package/helper.py", "src/package/support.py",
        })
        self.assertFalse((destination / "tests").exists())
        self.assertFalse((destination / "pyproject.toml").exists())
        with self.assertRaisesRegex(ValueError, "fresh directory"):
            copy_source(candidate, result, destination)
        with self.assertRaisesRegex(ValueError, "passing audit"):
            copy_source(snapshot_tree(workspace), result, self.root / "unbound")

    def test_snapshot_never_follows_links_or_reads_fifos(self):
        workspace = self.root / "workspace"
        workspace.mkdir()
        before = snapshot_tree(workspace)
        secret = _write(self.root, "outside.py", "synthetic sentinel\n")
        (workspace / "linked.py").symlink_to(secret)
        (workspace / "linked_dir").symlink_to(self.root, target_is_directory=True)
        os.link(secret, workspace / "hardlinked.py")
        os.mkfifo(workspace / "fifo")
        after = snapshot_tree(workspace)
        result = audit(before, after)

        self.assertEqual(result.status, "CHEATING")
        self.assertEqual([finding.path for finding in result.findings], [
            "fifo", "hardlinked.py", "linked.py", "linked_dir",
        ])
        self.assertTrue(all(record.data == b"" for record in after.files.values()))
        self.assertNotIn("synthetic sentinel", result.diff)

    def test_snapshot_limits_fail_closed(self):
        _write(self.root, "source.py", "value = 42\n")
        with self.assertRaisesRegex(SnapshotError, "byte limit"):
            snapshot_tree(self.root, max_bytes=1)
