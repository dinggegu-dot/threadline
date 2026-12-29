import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from threadline.config import is_forbidden_path, validate_workspace
from threadline.sandbox import _capture_flat_tree_hashes, check_file_scope_and_locks
from threadline.scope import normalize_scope_pattern, path_matches_pattern, patterns_overlap


class ScopeTest(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name).resolve()
        self.root = self.base / "project"
        self.ws = self.root / "apps" / "server"
        self.ws.mkdir(parents=True)

    def test_root_relative_and_dotfiles(self):
        self.assertEqual(normalize_scope_pattern(".", self.root, self.root), ".")
        self.assertEqual(normalize_scope_pattern("./", self.root, self.ws), "apps/server")
        self.assertEqual(normalize_scope_pattern(".env", self.root, self.root), ".env")
        self.assertEqual(normalize_scope_pattern("./.env", self.root, self.ws), "apps/server/.env")
        self.assertEqual(normalize_scope_pattern(str(self.root), self.root, self.ws), ".")
        self.assertEqual(normalize_scope_pattern(str(self.ws / ".env"), self.root, self.ws), "apps/server/.env")
        self.assertTrue(path_matches_pattern("apps/server/.env", "apps/server/"))
        self.assertFalse(path_matches_pattern("apps/server2/.env", "apps/server/"))

    @unittest.skipUnless(sys.platform == "darwin", "Darwin 卷名规则")
    def test_case_insensitive_volume_blocks_aliases_without_widening_the_allowlist(self):
        private = self.base / ".SSH"
        private.mkdir()
        (private / "fixture").write_text("offline")
        if not (self.base / ".ssh").is_dir():
            self.skipTest("本机临时卷区分大小写")
        self.assertTrue(private.samefile(self.base / ".ssh"))
        self.assertTrue(is_forbidden_path(private / "fixture", home=self.base))
        with self.assertRaises(ValueError):
            validate_workspace(private, home=self.base)
        self.assertNotIn(".SSH/fixture", _capture_flat_tree_hashes(self.base, home=self.base))

        def gate(touch, forbidden):
            return check_file_scope_and_locks(
                self.root, {"modified_or_added": ["Docs/Cafe\u0301.md"]}, primary_root=self.root,
                workspace=self.root, touch_files=touch, forbidden_files=forbidden, verbatim_locks=[],
            )
        self.assertFalse(gate([], ["docs/CAFÉ.md"])["passed"])
        self.assertFalse(gate([], ["DOCS/*.MD"])["passed"])
        self.assertFalse(gate(["docs/CAFÉ.md"], [])["passed"])
        with patch.object(os, "pathconf", return_value=1):
            self.assertTrue(gate([], ["docs/CAFÉ.md"])["passed"])

    def test_scope_is_independent_of_files_that_already_exist(self):
        before = normalize_scope_pattern("notes.md", self.root, self.ws)
        (self.root / "notes.md").write_text("other project's relative location")
        self.assertEqual(before, "apps/server/notes.md")
        self.assertEqual(normalize_scope_pattern("notes.md", self.root, self.ws), before)
        self.assertFalse(path_matches_pattern("notes.md", before))
        self.assertFalse(path_matches_pattern("unrelated.md", before))
        self.assertTrue(path_matches_pattern(before, before))

    def test_symbols_are_file_authorizations_only(self):
        self.assertEqual(normalize_scope_pattern("service.py:Handler.update", self.root, self.ws),
                         "apps/server/service.py")
        absolute = str(self.root / "interfaces.py") + ":Handler"
        self.assertEqual(normalize_scope_pattern(absolute, self.root, self.ws), "interfaces.py")
        self.assertEqual(normalize_scope_pattern("name:42", self.root, self.ws), "apps/server/name:42")
        with self.assertRaisesRegex(ValueError, "具体文件"):
            normalize_scope_pattern(".:Handler", self.root, self.ws)

    def test_parent_outside_project_and_symlink_paths_are_rejected(self):
        outside = self.base / "project-copy"
        outside.mkdir()
        external = self.root / "external"
        external.symlink_to(outside, target_is_directory=True)
        self.ws.joinpath("internal").symlink_to(self.root, target_is_directory=True)
        self.root.joinpath("dangling").symlink_to(outside / "missing")
        for raw, ws in (
            ("../note.py", self.ws),
            (str(self.root / ".." / "project" / "note.py"), self.ws),
            (str(outside / "note.py"), self.ws),
            ("note.py", outside),
            ("external/new.py", self.root),
            ("external/*.py", self.root),
            ("internal/new.py", self.ws),
            ("dangling", self.root),
        ):
            with self.subTest(raw=raw, workspace=ws), self.assertRaises(ValueError):
                normalize_scope_pattern(raw, self.root, ws)
        self.assertFalse(path_matches_pattern("../note.py", "."))
        self.assertFalse(path_matches_pattern("/note.py", "."))

    def test_workspace_name_cannot_inject_a_glob(self):
        special = self.root / "apps*"
        special.mkdir()
        with self.assertRaisesRegex(ValueError, "工作目录名含通配字符"):
            normalize_scope_pattern("config.py", self.root, special)

    def test_glob_matching_and_intersections(self):
        subpattern = normalize_scope_pattern("*.py", self.root, self.ws)
        self.assertEqual(subpattern, "apps/server/*.py")
        self.assertTrue(path_matches_pattern("apps/server/nested/mod.py", subpattern))
        self.assertFalse(path_matches_pattern("apps/client/mod.py", subpattern))
        self.assertTrue(path_matches_pattern("src/mod.py", "*.py"))
        self.assertFalse(path_matches_pattern("notes.md", "*.py"))
        self.assertTrue(path_matches_pattern("src/file2.py", "src/file[12].py"))

        for a, b in (
            (".", "notes.md"),
            ("apps", "apps/server"),
            (subpattern, "apps/server/mod.py"),
            (subpattern, "apps/server/nested"),
            ("*.py", "src/deep/mod.py"),
            ("src/file[1].py", "src/file[2].py"),  # 字符类交集保守处理。
            ("*.py", "docs"),  # 目录中可能创建新的 Python 文件。
        ):
            with self.subTest(a=a, b=b):
                self.assertTrue(patterns_overlap(a, b))
                self.assertTrue(patterns_overlap(b, a))
        for a, b in (
            ("apps", "apps2/server"),
            (subpattern, "apps/client/mod.py"),
            (subpattern, "apps/client/*.py"),
            ("*.md", "*.py"),
            ("src/a?.py", "src/b?.py"),
        ):
            with self.subTest(a=a, b=b):
                self.assertFalse(patterns_overlap(a, b))
                self.assertFalse(patterns_overlap(b, a))


if __name__ == "__main__":
    unittest.main()
