"""跨端接力只允许后端实际新增的改动，检查过程本身不得变成交付。"""
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from test_v5_supervised_delegation import _ScriptedSandboxDriver, _init_git_repo
from threadline.config import BridgePaths
from threadline.service import BridgeService


class ElevateContractTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.repo = self.root / "repo"
        self.ws = self.repo / "site"
        self.ws.mkdir(parents=True)
        (self.ws / "index.html").write_text("before")
        (self.repo / "api[1].py").write_text("old")
        _init_git_repo(self.repo)
        self.paths = BridgePaths.detect(home=self.root)
        self.front = _ScriptedSandboxDriver("antigravity", [self.edit])
        self.back = _ScriptedSandboxDriver("codex", [self.cooperate])
        self.service = BridgeService(
            host_runtime="codex", paths=self.paths, drivers={"codex": self.back, "antigravity": self.front},
            visual_probe_fn=lambda *_a, **_kw: {"captured": True, "passed": True},
        )

    @staticmethod
    def edit(cwd, _):
        (cwd / "index.html").write_text("after")
        return {"backend_coop_requests": ["supply value"]}

    @staticmethod
    def cooperate(cwd, _):
        (cwd.parent / "api[1].py").write_text("new")
        return {"summary": "updated api"}

    def elevate(self, **kwargs):
        return self.service.peer_elevate(self.ws, "simplify", task_slug="ui", frontend_files=["index.html"],
                                         auto_fix_rounds=0, **kwargs)

    def test_nested_backend_paths_are_exact_after_iteration_and_at_apply(self):
        ticket = self.elevate(visual_check=False)
        self.assertEqual(ticket["status"], "ready")
        self.assertEqual(ticket["changed_files"], ["api[1].py", "site/index.html"])
        options = self.service.ledger.get(ticket["exchange_id"])["spec"]
        self.assertEqual(options["touch_files"], ["index.html"])
        self.assertEqual(options["cooperative_files"], ["api[1].py"])

        def drift(cwd, _):
            (cwd.parent / "api1.py").write_text("unrelated")
            return {}

        self.front.step_handlers = [drift]
        wrong = self.service.peer_iterate(self.repo, "wrong", task_slug=ticket["exchange_id"])
        self.assertEqual(wrong["status"], "needs_revision")
        self.assertEqual(wrong["gate_report"]["scope_and_locks"]["out_of_scope_hits"], ["api1.py"])

        def correct(cwd, _):
            (cwd.parent / "api1.py").unlink()
            return {}

        self.front.step_handlers = [correct]
        ok = self.service.peer_iterate(self.repo, "restore")
        self.assertEqual(ok["status"], "ready")
        plan = self.service.peer_apply(self.repo, action="preview")
        self.assertTrue(plan["can_apply"])
        self.service.peer_apply(self.repo, action="apply", review_token=plan["review_token"])
        self.assertEqual((self.repo / "api[1].py").read_text(), "new")
        self.assertFalse((self.repo / "api1.py").exists())

    def test_backend_cannot_override_the_users_forbidden_paths(self):
        ticket = self.elevate(visual_check=False, forbidden_files=[str(self.repo / "api*")])
        self.assertEqual(ticket["status"], "needs_revision")
        plan = self.service.peer_apply(self.repo, action="preview")
        self.assertFalse(plan["can_apply"])
        self.assertEqual(plan["forbidden_hits"], ["api[1].py"])

    def test_probe_edits_before_or_after_cannot_be_credited_to_the_driver(self):
        for stage in ("before", "after"):
            def probe(cwd, *, prefix, **_kwargs):
                if prefix == stage:
                    (cwd / "index.html").write_text("probe edited")
                return {"captured": True, "passed": True}

            self.service._visual_probe_fn = probe
            with self.subTest(stage=stage), self.assertRaisesRegex(ValueError, "页面检查"):
                self.elevate(auto_coop=False)
            self.assertEqual((self.ws / "index.html").read_text(), "before")
            self.assertFalse(list(self.paths.worktrees_dir.iterdir()))

    def test_visual_iteration_checks_the_same_bytes_that_passed_verification(self):
        first = self.elevate(auto_coop=False)

        def probe(cwd, **_kwargs):
            (cwd / "index.html").write_text("changed after checks")
            return {"captured": True, "passed": True}

        self.service._visual_probe_fn = probe
        with self.assertRaisesRegex(ValueError, "页面检查"):
            self.service.peer_iterate(self.ws, "again")
        self.assertEqual(self.service.peer_apply(self.ws)["tasks"][0]["exchange_id"], first["exchange_id"])
        with self.assertRaises(ValueError):
            self.service.peer_apply(self.ws, action="apply")

    def test_verification_cannot_sign_a_stale_delivery(self):
        def mutate(box, *_args, **_kwargs):
            (box / "site/index.html").write_text("written by test")
            return {"passed": True}

        with patch("threadline.service.run_isolated_verify_cmds", side_effect=mutate):
            with self.assertRaisesRegex(ValueError, "验收命令"):
                self.elevate(auto_coop=False, visual_check=False, verify_cmds=["fixture"])
        self.assertEqual(self.service.peer_apply(self.ws)["tasks"], [])
