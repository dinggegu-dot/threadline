"""单文件快照与回退，仅访问合成文件。"""
import ctypes
import errno
import os
from pathlib import Path
import stat
import tempfile
import unittest
from unittest.mock import patch

from threadline.file_clone import copy_entry_cow


class FileCloneTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.src = self.root / "源文件.txt"
        self.src.write_bytes(b"independent")
        self.src.chmod(0o640)
        os.utime(self.src, ns=(1_700_000_000_123_456_000, 1_700_000_000_456_789_000))

    def assert_snapshot(self, output):
        original = self.src.stat()
        copied = output.stat()
        self.assertEqual(stat.S_IMODE(copied.st_mode), stat.S_IMODE(original.st_mode))
        self.assertEqual(copied.st_mtime_ns, original.st_mtime_ns)
        self.assertNotEqual(copied.st_ino, original.st_ino)
        self.assertEqual(output.read_bytes(), self.src.read_bytes())

    def test_copies_file_and_metadata_to_new_directories(self):
        output = self.root / "sandbox" / "nested" / "副本.txt"
        copy_entry_cow(self.src, output)
        self.assert_snapshot(output)
        output.write_bytes(b"peer edit")
        self.assertEqual(self.src.read_bytes(), b"independent")
        self.src.write_bytes(b"owner edit")
        self.assertEqual(output.read_bytes(), b"peer edit")

    def test_refuses_existing_destinations_and_symlinks(self):
        protected = self.root / "protected"
        protected.mkdir()
        ordinary = protected / "entry"
        ordinary.write_bytes(b"existing")
        symlink = self.root / "link"
        symlink.symlink_to(ordinary)
        dangling = self.root / "dangling"
        dangling.symlink_to(protected / "new")
        parent_link = self.root / "parent-link"
        parent_link.symlink_to(protected, target_is_directory=True)

        for target in (ordinary, symlink, dangling, parent_link / "new" / "nested" / "entry"):
            with self.subTest(target=target):
                with self.assertRaises(OSError):
                    copy_entry_cow(self.src, target)
        for source in (symlink, parent_link / "entry", protected):
            with self.subTest(source=source):
                with self.assertRaises(OSError):
                    copy_entry_cow(source, self.root / "copied")
        self.assertFalse((protected / "new").exists())
        self.assertEqual(ordinary.read_bytes(), b"existing")

    def test_fifo_source_is_rejected(self):
        fifo = self.root / "pipe"
        os.mkfifo(fifo)
        with self.assertRaises(OSError):
            copy_entry_cow(fifo, self.root / "copied")

    def test_cross_volume_or_unsupported_clone_uses_fd_copy(self):
        for error in (errno.EXDEV, errno.ENOTSUP, errno.ENOSYS):
            with self.subTest(error=error):
                def unavailable(*args):
                    ctypes.set_errno(error)
                    return -1

                output = self.root / f"copy-{error}"
                with patch("threadline.file_clone._FCLONEFILEAT", unavailable):
                    copy_entry_cow(self.src, output)
                self.assert_snapshot(output)

    def test_generic_fallback_and_failed_copy_cleanup(self):
        output = self.root / "generic"
        failed = self.root / "failed"
        with patch("threadline.file_clone._FCLONEFILEAT", None), patch("threadline.file_clone._FCOPYFILE", None):
            copy_entry_cow(self.src, output)
            self.assert_snapshot(output)
            with patch("threadline.file_clone._copy_contents", side_effect=OSError(errno.ENOSPC, "synthetic short copy")):
                with self.assertRaises(OSError):
                    copy_entry_cow(self.src, failed)
            self.assertFalse(failed.exists())

    def test_unsupported_platform_copy_restarts_after_partial_write(self):
        def partial_copy(source_fd, target_fd, *args):
            os.read(source_fd, 3)
            os.write(target_fd, b"bad partial data")
            ctypes.set_errno(errno.ENOTSUP)
            return -1

        output = self.root / "partial"
        with patch("threadline.file_clone._FCLONEFILEAT", None), patch("threadline.file_clone._FCOPYFILE", partial_copy):
            copy_entry_cow(self.src, output)
        self.assert_snapshot(output)

    def test_permission_failure_does_not_fall_back(self):
        def denied(*args):
            ctypes.set_errno(errno.EACCES)
            return -1

        output = self.root / "blocked"
        with patch("threadline.file_clone._FCLONEFILEAT", denied), patch("threadline.file_clone._copy_contents") as copy:
            with self.assertRaises(PermissionError):
                copy_entry_cow(self.src, output)
        copy.assert_not_called()
        self.assertFalse(output.exists())
