"""Threadline v4 通用多软件 MCP stdio 服务器（12 项标准工具 · 紧凑 JSON · 向后兼容 v3）。

启动方式示例：
  python3 -B -m threadline.mcp_server --runtime antigravity
  python3 -B -m threadline.mcp_server --runtime codex
  python3 -B -m threadline.mcp_server --runtime claude_code
  python3 -B -m threadline.mcp_server --runtime deepseek
"""
from __future__ import annotations

import argparse
import json
import sys
from typing import Any

from . import VALID_DEPTHS, VALID_OUTPUT_MODES, __version__, normalize_runtime
from .config import BridgePaths
from .drivers import DriverInvocationError
from .ledger import VALID_PIN_CATEGORIES
from .service import BridgeService


PROTOCOL_VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")


def _tool_spec(
    name: str,
    description: str,
    properties: dict[str, Any],
    required: list[str],
    *,
    read_only: bool = True,
    open_world: bool = False,
) -> dict[str, Any]:
    return {
        "name": name,
        "description": description,
        "inputSchema": {
            "type": "object",
            "properties": properties,
            "required": required,
            "additionalProperties": False,
        },
        "annotations": {
            "readOnlyHint": read_only,
            "openWorldHint": open_world,
        },
    }


def build_tools(registered_runtimes: tuple[str, ...] = ("codex", "antigravity", "claude_code", "deepseek")) -> list[dict[str, Any]]:
    rt_csv = "/".join(registered_runtimes)
    ws_prop = {"type": "string", "minLength": 1, "description": "工作区路径或别名(省略取当前目录)"}
    depth_prop = {"type": "string", "enum": list(VALID_DEPTHS)}
    str_arr = {"type": "array", "items": {"type": "string", "minLength": 1}}
    str_opt = {"type": "string", "minLength": 1}
    bool_opt = {"type": "boolean"}
    tmo_180 = {"type": "integer", "minimum": 15, "maximum": 600}
    tmo_240 = {"type": "integer", "minimum": 15, "maximum": 600}
    return [
        _tool_spec(
            "bridge_status",
            f"毫秒级只读探测引擎({rt_csv})状态、别名、在途单、子仓与未读数。",
            {"workspace": ws_prop, "verbose": bool_opt, "force_refresh": bool_opt},
            [],
            read_only=True,
            open_world=False,
        ),
        _tool_spec(
            "peer_sync_context",
            "同步对端最新会话、实时AGENTS.md、置顶共识、收件箱与Git漂移(项目零写入)。",
            {
                "workspace": ws_prop,
                "from_runtime": {**str_opt, "description": f"{rt_csv}或all"},
                "extra_read_paths": str_arr,
                "max_turns": {"type": "integer", "minimum": 1, "maximum": 30},
                "mark_inbox_read": bool_opt,
                "verbose": bool_opt,
            },
            [],
            read_only=False,
            open_world=False,
        ),
        _tool_spec(
            "peer_audit",
            "呼叫对端在只读沙箱做P0/P1/P2独立审计(AST切片预内联+反幻觉核验)。",
            {
                "workspace": ws_prop,
                "task": {**str_opt, "description": "审计重点"},
                "focus_files": str_arr,
                "criteria": {"type": "string"},
                "target_runtime": str_opt,
                "model": str_opt,
                "depth": depth_prop,
                "inline_focus": bool_opt,
                "async_mode": bool_opt,
                "timeout_sec": tmo_180,
            },
            ["task"],
            read_only=True,
            open_world=True,
        ),
        _tool_spec(
            "peer_optimize",
            "呼叫对端在只读沙箱输出优化方案或prose纯自然语言改写稿。",
            {
                "workspace": ws_prop,
                "task": {**str_opt, "description": "优化目标"},
                "dissatisfaction": {"type": "string"},
                "focus_files": str_arr,
                "output_mode": {"type": "string", "enum": list(VALID_OUTPUT_MODES)},
                "target_runtime": str_opt,
                "model": str_opt,
                "depth": depth_prop,
                "inline_focus": bool_opt,
                "async_mode": bool_opt,
                "timeout_sec": tmo_180,
            },
            ["task"],
            read_only=True,
            open_world=True,
        ),
        _tool_spec(
            "peer_reply",
            "基于exchange_id(默认latest)在原只读会话做纯增量追问或复核。",
            {
                "workspace": ws_prop,
                "exchange_id": {"type": "string", "minLength": 4},
                "message": {**str_opt, "description": "追问或修改说明"},
                "focus_files": str_arr,
                "target_runtime": str_opt,
                "model": str_opt,
                "depth": depth_prop,
                "async_mode": bool_opt,
                "timeout_sec": tmo_180,
            },
            ["message"],
            read_only=True,
            open_world=True,
        ),
        _tool_spec(
            "peer_panel",
            "基于冻结快照并发召集1~6个对端独立盲审或比选，输出共识与分歧矩阵。",
            {
                "workspace": ws_prop,
                "task": str_opt,
                "mode": {"type": "string", "enum": ["audit", "optimize"]},
                "target_runtimes": {"type": "array", "minItems": 1, "maxItems": 6, "items": str_opt},
                "focus_files": str_arr,
                "criteria": {"type": "string"},
                "dissatisfaction": {"type": "string"},
                "depth": depth_prop,
                "async_mode": bool_opt,
                "timeout_sec": tmo_180,
            },
            ["task"],
            read_only=True,
            open_world=True,
        ),
        _tool_spec(
            "peer_try_in_worktree",
            "兼容v4 Git worktree隔离试改(run)、带备份合入(apply)与丢弃(discard)。",
            {
                "workspace": ws_prop,
                "action": {"type": "string", "enum": ["run", "apply", "discard"]},
                "task": {"type": "string"},
                "exchange_id": {"type": "string"},
                "include_dirty": bool_opt,
                "force": bool_opt,
                "cleanup": bool_opt,
                "target_runtime": str_opt,
                "model": str_opt,
                "depth": depth_prop,
                "async_mode": bool_opt,
                "timeout_sec": {"type": "integer", "minimum": 30, "maximum": 600},
            },
            [],
            read_only=False,
            open_world=True,
        ),
        _tool_spec(
            "peer_pin_memory",
            "跨软件共享记忆板(project/global)，支持add/upsert/batch_upsert/list/remove。",
            {
                "workspace": ws_prop,
                "action": {"type": "string", "enum": ["add", "upsert", "batch_upsert", "list", "remove"]},
                "scope": {"type": "string", "enum": ["project", "global", "all"]},
                "category": {"type": "string", "enum": list(VALID_PIN_CATEGORIES)},
                "key": {"type": "string"},
                "title": {"type": "string"},
                "content": {"type": "string"},
                "ttl_hours": {"type": "number", "minimum": 0},
                "pin_id": {"type": "string"},
                "items": {
                    "type": "array",
                    "minItems": 1,
                    "maxItems": 30,
                    "items": {
                        "type": "object",
                        "properties": {
                            "title": str_opt,
                            "content": str_opt,
                            "category": {"type": "string", "enum": list(VALID_PIN_CATEGORIES)},
                            "scope": {"type": "string", "enum": ["project", "global"]},
                            "key": {"type": "string"},
                            "workspace": {"type": "string"},
                            "ttl_hours": {"type": "number", "minimum": 0},
                        },
                        "required": ["title", "content"],
                    },
                },
            },
            [],
            read_only=False,
            open_world=False,
        ),
        _tool_spec(
            "peer_send_message",
            "向指定引擎或*(全体)投递project/global跨端交接便签。",
            {
                "workspace": ws_prop,
                "body": str_opt,
                "to_runtime": str_opt,
                "subject": {"type": "string"},
                "related_exchange_id": {"type": "string"},
                "scope": {"type": "string", "enum": ["project", "global"]},
            },
            ["body"],
            read_only=False,
            open_world=False,
        ),
        _tool_spec(
            "peer_link_workspaces",
            "绑定平行目录组(link/unlink/list)或管理项目短别名(alias/unalias/aliases)。",
            {
                "workspace": ws_prop,
                "action": {"type": "string", "enum": ["link", "unlink", "list", "alias", "unalias", "aliases"]},
                "linked_paths": str_arr,
                "alias": {"type": "string"},
                "note": {"type": "string"},
            },
            [],
            read_only=False,
            open_world=False,
        ),
        _tool_spec(
            "peer_search_history",
            "并发检索同项目组全部引擎会话、置顶共识与账本历史。",
            {
                "workspace": ws_prop,
                "query": str_opt,
                "runtime": str_opt,
                "limit": {"type": "integer", "minimum": 1, "maximum": 20},
            },
            ["query"],
            read_only=True,
            open_world=False,
        ),
        _tool_spec(
            "peer_jobs",
            "只读查询独立后台任务状态、阶段心跳与结果(list/get)。",
            {
                "workspace": ws_prop,
                "action": {"type": "string", "enum": ["list", "get"]},
                "job_id": {"type": "string"},
                "wait_sec": {"type": "integer", "minimum": 0, "maximum": 30},
                "limit": {"type": "integer", "minimum": 1, "maximum": 30},
            },
            [],
            read_only=True,
            open_world=False,
        ),
        _tool_spec(
            "peer_delegate",
            "按《5+3契约》在仓外隔离沙箱(Git水合/非Git APFS)派单施工(工程默认codex,prose默认antigravity)，Seatbelt独立跑verify_cmds并自动打回修补(主目录零写入)。",
            {
                "workspace": ws_prop,
                "goal": {**str_opt, "description": "施工目标与方案"},
                "task_slug": str_opt,
                "non_goals": {**str_arr, "description": "禁改项"},
                "touch_files": {**str_arr, "description": "可改文件范围"},
                "must_reuse": {**str_arr, "description": "必复用函数(file.py:sym)"},
                "forbidden_files": str_arr,
                "verbatim_locks": {**str_arr, "description": "原样锁死文案/字面量"},
                "verify_cmds": {**str_arr, "description": "沙箱独立验收命令"},
                "required_cases": {**str_arr, "description": "必测新场景"},
                "focus_files": str_arr,
                "output_mode": {"type": "string", "enum": list(VALID_OUTPUT_MODES)},
                "auto_fix_rounds": {"type": "integer", "minimum": 0, "maximum": 2},
                "stack_on": {"type": "string"},
                "allow_overlap": bool_opt,
                "include_dirty": bool_opt,
                "background": bool_opt,
                "target_runtime": str_opt,
                "model": str_opt,
                "depth": depth_prop,
                "timeout_sec": tmo_240,
            },
            ["goal"],
            read_only=False,
            open_world=True,
        ),
        _tool_spec(
            "peer_iterate",
            "对在途隔离单(task_slug)在同一隔离沙箱原会话继续可写返工/微调并重跑硬门禁(主目录零写入)。",
            {
                "workspace": ws_prop,
                "task_slug": str_opt,
                "feedback": {**str_opt, "description": "返工或微调要求"},
                "verify_cmds": str_arr,
                "verbatim_locks": str_arr,
                "auto_fix_rounds": {"type": "integer", "minimum": 0, "maximum": 2},
                "is_auto_review": bool_opt,
                "background": bool_opt,
                "model": str_opt,
                "depth": depth_prop,
                "timeout_sec": tmo_240,
            },
            ["feedback"],
            read_only=False,
            open_world=True,
        ),
        _tool_spec(
            "peer_apply",
            "隔离单收口与清理：list(查在途/可撤回)、apply(预追平合体测试+0600备份合入并当场删沙箱/截图)、discard(丢弃)、undo(无损撤回并消费备份)、gc(清缓存)。",
            {
                "workspace": ws_prop,
                "action": {"type": "string", "enum": ["list", "apply", "discard", "undo", "gc"]},
                "task_slug": str_opt,
                "force": bool_opt,
                "cleanup": bool_opt,
                "verify_timeout_sec": {"type": "integer", "minimum": 15, "maximum": 300},
            },
            [],
            read_only=False,
            open_world=False,
        ),
        _tool_spec(
            "peer_elevate",
            "原地召唤主创引擎(默认antigravity)接管重塑粗糙网页/交互/文案：无头Chrome拍双视口真图体检->按UI/UX标尺重构->按需同沙箱唤醒codex补后端字段->零报错零溢出复验(主目录零写入)。",
            {
                "workspace": ws_prop,
                "complaint": {**str_opt, "description": "用户任务与对界面/交互/文案的不满(勿写死板样式指令)"},
                "task_slug": str_opt,
                "entry": {"type": "string", "description": "预览入口(index.html或含{port}命令,省略自动探测)"},
                "frontend_files": str_arr,
                "forbidden_files": str_arr,
                "backend_notes": {"type": "string"},
                "verify_cmds": str_arr,
                "auto_coop": bool_opt,
                "auto_fix_rounds": {"type": "integer", "minimum": 0, "maximum": 2},
                "visual_check": bool_opt,
                "include_dirty": bool_opt,
                "background": bool_opt,
                "target_runtime": str_opt,
                "model": str_opt,
                "depth": depth_prop,
                "timeout_sec": tmo_240,
            },
            ["complaint"],
            read_only=False,
            open_world=True,
        ),
    ]


# 默认静态工具表（供外部静态内省；运行期 McpSession 会按 service.registered_runtimes() 动态刷新描述）
TOOLS: list[dict[str, Any]] = build_tools()
TOOLS_BY_NAME: dict[str, dict[str, Any]] = {spec["name"]: spec for spec in TOOLS}


def _validate_tool_args(spec: dict[str, Any], args: dict[str, Any]) -> None:
    """严格执行 inputSchema 的必填、额外字段、类型、枚举、布尔、字符串长度、数值与整数上下界校验。"""
    schema = spec["inputSchema"]
    props = schema["properties"]
    required = schema.get("required") or []

    for req_key in required:
        if req_key not in args:
            raise ValueError(f"缺少必填参数：{req_key}")

    if schema.get("additionalProperties") is False:
        unknown = [k for k in args if k not in props]
        if unknown:
            raise ValueError(f"包含未声明的额外参数：{', '.join(sorted(unknown))}")

    for key, val in args.items():
        rule = props[key]
        expected = rule.get("type")
        if expected == "string":
            if not isinstance(val, str):
                raise ValueError(f"参数 {key} 必须为字符串")
            if "minLength" in rule and len(val) < rule["minLength"]:
                raise ValueError(f"参数 {key} 不能为空")
            if "enum" in rule and val not in rule["enum"]:
                raise ValueError(f"参数 {key} 必须为 {rule['enum']} 之一")
        elif expected == "boolean":
            if type(val) is not bool:
                raise ValueError(f"参数 {key} 必须为布尔值")
        elif expected == "integer":
            if type(val) is not int:
                raise ValueError(f"参数 {key} 必须为整数")
            if "minimum" in rule and val < rule["minimum"]:
                raise ValueError(f"参数 {key} 不能小于 {rule['minimum']}")
            if "maximum" in rule and val > rule["maximum"]:
                raise ValueError(f"参数 {key} 不能大于 {rule['maximum']}")
        elif expected == "number":
            if type(val) not in (int, float):
                raise ValueError(f"参数 {key} 必须为数字")
            if "minimum" in rule and val < rule["minimum"]:
                raise ValueError(f"参数 {key} 不能小于 {rule['minimum']}")
        elif expected == "array":
            if not isinstance(val, list):
                raise ValueError(f"参数 {key} 必须为数组")
            if "minItems" in rule and len(val) < rule["minItems"]:
                raise ValueError(f"参数 {key} 至少需要 {rule['minItems']} 项")
            if "maxItems" in rule and len(val) > rule["maxItems"]:
                raise ValueError(f"参数 {key} 最多允许 {rule['maxItems']} 项")
            item_rule = rule.get("items") or {}
            for idx, elem in enumerate(val):
                if item_rule.get("type") == "string":
                    if not isinstance(elem, str) or ("minLength" in item_rule and len(elem) < item_rule["minLength"]):
                        raise ValueError(f"参数 {key}[{idx}] 必须为非空字符串")
                elif item_rule.get("type") == "object":
                    if not isinstance(elem, dict):
                        raise ValueError(f"参数 {key}[{idx}] 必须为对象")


_MAX_TOOL_BYTES = 32768


def _tool_text(payload: dict[str, Any]) -> str:
    """超限时按字段裁剪，保留完整 JSON、状态和可追溯 ID，不切断证据围栏。"""
    def encode(value: Any) -> str:
        return json.dumps(value, ensure_ascii=False, separators=(",", ":"))

    raw = encode(payload)
    if len(raw.encode("utf-8")) <= _MAX_TOOL_BYTES:
        return raw
    compact: dict[str, Any] = {"truncated": True}
    priority = ("error", "message", "status", "exchange_id", "job_id", "task_slug", "action",
                "applied", "undone", "discarded", "sandbox_cleaned", "gate_report", "inbox_pulse")
    for key in dict.fromkeys((*priority, *payload)):
        if key not in payload or key == "truncated":
            continue
        value = payload[key]
        if key == "gate_report" and isinstance(value, dict):
            value = {k: value[k] for k in ("passed", "circuit_breaker", "auto_bounces_used", "visual_passed") if k in value}
        if isinstance(value, str) and len(value) > 2000 and "<peer_context_evidence>" not in value:
            value = value[:2000] + "…"
        if len(encode(value).encode("utf-8")) <= 8192:
            compact[key] = value
            if len(encode(compact).encode("utf-8")) > _MAX_TOOL_BYTES:
                del compact[key]
    return encode(compact)


def _rpc_error(identifier: Any, code: int, message: str) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": identifier, "error": {"code": code, "message": message}}


class McpSession:
    """无状态外层的标准 MCP JSON-RPC 2.0 会话处理器（紧凑 JSON 序列化，节省宿主 Token）。"""

    def __init__(self, service: BridgeService):
        self.service = service
        self.version: str | None = None
        self.ready = False
        self._tools = build_tools(self.service.registered_runtimes())
        self._tools_by_name = {spec["name"]: spec for spec in self._tools}

    def _call_tool(self, params: dict[str, Any]) -> dict[str, Any]:
        name = params.get("name")
        args = params.get("arguments")
        if args is None:
            args = {}
        if not isinstance(name, str) or not isinstance(args, dict):
            return {
                "isError": True,
                "content": [{"type": "text", "text": json.dumps({"error": "invalid_tool_params"}, ensure_ascii=False)}],
            }
        spec = self._tools_by_name.get(name)
        if spec is None:
            return {
                "isError": True,
                "content": [{"type": "text", "text": _tool_text({"error": f"unknown_tool: {name}"})}],
            }
        try:
            _validate_tool_args(spec, args)
            ws_arg = args.get("workspace")
            if name == "bridge_status":
                payload = self.service.bridge_status(
                    ws_arg,
                    verbose=args.get("verbose", False),
                    force_refresh=args.get("force_refresh", False),
                )
            elif name == "peer_sync_context":
                payload = self.service.peer_sync_context(
                    ws_arg,
                    from_runtime=args.get("from_runtime"),
                    extra_read_paths=args.get("extra_read_paths"),
                    max_turns=args.get("max_turns", 6),
                    mark_inbox_read=args.get("mark_inbox_read", True),
                    verbose=args.get("verbose", False),
                )
            elif name == "peer_audit":
                payload = self.service.peer_audit(
                    ws_arg,
                    args["task"],
                    focus_files=args.get("focus_files"),
                    criteria=args.get("criteria") or "",
                    target_runtime=args.get("target_runtime"),
                    model=args.get("model"),
                    depth=args.get("depth") or "standard",
                    inline_focus=args.get("inline_focus", True),
                    async_mode=args.get("async_mode", False),
                    timeout_sec=args.get("timeout_sec", 180),
                )
            elif name == "peer_optimize":
                payload = self.service.peer_optimize(
                    ws_arg,
                    args["task"],
                    dissatisfaction=args.get("dissatisfaction") or "",
                    focus_files=args.get("focus_files"),
                    output_mode=args.get("output_mode") or "code",
                    target_runtime=args.get("target_runtime"),
                    model=args.get("model"),
                    depth=args.get("depth") or "standard",
                    inline_focus=args.get("inline_focus", True),
                    async_mode=args.get("async_mode", False),
                    timeout_sec=args.get("timeout_sec", 180),
                )
            elif name == "peer_reply":
                payload = self.service.peer_reply(
                    ws_arg,
                    args.get("exchange_id") or "latest",
                    args["message"],
                    focus_files=args.get("focus_files"),
                    target_runtime=args.get("target_runtime"),
                    model=args.get("model"),
                    depth=args.get("depth") or "standard",
                    async_mode=args.get("async_mode", False),
                    timeout_sec=args.get("timeout_sec", 180),
                )
            elif name == "peer_panel":
                payload = self.service.peer_panel(
                    ws_arg,
                    args["task"],
                    mode=args.get("mode") or "audit",
                    target_runtimes=args.get("target_runtimes"),
                    focus_files=args.get("focus_files"),
                    criteria=args.get("criteria") or "",
                    dissatisfaction=args.get("dissatisfaction") or "",
                    depth=args.get("depth") or "standard",
                    async_mode=args.get("async_mode", False),
                    timeout_sec=args.get("timeout_sec", 180),
                )
            elif name == "peer_try_in_worktree":
                payload = self.service.peer_try_in_worktree(
                    ws_arg,
                    args.get("task") or "",
                    action=args.get("action") or "run",
                    exchange_id=args.get("exchange_id") or "",
                    include_dirty=args.get("include_dirty", True),
                    force=args.get("force", False),
                    cleanup=args.get("cleanup", True),
                    target_runtime=args.get("target_runtime"),
                    model=args.get("model"),
                    depth=args.get("depth") or "standard",
                    async_mode=args.get("async_mode", False),
                    timeout_sec=args.get("timeout_sec", 240),
                )
            elif name == "peer_pin_memory":
                payload = self.service.peer_pin_memory(
                    ws_arg,
                    action=args.get("action") or "list",
                    title=args.get("title") or "",
                    content=args.get("content") or "",
                    category=args.get("category") or "decision",
                    scope=args.get("scope"),
                    key=args.get("key") or "",
                    ttl_hours=float(args.get("ttl_hours") or 0.0),
                    pin_id=args.get("pin_id") or "",
                    items=args.get("items"),
                )
            elif name == "peer_send_message":
                payload = self.service.peer_send_message(
                    ws_arg,
                    args["body"],
                    to_runtime=args.get("to_runtime") or "*",
                    subject=args.get("subject") or "",
                    related_exchange_id=args.get("related_exchange_id") or "",
                    scope=args.get("scope") or "project",
                )
            elif name == "peer_link_workspaces":
                payload = self.service.peer_link_workspaces(
                    ws_arg,
                    action=args.get("action") or "list",
                    linked_paths=args.get("linked_paths"),
                    alias=args.get("alias") or "",
                    note=args.get("note") or "",
                )
            elif name == "peer_search_history":
                payload = self.service.peer_search_history(
                    ws_arg,
                    args["query"],
                    runtime=args.get("runtime") or "all",
                    limit=args.get("limit", 8),
                )
            elif name == "peer_jobs":
                payload = self.service.peer_jobs(
                    ws_arg,
                    action=args.get("action") or "list",
                    job_id=args.get("job_id") or "",
                    wait_sec=args.get("wait_sec", 0),
                    limit=args.get("limit", 10),
                )
            elif name == "peer_delegate":
                payload = self.service.peer_delegate(
                    ws_arg,
                    args["goal"],
                    task_slug=args.get("task_slug") or "",
                    non_goals=args.get("non_goals"),
                    touch_files=args.get("touch_files"),
                    must_reuse=args.get("must_reuse"),
                    forbidden_files=args.get("forbidden_files"),
                    verbatim_locks=args.get("verbatim_locks"),
                    verify_cmds=args.get("verify_cmds"),
                    required_cases=args.get("required_cases"),
                    focus_files=args.get("focus_files"),
                    output_mode=args.get("output_mode") or "code",
                    auto_fix_rounds=args.get("auto_fix_rounds", 2),
                    stack_on=args.get("stack_on") or "",
                    allow_overlap=args.get("allow_overlap", False),
                    include_dirty=args.get("include_dirty", True),
                    background=args.get("background", False),
                    target_runtime=args.get("target_runtime"),
                    model=args.get("model"),
                    depth=args.get("depth") or "standard",
                    timeout_sec=args.get("timeout_sec", 240),
                )
            elif name == "peer_iterate":
                payload = self.service.peer_iterate(
                    ws_arg,
                    args["feedback"],
                    task_slug=args.get("task_slug") or "latest",
                    verify_cmds=args.get("verify_cmds"),
                    verbatim_locks=args.get("verbatim_locks"),
                    auto_fix_rounds=args.get("auto_fix_rounds", 1),
                    is_auto_review=args.get("is_auto_review", False),
                    background=args.get("background", False),
                    model=args.get("model"),
                    depth=args.get("depth") or "standard",
                    timeout_sec=args.get("timeout_sec", 240),
                )
            elif name == "peer_apply":
                payload = self.service.peer_apply(
                    ws_arg,
                    action=args.get("action") or "list",
                    task_slug=args.get("task_slug") or "latest",
                    force=args.get("force", False),
                    cleanup=args.get("cleanup", True),
                    verify_timeout_sec=args.get("verify_timeout_sec", 120),
                )
            elif name == "peer_elevate":
                payload = self.service.peer_elevate(
                    ws_arg,
                    args["complaint"],
                    task_slug=args.get("task_slug") or "",
                    entry=args.get("entry") or "",
                    frontend_files=args.get("frontend_files"),
                    forbidden_files=args.get("forbidden_files"),
                    backend_notes=args.get("backend_notes") or "",
                    verify_cmds=args.get("verify_cmds"),
                    auto_coop=args.get("auto_coop", True),
                    auto_fix_rounds=args.get("auto_fix_rounds", 2),
                    visual_check=args.get("visual_check", True),
                    include_dirty=args.get("include_dirty", True),
                    background=args.get("background", False),
                    target_runtime=args.get("target_runtime"),
                    model=args.get("model"),
                    depth=args.get("depth") or "standard",
                    timeout_sec=args.get("timeout_sec", 240),
                )
            else:
                raise ValueError(f"unknown_tool: {name}")
            return {
                "isError": False,
                "content": [{"type": "text", "text": _tool_text(payload)}],
            }
        except DriverInvocationError as exc:
            return {
                "isError": True,
                "content": [{"type": "text", "text": _tool_text({"error": exc.code, "message": str(exc), "detail": exc.detail})}],
            }
        except (KeyError, ValueError, TypeError, RuntimeError, OSError) as exc:
            return {
                "isError": True,
                "content": [{"type": "text", "text": _tool_text({"error": type(exc).__name__, "message": str(exc)})}],
            }

    def dispatch(self, request: Any) -> dict[str, Any] | None:
        if not isinstance(request, dict) or request.get("jsonrpc") != "2.0":
            return _rpc_error(None, -32600, "Invalid Request")
        identifier = request.get("id")
        method = request.get("method")
        if not isinstance(method, str) or ("id" in request and type(identifier) not in (int, str)):
            return _rpc_error(None, -32600, "Invalid Request")

        if "id" not in request:
            if method == "notifications/initialized" and self.version is not None:
                self.ready = True
            return None

        params = request.get("params")
        if params is None:
            params = {}
        if not isinstance(params, dict):
            return _rpc_error(identifier, -32602, "Invalid params")

        if method == "ping":
            return {"jsonrpc": "2.0", "id": identifier, "result": {}}
        if method == "initialize":
            version = params.get("protocolVersion")
            if not isinstance(version, str):
                return _rpc_error(identifier, -32602, "Missing protocolVersion")
            self.version = version if version in PROTOCOL_VERSIONS else PROTOCOL_VERSIONS[0]
            return {
                "jsonrpc": "2.0",
                "id": identifier,
                "result": {
                    "protocolVersion": self.version,
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": "threadline", "version": __version__},
                },
            }
        if not self.ready:
            return _rpc_error(identifier, -32002, "Server not initialized")
        if method == "tools/list":
            return {"jsonrpc": "2.0", "id": identifier, "result": {"tools": self._tools}}
        if method == "tools/call":
            return {"jsonrpc": "2.0", "id": identifier, "result": self._call_tool(params)}
        return _rpc_error(identifier, -32601, f"Method not found: {method}")

    def receive(self, request: Any) -> Any:
        if not isinstance(request, list):
            return self.dispatch(request)
        if not request:
            return _rpc_error(None, -32600, "Invalid Request")
        replies = [r for item in request if (r := self.dispatch(item)) is not None]
        return replies or None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Threadline v4 多软件通用直连 MCP Server (stdio)")
    parser.add_argument(
        "--runtime",
        required=True,
        help="当前挂载宿主标识（如 codex / antigravity / claude_code / deepseek 或自定义引擎 ID）",
    )
    parser.add_argument("--state-dir", default=None, help="可选，指定共享账本目录")
    args = parser.parse_args(argv)

    paths = BridgePaths.detect(ledger_dir=args.state_dir)
    service = BridgeService(host_runtime=normalize_runtime(args.runtime), paths=paths)
    session = McpSession(service)

    for raw_line in sys.stdin.buffer:
        if not raw_line.strip():
            continue
        try:
            req = json.loads(raw_line.decode("utf-8"))
        except (UnicodeError, ValueError):
            resp = _rpc_error(None, -32700, "Parse error")
        else:
            resp = session.receive(req)
        if resp is not None:
            sys.stdout.buffer.write(json.dumps(resp, ensure_ascii=False, separators=(",", ":")).encode("utf-8") + b"\n")
            sys.stdout.buffer.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
