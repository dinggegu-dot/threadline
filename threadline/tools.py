"""对外工具契约。CLI 与 MCP 均只能调用这里公开的方法和参数。"""
from __future__ import annotations

import math
from typing import Any

from . import VALID_DEPTHS, VALID_OUTPUT_MODES
from .ledger import VALID_PIN_CATEGORIES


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
    include_dirty = {"type": "boolean", "default": True, "description":
                     "Git 项目默认带入未提交改动。false 从已提交版本读取代码、规则和仓内附件。"}
    timeout = {"type": "integer", "minimum": 15, "maximum": 600}
    return [
        _tool_spec(
            "bridge_status",
            f"只读探测引擎({rt_csv})状态、别名、在途单、子仓与未读数。",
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
                "timeout_sec": timeout,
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
                "timeout_sec": timeout,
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
                "timeout_sec": timeout,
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
                "timeout_sec": timeout,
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
                "include_dirty": include_dirty,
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
                        "additionalProperties": False,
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
            "按字面检索项目组账本、有效置顶和各端近期会话。% 与 _ 是普通字符，runtime 仅筛选会话。",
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
            "将代码或文稿交给另一端，在仓外副本修改并运行 verify_cmds。主目录不变，完成后用 peer_apply 预览。",
            {
                "workspace": ws_prop,
                "goal": {**str_opt, "description": "目标与方案"},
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
                "include_dirty": include_dirty,
                "background": bool_opt,
                "target_runtime": str_opt,
                "model": str_opt,
                "depth": depth_prop,
                "timeout_sec": timeout,
            },
            ["goal"],
            read_only=False,
            open_world=True,
        ),
        _tool_spec(
            "peer_iterate",
            "在同一隔离区继续修改指定工单，重跑验收。",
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
                "timeout_sec": timeout,
            },
            ["feedback"],
            read_only=False,
            open_world=True,
        ),
        _tool_spec(
            "peer_apply",
            "管理工单。list 查看归属和状态，preview 只读核对差异与冲突。用户确认后用同一工单 ID 和 review_token 执行 apply。"
            "discard 丢弃，隔离副本已丢失时只关闭记录。undo 撤回，多张可撤回时请指定 ID。gc 清缓存。",
            {
                "workspace": ws_prop,
                "action": {"type": "string", "enum": ["list", "preview", "apply", "discard", "undo", "gc"]},
                "task_slug": str_opt,
                "force": bool_opt,
                "cleanup": bool_opt,
                "offset": {"type": "integer", "minimum": 0, "description": "list 翻页用 next_offset"},
                "review_token": {"type": "string", "minLength": 64, "maxLength": 64},
                "verify_timeout_sec": {"type": "integer", "minimum": 15, "maximum": 300},
            },
            [],
            read_only=False,
            open_world=False,
        ),
        _tool_spec(
            "peer_elevate",
            "在隔离区改进界面、交互或文案。可用 Chrome 采集双视口截图并复验，按需与后端协作。",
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
                "include_dirty": include_dirty,
                "background": bool_opt,
                "target_runtime": str_opt,
                "model": str_opt,
                "depth": depth_prop,
                "timeout_sec": timeout,
            },
            ["complaint"],
            read_only=False,
            open_world=True,
        ),
    ]


# 默认静态工具表（供外部静态内省；运行期 McpSession 会按 service.registered_runtimes() 动态刷新描述）
TOOLS: list[dict[str, Any]] = build_tools()
TOOLS_BY_NAME: dict[str, dict[str, Any]] = {spec["name"]: spec for spec in TOOLS}


def _validate(rule: dict[str, Any], value: Any, path: str) -> None:
    kind = rule["type"]
    if kind == "object":
        if not isinstance(value, dict):
            raise ValueError(f"{path} 必须为对象")
        fields = rule["properties"]
        for name in rule.get("required", ()):
            if name not in value:
                raise ValueError(f"缺少必填参数 {path}.{name}")
        for name, item in value.items():
            if name not in fields:
                raise ValueError(f"未声明的参数 {path}.{name}")
            _validate(fields[name], item, f"{path}.{name}")
    elif kind == "array":
        if not isinstance(value, list):
            raise ValueError(f"{path} 必须为数组")
        if len(value) < rule.get("minItems", 0) or len(value) > rule.get("maxItems", math.inf):
            raise ValueError(f"{path} 数组长度超出允许范围")
        for i, item in enumerate(value):
            _validate(rule["items"], item, f"{path}[{i}]")
    elif kind == "string":
        if not isinstance(value, str):
            raise ValueError(f"{path} 必须为字符串")
        if len(value) < rule.get("minLength", 0) or len(value) > rule.get("maxLength", math.inf):
            raise ValueError(f"{path} 字符串长度超出允许范围")
        if "enum" in rule and value not in rule["enum"]:
            raise ValueError(f"{path} 必须为 {rule['enum']} 之一")
    elif kind == "boolean":
        if type(value) is not bool:
            raise ValueError(f"{path} 必须为布尔值")
    elif kind in ("number", "integer"):
        if type(value) is not int and not (kind == "number" and type(value) is float and math.isfinite(value)):
            raise ValueError(f"{path} 必须为{'整数' if kind == 'integer' else '有限数字'}")
        if value < rule.get("minimum", -math.inf) or value > rule.get("maximum", math.inf):
            raise ValueError(f"{path} 数值超出允许范围")
    else:
        raise ValueError(f"不支持的参数类型 {kind}")


def _validate_tool_args(spec: dict[str, Any], args: dict[str, Any]) -> None:
    _validate(spec["inputSchema"], args, spec["name"])


def invoke_tool(service: Any, name: str, args: dict[str, Any]) -> dict[str, Any]:
    # 先取白名单，再用规范名分发。内部参数（如 _resources、_progress_cb）不可传入。
    spec = TOOLS_BY_NAME.get(name)
    if spec is None:
        raise ValueError(f"unknown_tool: {name}")
    _validate_tool_args(spec, args)
    return getattr(service, spec["name"])(**args)


def operation_failed(payload: dict[str, Any]) -> bool:
    """成功查询到阻塞原因属于有效预览。已要求写入但未生效应向脚本报告失败。"""
    if payload.get("action") == "preview":
        return False
    return (payload.get("applied") is False or payload.get("undone") is False
            or payload.get("discarded") is False or payload.get("status") in ("failed", "needs_revision"))
