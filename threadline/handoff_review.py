"""从已落账的交付记录生成 CLI 与 MCP 共用的只读审阅回执。"""
from __future__ import annotations

from pathlib import Path
from typing import Any

from .config import fence_untrusted_history, redact_secrets


def task_card(head: dict[str, Any]) -> dict[str, Any]:
    """列表只展示已记录的验收结果。预览时才读取当前文件进行比较。"""
    status = head["status"]
    bundle = head.get("undo_bundle_path")
    undo = bool(status == "applied" and bundle and (Path(bundle) / "manifest.json").is_file())
    if status in {"applied", "undone", "discarded"}:
        next_action = "undo" if undo else None
    elif head["kind"] == "try_worktree":
        next_action = "review_legacy_diff"
    else:
        next_action = "preview" if status == "ready" else "iterate"
    return {
        "task_slug": head.get("task_slug") or head["id"], "exchange_id": head["id"],
        "workspace": head.get("workspace") or "",
        "status": status, "round_index": head["round_index"], "target_runtime": head["target_runtime"],
        "gate_passed": (head.get("verify_report") or {}).get("passed"),
        "changed_files": (head.get("snapshot") or {}).get("changed_files") or [],
        "can_undo": undo, "next_action": next_action, "created_iso": head["created_iso"],
        "summary_evidence": fence_untrusted_history(head.get("summary") or ""),
    }


def review_hint(exchange_id: str) -> str:
    return (f"调用 peer_apply(action='preview', task_slug='{exchange_id}') 核对实际差异和冲突。"
            "向用户展示结果，确认后用返回的 exchange_id 作为 task_slug，携带 review_token 执行 apply。")


def failed_review(head: dict) -> dict:
    """从上次验收解释阻断原因。禁止为获取日志而再次运行命令或模型。"""
    report = head.get("verify_report") or {}
    scope = report.get("scope_and_locks") or {}
    verification = report.get("verification") or {}
    breaker = report.get("circuit_breaker") or ""
    messages = []
    details = []
    forbidden = scope.get("forbidden_hits") or []
    outside = scope.get("out_of_scope_hits") or []
    if forbidden:
        messages.append(f"修改了 {len(forbidden)} 个禁止改动的文件，请先恢复。")
    if outside:
        messages.append(f"有 {len(outside)} 个文件超出派单范围，请先恢复。")
    missing = scope.get("missing_verbatim_locks") or []
    if missing:
        messages.append(f"缺少 {len(missing)} 处必须保留的原文。")
        details.append("需要保留的原文\n" + "\n".join(missing))

    if breaker == "architectural_pushback":
        messages.append("执行方对方案有异议，请核对后再决定是否继续。")
        if (head.get("response") or {}).get("pushback"):
            details.append(str(head["response"]["pushback"]))
    elif ((head.get("spec") or {}).get("output_mode") != "prose"
          and not (head.get("snapshot") or {}).get("changed_files")):
        messages.append("没有可写回的文件改动，请在隔离区完成修改。")
    elif report.get("round_changed") is False and (head.get("spec") or {}).get("output_mode") != "prose":
        messages.append("本轮没有新增改动，现有差异来自之前的施工。请核对返工要求。")

    if verification.get("passed") is False or report.get("verify_passed") is False:
        failures = [(i, item) for i, item in enumerate(verification.get("results") or [], 1)
                    if item.get("passed") is False]
        if not failures:
            messages.append("验收命令未通过。")
        for number, item in failures[:3]:
            code = item.get("exit_code")
            cause = "超时" if item.get("timed_out") else f"未通过（退出码 {code}）" if type(code) is int else "未通过"
            messages.append(f"第 {number} 条验收命令{cause}。")
            command = redact_secrets(str(item.get("command") or ""))[0][:180]
            output = redact_secrets(str(item.get("output_tail") or ""))[0][-420:]
            details.append(f"第 {number} 条命令  {command}\n{output}".strip())
        if len(failures) > 3:
            messages.append(f"另有 {len(failures) - 3} 条命令失败。")
    if report.get("visual_passed") is False:
        messages.append("页面检查未通过，请核对预览入口和页面表现。")
        details.extend(str(item) for item in (report.get("after_issues") or [])[:4])
    if breaker == "env_blocked":
        messages.append("请先排查运行环境或超时问题。")
    payload = {
        "action": "preview", **task_card(head), "can_apply": False, "gate_passed": False,
        "circuit_breaker": breaker, "reason": " ".join(messages) or "上次验收未通过，请在原隔离区返工。",
        "forbidden_hits": forbidden, "out_of_scope_hits": outside,
    }
    if details:
        # 先脱敏后限长，并对历史终端输出和执行方原文重新加上证据边界。
        text = redact_secrets("\n\n".join(details))[0]
        payload["gate_evidence"] = fence_untrusted_history(text[:1800] + ("\n…" if len(text) > 1800 else ""))
    return payload
