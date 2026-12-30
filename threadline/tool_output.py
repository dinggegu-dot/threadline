"""MCP 文本回执的 UTF-8 大小控制与可追溯摘要。"""
from __future__ import annotations

import json
import re
from typing import Any

from .config import fence_untrusted_history


_MAX_TOOL_BYTES = 32768
_MAX_FIELD_BYTES = 8192
_FENCE_OPEN = "<peer_context_evidence>\n"
_FENCE_CLOSE = "\n</peer_context_evidence>"

_RECEIPT_FIELDS = (
    "exchange_id", "job_id", "result_exchange_id", "panel_exchange_id", "parent_exchange_id",
    "pin_id", "message_id", "task_slug", "action", "status", "stage", "failed", "ledger_updated",
    "applied", "undone", "discarded", "can_apply", "review_token", "undo_bundle_path",
    "recovery_required", "recovery_path", "sandbox_missing",
    "recovery", "bundle_cleaned", "sandbox_cleaned", "cleanup_warnings", "can_undo", "gate_passed", "conflict", "combined_verify_failed",
    "will_reverify", "next_action", "has_more", "next_offset", "counts", "total_active_pins",
    "omitted_pins_count", "active_delegations_count", "upserted_count",
)
_ERROR_FIELDS = ("error", "message", "reason")
_DETAIL_FIELDS = ("gate_report", "gate_evidence", "inbox_pulse")
_PATH_FIELDS = ("conflicting_files", "forbidden_hits", "out_of_scope_hits", "unverified_files", "added", "modified", "deleted",
                "main_drifted_files", "auto_merged", "changed_files", "applied_files", "deleted_files",
                "restored_files", "removed_added_files")
_ROW_IDENTITY = ("id", "exchange_id", "session_id", "job_id", "result_exchange_id", "task_slug", "status", "active", "pin")

_JOB_ROW = ("job_id", "result_exchange_id", "task_slug", "status", "stage", "kind")
_TASK_ROW = ("exchange_id", "task_slug", "status", "gate_passed", "can_undo", "next_action", "round_index",
             "recovery_required", "recovery_path", "workspace", "sandbox_missing")
_PIN_ROW = ("id", "active", "scope", "category", "slug", "supersedes_id")
_EXCHANGE_ROW = ("id", "exchange_id", "parent_exchange_id", "round_index", "kind", "status", "route", "matched_field")
_SESSION_ROW = ("session_id", "runtime", "updated_iso")
_ROW_FIELDS = {
    "tasks": _TASK_ROW,
    "active_delegations": _TASK_ROW,
    "jobs": _JOB_ROW,
    "exchange_hits": _EXCHANGE_ROW,
    "session_hits": _SESSION_ROW,
    "pin_hits": _PIN_ROW,
    "pins": _PIN_ROW,
    "pinned_memories": _PIN_ROW,
    "inbox_messages": ("id", "from_runtime", "to_runtime", "related_exchange_id", "scope"),
    "recent_exchanges": _EXCHANGE_ROW,
    "recent_bridge_exchanges": _EXCHANGE_ROW,
    "panelists": ("exchange_id", "audited_by", "optimized_by", "status"),
    "results": ("pin", "replaced_pin_ids"),
}
_COMPACT_MAPPINGS = {
    "gate_report": ("passed", "circuit_breaker", "auto_bounces_used", "visual_passed"),
    "pin": _PIN_ROW,
    "peer_session": _SESSION_ROW,
    "result": _RECEIPT_FIELDS + _ERROR_FIELDS,
    "error": ("code", "error", "message"),
}


def _encode(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def _fields(value: dict[str, Any], names: tuple[str, ...]) -> dict[str, Any]:
    return {name: value[name] for name in names if name in value}


class _Compact:
    def __init__(self) -> None:
        self.fields = ['"truncated":true']
        self.remaining = _MAX_TOOL_BYTES - len('{"truncated":true}')

    def add_encoded(self, key: str, encoded: str) -> bool:
        member = f"{_encode(key)}:{encoded}"
        size = len(member.encode("utf-8")) + 1  # 逗号，外层花括号已预留。
        if size > self.remaining:
            return False
        self.fields.append(member)
        self.remaining -= size
        return True

    def add(self, key: str, value: Any) -> bool:
        # 字符数已超过上限的字符串无需再次编码。
        if isinstance(value, str) and len(value) > _MAX_FIELD_BYTES:
            return False
        encoded = _encode(value)
        if len(encoded.encode("utf-8")) > _MAX_FIELD_BYTES:
            return False
        return self.add_encoded(key, encoded)

    def add_rows(self, key: str, rows: list[Any], names: tuple[str, ...]) -> None:
        limit = self.remaining - len(_encode(key).encode("utf-8")) - 4  # 逗号、冒号、方括号
        encoded = []
        size = 0
        for row in rows:
            if not isinstance(row, dict):
                continue
            summary = _fields(row, names)
            if isinstance(summary.get("pin"), dict):
                summary["pin"] = _fields(summary["pin"], _PIN_ROW)
            if not summary:
                continue
            line = _encode(summary)
            row_size = len(line.encode("utf-8"))
            if row_size > _MAX_FIELD_BYTES:
                summary = _fields(summary, _ROW_IDENTITY)
                if not summary:
                    continue
                line = _encode(summary)
                row_size = len(line.encode("utf-8"))
            size += row_size + bool(encoded)
            if size > limit:
                break
            encoded.append(line)
        self.add_encoded(key, "[" + ",".join(encoded) + "]")

    def render(self) -> str:
        return "{" + ",".join(self.fields) + "}"


def _add_diff(out: _Compact, payload: dict[str, Any]) -> None:
    evidence = payload.get("diff_evidence")
    if isinstance(evidence, str) and out.add("diff_evidence", evidence):
        if "diff_incomplete" in payload:
            out.add("diff_incomplete", payload["diff_incomplete"])
        return
    if "diff_evidence" not in payload:
        if "diff_incomplete" in payload:
            out.add("diff_incomplete", payload["diff_incomplete"])
        return
    out.add("diff_incomplete", True)
    if isinstance(evidence, str) and evidence.startswith(_FENCE_OPEN) and evidence.endswith(_FENCE_CLOSE):
        # 仅摘取已围起的正文。再走一遍脱敏和转义，确保截断片段不能逃出围栏。
        snippet = evidence[len(_FENCE_OPEN):min(len(_FENCE_OPEN) + 1200, len(evidence) - len(_FENCE_CLOSE))]
        out.add("diff_evidence", fence_untrusted_history(snippet + "\n…"))


def _short_message(value: Any) -> Any:
    if not isinstance(value, str) or len(value) <= 1200:
        return value
    if "peer_context_evidence" in value.casefold():
        return None
    return value[:1200] + "…"


def _add_paths(out: _Compact, payload: dict[str, Any]) -> set[str]:
    """保留完整的路径前缀及省略数。每一组分到预算，冲突和越界不会被大段差异挤掉。"""
    groups = [key for key in _PATH_FIELDS if isinstance(payload.get(key), list)]
    omitted = {}
    for i, key in enumerate(groups):
        values = payload[key]
        # 预留省略数与只读查看提示。逐项计算 JSON 转义后的 UTF-8 字节数。
        limit = min(_MAX_FIELD_BYTES, (out.remaining - 1024) // (len(groups) - i))
        encoded = []
        size = 2
        for value in values:
            entry = _encode(value)
            size += len(entry.encode("utf-8")) + bool(encoded)
            if size > limit:
                break
            encoded.append(entry)
        if not out.add_encoded(key, "[" + ",".join(encoded) + "]"):
            encoded.clear()
        if len(encoded) != len(values):
            omitted[key] = len(values) - len(encoded)
    if omitted:
        out.add("omitted_paths", omitted)
        out.add("path_counts", {key: len(payload[key]) for key in groups})
        ident = payload.get("exchange_id")
        if payload.get("action") == "preview" and isinstance(ident, str) and re.fullmatch(r"ex-[0-9a-f]{12}", ident):
            out.add("review_hint", f"完整路径请在原工作区用 python3 -B -m threadline review {ident} 查看。"
                    "如指定过 --workspace 或 --state-dir，请保留相同参数。")
    return set(groups)


def _add_field(out: _Compact, key: str, value: Any) -> None:
    if isinstance(value, dict) and key in _COMPACT_MAPPINGS:
        value = _fields(value, _COMPACT_MAPPINGS[key])
        for name in ("message", "reason"):
            if name in value:
                value[name] = _short_message(value[name])
    if not out.add(key, value) and isinstance(value, str):
        clipped = _short_message(value)
        if clipped is not None and clipped != value:
            out.add(key, clipped)


def sync_text(payload: dict[str, Any]) -> tuple[str, tuple[str, ...]]:
    """按实际 UTF-8 字节选取整条消息。仅返回可随正文一起签收的 ID。"""
    rows = payload["inbox_messages"]
    raw = _encode(payload)
    if len(raw.encode("utf-8")) <= _MAX_TOOL_BYTES:
        return raw, tuple(row["id"] for row in rows)

    page = _fields(payload, ("host_runtime", "synced_from", "workspace", "safety_note"))
    page.update(truncated=True, inbox_messages=[], inbox_hint=(
        "未返回的消息仍未读。再次同步可读下一批，单条过长请在同一账本用 "
        "python3 -B -m threadline --runtime <host_runtime> sync --workspace <workspace> 查看全文。"
    ))
    remaining = _MAX_TOOL_BYTES - len(_encode(page).encode("utf-8"))
    if remaining < 0:
        return tool_text(payload), ()
    chosen = page["inbox_messages"]
    for row in rows:
        cost = len(_encode(row).encode("utf-8")) + bool(chosen)
        if cost <= remaining:
            chosen.append(row)
            remaining -= cost
    if len(chosen) == len(rows):
        del page["inbox_hint"]
    return _encode(page), tuple(row["id"] for row in chosen)


def tool_text(payload: dict[str, Any]) -> str:
    """尽量保留回执、状态和列表 ID，超长时仍返回合法 JSON。"""
    raw = _encode(payload)
    if len(raw.encode("utf-8")) <= _MAX_TOOL_BYTES:
        return raw
    del raw

    out = _Compact()
    for key in _RECEIPT_FIELDS:
        if key in payload:
            out.add(key, payload[key])
    for key in _ERROR_FIELDS:
        if key in payload:
            _add_field(out, key, payload[key])
    for key, names in _ROW_FIELDS.items():
        rows = payload.get(key)
        if isinstance(rows, list):
            out.add_rows(key, rows, names)
    _add_diff(out, payload)
    paths = _add_paths(out, payload)

    handled = {*_RECEIPT_FIELDS, *_ERROR_FIELDS, *_ROW_FIELDS, *paths, "truncated",
               "diff_evidence", "diff_incomplete", "omitted_paths", "path_counts"}
    for key in dict.fromkeys((*_DETAIL_FIELDS, *payload)):
        if key not in handled and key in payload:
            _add_field(out, key, payload[key])
    return out.render()
