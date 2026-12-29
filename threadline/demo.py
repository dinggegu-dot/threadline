"""可离线重复的产品演练。只替换对端，沿用实际隔离、验收、合入及撤回流程。"""
from __future__ import annotations

from pathlib import Path
import tempfile
from typing import Any

from .config import BridgePaths
from .drivers import PeerRunResult
from .git_truth import find_git_root
from .service import BridgeService


class _LocalEditor:
    label = "Threadline offline demo"

    def invoke(self, *, workspace: Path, sandbox: str, **_kwargs: Any) -> PeerRunResult:
        if sandbox != "workspace-write":
            raise RuntimeError("演练需要独立的可写副本")
        (workspace / "welcome.txt").write_text("Hello, Threadline!\n", encoding="utf-8")
        return PeerRunResult(
            runtime="demo", model="offline", sandbox_mode=sandbox, session_id="demo",
            structured={"summary": "更新欢迎语"}, raw_text="更新欢迎语", evidence=[], duration_ms=0,
        )


def run_demo(*, conflict: bool = False) -> dict[str, Any]:
    """演练失败时也由 TemporaryDirectory 清理项目和整套临时状态。"""
    with tempfile.TemporaryDirectory(prefix="threadline-demo-") as tmp:
        root = Path(tmp).resolve()
        if find_git_root(root) is not None:
            raise ValueError("临时目录位于 Git 仓库中，请把 TMPDIR 指向仓库外再演练")
        paths = BridgePaths.detect(home=root, ledger_dir=root / "state")
        project = root / "project"
        project.mkdir()
        path = project / "welcome.txt"
        original = b"Hello!\n"
        path.write_bytes(original)
        service = BridgeService(paths=paths, drivers={"demo": _LocalEditor()})
        ticket = service.peer_delegate(
            project, "更新欢迎语", task_slug="welcome", target_runtime="demo",
            touch_files=[path.name], verbatim_locks=["Threadline"], auto_fix_rounds=0,
        )
        if ticket["status"] != "ready" or path.read_bytes() != original:
            raise RuntimeError("隔离或原文检查未通过")
        if conflict:
            path.write_bytes(b"Hello from my editor!\n")
        before = path.read_bytes()
        preview = service.peer_apply(project, action="preview", task_slug=ticket["exchange_id"])
        if path.read_bytes() != before:
            raise RuntimeError("预览写入了演练原件")
        report = {
            "offline": True, "scenario": "conflict" if conflict else "apply_undo",
            "file": path.name, "before": before.decode().strip(), "gate_passed": True,
            "can_apply": preview["can_apply"], "applied": False, "undone": False,
        }
        if conflict:
            if preview["can_apply"] or preview.get("conflicting_files") != [path.name]:
                raise RuntimeError("未识别同一行的并发编辑")
            report["conflicting_files"] = preview["conflicting_files"]
            service.peer_apply(project, action="discard", task_slug=ticket["exchange_id"])
        else:
            if not preview["can_apply"]:
                raise RuntimeError(preview["reason"])
            applied = service.peer_apply(project, action="apply", task_slug=preview["exchange_id"],
                                         review_token=preview["review_token"])
            if not applied["applied"] or path.read_bytes() != b"Hello, Threadline!\n":
                raise RuntimeError("演练文件未按预览写入")
            report.update(applied=True, after=path.read_text(encoding="utf-8").strip())
            undone = service.peer_apply(project, action="undo", task_slug=ticket["exchange_id"])
            if not undone["undone"] or not undone["bundle_cleaned"]:
                raise RuntimeError("演练撤回未完成")
            report["undone"] = True
        if (path.read_bytes() != before or any(paths.worktrees_dir.iterdir())
                or any(paths.backups_dir.iterdir())):
            raise RuntimeError("演练恢复或清理未完成")
        report["final"] = path.read_text(encoding="utf-8").strip()
    report["cleaned"] = not root.exists()
    return report


def render_demo(report: dict[str, Any]) -> str:
    lines = ["Threadline · 离线演练（模拟对端，临时项目）", "1  在隔离区修改 welcome.txt，文件范围和原文检查通过。"]
    if report["can_apply"]:
        lines.extend([
            f"2  预览  {report['before']} → {report['after']}",
            f"3  合入  {report['after']}",
            f"4  撤回  {report['final']}",
        ])
    else:
        lines.extend([
            "2  主目录也改了同一行。预览发现冲突，未执行合入。",
            f"3  丢弃隔离区，保留手改  {report['final']}",
        ])
    lines.append("临时项目、隔离区和撤回包已清理。")
    return "\n".join(lines)
