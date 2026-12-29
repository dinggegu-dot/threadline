"""Threadline 命令行。所有业务命令沿用 MCP 工具契约和服务默认值。"""
from __future__ import annotations

import argparse
import json
import sqlite3
import subprocess
import sys

from . import VALID_DEPTHS, VALID_OUTPUT_MODES, __version__, normalize_runtime
from .config import BridgePaths, redact_secrets
from .drivers import DriverInvocationError
from .tools import invoke_tool, operation_failed
from .mcp_server import main as mcp_main
from .review_view import render_review
from .service import BridgeService


COMMANDS = {
    "status": "bridge_status", "sync": "peer_sync_context", "audit": "peer_audit",
    "optimize": "peer_optimize", "reply": "peer_reply", "panel": "peer_panel",
    "try-worktree": "peer_try_in_worktree", "pin": "peer_pin_memory", "send": "peer_send_message",
    "link": "peer_link_workspaces", "search": "peer_search_history", "jobs": "peer_jobs",
    "delegate": "peer_delegate", "iterate": "peer_iterate", "apply": "peer_apply", "elevate": "peer_elevate",
}


def build_parser() -> argparse.ArgumentParser:
    no_dirty = "Git 项目从已提交版本读取代码、规则和仓内附件，省略本地未提交改动"
    parser = argparse.ArgumentParser(
        prog="threadline",
        description="在本机连接编程助手，隔离试改，确认后再合入。",
        epilog="从这里开始  python3 -B -m threadline demo",
        allow_abbrev=False,
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    parser.add_argument("--runtime", dest="host_runtime", default="antigravity", help="当前宿主视角（默认 antigravity，支持 codex / claude_code / deepseek 等）")
    parser.add_argument("--state-dir", help="可选，覆盖共享账本目录")
    sub = parser.add_subparsers(dest="cmd", required=True)

    demo = sub.add_parser("demo", help="离线演练一次隔离修改、预览、合入和撤回")
    demo.add_argument("--conflict", action="store_true", help="演练同一行手改冲突，保留用户的编辑")
    demo.add_argument("--json", action="store_true", help="输出机器可读的演练结果")

    doctor = sub.add_parser("doctor", help="离线检查 Git、MCP、临时账本和 macOS 隔离能力")
    doctor.add_argument("--json", action="store_true", help="输出机器可读的检查结果")

    review = sub.add_parser("review", help="只读查看工单和差异",
                            description="不指定工单时列出任务。传入 ID 或工单名可查看合入预览，不执行命令。")
    review.add_argument("task_slug", nargs="?", help="工单名或精确 exchange_id")
    review.add_argument("--workspace", help="目标项目目录或短别名")
    review.add_argument("--offset", type=int, help="仅用于列表翻页")

    p_status = sub.add_parser("status", help="查看全部已接入软件状态、模型、别名、关联目录及最新进度")
    p_status.add_argument("--workspace", help="目标项目目录或已注册短别名")
    p_status.add_argument("--verbose", action="store_true")
    p_status.add_argument("--refresh", dest="force_refresh", action="store_true", help="强制绕过探测缓存刷新模型与登录态")

    p_sync = sub.add_parser("sync", help="读取会话进度、置顶记录和收件箱")
    p_sync.add_argument("--workspace")
    p_sync.add_argument("--from", dest="from_runtime", help="指定来源软件或 all")
    p_sync.add_argument("--extra", dest="extra_read_paths", action="append", help="附加只读路径（可重复）")
    p_sync.add_argument("--turns", dest="max_turns", type=int)
    p_sync.add_argument("--keep-unread", dest="mark_inbox_read", action="store_false", help="不把收件箱标为已读")
    p_sync.add_argument("--verbose", action="store_true")

    p_audit = sub.add_parser("audit", help="呼叫指定对端软件只读沙箱执行独立审计")
    p_audit.add_argument("task", help="审计请求描述")
    p_audit.add_argument("--workspace")
    p_audit.add_argument("--focus", dest="focus_files", action="append", help="重点文件/目录/截图路径")
    p_audit.add_argument("--criteria")
    p_audit.add_argument("--target", dest="target_runtime", help="目标软件（如 codex / antigravity / claude_code / deepseek）")
    p_audit.add_argument("--model")
    p_audit.add_argument("--depth", choices=VALID_DEPTHS)
    p_audit.add_argument("--no-inline", dest="inline_focus", action="store_false", help="禁用小文件切片预内联")
    p_audit.add_argument("--timeout", dest="timeout_sec", type=int)

    p_opt = sub.add_parser("optimize", help="请对端只读审阅并提出改进建议")
    p_opt.add_argument("task", help="优化目标描述")
    p_opt.add_argument("--workspace")
    p_opt.add_argument("--mode", dest="output_mode", choices=VALID_OUTPUT_MODES)
    p_opt.add_argument("--dissatisfaction", help="当前不满意的具体点")
    p_opt.add_argument("--focus", dest="focus_files", action="append", help="相关文件/目录/截图路径")
    p_opt.add_argument("--target", dest="target_runtime")
    p_opt.add_argument("--model")
    p_opt.add_argument("--depth", choices=VALID_DEPTHS)
    p_opt.add_argument("--no-inline", dest="inline_focus", action="store_false")
    p_opt.add_argument("--timeout", dest="timeout_sec", type=int)

    p_reply = sub.add_parser("reply", help="基于 exchange_id（支持 latest）与对端原会话进行纯增量多轮复核")
    p_reply.add_argument("exchange_id", help="上一轮账本 ID（ex-xxxx 或 latest）")
    p_reply.add_argument("message", help="本轮追问或修改说明")
    p_reply.add_argument("--workspace")
    p_reply.add_argument("--focus", dest="focus_files", action="append")
    p_reply.add_argument("--target", dest="target_runtime")
    p_reply.add_argument("--model")
    p_reply.add_argument("--depth", choices=VALID_DEPTHS)
    p_reply.add_argument("--timeout", dest="timeout_sec", type=int)

    p_panel = sub.add_parser("panel", help="请多个助手独立审阅同一份材料")
    p_panel.add_argument("task", help="会诊请求描述")
    p_panel.add_argument("--workspace")
    p_panel.add_argument("--mode", choices=("audit", "optimize"))
    p_panel.add_argument("--target", dest="target_runtimes", action="append", help="参会软件（可重复；不传则自动召集全部可用对端）")
    p_panel.add_argument("--focus", dest="focus_files", action="append")
    p_panel.add_argument("--criteria")
    p_panel.add_argument("--dissatisfaction")
    p_panel.add_argument("--depth", choices=VALID_DEPTHS)
    p_panel.add_argument("--timeout", dest="timeout_sec", type=int)

    p_wt = sub.add_parser("try-worktree", help="兼容旧版 Git worktree 试改、合入和丢弃")
    p_wt.add_argument("task", nargs="?", help="试改任务描述（run 时必填）")
    p_wt.add_argument("--action", choices=("run", "apply", "discard"))
    p_wt.add_argument("--exchange", dest="exchange_id")
    p_wt.add_argument("--workspace")
    p_wt.add_argument("--no-dirty", dest="include_dirty", action="store_false", help=no_dirty)
    p_wt.add_argument("--force", action="store_true")
    p_wt.add_argument("--keep-worktree", dest="cleanup", action="store_false")
    p_wt.add_argument("--target", dest="target_runtime")
    p_wt.add_argument("--model")
    p_wt.add_argument("--depth", choices=VALID_DEPTHS)
    p_wt.add_argument("--timeout", dest="timeout_sec", type=int)

    p_pin = sub.add_parser("pin", help="管理跨所有软件共享的项目/全局置顶硬约束与决策板")
    p_pin.add_argument("--workspace")
    p_pin.add_argument("--action", choices=("add", "upsert", "batch_upsert", "list", "remove"))
    p_pin.add_argument("--items-json", dest="items", type=json.loads, help="batch_upsert 的 JSON 数组")
    p_pin.add_argument("--scope", choices=("project", "global", "all"))
    p_pin.add_argument("--category", choices=("constraint", "decision", "milestone", "note"))
    p_pin.add_argument("--key")
    p_pin.add_argument("--title")
    p_pin.add_argument("--content")
    p_pin.add_argument("--ttl-hours", type=float)
    p_pin.add_argument("--id", dest="pin_id")

    p_msg = sub.add_parser("send", help="向指定软件或全体软件（*）投递跨端交接信箱消息")
    p_msg.add_argument("body", help="交接消息正文")
    p_msg.add_argument("--workspace")
    p_msg.add_argument("--to", dest="to_runtime")
    p_msg.add_argument("--subject")
    p_msg.add_argument("--exchange", dest="related_exchange_id")
    p_msg.add_argument("--scope", choices=("project", "global"))

    p_link = sub.add_parser("link", help="绑定关联目录或管理项目短别名")
    p_link.add_argument("--workspace")
    p_link.add_argument("--action", choices=("link", "unlink", "list", "alias", "unalias", "aliases"))
    p_link.add_argument("--peer-path", dest="linked_paths", action="append", help="关联目录路径（可重复）")
    p_link.add_argument("--alias")
    p_link.add_argument("--note")

    p_search = sub.add_parser("search", help="查询工单、有效置顶和各端近期会话")
    p_search.add_argument("query", help="字面子串，百分号和下划线按原样匹配")
    p_search.add_argument("--workspace")
    p_search.add_argument("--scope", dest="runtime", help="只筛选会话来源。可用 all 或指定软件名")
    p_search.add_argument("--limit", type=int, help="每类结果上限，范围 1 到 20。工单与置顶各最多 5 项")

    p_jobs = sub.add_parser("jobs", help="查询异步后台跨端任务列表或单任务结果")
    p_jobs.add_argument("--workspace")
    p_jobs.add_argument("--action", choices=("list", "get"))
    p_jobs.add_argument("--id", dest="job_id")
    p_jobs.add_argument("--limit", type=int)
    p_jobs.add_argument("--wait", dest="wait_sec", type=int)

    p_del = sub.add_parser("delegate", help="委派对端在隔离区修改文件并验收")
    p_del.add_argument("goal", help="施工目标描述")
    p_del.add_argument("--workspace")
    p_del.add_argument("--slug", dest="task_slug", help="可读短工单号")
    p_del.add_argument("--non-goal", dest="non_goals", action="append")
    p_del.add_argument("--touch", dest="touch_files", action="append")
    p_del.add_argument("--reuse", dest="must_reuse", action="append")
    p_del.add_argument("--forbid", dest="forbidden_files", action="append")
    p_del.add_argument("--lock", dest="verbatim_locks", action="append")
    p_del.add_argument("--verify", dest="verify_cmds", action="append")
    p_del.add_argument("--case", dest="required_cases", action="append")
    p_del.add_argument("--focus", dest="focus_files", action="append")
    p_del.add_argument("--mode", dest="output_mode", choices=VALID_OUTPUT_MODES)
    p_del.add_argument("--auto-fix", dest="auto_fix_rounds", type=int)
    p_del.add_argument("--stack-on")
    p_del.add_argument("--allow-overlap", action="store_true")
    p_del.add_argument("--no-dirty", dest="include_dirty", action="store_false", help=no_dirty)
    p_del.add_argument("--bg", dest="background", action="store_true")
    p_del.add_argument("--target", dest="target_runtime")
    p_del.add_argument("--model")
    p_del.add_argument("--depth", choices=VALID_DEPTHS)
    p_del.add_argument("--timeout", dest="timeout_sec", type=int)

    p_iter = sub.add_parser("iterate", help="在原隔离区继续修改并复验")
    p_iter.add_argument("feedback", help="返工或微调意见")
    p_iter.add_argument("--workspace")
    p_iter.add_argument("--slug", dest="task_slug")
    p_iter.add_argument("--verify", dest="verify_cmds", action="append")
    p_iter.add_argument("--lock", dest="verbatim_locks", action="append")
    p_iter.add_argument("--auto-fix", dest="auto_fix_rounds", type=int)
    p_iter.add_argument("--auto-review", dest="is_auto_review", action="store_true")
    p_iter.add_argument("--bg", dest="background", action="store_true")
    p_iter.add_argument("--model")
    p_iter.add_argument("--depth", choices=VALID_DEPTHS)
    p_iter.add_argument("--timeout", dest="timeout_sec", type=int)

    p_app = sub.add_parser("apply", help="查看工单、预览差异、合入、丢弃、撤回或清理",
                           description="默认只列出工单。先 preview，核对冲突和差异，确认后再用 apply。")
    p_app.add_argument("--workspace")
    p_app.add_argument("--action", choices=("list", "preview", "apply", "discard", "undo", "gc"))
    p_app.add_argument("--slug", dest="task_slug", help="工单名或精确 exchange_id，多张可撤回时请指定 ID")
    p_app.add_argument("--offset", type=int, help="继续列出工单，传入上一页的 next_offset")
    p_app.add_argument("--review-token", help="上一次 preview 返回的 review_token，状态变化时停止合入")
    p_app.add_argument("--verify-timeout", dest="verify_timeout_sec", type=int, help="复验超时秒数（15–300）")
    p_app.add_argument("--force", action="store_true", help="允许覆盖后续手改。不能与 --review-token 一起用")
    p_app.add_argument("--keep-sandbox", dest="cleanup", action="store_false")

    p_elv = sub.add_parser("elevate", help="在隔离区改进界面或文案，按需实拍和联调")
    p_elv.add_argument("complaint", help="用户当前任务与对界面/交互/文案的不满描述")
    p_elv.add_argument("--workspace")
    p_elv.add_argument("--slug", dest="task_slug")
    p_elv.add_argument("--entry", help="预览入口（如 index.html 或启动命令）")
    p_elv.add_argument("--frontend", dest="frontend_files", action="append")
    p_elv.add_argument("--forbid", dest="forbidden_files", action="append")
    p_elv.add_argument("--backend-notes")
    p_elv.add_argument("--verify", dest="verify_cmds", action="append")
    p_elv.add_argument("--no-coop", dest="auto_coop", action="store_false")
    p_elv.add_argument("--no-visual", dest="visual_check", action="store_false")
    p_elv.add_argument("--auto-fix", dest="auto_fix_rounds", type=int)
    p_elv.add_argument("--no-dirty", dest="include_dirty", action="store_false", help=no_dirty)
    p_elv.add_argument("--bg", dest="background", action="store_true")
    p_elv.add_argument("--target", dest="target_runtime")
    p_elv.add_argument("--model")
    p_elv.add_argument("--depth", choices=VALID_DEPTHS)
    p_elv.add_argument("--timeout", dest="timeout_sec", type=int)

    for command in (p_audit, p_opt, p_reply, p_panel, p_wt):
        command.add_argument("--bg", dest="async_mode", action="store_true", help="提交后台运行，使用 jobs 查询")

    sub.add_parser("serve-mcp", help="以标准 MCP stdio 模式运行")

    for command in sub.choices.values():
        command.allow_abbrev = False
    return parser


def main(argv: list[str] | None = None) -> int:
    args = vars(build_parser().parse_args(argv))
    cmd = args.pop("cmd")
    state = args.pop("state_dir")
    host = args.pop("host_runtime")
    try:
        if cmd == "doctor":
            from .doctor import diagnose, render_diagnosis
            report = diagnose()
            print(json.dumps(report, ensure_ascii=False) if args["json"] else render_diagnosis(report))
            return 0 if report["passed"] else 1
        if cmd == "demo":
            from .demo import render_demo, run_demo
            report = run_demo(conflict=args["conflict"])
            print(json.dumps(report, ensure_ascii=False) if args["json"] else render_demo(report))
            return 0
        runtime = normalize_runtime(host)
        if cmd == "serve-mcp":
            return mcp_main(["--runtime", runtime] + (["--state-dir", state] if state else []))

        service = BridgeService(host_runtime=runtime, paths=BridgePaths.detect(ledger_dir=state))
        public = {k: v for k, v in args.items() if v is not None}
        if cmd == "review":
            public["action"] = "preview" if "task_slug" in public else "list"
            print(render_review(invoke_tool(service, "peer_apply", public)))
            return 0
        payload = invoke_tool(service, COMMANDS[cmd], public)
        print(json.dumps(payload, ensure_ascii=False, allow_nan=False, indent=2))
        return 1 if operation_failed(payload) else 0
    except (KeyError, ValueError, TypeError, RuntimeError, OSError, OverflowError,
            sqlite3.Error, subprocess.SubprocessError) as exc:
        code = exc.code if isinstance(exc, DriverInvocationError) else type(exc).__name__
        error = {"error": code, "message": redact_secrets(str(exc))[0]}
        print(render_review(error) if cmd == "review" else json.dumps(error, ensure_ascii=False), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
