"""Threadline MCP stdio 服务器。

启动方式示例：
  python3 -B -m threadline.mcp_server --runtime antigravity
  python3 -B -m threadline.mcp_server --runtime codex
  python3 -B -m threadline.mcp_server --runtime claude_code
  python3 -B -m threadline.mcp_server --runtime deepseek
"""
from __future__ import annotations

import argparse
import json
import math
import sqlite3
import subprocess
import sys
from pathlib import Path
from typing import Any

from . import __version__, normalize_runtime
from .config import BridgePaths, redact_secrets
from .drivers import DriverInvocationError
# 仍从这里导出 5.1 调用方使用的工具表和校验函数。
from .tools import TOOLS, TOOLS_BY_NAME, build_tools, invoke_tool, operation_failed, _validate_tool_args
from .tool_output import sync_text, tool_text as _tool_text
from .service import BridgeService


PROTOCOL_VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")
MAX_JSON_DEPTH = 64


def _validate_json(value: Any, depth: int = 0) -> None:
    """统一各 Python 版本的输入边界，避免将整个请求再次序列化。"""
    if isinstance(value, (dict, list)):
        if depth >= MAX_JSON_DEPTH:
            raise ValueError("JSON nesting too deep")
        if isinstance(value, dict):
            for key in value:
                key.encode("utf-8")
            value = value.values()
        for child in value:
            _validate_json(child, depth + 1)
    elif isinstance(value, str):
        value.encode("utf-8")
    elif isinstance(value, float) and not math.isfinite(value):
        raise ValueError("Non-finite number")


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
            # MCP 有字节上限。先生成最终文本，再按 ID 签收，避免误签收并发新消息。
            ack = name == "peer_sync_context" and args.get("mark_inbox_read", True) is True
            payload = invoke_tool(self.service, name, {**args, "mark_inbox_read": False} if ack else args)
            if name == "peer_sync_context" and payload.get("inbox_messages"):
                text, ids = sync_text(payload)
                if ack and ids:
                    self.service.ledger.inbox_for_runtime(
                        Path(payload["workspace"]), self.service.host_runtime, mark_read=True,
                        message_ids=ids, limit=len(ids),
                    )
            else:
                text = _tool_text(payload)
            return {
                "isError": operation_failed(payload),
                "content": [{"type": "text", "text": text}],
            }
        except DriverInvocationError as exc:
            return {
                "isError": True,
                "content": [{"type": "text", "text": _tool_text({"error": exc.code, "message": redact_secrets(str(exc))[0], "detail": redact_secrets(exc.detail)[0]})}],
            }
        except (KeyError, ValueError, TypeError, RuntimeError, OSError, OverflowError, sqlite3.Error, subprocess.SubprocessError) as exc:
            return {
                "isError": True,
                "content": [{"type": "text", "text": _tool_text({"error": type(exc).__name__, "message": redact_secrets(str(exc))[0]})}],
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
    parser = argparse.ArgumentParser(description="Threadline MCP Server (stdio)")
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
            _validate_json(req)
        except (UnicodeError, ValueError, RecursionError):
            resp = _rpc_error(None, -32700, "Parse error")
        else:
            resp = session.receive(req)
        if resp is not None:
            sys.stdout.buffer.write(json.dumps(resp, ensure_ascii=False, separators=(",", ":")).encode("utf-8", "backslashreplace") + b"\n")
            sys.stdout.buffer.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
