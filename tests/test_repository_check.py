"""仓库预检使用真实的临时 Git 索引和历史。"""
from pathlib import Path
import tempfile
import unittest

from scripts.check_repository import _git, check_repository


class RepositoryCheckTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve() / "repository"
        self.root.mkdir()
        _git(self.root, "init", "-q")
        self.write("README.md", "# Temporary fixture\n")
        _git(self.root, "add", "README.md")

    def write(self, name, text):
        target = self.root / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
        return target

    def stage(self, *paths):
        _git(self.root, "add", "--", *paths)

    def commit(self):
        _git(self.root, "-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "-qm", "Fixture")
        return _git(self.root, "rev-parse", "HEAD").decode().strip()

    def test_staged_and_worktree_material_are_both_checked_without_echoing_secret(self):
        token_a = "gh" + "p_" + "b4" * 20
        token_b = "sk-" + "proj-" + "a6" * 20
        first = self.write("config.py", f"token = {token_a!r}\n")
        self.stage("config.py")
        first.write_text("clean = True\n")
        self.write("other.py", "clean = True\n")
        self.stage("other.py")
        self.write("other.py", f"token = {token_b!r}\n")
        issues = "\n".join(check_repository(self.root))
        self.assertIn('索引 "config.py":1 provider_key', issues)
        self.assertIn('工作区 "other.py":1 provider_key', issues)
        self.assertNotIn(token_a, issues)
        self.assertNotIn(token_b, issues)

    def test_private_paths_database_and_loose_private_key_are_rejected(self):
        files = (".codex/config.toml", "notes/output.log", "docs/originals/source.md", "ledger.sqlite3")
        for name in files:
            self.write(name, "synthetic fixture")
        self.write("key-example.txt", "-" * 5 + "BEGIN " + "PRIVATE KEY" + "-" * 5)
        self.write("user-example.txt", "/Us" + "ers/fictitious-person/Documents/file")
        self.write("env-sample.txt", "PASS" + "WORD=" + "p4" * 12)
        data = self.write("renamed.md", "synthetic fixture")
        data.write_bytes(b"SQLite format 3" + bytes([0]))
        self.stage(*files, "key-example.txt", "user-example.txt", "env-sample.txt", "renamed.md")
        output = "\n".join(check_repository(self.root))
        for name in files:
            self.assertIn(f'"{name}" 私有配置、原件或运行产物', output)
        self.assertIn('"key-example.txt":1 private_key', output)
        self.assertIn('"user-example.txt":1 user_path', output)
        self.assertIn('"env-sample.txt":1 secret_assignment', output)
        self.assertIn('"renamed.md":1 未经登记的二进制文件', output)
        self.assertNotIn("fictitious-person", output)

    def test_existing_fixture_exception_is_exact_and_path_bound(self):
        known = "sk-" + "proj-" + "ABCDEFGHIJKLMNOPQRSTUVWXYZ123456"
        specimen = self.write("tests/test_readers.py", f"synthetic = {known!r}\n")
        self.stage("tests/test_readers.py")
        self.assertEqual(check_repository(self.root), [])
        self.write("tests/extra_fixture.py", f"synthetic = {known!r}\n")
        self.stage("tests/extra_fixture.py")
        with specimen.open("a") as stream:
            stream.write("extra = " + repr("sk-" + "proj-" + "t8" * 20) + "\n")
        issues = "\n".join(check_repository(self.root))
        self.assertIn('索引 "tests/extra_fixture.py":1 provider_key', issues)
        self.assertIn('工作区 "tests/test_readers.py":2 provider_key', issues)

    def test_index_symlink_and_worktree_parent_symlink_are_rejected(self):
        outside = self.root.parent / "isolated"
        outside.mkdir()
        (outside / "notes.md").write_text("outside fixture")
        (self.root / "tracked-link").symlink_to(outside / "notes.md")
        self.write("nested/notes.md", "inside fixture")
        self.stage("tracked-link", "nested/notes.md")
        (self.root / "nested").rename(self.root / "former")
        (self.root / "nested").symlink_to(outside, target_is_directory=True)
        output = "\n".join(check_repository(self.root))
        self.assertIn('"tracked-link" 仅允许跟踪常规文件', output)
        self.assertIn('"nested/notes.md" 无法读取常规文件', output)
        self.assertNotIn(str(outside), output)

    def test_readme_tracks_relative_links_anchors_and_image_assets(self):
        self.write("docs/space name.md", "# 工单，回顾\n")
        self.write("README.md", "# Home\n[跳转](#home) [目录](docs/)\n"
                   "[文档](docs/space%20name.md#工单回顾)\n"
                   "[参考][local]\n[local]: <docs/space name.md>\n"
                   "[外链](https://example.invalid/unreachable)\n"
                   "`[代码示例](never.md)`\n"
                   "```text\n[示例](missing.md)\n```\n")
        self.stage("README.md", "docs/space name.md")
        self.assertEqual(check_repository(self.root), [])
        self.write("untracked.md", "untracked fixture")
        self.write("README.md", "# Home\n[未提交](untracked.md)\n[逃出](../outside.md)\n"
                   "[锚点](docs/space%20name.md#no-anchor)\n")
        issues = check_repository(self.root)
        self.assertEqual(len(issues), 3)
        self.assertNotIn("untracked.md", "\n".join(issues))

    def test_incremental_history_checks_blob_removed_at_head(self):
        base = self.commit()
        token = "gh" + "p_" + "y7" * 20
        target = self.write("intermediate.py", f"example = {token!r}\n")
        self.stage("intermediate.py")
        self.commit()
        target.unlink()
        _git(self.root, "add", "-u")
        self.commit()
        self.assertEqual(check_repository(self.root), [])
        issues = check_repository(self.root, since=base)
        self.assertEqual(len(issues), 1)
        self.assertIn('"intermediate.py":1 provider_key', issues[0])
        self.assertNotIn(token, issues[0])
        with self.assertRaises(ValueError):
            check_repository(self.root, since="--all")

    def test_documentation_links_resolve_from_source_in_worktree_and_index(self):
        self.write("README.en.md", "[quick start](docs/guide/start.md#read-this)\n")
        self.write("docs/guide/start.md", "# Read this\n[local](#read-this)\n[parent](../../README.md)\n")
        self.stage("README.en.md", "docs/guide/start.md")
        self.assertEqual(check_repository(self.root), [])
        self.write("docs/guide/start.md", "# Read this\n[missing](../sample.md)\n")
        self.stage("docs/guide/start.md")
        self.write("docs/guide/start.md", "# Changed\n[valid](../../README.md)\n")
        issues = check_repository(self.root)
        self.assertEqual(len(issues), 2)
        self.assertTrue(any(i.startswith('索引 "docs/guide/start.md":2') for i in issues))
        self.assertTrue(any(i.startswith('"README.en.md":1') for i in issues))
