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

from . import VALID_DEPTHS, __version__, normalize_runtime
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
    rt_csv = ", ".join(registered_runtimes)
    ws_prop = {
        "type": "string",
        "minLength": 1,
        "description": "可选，项目工作区绝对路径或已注册短别名（如 afr / threadline）；省略时默认使用当前目录",
    }
    depth_prop = {
        "type": "string",
        "enum": list(VALID_DEPTHS),
        "description": "可选，推理档位：fast（快速单轮直出，低延迟）/ standard（默认均衡）/ deep（顶配深度盲审）",
    }
    return [
        _tool_spec(
            "bridge_status",
            f"纯本地只读（毫秒级缓存）：探测本机全部已注册 AI 编程软件（{rt_csv}）的可用状态与模型、项目短别名、关联目录组、置顶数、未读信箱、后台任务数与各端最新会话时间线。",
            {
                "workspace": ws_prop,
                "verbose": {"type": "boolean", "description": "可选，为 true 时展开全部模型列表，默认 false 紧凑输出"},
                "force_refresh": {"type": "boolean", "description": "可选，为 true 时绕过探测缓存强制刷新模型与登录态"},
            },
            [],
            read_only=True,
            open_world=False,
        ),
        _tool_spec(
            "peer_sync_context",
            "纯本地极速上下文同步（零拷贝 WAL、项目文件严格只读；mark_inbox_read=true 默认更新本机 0600 账本已读状态）：拉取单端或全网（from_runtime='all'）最新会话、项目+全局置顶共识板、未读交接信箱与单进程 Git 漂移校准。",
            {
                "workspace": ws_prop,
                "from_runtime": {
                    "type": "string",
                    "minLength": 1,
                    "description": f"可选，指定拉取来源（{rt_csv} 或 'all' 拉取全网对端），默认智能选择最近活跃对端",
                },
                "extra_read_paths": {
                    "type": "array",
                    "items": {"type": "string", "minLength": 1},
                    "description": "可选，附加核对的关联文件或目录绝对路径",
                },
                "max_turns": {"type": "integer", "minimum": 1, "maximum": 30, "description": "提取最近轮数，默认 6"},
                "mark_inbox_read": {"type": "boolean", "description": "是否将当前端收件箱未读消息标为已读，默认 true"},
                "verbose": {"type": "boolean", "description": "可选，为 true 时展开完整长文与全字段，默认 false 省 Token 紧凑输出"},
            },
            [],
            read_only=False,
            open_world=False,
        ),
        _tool_spec(
            "peer_audit",
            f"在当前窗口内一键呼叫任意对端 AI（{rt_csv}）对当前成果做独立 P0/P1/P2 审计（严格只读；支持 depth=fast/standard/deep 三档路由、小文件 SHA-256 切片预内联单轮直出、反幻觉证据核验与 async_mode 异步后台派单）。",
            {
                "workspace": ws_prop,
                "task": {"type": "string", "minLength": 1, "description": "本次希望对方审计的目标与重点"},
                "focus_files": {
                    "type": "array",
                    "items": {"type": "string", "minLength": 1},
                    "description": "可选，重点核查的文件、目录或截图绝对路径（小文本文件自动预内联；deepseek/自定义引擎不支持截图）",
                },
                "criteria": {"type": "string", "description": "可选，补充验收标准或硬性约束"},
                "target_runtime": {
                    "type": "string",
                    "minLength": 1,
                    "description": f"可选，指定目标软件（{rt_csv}；支持别名 agy / claude / dsh），默认智能路由对端",
                },
                "model": {"type": "string", "minLength": 1, "description": "可选，指定对端模型 slug（deepseek 不支持单次覆盖）"},
                "depth": depth_prop,
                "inline_focus": {"type": "boolean", "description": "是否自动预内联聚焦/脏文件切片（默认 true，大幅提速）"},
                "async_mode": {"type": "boolean", "description": "是否后台异步运行并立即返回 job_id（默认 false）"},
                "timeout_sec": {"type": "integer", "minimum": 15, "maximum": 600, "description": "超时秒数，默认 180"},
            },
            ["task"],
            read_only=True,
            open_world=True,
        ),
        _tool_spec(
            "peer_optimize",
            f"当对当前设计、文案或代码不满意时，一键呼叫任意对端 AI（{rt_csv}）在只读沙箱内独立诊断并回传 1–3 套可落地优化方案（支持 depth 三档路由、智能切片预内联与 async_mode 后台派单）。",
            {
                "workspace": ws_prop,
                "task": {"type": "string", "minLength": 1, "description": "需要优化的对象与期望目标"},
                "dissatisfaction": {"type": "string", "description": "当前具体觉得别扭或不满意的地方"},
                "focus_files": {
                    "type": "array",
                    "items": {"type": "string", "minLength": 1},
                    "description": "可选，相关源码、文档或渲染截图绝对路径",
                },
                "target_runtime": {
                    "type": "string",
                    "minLength": 1,
                    "description": f"可选，指定目标软件（{rt_csv}；支持别名 agy / claude / dsh），默认智能路由对端",
                },
                "model": {"type": "string", "minLength": 1, "description": "可选，指定对端模型 slug"},
                "depth": depth_prop,
                "inline_focus": {"type": "boolean", "description": "是否自动预内联目标文件切片（默认 true）"},
                "async_mode": {"type": "boolean", "description": "是否后台异步运行并立即返回 job_id（默认 false）"},
                "timeout_sec": {"type": "integer", "minimum": 15, "maximum": 600, "description": "超时秒数，默认 180"},
            },
            ["task"],
            read_only=True,
            open_world=True,
        ),
        _tool_spec(
            "peer_reply",
            "基于同项目组上一轮 exchange_id（支持传 'latest' 免记随机码）与对端 AI 多轮连续追问或改后复核（原生 resume 命中时走纯增量 Delta Diff 模式保住 Prompt Cache；严格校验工作区归属与只读安全）。",
            {
                "workspace": ws_prop,
                "exchange_id": {"type": "string", "minLength": 4, "description": "同项目组上一轮账本 ID（ex-xxxx）或 'latest'（默认 'latest'）"},
                "message": {"type": "string", "minLength": 1, "description": "本轮追问、约束说明或请求复核的修改说明"},
                "focus_files": {
                    "type": "array",
                    "items": {"type": "string", "minLength": 1},
                    "description": "可选，本轮新增或修改后需重点复核的文件/截图路径",
                },
                "target_runtime": {
                    "type": "string",
                    "minLength": 1,
                    "description": "可选，默认自动路由给该 exchange_id 对应的另一方软件",
                },
                "model": {"type": "string", "minLength": 1, "description": "可选，指定对端模型 slug"},
                "depth": depth_prop,
                "async_mode": {"type": "boolean", "description": "是否后台异步运行并立即返回 job_id（默认 false）"},
                "timeout_sec": {"type": "integer", "minimum": 15, "maximum": 600, "description": "超时秒数，默认 180"},
            },
            ["message"],
            read_only=True,
            open_world=True,
        ),
        _tool_spec(
            "peer_panel",
            "多软件并发盲审/方案会诊：基于启动前冻结的同一份预内联上下文快照并发召集 1~6 个非宿主对端独立盲审，隔离单端故障并输出确定性共识与分歧矩阵（支持 depth 分档与 async_mode 后台派单）。",
            {
                "workspace": ws_prop,
                "task": {"type": "string", "minLength": 1, "description": "会诊审计或优化任务描述"},
                "mode": {"type": "string", "enum": ["audit", "optimize"], "description": "会诊模式：audit（盲审）或 optimize（方案比选），默认 audit"},
                "target_runtimes": {
                    "type": "array",
                    "minItems": 1,
                    "maxItems": 6,
                    "items": {"type": "string", "minLength": 1},
                    "description": "可选，显式指定 1~6 个参会对端软件（不含当前宿主自身），默认召集全部 available=true 对端",
                },
                "focus_files": {
                    "type": "array",
                    "items": {"type": "string", "minLength": 1},
                    "description": "可选，重点文件、目录或截图绝对路径",
                },
                "criteria": {"type": "string", "description": "可选，audit 模式下的补充验收标准"},
                "dissatisfaction": {"type": "string", "description": "可选，optimize 模式下当前不满意的具体点"},
                "depth": depth_prop,
                "async_mode": {"type": "boolean", "description": "是否后台异步运行并立即返回 job_id（默认 false）"},
                "timeout_sec": {"type": "integer", "minimum": 15, "maximum": 600, "description": "单引擎超时秒数，默认 180"},
            },
            ["task"],
            read_only=True,
            open_world=True,
        ),
        _tool_spec(
            "peer_try_in_worktree",
            f"Dirty-Aware 隔离 Git 工作树试改与安全合入闭环：action='run'（默认）创建独立 detach worktree（include_dirty=true 默认携带当前未提交改动）让对端（{rt_csv}）试改并返回 SHA-256 指纹与 Diff；action='apply' 经漂移校验与 0600 回退补丁备份后一键安全合入主目录；action='discard' 丢弃清理。",
            {
                "workspace": ws_prop,
                "action": {"type": "string", "enum": ["run", "apply", "discard"], "description": "操作类型：run（隔离试改，默认）/ apply（带备份安全合入）/ discard（丢弃清理）"},
                "task": {"type": "string", "description": "action='run' 时希望对方在隔离工作树中实现或重构的任务"},
                "exchange_id": {"type": "string", "description": "action='apply' 或 'discard' 时的试改账本 ID（支持 'latest'）"},
                "include_dirty": {"type": "boolean", "description": "action='run' 时是否将主目录未提交脏改动镜像进隔离 worktree，默认 true"},
                "force": {"type": "boolean", "description": "action='apply' 时若主目录发生过新改动是否强制合入，默认 false"},
                "cleanup": {"type": "boolean", "description": "action='apply' 成功后是否自动移除隔离 worktree，默认 true"},
                "target_runtime": {
                    "type": "string",
                    "minLength": 1,
                    "description": f"可选，指定执行试改的软件（{rt_csv}），默认智能选择对端",
                },
                "model": {"type": "string", "minLength": 1, "description": "可选，指定对端模型 slug"},
                "depth": depth_prop,
                "async_mode": {"type": "boolean", "description": "action='run' 时是否后台异步试改，默认 false"},
                "timeout_sec": {"type": "integer", "minimum": 30, "maximum": 600, "description": "超时秒数，默认 240"},
            },
            [],
            read_only=False,
            open_world=True,
        ),
        _tool_spec(
            "peer_pin_memory",
            "纯本地跨软件共享记忆板（0600 账本，支持 project / global 双层作用域与 upsert 幂等覆盖）：支持 add / upsert / batch_upsert / list / remove 与可选 ttl_hours 过期时间，跨端呼叫按 constraint 最高优先最多注入 25 条（全字段带证据围栏）。",
            {
                "workspace": ws_prop,
                "action": {"type": "string", "enum": ["add", "upsert", "batch_upsert", "list", "remove"], "description": "操作类型：add / upsert / batch_upsert / list（默认）/ remove"},
                "scope": {"type": "string", "enum": ["project", "global", "all"], "description": "作用域：写入时 project（默认）或 global（全工作区可见）；list 时默认 all"},
                "category": {
                    "type": "string",
                    "enum": list(VALID_PIN_CATEGORIES),
                    "description": "条目类别：constraint（硬约束）/ decision（决策）/ milestone（里程碑）/ note（备忘）",
                },
                "key": {"type": "string", "description": "可选，upsert 幂等覆盖键（省略时按 title 归一化）"},
                "title": {"type": "string", "description": "action='add' 或 'upsert' 时的简短标题"},
                "content": {"type": "string", "description": "action='add' 或 'upsert' 时的具体内容"},
                "ttl_hours": {"type": "number", "minimum": 0, "description": "可选，临时备忘自动过期小时数（0 为永久）"},
                "pin_id": {"type": "string", "description": "action='remove' 时要移除的 pin-xxxx ID"},
                "items": {
                    "type": "array",
                    "minItems": 1,
                    "maxItems": 30,
                    "items": {
                        "type": "object",
                        "properties": {
                            "title": {"type": "string", "minLength": 1},
                            "content": {"type": "string", "minLength": 1},
                            "category": {"type": "string", "enum": list(VALID_PIN_CATEGORIES)},
                            "scope": {"type": "string", "enum": ["project", "global"]},
                            "key": {"type": "string"},
                            "workspace": {"type": "string"},
                            "ttl_hours": {"type": "number", "minimum": 0},
                        },
                        "required": ["title", "content"],
                    },
                    "description": "action='batch_upsert' 时的批量条目数组 [{title, content, category?, scope?, key?, workspace?, ttl_hours?}]",
                },
            },
            [],
            read_only=False,
            open_world=False,
        ),
        _tool_spec(
            "peer_send_message",
            f"纯本地跨软件交接信箱（0600 账本，支持 project 项目级与 global 全局级）：向指定软件（{rt_csv}）或 '*'（全体对端广播）投递异步交接便签，目标端下次任意调用即自动触发未读脉冲提醒。",
            {
                "workspace": ws_prop,
                "body": {"type": "string", "minLength": 1, "description": "交接消息正文"},
                "to_runtime": {
                    "type": "string",
                    "minLength": 1,
                    "description": f"接收方软件（{rt_csv} 或 '*' 广播给全体对端），默认 '*'",
                },
                "subject": {"type": "string", "description": "可选，消息主题"},
                "related_exchange_id": {"type": "string", "description": "可选，关联的审计/优化账本 ID（ex-xxxx）"},
                "scope": {"type": "string", "enum": ["project", "global"], "description": "投递范围：project（默认，同项目组）或 global（任意工作区均可见）"},
            },
            ["body"],
            read_only=False,
            open_world=False,
        ),
        _tool_spec(
            "peer_link_workspaces",
            "纯本地项目目录组绑定与短别名注册表：绑定平行关联目录（link/unlink/list）或注册项目短别名（alias/unalias/aliases，如 afr -> 完整路径），此后所有工具均可直接传短别名调用。",
            {
                "workspace": ws_prop,
                "action": {"type": "string", "enum": ["link", "unlink", "list", "alias", "unalias", "aliases"], "description": "操作类型：link / unlink / list（默认）/ alias / unalias / aliases"},
                "linked_paths": {
                    "type": "array",
                    "items": {"type": "string", "minLength": 1},
                    "description": "action='link' 或 'unlink' 时的关联目录绝对路径或短别名列表",
                },
                "alias": {"type": "string", "description": "action='alias' 或 'unalias' 时的项目短别名（字母数字及 ._-）"},
                "note": {"type": "string", "description": "可选，绑定或别名备注"},
            },
            [],
            read_only=False,
            open_world=False,
        ),
        _tool_spec(
            "peer_search_history",
            f"纯本地只读（并发极速检索）：按关键词跨全部已接入 AI 软件（{rt_csv}）、置顶共识板与共享账本检索同项目组的历史讨论与决定（结果全部脱敏并加围栏）。",
            {
                "workspace": ws_prop,
                "query": {"type": "string", "minLength": 1, "description": "检索关键词"},
                "runtime": {
                    "type": "string",
                    "minLength": 1,
                    "description": f"检索范围：'all'（默认，检索全部软件，亦兼容 'both'）或指定单一软件（{rt_csv}）",
                },
                "limit": {"type": "integer", "minimum": 1, "maximum": 20, "description": "最多返回条数，默认 8"},
            },
            ["query"],
            read_only=True,
            open_world=False,
        ),
        _tool_spec(
            "peer_jobs",
            "纯本地只读：列出或查询由 async_mode=true 派发的异步后台跨端任务状态与最终结果（严格按项目组隔离，支持 wait_sec 短轮询等待）。",
            {
                "workspace": ws_prop,
                "action": {"type": "string", "enum": ["list", "get"], "description": "操作类型：list（默认）/ get"},
                "job_id": {"type": "string", "description": "action='get' 时的后台任务 ID（job-xxxx）"},
                "wait_sec": {"type": "integer", "minimum": 0, "maximum": 30, "description": "action='get' 时最多短轮询等待秒数，默认 0 立即返回"},
                "limit": {"type": "integer", "minimum": 1, "maximum": 30, "description": "action='list' 时最多返回条数，默认 10"},
            },
            [],
            read_only=True,
            open_world=False,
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
                "content": [{"type": "text", "text": json.dumps({"error": f"unknown_tool: {name}"}, ensure_ascii=False)}],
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
            else:
                raise ValueError(f"unknown_tool: {name}")
            return {
                "isError": False,
                "content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False, separators=(",", ":"))}],
            }
        except DriverInvocationError as exc:
            return {
                "isError": True,
                "content": [{"type": "text", "text": json.dumps({"error": exc.code, "message": str(exc), "detail": exc.detail}, ensure_ascii=False, separators=(",", ":"))}],
            }
        except (KeyError, ValueError, TypeError, RuntimeError, OSError) as exc:
            return {
                "isError": True,
                "content": [{"type": "text", "text": json.dumps({"error": type(exc).__name__, "message": str(exc)}, ensure_ascii=False, separators=(",", ":"))}],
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
