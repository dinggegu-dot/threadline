"""Threadline v4 通用命令行入口：极速查状态、同步、分档审计/优化、增量续聊、并发会诊、全局共识、别名与试改闭环。"""
from __future__ import annotations

import argparse
import json

from . import VALID_DEPTHS, VALID_OUTPUT_MODES, normalize_runtime
from .config import BridgePaths
from .mcp_server import main as mcp_main
from .service import BridgeService


def _print_json(data: object) -> None:
    print(json.dumps(data, ensure_ascii=False, indent=2))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="threadline",
        description="Threadline v4 — 100× 极速多软件通用原生直连协同总线",
    )
    parser.add_argument("--runtime", default="antigravity", help="当前宿主视角（默认 antigravity，支持 codex / claude_code / deepseek 等）")
    parser.add_argument("--state-dir", default=None, help="可选，覆盖共享账本目录")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_status = sub.add_parser("status", help="查看全部已接入软件状态、模型、别名、关联目录及最新进度")
    p_status.add_argument("--workspace", default=".", help="目标项目目录或已注册短别名")
    p_status.add_argument("--verbose", action="store_true")
    p_status.add_argument("--refresh", action="store_true", help="强制绕过探测缓存刷新模型与登录态")

    p_sync = sub.add_parser("sync", help="免前置交接词拉取单端或全网（--from all）最新进度、共识板与收件箱")
    p_sync.add_argument("--workspace", default=".")
    p_sync.add_argument("--from", dest="from_runtime", default=None, help="指定来源软件或 all")
    p_sync.add_argument("--extra", action="append", default=[], help="附加只读路径（可重复）")
    p_sync.add_argument("--turns", type=int, default=6)
    p_sync.add_argument("--verbose", action="store_true")

    p_audit = sub.add_parser("audit", help="呼叫指定对端软件只读沙箱执行独立审计")
    p_audit.add_argument("task", help="审计请求描述")
    p_audit.add_argument("--workspace", default=".")
    p_audit.add_argument("--focus", action="append", default=[], help="重点文件/目录/截图路径")
    p_audit.add_argument("--criteria", default="")
    p_audit.add_argument("--target", default=None, help="目标软件（如 codex / antigravity / claude_code / deepseek）")
    p_audit.add_argument("--model", default=None)
    p_audit.add_argument("--depth", choices=VALID_DEPTHS, default="standard")
    p_audit.add_argument("--no-inline", action="store_true", help="禁用小文件切片预内联")
    p_audit.add_argument("--timeout", type=int, default=180)

    p_opt = sub.add_parser("optimize", help="不满意当前产出时，呼叫对端只读沙箱输出优化方案")
    p_opt.add_argument("task", help="优化目标描述")
    p_opt.add_argument("--workspace", default=".")
    p_opt.add_argument("--dissatisfaction", default="", help="当前不满意的具体点")
    p_opt.add_argument("--focus", action="append", default=[], help="相关文件/目录/截图路径")
    p_opt.add_argument("--target", default=None)
    p_opt.add_argument("--model", default=None)
    p_opt.add_argument("--depth", choices=VALID_DEPTHS, default="standard")
    p_opt.add_argument("--no-inline", action="store_true")
    p_opt.add_argument("--timeout", type=int, default=180)

    p_reply = sub.add_parser("reply", help="基于 exchange_id（支持 latest）与对端原会话进行纯增量多轮复核")
    p_reply.add_argument("exchange_id", help="上一轮账本 ID（ex-xxxx 或 latest）")
    p_reply.add_argument("message", help="本轮追问或修改说明")
    p_reply.add_argument("--workspace", default=".")
    p_reply.add_argument("--focus", action="append", default=[])
    p_reply.add_argument("--target", default=None)
    p_reply.add_argument("--model", default=None)
    p_reply.add_argument("--depth", choices=VALID_DEPTHS, default="standard")
    p_reply.add_argument("--timeout", type=int, default=180)

    p_panel = sub.add_parser("panel", help="并发召集多个已就绪 AI 软件独立盲审或方案会诊")
    p_panel.add_argument("task", help="会诊请求描述")
    p_panel.add_argument("--workspace", default=".")
    p_panel.add_argument("--mode", choices=("audit", "optimize"), default="audit")
    p_panel.add_argument("--target", action="append", default=[], help="参会软件（可重复；不传则自动召集全部可用对端）")
    p_panel.add_argument("--focus", action="append", default=[])
    p_panel.add_argument("--criteria", default="")
    p_panel.add_argument("--dissatisfaction", default="")
    p_panel.add_argument("--depth", choices=VALID_DEPTHS, default="standard")
    p_panel.add_argument("--timeout", type=int, default=180)

    p_wt = sub.add_parser("try-worktree", help="Dirty-Aware 隔离 Git Worktree 试改、安全合入或丢弃清理")
    p_wt.add_argument("task", nargs="?", default="", help="试改任务描述（run 时必填）")
    p_wt.add_argument("--action", choices=("run", "apply", "discard"), default="run")
    p_wt.add_argument("--exchange", dest="exchange_id", default="")
    p_wt.add_argument("--workspace", default=".")
    p_wt.add_argument("--no-dirty", action="store_true", help="不带入主工作区未提交脏改动")
    p_wt.add_argument("--force", action="store_true")
    p_wt.add_argument("--keep-worktree", action="store_true")
    p_wt.add_argument("--target", default=None)
    p_wt.add_argument("--model", default=None)
    p_wt.add_argument("--depth", choices=VALID_DEPTHS, default="standard")
    p_wt.add_argument("--timeout", type=int, default=240)

    p_pin = sub.add_parser("pin", help="管理跨所有软件共享的项目/全局置顶硬约束与决策板")
    p_pin.add_argument("--workspace", default=".")
    p_pin.add_argument("--action", choices=("add", "upsert", "list", "remove"), default="list")
    p_pin.add_argument("--scope", choices=("project", "global", "all"), default=None)
    p_pin.add_argument("--category", choices=("constraint", "decision", "milestone", "note"), default="decision")
    p_pin.add_argument("--key", default="")
    p_pin.add_argument("--title", default="")
    p_pin.add_argument("--content", default="")
    p_pin.add_argument("--ttl-hours", type=float, default=0.0)
    p_pin.add_argument("--id", dest="pin_id", default="")

    p_msg = sub.add_parser("send", help="向指定软件或全体软件（*）投递跨端交接信箱消息")
    p_msg.add_argument("body", help="交接消息正文")
    p_msg.add_argument("--workspace", default=".")
    p_msg.add_argument("--to", dest="to_runtime", default="*")
    p_msg.add_argument("--subject", default="")
    p_msg.add_argument("--exchange", dest="exchange_id", default="")
    p_msg.add_argument("--scope", choices=("project", "global"), default="project")

    p_link = sub.add_parser("link", help="绑定关联目录或管理项目短别名")
    p_link.add_argument("--workspace", default=".")
    p_link.add_argument("--action", choices=("link", "unlink", "list", "alias", "unalias", "aliases"), default="list")
    p_link.add_argument("--peer-path", action="append", default=[], help="关联目录路径（可重复）")
    p_link.add_argument("--alias", default="")
    p_link.add_argument("--note", default="")

    p_search = sub.add_parser("search", help="跨全部已接入 AI 软件、置顶共识与账本检索历史决定")
    p_search.add_argument("query", help="检索关键词")
    p_search.add_argument("--workspace", default=".")
    p_search.add_argument("--scope", default="all", help="all 或指定软件名")
    p_search.add_argument("--limit", type=int, default=8)

    p_jobs = sub.add_parser("jobs", help="查询异步后台跨端任务列表或单任务结果")
    p_jobs.add_argument("--workspace", default=".")
    p_jobs.add_argument("--action", choices=("list", "get"), default="list")
    p_jobs.add_argument("--id", dest="job_id", default="")
    p_jobs.add_argument("--wait", type=int, default=0)

    p_del = sub.add_parser("delegate", help="按《5+3 施工契约》在统一隔离区派单施工并执行自动实测监工")
    p_del.add_argument("goal", help="施工目标描述")
    p_del.add_argument("--workspace", default=".")
    p_del.add_argument("--slug", dest="task_slug", default="", help="可读短工单号")
    p_del.add_argument("--non-goal", dest="non_goals", action="append", default=[])
    p_del.add_argument("--touch", dest="touch_files", action="append", default=[])
    p_del.add_argument("--reuse", dest="must_reuse", action="append", default=[])
    p_del.add_argument("--forbid", dest="forbidden_files", action="append", default=[])
    p_del.add_argument("--lock", dest="verbatim_locks", action="append", default=[])
    p_del.add_argument("--verify", dest="verify_cmds", action="append", default=[])
    p_del.add_argument("--case", dest="required_cases", action="append", default=[])
    p_del.add_argument("--focus", dest="focus_files", action="append", default=[])
    p_del.add_argument("--mode", dest="output_mode", choices=VALID_OUTPUT_MODES, default="code")
    p_del.add_argument("--auto-fix", dest="auto_fix_rounds", type=int, default=2)
    p_del.add_argument("--stack-on", default="")
    p_del.add_argument("--allow-overlap", action="store_true")
    p_del.add_argument("--no-dirty", action="store_true")
    p_del.add_argument("--bg", action="store_true")
    p_del.add_argument("--target", default=None)
    p_del.add_argument("--model", default=None)
    p_del.add_argument("--depth", choices=VALID_DEPTHS, default="standard")
    p_del.add_argument("--timeout", type=int, default=240)

    p_iter = sub.add_parser("iterate", help="在同一隔离区原会话继续可写返工或微调")
    p_iter.add_argument("feedback", help="返工或微调意见")
    p_iter.add_argument("--workspace", default=".")
    p_iter.add_argument("--slug", dest="task_slug", default="latest")
    p_iter.add_argument("--verify", dest="verify_cmds", action="append", default=None)
    p_iter.add_argument("--auto-fix", dest="auto_fix_rounds", type=int, default=1)
    p_iter.add_argument("--auto-review", action="store_true")
    p_iter.add_argument("--bg", action="store_true")
    p_iter.add_argument("--model", default=None)
    p_iter.add_argument("--depth", choices=VALID_DEPTHS, default="standard")
    p_iter.add_argument("--timeout", type=int, default=240)

    p_app = sub.add_parser("apply", help="列出、预追平合入、丢弃、一键撤回（undo）或清理缓存（gc）")
    p_app.add_argument("--workspace", default=".")
    p_app.add_argument("--action", choices=("list", "apply", "discard", "undo", "gc"), default="list")
    p_app.add_argument("--slug", dest="task_slug", default="latest")
    p_app.add_argument("--force", action="store_true")
    p_app.add_argument("--keep-sandbox", action="store_true")

    p_elv = sub.add_parser("elevate", help="原地召唤主创引擎（默认 Antigravity）通过无头 Chrome 实拍真图重塑 UI/交互并按需前后端联调")
    p_elv.add_argument("complaint", help="用户当前任务与对界面/交互/文案的不满描述")
    p_elv.add_argument("--workspace", default=".")
    p_elv.add_argument("--slug", dest="task_slug", default="")
    p_elv.add_argument("--entry", default="", help="预览入口（如 index.html 或启动命令）")
    p_elv.add_argument("--frontend", dest="frontend_files", action="append", default=[])
    p_elv.add_argument("--forbid", dest="forbidden_files", action="append", default=[])
    p_elv.add_argument("--backend-notes", default="")
    p_elv.add_argument("--verify", dest="verify_cmds", action="append", default=[])
    p_elv.add_argument("--no-coop", action="store_true")
    p_elv.add_argument("--no-visual", action="store_true")
    p_elv.add_argument("--auto-fix", dest="auto_fix_rounds", type=int, default=2)
    p_elv.add_argument("--no-dirty", action="store_true")
    p_elv.add_argument("--bg", action="store_true")
    p_elv.add_argument("--target", default=None)
    p_elv.add_argument("--model", default=None)
    p_elv.add_argument("--depth", choices=VALID_DEPTHS, default="standard")
    p_elv.add_argument("--timeout", type=int, default=240)

    sub.add_parser("serve-mcp", help="以标准 MCP stdio 模式运行")

    args = parser.parse_args(argv)
    norm_rt = normalize_runtime(args.runtime)
    if args.cmd == "serve-mcp":
        mcp_argv = ["--runtime", norm_rt]
        if args.state_dir:
            mcp_argv.extend(["--state-dir", args.state_dir])
        return mcp_main(mcp_argv)

    paths = BridgePaths.detect(ledger_dir=args.state_dir)
    svc = BridgeService(host_runtime=norm_rt, paths=paths)
    ws = args.workspace

    if args.cmd == "status":
        _print_json(svc.bridge_status(ws, verbose=args.verbose, force_refresh=args.refresh))
    elif args.cmd == "sync":
        _print_json(svc.peer_sync_context(ws, from_runtime=args.from_runtime, extra_read_paths=args.extra, max_turns=args.turns, verbose=args.verbose))
    elif args.cmd == "audit":
        _print_json(svc.peer_audit(ws, args.task, focus_files=args.focus, criteria=args.criteria, target_runtime=args.target, model=args.model, depth=args.depth, inline_focus=not args.no_inline, timeout_sec=args.timeout))
    elif args.cmd == "optimize":
        _print_json(svc.peer_optimize(ws, args.task, dissatisfaction=args.dissatisfaction, focus_files=args.focus, target_runtime=args.target, model=args.model, depth=args.depth, inline_focus=not args.no_inline, timeout_sec=args.timeout))
    elif args.cmd == "reply":
        _print_json(svc.peer_reply(ws, args.exchange_id, args.message, focus_files=args.focus, target_runtime=args.target, model=args.model, depth=args.depth, timeout_sec=args.timeout))
    elif args.cmd == "panel":
        _print_json(svc.peer_panel(ws, args.task, mode=args.mode, target_runtimes=args.target or None, focus_files=args.focus, criteria=args.criteria, dissatisfaction=args.dissatisfaction, depth=args.depth, timeout_sec=args.timeout))
    elif args.cmd == "try-worktree":
        _print_json(svc.peer_try_in_worktree(ws, args.task, action=args.action, exchange_id=args.exchange_id, include_dirty=not args.no_dirty, force=args.force, cleanup=not args.keep_worktree, target_runtime=args.target, model=args.model, depth=args.depth, timeout_sec=args.timeout))
    elif args.cmd == "pin":
        _print_json(svc.peer_pin_memory(ws, action=args.action, title=args.title, content=args.content, category=args.category, scope=args.scope, key=args.key, ttl_hours=args.ttl_hours, pin_id=args.pin_id))
    elif args.cmd == "send":
        _print_json(svc.peer_send_message(ws, args.body, to_runtime=args.to_runtime, subject=args.subject, related_exchange_id=args.exchange_id, scope=args.scope))
    elif args.cmd == "link":
        _print_json(svc.peer_link_workspaces(ws, action=args.action, linked_paths=args.peer_path or None, alias=args.alias, note=args.note))
    elif args.cmd == "search":
        _print_json(svc.peer_search_history(ws, args.query, runtime=args.scope, limit=args.limit))
    elif args.cmd == "jobs":
        _print_json(svc.peer_jobs(ws, action=args.action, job_id=args.job_id, wait_sec=args.wait))
    elif args.cmd == "delegate":
        _print_json(
            svc.peer_delegate(
                ws,
                args.goal,
                task_slug=args.task_slug,
                non_goals=args.non_goals,
                touch_files=args.touch_files,
                must_reuse=args.must_reuse,
                forbidden_files=args.forbidden_files,
                verbatim_locks=args.verbatim_locks,
                verify_cmds=args.verify_cmds,
                required_cases=args.required_cases,
                focus_files=args.focus_files,
                output_mode=args.output_mode,
                auto_fix_rounds=args.auto_fix_rounds,
                stack_on=args.stack_on,
                allow_overlap=args.allow_overlap,
                include_dirty=not args.no_dirty,
                background=args.bg,
                target_runtime=args.target,
                model=args.model,
                depth=args.depth,
                timeout_sec=args.timeout,
            )
        )
    elif args.cmd == "iterate":
        _print_json(
            svc.peer_iterate(
                ws,
                args.feedback,
                task_slug=args.task_slug,
                verify_cmds=args.verify_cmds,
                auto_fix_rounds=args.auto_fix_rounds,
                is_auto_review=args.auto_review,
                background=args.bg,
                model=args.model,
                depth=args.depth,
                timeout_sec=args.timeout,
            )
        )
    elif args.cmd == "apply":
        _print_json(
            svc.peer_apply(
                ws,
                action=args.action,
                task_slug=args.task_slug,
                force=args.force,
                cleanup=not args.keep_sandbox,
            )
        )
    elif args.cmd == "elevate":
        _print_json(
            svc.peer_elevate(
                ws,
                args.complaint,
                task_slug=args.task_slug,
                entry=args.entry,
                frontend_files=args.frontend_files,
                forbidden_files=args.forbidden_files,
                backend_notes=args.backend_notes,
                verify_cmds=args.verify_cmds,
                auto_coop=not args.no_coop,
                auto_fix_rounds=args.auto_fix_rounds,
                visual_check=not args.no_visual,
                include_dirty=not args.no_dirty,
                background=args.bg,
                target_runtime=args.target,
                model=args.model,
                depth=args.depth,
                timeout_sec=args.timeout,
            )
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
