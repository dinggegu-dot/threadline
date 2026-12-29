import ctypes
from pathlib import Path
import os
import stat
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from scripts import install_files, install_local_mcp
from threadline import atomic_publish, file_metadata


class InstallPlanTest(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name).resolve()

    def write(self, name, text):
        path = self.home / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(text.encode("utf-8"))
        return path

    def tree(self):
        return {
            str(path.relative_to(self.home)): (path.read_bytes(), path.stat().st_mtime_ns)
            for path in self.home.rglob("*") if path.is_file() and not path.is_symlink()
        }

    def test_preview_and_commit_share_plan_and_skip_unselected_hosts(self):
        json_file = self.write(".gemini/config/mcp_config.json", '{"example": "local test"}\n')
        self.write(".claude.json", "{malformed")
        (self.home / ".codex").mkdir()
        before = self.tree()
        hosts = ["antigravity", "codex", "antigravity"]
        preview = install_local_mcp.install_all(home=self.home, dry_run=True, hosts=hosts)
        self.assertEqual(before, self.tree())
        self.assertEqual([item["action"] for item in preview["plan"]],
                         ["update", "create", "create", "create"])
        result = install_local_mcp.install_all(home=self.home, hosts=hosts)
        self.assertEqual(result["plan"], preview["plan"])
        self.assertIn("local test", json_file.read_text())
        self.assertEqual(len(result["changed_files"]), 4)
        after = self.tree()
        self.assertEqual(install_local_mcp.install_all(home=self.home, hosts=hosts)["changed_files"], [])
        self.assertEqual(after, self.tree())

    def test_cli_repeated_host_and_nonzero_on_invalid_configuration(self):
        cfg = self.write(".codex/config.toml", '[other]\nmode = "private example"\n')
        self.write(".claude.json", "{malformed")
        installer = Path(install_local_mcp.__file__).resolve()
        command = [sys.executable, "-B", str(installer), "--dry-run", "--host", "codex"]
        env = {**os.environ, "HOME": str(self.home)}
        res = subprocess.run(command + ["--host", "deepseek"], cwd=self.home,
                             env=env, capture_output=True, text=True, check=True)
        self.assertIn(str(cfg), res.stdout)
        self.assertIn("deepseek", res.stdout)
        self.assertNotIn("private example", res.stdout)
        self.assertNotIn(".claude.json", res.stdout)
        res = subprocess.run(command + ["--host", "claude_code"], cwd=self.home,
                             env=env, capture_output=True, text=True)
        self.assertNotEqual(res.returncode, 0)
        self.assertIn(".claude.json", res.stderr)
        self.assertFalse((self.home / ".codex/AGENTS.md").exists())

    def test_invalid_last_config_prevents_earlier_writes(self):
        self.write(".gemini/config/mcp_config.json", '{"example": true}')
        self.write(".codex/config.toml", "keep = true\n")
        self.write(".claude.json", '{"mcpServers":null}')
        before = self.tree()
        for dry_run in (True, False):
            with self.assertRaisesRegex(ValueError, "mcpServers"):
                install_local_mcp.install_all(home=self.home, dry_run=dry_run)
            self.assertEqual(before, self.tree())
            self.assertFalse((self.home / ".gemini/config/rules").exists())

    def test_toml_multiline_and_quoted_tables_and_arrays_preserved(self):
        kept_before = (
            'instructions = """hello\n[mcp_servers.threadline]\n'
            'command = not a live key\n"""\n'
            "literal = '''\n[mcp_servers.autoloop_bridge]\n'''\n"
            '# line before owned table\n'
        )
        kept_after = (
            '\n[mcp_servers."threadline.other"]\ncommand = "other"\n'
            '[mcp_servers.threadline_other]\nargs = [\n  "x",\n  "y", # comment\n]\n'
            '[[profiles.example.tools]]\nname = "a"\n'
            '[[profiles.example.tools]]\nname = "b"\n'
        )
        cfg = self.write(".codex/config.toml", (kept_before +
                         "[ mcp_servers . 'threadline' ] # old\ncommand = 'old'\n"
                         '[mcp_servers."threadline".env]\nORIGINAL = "old"\n'
                         + kept_after).replace("\n", "\r\n"))
        install_local_mcp.install_all(home=self.home, hosts=["codex"])
        updated = cfg.read_bytes()
        self.assertIn(kept_before.replace("\n", "\r\n").encode(), updated)
        self.assertIn(kept_after.replace("\n", "\r\n").encode(), updated)
        self.assertIn(b'[mcp_servers.threadline.env]\r\n', updated)
        self.assertNotIn(b"ORIGINAL", updated)
        self.assertIn(b"# old\r\n", updated)
        self.assertEqual(install_local_mcp.install_all(home=self.home, hosts=["codex"])["changed_files"], [])

    def test_toml_ambiguous_or_malformed_config_rejected(self):
        for source in (
            'mcp_servers = { threadline = {} }\n',
            '[mcp_servers.threadline.user_custom]\nsetting = "keep"\n',
            '[[mcp_servers.threadline]]\ncommand = "custom"\n',
            'value = """\nunterminated\n',
            '[other]\nvalue = [1, 2\n',
            '[other]\nvalue = 1\nvalue = 2\n',
            '[other]\nvalue = 1 2\n',
        ):
            with self.subTest(source=source):
                self.write(".codex/config.toml", source)
                before = self.tree()
                with self.assertRaises(ValueError):
                    install_local_mcp.install_all(home=self.home, hosts=["codex"])
                self.assertEqual(before, self.tree())

    def test_markdown_preserves_fenced_example_and_handwritten_bytes(self):
        penned_before = (
            "Manual text  \r\n\r\n```md\r\n"
            "<!-- THREADLINE_INTEROP_START -->\r\n"
            "```\r\n\r\n"
        )
        penned_after = "\r\n\r\nHandwritten section\r\n\r\n  "
        rules = self.write(".codex/AGENTS.md", penned_before +
                           "<!-- THREADLINE_INTEROP_START -->\r\nOld rule\r\n"
                           "<!-- THREADLINE_INTEROP_END -->" + penned_after)
        install_local_mcp.install_all(home=self.home, hosts=["codex"])
        updated = rules.read_bytes()
        self.assertTrue(updated.startswith(penned_before.encode()))
        self.assertTrue(updated.endswith(penned_after.encode()))
        self.assertIn(b'review_token', updated)

    def test_marker_mismatch_blocks_other_config(self):
        self.write(".codex/config.toml", "x = true\n")
        self.write(".codex/AGENTS.md", "Text\n<!-- THREADLINE_INTEROP_START -->\n")
        before = self.tree()
        with self.assertRaisesRegex(ValueError, "标记"):
            install_local_mcp.install_all(home=self.home, hosts=["codex"])
        self.assertEqual(before, self.tree())

    def test_dsh_preserves_patch_and_refuses_ambiguous_yaml(self):
        original = "# local patch\n- insert:\n    - id: other\n      name: example\n"
        cfg = self.write(".dsh/profiles/desktop/cordis.patch.yml", original)
        install_local_mcp.install_all(home=self.home, hosts=["deepseek"])
        self.assertTrue(cfg.read_text().startswith(original))
        self.assertIn("mcp-threadline", cfg.read_text())
        self.assertEqual(install_local_mcp.install_all(home=self.home, hosts=["deepseek"])["changed_files"], [])
        for body in ("---\n" + original, original.replace("other", "mcp-threadline"),
                     original.replace("example", "[unterminated")):
            cfg.write_text(body)
            with self.assertRaises(ValueError):
                install_local_mcp.install_all(home=self.home, hosts=["deepseek"])

    def test_dsh_rejects_unmanaged_ids_in_all_supported_mapping_forms(self):
        cases = (
            '- insert: [{"id":"mcp-threadline","name":"manual-custom"}]\n',
            '- insert: {"id":"mcp-threadline"}\n',
            '- insert: [{"config":{"nested":[{"id":"mcp-threadline"}]}}]\n',
            '- insert:\n    - metadata: {"id":"mcp-threadline"}\n',
            '- insert:\n    - id: "mcp-threadline"\n',
            '- insert:\n    - id: mcp-threadline # hand-edited\n',
        )
        for source in cases:
            with self.subTest(source=source):
                self.write(".dsh/profiles/desktop/cordis.patch.yml", source)
                before = self.tree()
                for dry_run in (True, False):
                    with self.assertRaisesRegex(ValueError, "未受管的 mcp-threadline"):
                        install_local_mcp.install_all(home=self.home, dry_run=dry_run, hosts=["deepseek"])
                    self.assertEqual(before, self.tree())

        source = '- insert: [{"id":"local-other","name":"mcp-threadline"}]\n'
        target = self.write(".dsh/profiles/desktop/cordis.patch.yml", source)
        install_local_mcp.install_all(home=self.home, hosts=["deepseek"])
        self.assertTrue(target.read_text().startswith(source))

    @unittest.skipUnless(sys.platform == "darwin", "macOS ACL / xattr")
    def test_macos_acl_and_xattr_rejected_in_preview_and_apply_before_writes(self):
        self.write(".gemini/config/mcp_config.json", "{}")
        self.write(".codex/config.toml", "setting = true\n")
        for tag, command, check in (
            ("ACL", ["/bin/chmod", "+a", "everyone deny write"], ["/bin/ls", "-lde"]),
            ("xattr", ["/usr/bin/xattr", "-w", "user.threadline-fixture", "keep"],
             ["/usr/bin/xattr", "-p", "user.threadline-fixture"]),
        ):
            with self.subTest(tag=tag):
                target = self.home / ".codex/AGENTS.md"
                target.unlink(missing_ok=True)
                self.write(".codex/AGENTS.md", "# Manual notes\n")
                subprocess.run(command + [str(target)], check=True)
                metadata = subprocess.check_output(check + [str(target)])
                original = self.tree()
                with patch.object(atomic_publish, "exchange", side_effect=OSError("injected late failure")) as write:
                    for dry_run in (True, False):
                        with self.assertRaisesRegex(ValueError, f"无法安全保留文件元数据.*{tag}"):
                            install_local_mcp.install_all(home=self.home, dry_run=dry_run)
                        self.assertEqual(self.tree(), original)
                        self.assertEqual(subprocess.check_output(check + [str(target)]), metadata)
                    write.assert_not_called()
                self.assertFalse((self.home / ".gemini/config/rules").exists())

    @unittest.skipUnless(sys.platform == "darwin", "macOS ACL / xattr")
    def test_macos_acl_and_xattr_noop_keeps_original_inode(self):
        (self.home / ".codex").mkdir()
        install_local_mcp.install_all(home=self.home, hosts=["codex"])
        target = self.home / ".codex/config.toml"
        subprocess.run(["/bin/chmod", "+a", "everyone deny write", str(target)], check=True)
        subprocess.run(["/usr/bin/xattr", "-w", "user.threadline-fixture", "keep", str(target)], check=True)
        info = target.stat()
        before = self.tree()
        preview = install_local_mcp.install_all(home=self.home, dry_run=True, hosts=["codex"])
        self.assertTrue(all(item["action"] == "unchanged" for item in preview["plan"]))
        self.assertEqual(install_local_mcp.install_all(home=self.home, hosts=["codex"])["changed_files"], [])
        self.assertEqual(self.tree(), before)
        self.assertEqual(target.stat().st_ino, info.st_ino)
        self.assertEqual(target.stat().st_ctime_ns, info.st_ctime_ns)

    @unittest.skipUnless(sys.platform == "darwin", "macOS provenance xattr")
    def test_macos_only_ignores_exact_system_provenance_attribute(self):
        self.write(".codex/config.toml", "setting = true\n")

        def attr_list(names):
            def flistxattr(_fd, dest, _size, _flags):
                if dest is not None:
                    ctypes.memmove(dest, names, len(names))
                return len(names)
            return flistxattr

        with patch.object(file_metadata._libc, "flistxattr",
                          side_effect=attr_list(b"com.apple.provenance.local\0")):
            with self.assertRaisesRegex(ValueError, "xattr"):
                install_local_mcp.install_all(home=self.home, dry_run=True, hosts=["codex"])
        with patch.object(file_metadata._libc, "flistxattr",
                          side_effect=attr_list(b"com.apple.provenance\0")):
            preview = install_local_mcp.install_all(home=self.home, dry_run=True, hosts=["codex"])
            result = install_local_mcp.install_all(home=self.home, hosts=["codex"])
        self.assertEqual(preview["plan"], result["plan"])
        self.assertEqual(len(result["changed_files"]), 2)

    def test_symlink_and_hardlink_targets_are_rejected(self):
        real = self.write("local-data", "contents")
        codex = self.home / ".codex"
        codex.symlink_to(self.home)
        with self.assertRaises((OSError, ValueError)):
            install_local_mcp.install_all(home=self.home, dry_run=True, hosts=["codex"])
        codex.unlink()
        codex.mkdir()
        target = codex / "config.toml"
        target.symlink_to(real)
        with self.assertRaises((OSError, ValueError)):
            install_local_mcp.install_all(home=self.home, hosts=["codex"])
        target.unlink()
        os.link(real, target)
        with self.assertRaises(ValueError):
            install_local_mcp.install_all(home=self.home, hosts=["codex"])
        self.assertEqual(real.read_text(), "contents")

    def test_shared_metadata_check_is_read_only_and_allows_missing_path(self):
        path = self.write("subdir/original", "original")
        before = path.stat()
        file_metadata.check_replaceable(path)
        file_metadata.check_replaceable(self.home / "missing" / "new")
        after = path.stat()
        self.assertEqual((before.st_ino, before.st_atime_ns, before.st_ctime_ns),
                         (after.st_ino, after.st_atime_ns, after.st_ctime_ns))
        self.assertFalse((self.home / "missing").exists())
        hardlink = self.home / "hardlink"
        os.link(path, hardlink)
        with self.assertRaisesRegex(ValueError, "硬链接"):
            file_metadata.check_replaceable(path)
        hardlink.unlink()
        symlink = self.home / "symlink"
        symlink.symlink_to(path)
        with self.assertRaisesRegex(ValueError, "符号链接"):
            file_metadata.check_replaceable(symlink)
        symlink.unlink()
        symlink.symlink_to(path.parent, target_is_directory=True)
        with self.assertRaises(ValueError):
            file_metadata.check_replaceable(symlink / path.name)
        path.chmod(0o1755)
        with self.assertRaisesRegex(ValueError, "权限"):
            file_metadata.check_replaceable(path)
        fifo = self.home / "fifo"
        os.mkfifo(fifo)
        with self.assertRaisesRegex(ValueError, "普通文件"):
            file_metadata.check_replaceable(fifo)
        self.assertEqual(path.read_text(), "original")

    @unittest.skipUnless(sys.platform == "darwin", "macOS ACL / xattr")
    def test_shared_metadata_check_rejects_without_modifying_acl_or_xattr(self):
        path = self.write("original", "original")
        subprocess.run(["/bin/chmod", "+a", "everyone deny write", str(path)], check=True)
        subprocess.run(["/usr/bin/xattr", "-w", "user.threadline-fixture", "keep", str(path)], check=True)
        acl = subprocess.check_output(["/bin/ls", "-lde", str(path)])
        before = path.stat()
        with self.assertRaisesRegex(ValueError, "ACL.*xattr"):
            file_metadata.check_replaceable(path)
        after = path.stat()
        self.assertEqual((before.st_ino, before.st_mode, before.st_atime_ns, before.st_ctime_ns),
                         (after.st_ino, after.st_mode, after.st_atime_ns, after.st_ctime_ns))
        self.assertEqual(subprocess.check_output(["/usr/bin/xattr", "-p", "user.threadline-fixture", str(path)]),
                         b"keep\n")
        self.assertEqual(subprocess.check_output(["/bin/ls", "-lde", str(path)]), acl)

    def test_replaced_parent_is_rejected_before_first_write(self):
        gemini = self.home / ".gemini"
        gemini.mkdir()
        real_commit = install_local_mcp.commit

        def swap_parent(root, home, edits):
            gemini.rename(self.home / ".gemini-old")
            gemini.mkdir()
            return real_commit(root, home, edits)

        with patch.object(install_local_mcp, "commit", side_effect=swap_parent):
            with self.assertRaisesRegex(ValueError, "文件已变化"):
                install_local_mcp.install_all(home=self.home, hosts=["antigravity"])
        self.assertEqual(list(gemini.iterdir()), [])
        self.assertEqual(list((self.home / ".gemini-old").iterdir()), [])

    def test_replaced_home_is_never_reported_as_success(self):
        settings = self.write("selected/.codex/config.toml", "original = true\n")
        home = self.home / "selected"
        moved = self.home / "moved"
        original_commit = install_local_mcp.commit

        def swap_home(root, target, edits):
            home.rename(moved)
            self.write("selected/.codex/config.toml", "replacement = true\n")
            return original_commit(root, target, edits)

        with patch.object(install_local_mcp, "commit", side_effect=swap_home):
            with self.assertRaisesRegex(ValueError, "HOME 路径已变化"):
                install_local_mcp.install_all(home=home, hosts=["codex"])
        self.assertEqual(settings.read_text(), "replacement = true\n")
        self.assertEqual((moved / ".codex/config.toml").read_text(), "original = true\n")
        self.assertFalse((moved / ".codex/AGENTS.md").exists())
        self.assertFalse(list(self.home.rglob("*.recovery")))

    def test_home_moved_mid_install_rolls_back_the_original_inode(self):
        settings = self.write("selected/.codex/config.toml", "original = true\n")
        self.write("selected/.codex/AGENTS.md", "# Keep my original notes\n")
        home = self.home / "selected"
        moved = self.home / "moved"
        real_exchange = atomic_publish.exchange
        switched = False

        def move_after_first_publish(parent, src, dst):
            nonlocal switched
            real_exchange(parent, src, dst)
            if dst == "config.toml" and not switched:
                switched = True
                home.rename(moved)
                self.write("selected/.codex/config.toml", "replacement = true\n")

        with patch.object(atomic_publish, "exchange", side_effect=move_after_first_publish):
            with self.assertRaisesRegex(RuntimeError, "已恢复.*HOME 路径已变化"):
                install_local_mcp.install_all(home=home, hosts=["codex"])
        self.assertTrue(switched)
        self.assertEqual(settings.read_text(), "replacement = true\n")
        self.assertEqual((moved / ".codex/config.toml").read_text(), "original = true\n")
        self.assertEqual((moved / ".codex/AGENTS.md").read_text(), "# Keep my original notes\n")
        self.assertFalse(list(self.home.rglob("*.recovery")))

    @unittest.skipUnless(sys.platform == "darwin", "需要 Darwin ACL")
    def test_preview_rejects_only_file_inheritance_and_stays_read_only(self):
        cfg = self.write(".codex/config.toml", "local = true\n")
        original = self.tree()
        for acl in ("everyone allow read", "everyone allow read,directory_inherit"):
            subprocess.run(["/bin/chmod", "+a", acl, cfg.parent], check=True, capture_output=True)
            self.addCleanup(subprocess.run, ["/bin/chmod", "-N", cfg.parent], capture_output=True)
            plan = install_local_mcp.install_all(home=self.home, hosts=["codex"], dry_run=True)
            self.assertEqual(plan["plan"][0]["action"], "update")
            self.assertEqual(self.tree(), original)
            subprocess.run(["/bin/chmod", "-N", cfg.parent], check=True, capture_output=True)
        subprocess.run(["/bin/chmod", "+a", "everyone allow read,file_inherit", cfg.parent],
                       check=True, capture_output=True)
        for dry_run in (True, False):
            with self.assertRaisesRegex(ValueError, "继承 ACL"):
                install_local_mcp.install_all(home=self.home, hosts=["codex"], dry_run=dry_run)
            self.assertEqual(self.tree(), original)

    @unittest.skipUnless(sys.platform == "darwin", "需要 Darwin ACL")
    def test_late_inheritance_never_receives_original_config_bytes(self):
        cfg = self.write(".codex/config.toml", "local = true\n")
        original = self.tree()
        real_commit = install_local_mcp.commit
        real_metadata = install_files.metadata_restrictions
        sizes = []

        def acquire_acl_after_plan(root, home, edits):
            subprocess.run(["/bin/chmod", "+a", "everyone allow read,file_inherit", cfg.parent],
                           check=True, capture_output=True)
            self.addCleanup(subprocess.run, ["/bin/chmod", "-N", cfg.parent], capture_output=True)
            return real_commit(root, home, edits)

        def inspect_staging(fd, parent, info):
            details = real_metadata(fd, parent, info)
            if details:
                sizes.append(info.st_size)
            return details

        with patch.object(install_local_mcp, "commit", side_effect=acquire_acl_after_plan), \
                patch.object(install_files, "metadata_restrictions", side_effect=inspect_staging):
            with self.assertRaisesRegex(RuntimeError, "ACL"):
                install_local_mcp.install_all(home=self.home, hosts=["codex"])
        self.assertEqual(sizes, [0])
        self.assertEqual(self.tree(), original)

    def test_installation_lock_does_not_create_lockfile(self):
        (self.home / ".codex").mkdir()
        with install_files.open_home(self.home, write=True):
            install_local_mcp.install_all(home=self.home, dry_run=True, hosts=["codex"])
            with self.assertRaisesRegex(ValueError, "已有安装程序"):
                install_local_mcp.install_all(home=self.home, hosts=["codex"])
        self.assertEqual(self.tree(), {})

    def test_interruption_after_publishing_a_config_retains_its_original(self):
        cfg = self.write(".codex/config.toml", "original = true\n")
        publish = install_files._write

        def publish_then_interrupt(root, parts, *args, **kwargs):
            installed = publish(root, parts, *args, **kwargs)
            if parts[-1] == cfg.name:
                raise KeyboardInterrupt()
            return installed

        with patch.object(install_files, "_write", side_effect=publish_then_interrupt):
            with self.assertRaisesRegex(RuntimeError, "需检查.*备份"):
                install_local_mcp.install_all(home=self.home, hosts=["codex"])
        self.assertNotEqual(cfg.read_text(), "original = true\n")
        [recovery] = cfg.parent.glob("config.toml.*.recovery")
        self.assertEqual(recovery.read_text(), "original = true\n")
        self.assertEqual(stat.S_IMODE(recovery.stat().st_mode), 0o600)

    def test_late_write_failure_rolls_back_all_hosts_and_preserves_backups(self):
        cfg = self.write(".codex/config.toml", "x = true\n")
        cfg.chmod(0o640)
        old_backup = self.write(".codex/config.toml.backup-threadline-20260101-010101", "old")
        self.write(".codex/AGENTS.md", "# Existing user rules\n")
        (self.home / ".gemini").mkdir()
        original_exchange = atomic_publish.exchange
        before = self.tree()

        def fail_late(parent, src, dst):
            if dst == "AGENTS.md":
                raise OSError("injected failure")
            return original_exchange(parent, src, dst)

        with patch.object(atomic_publish, "exchange", side_effect=fail_late):
            with self.assertRaisesRegex(RuntimeError, "已恢复"):
                install_local_mcp.install_all(home=self.home)
        self.assertEqual({p: data for p, (data, _) in before.items()},
                         {p: data for p, (data, _) in self.tree().items()})
        self.assertEqual(stat.S_IMODE(cfg.stat().st_mode), 0o640)
        self.assertEqual(old_backup.stat().st_mtime_ns, before[str(old_backup.relative_to(self.home))][1])
        self.assertFalse((self.home / ".gemini/config").exists())

    def test_concurrent_change_is_not_rolled_back_and_backup_is_retained(self):
        cfg = self.write(".codex/config.toml", "x = true\n")
        self.write(".codex/AGENTS.md", "# Existing user rules\n")
        original_exchange = atomic_publish.exchange

        def fail_late(parent, src, dst):
            if dst == "AGENTS.md":
                cfg.write_text("# concurrent user change\n")
                raise OSError("injected failure")
            return original_exchange(parent, src, dst)

        with patch.object(atomic_publish, "exchange", side_effect=fail_late):
            with self.assertRaisesRegex(RuntimeError, "需检查.*备份"):
                install_local_mcp.install_all(home=self.home, hosts=["codex"])
        self.assertEqual(cfg.read_text(), "# concurrent user change\n")
        backups = list(cfg.parent.glob("config.toml.backup-threadline-*"))
        self.assertEqual(len(backups), 1)
        self.assertEqual(backups[0].read_text(), "x = true\n")
        self.assertEqual(stat.S_IMODE(backups[0].stat().st_mode), 0o600)
        recovery = backups[0]
        self.assertTrue(recovery.name.endswith(".recovery"))

        # 后续安装不能滚动淘汰先前需要人工核对的原件。
        install_local_mcp.install_all(home=self.home, hosts=["codex"])
        self.assertEqual(recovery.read_text(), "x = true\n")
        rolling = [path for path in cfg.parent.glob("config.toml.backup-threadline-*") if path != recovery]
        self.assertEqual(len(rolling), 1)
        self.assertEqual(rolling[0].read_text(), "# concurrent user change\n")
        after = self.tree()
        install_local_mcp.install_all(home=self.home, hosts=["codex"])
        self.assertEqual(after, self.tree())


    def test_install_keeps_the_save_at_the_exchange_boundary(self):
        for replaces_inode in (False, True):
            with self.subTest(replaces_inode=replaces_inode):
                cfg = self.write(".codex/config.toml", "owner = true\n")
                real = atomic_publish.exchange
                changed_inode = None

                def late_edit(parent, src, dst):
                    nonlocal changed_inode
                    if dst == cfg.name and changed_inode is None:
                        if replaces_inode:
                            # 即使内容相同，用户用原子保存带来的新 inode 也应保留。
                            new = cfg.with_name("editor-tmp")
                            new.write_text(cfg.read_text())
                            os.replace(new, cfg)
                        else:
                            cfg.write_text("owner_late = true\n")
                        changed_inode = cfg.stat().st_ino
                    return real(parent, src, dst)

                with patch.object(atomic_publish, "exchange", side_effect=late_edit):
                    with self.assertRaisesRegex(RuntimeError, "并发改动"):
                        install_local_mcp.install_all(home=self.home, hosts=["codex"])
                self.assertEqual(cfg.stat().st_ino, changed_inode)
                expected = "owner = true\n" if replaces_inode else "owner_late = true\n"
                self.assertEqual(cfg.read_text(), expected)
                self.assertFalse(list(cfg.parent.glob(".threadline-install-*")))

    def test_rollback_does_not_remove_a_new_configuration_edited_at_deletion(self):
        self.write(".codex/AGENTS.md", "# Existing note\n")
        (self.home / ".gemini").mkdir()
        cfg = self.home / ".gemini/config/mcp_config.json"
        real_exchange = atomic_publish.exchange
        real_move = atomic_publish.move_exclusive

        def fail_late(parent, src, dst):
            if dst == "AGENTS.md":
                raise OSError("synthetic second host failed")
            return real_exchange(parent, src, dst)

        def save_before_delete(parent, src, dst):
            if src == cfg.name and dst.startswith(".tl-write-"):
                cfg.write_text('{"late_owner":true}\n')
            return real_move(parent, src, dst)

        with patch.object(atomic_publish, "exchange", side_effect=fail_late), \
                patch.object(atomic_publish, "move_exclusive", side_effect=save_before_delete):
            with self.assertRaisesRegex(RuntimeError, "需检查"):
                install_local_mcp.install_all(home=self.home, hosts=["antigravity", "codex"])
        self.assertEqual(cfg.read_text(), '{"late_owner":true}\n')
        self.assertFalse(list(cfg.parent.glob(".tl-write-*")))

    def test_unresolved_exchange_preserves_the_recovery_backup_and_displaced_edit(self):
        cfg = self.write(".codex/config.toml", "owner = true\n")
        real = atomic_publish.exchange
        private_stage = None

        def edit_both(parent, src, dst):
            nonlocal private_stage
            real(parent, src, dst)
            if dst == cfg.name and private_stage is None:
                private_stage = cfg.parent / src
                cfg.write_text("last_save = true\n")
                private_stage.write_text("displaced_save = true\n")

        with patch.object(atomic_publish, "exchange", side_effect=edit_both):
            with self.assertRaisesRegex(RuntimeError, "需检查.*原件备份"):
                install_local_mcp.install_all(home=self.home, hosts=["codex"])
        self.assertEqual(cfg.read_text(), "last_save = true\n")
        self.assertEqual(private_stage.read_text(), "displaced_save = true\n")
        recoveries = list(cfg.parent.glob("config.toml.backup-threadline-*.recovery"))
        self.assertEqual(len(recoveries), 1)
        recovery = recoveries[0]
        self.assertEqual(recovery.read_text(), "owner = true\n")
        install_local_mcp.install_all(home=self.home, hosts=["codex"])
        self.assertEqual(recovery.read_text(), "owner = true\n")
        self.assertEqual(private_stage.read_text(), "displaced_save = true\n")


if __name__ == "__main__":
    unittest.main()
