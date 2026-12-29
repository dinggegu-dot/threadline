#!/usr/bin/env python3
"""在临时目录用明确指定的可信 5.1 提交派单，再由当前 CLI 和 stdio 接手。"""
from __future__ import annotations

import argparse
from contextlib import closing
from io import BytesIO
import json
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
import tempfile
import unittest
import zipfile


ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "tests")]

from test_public_entrypoints import ProcessTests


_CREATE = """
import json, sys
from pathlib import Path
source, project, state = map(Path, sys.argv[1:4])
sys.path[:0] = [str(source), str(source / "tests")]
from test_v5_supervised_delegation import _ScriptedSandboxDriver, _init_git_repo
from threadline.config import BridgePaths
from threadline.service import BridgeService

if sys.argv[4] == "git":
    _init_git_repo(project)

def change(cwd, _):
    (cwd / "note.txt").write_text("proposed")
    return {"summary": "offline edit"}

paths = BridgePaths.detect(home=state.parent, ledger_dir=state)
svc = BridgeService(paths=paths, codex_driver=_ScriptedSandboxDriver("codex", [change]))
task = svc.peer_delegate(project, "edit", task_slug="sample", target_runtime="codex", touch_files=["note.txt"])
print(json.dumps([task["exchange_id"], task["sandbox_root"], str(paths.ledger_db)]))
"""


class UpgradeCheck(ProcessTests):
    source: Path

    def check_plain(self):
        self.check_handoff("plain")

    def check_git(self):
        self.check_handoff("git")

    def check_handoff(self, kind):
        note = self.ws / "note.txt"
        note.write_text("original")
        old = subprocess.run(
            [sys.executable, "-I", "-B", "-c", _CREATE, str(self.source), str(self.ws), str(self.state), kind],
            cwd=self.root, env=self.env, capture_output=True, text=True, timeout=45,
        )
        self.assertEqual(old.returncode, 0, old.stderr)
        ident, box, database = json.loads(old.stdout)
        self.assertTrue(Path(box).is_dir())
        failed, preview = self.mcp("preview", task_slug=ident)
        self.assertFalse(failed, preview)
        self.assertTrue(preview["can_apply"], preview)
        token = preview["review_token"]
        self.assertIn(token, self.run_cli("review", ident).stdout)
        self.assertEqual(note.read_text(), "original")
        result = self.run_cli("apply", "--action", "apply", "--slug", ident, "--review-token", token)
        written = json.loads(result.stdout)
        self.assertTrue(written["applied"] and written["sandbox_cleaned"])
        self.assertEqual(note.read_text(), "proposed")
        self.assertFalse(Path(box).exists())
        failed, undone = self.mcp("undo", task_slug=ident)
        self.assertFalse(failed, undone)
        self.assertTrue(undone["undone"] and undone["bundle_cleaned"])
        self.assertEqual(note.read_text(), "original")
        with closing(sqlite3.connect(database)) as db:
            self.assertEqual(db.execute("PRAGMA integrity_check").fetchone(), ("ok",))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--baseline-ref", required=True, help="只传入已信任的本地提交 SHA。会执行该版本的源码和测试替身。")
    ref = parser.parse_args().baseline_ref
    if not re.fullmatch(r"[a-f0-9]{7,40}", ref):
        parser.error("需要 7 到 40 位的提交 SHA")
    archive = subprocess.check_output(
        ["git", "archive", "--format=zip", ref, "threadline", "tests/test_v5_supervised_delegation.py"], cwd=ROOT,
    )
    with tempfile.TemporaryDirectory(prefix="threadline-upgrade-") as tmp:
        with zipfile.ZipFile(BytesIO(archive)) as prior:
            prior.extractall(tmp)
        UpgradeCheck.source = Path(tmp).resolve()
        # 只运行升级场景。与日常回归复用同一个独立 HOME、CLI 与 MCP 客户端。
        suite = unittest.TestSuite(UpgradeCheck(name) for name in ("check_plain", "check_git"))
        result = unittest.TextTestRunner(verbosity=2).run(suite)
    return 0 if result.wasSuccessful() else 1


if __name__ == "__main__":
    raise SystemExit(main())
