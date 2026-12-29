"""对端模型输出的 JSON Schema。与 MCP 入参分开，所有输出对象使用严格字段集。"""
from __future__ import annotations

from typing import Any


def _record(**fields: dict[str, Any]) -> dict[str, Any]:
    return {
        "type": "object", "properties": fields, "required": list(fields), "additionalProperties": False,
    }


def _text(*choices: str) -> dict[str, Any]:
    return {"type": "string", **({"enum": list(choices)} if choices else {})}


def _many(schema: dict[str, Any] | None = None) -> dict[str, Any]:
    return {"type": "array", "items": schema or _text()}


AUDIT_SCHEMA = _record(
    verdict=_text("pass", "needs_revision", "blocking_issues"),
    summary=_text(),
    findings=_many(_record(
        severity=_text("P0", "P1", "P2"), location=_text(), issue=_text(), suggestion=_text(),
    )),
    verified_files=_many(),
    next_step=_text(),
)
OPTIMIZE_SCHEMA = _record(
    diagnosis=_text(),
    recommended_approach=_text(),
    proposals=_many(_record(title=_text(), rationale=_text(), concrete_changes=_text(), tradeoff=_text())),
    referenced_files=_many(),
    ready_to_apply_steps=_many(),
)
REPLY_SCHEMA = _record(
    resolution_status=_text("resolved", "needs_followup", "disagree_with_reason"),
    reply=_text(), remaining_items=_many(), verified_files=_many(), next_step=_text(),
)
TRY_FIX_SCHEMA = _record(summary=_text(), changes_made=_many(), checks_run=_many(), caveats=_text())
DELEGATE_CODE_SCHEMA = _record(
    summary=_text(), changes_made=_many(), tests_added_or_run=_many(),
    assumptions=_many(), pushback=_text(), caveats=_text(),
)
ELEVATE_UI_SCHEMA = _record(
    ux_diagnosis=_many(), elevation_summary=_text(), changes_made=_many(),
    backend_coop_requests=_many(), caveats=_text(),
)
