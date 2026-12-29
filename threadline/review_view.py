"""命令行的只读工单审阅视图。"""
from __future__ import annotations

import re
import unicodedata

from .config import redact_secrets


_ANSI = re.compile(
    r"(?:\x1b\[|\x9b)[0-?]*[ -/]*[@-~]"
    r"|(?:\x1b\]|\x9d)[^\x07\x1b\x9c]*(?:\x07|\x1b\\|\x9c)"
    r"|(?:\x1b[PX^_]|[\x90\x98\x9e\x9f])[^\x1b\x9c]*(?:\x1b\\|\x9c)"
)
_STATUS = {"ready": "待审阅", "needs_revision": "待返工", "applied": "已合入", "discarded": "已丢弃",
           "undone": "已撤回", "ok": "待核对"}
_STOP_REASONS = {
    "budget_exhausted": "已用完本次自动返工次数",
    "identical_error_no_progress": "连续两轮出现相同问题，已暂停自动返工",
    "env_blocked": "运行环境受限或命令超时",
    "architectural_pushback": "需要先确认方案",
}
_NEXT = {
    "preview": "查看合入预览",
    "iterate": "在隔离区返工后重新预览",
    "confirm_apply": "核对差异后，决定是否合入",
    "discard": "核对主目录后，可丢弃工单",
    "undo": "可按工单 ID 撤回",
    "review_legacy_diff": "旧版试改单，核对原始差异或重新派单",
    "inspect_recovery": "等待写入完成。如已中断，先人工核对恢复包和主目录",
    "discard_missing": "核对 ID 后用 apply --action discard --slug <工单 ID> 只关闭记录",
    "inspect_sandbox": "检查原隔离目录及访问权限",
    "switch_workspace": "用 --workspace 指定下方的原工作区后再操作",
    "redispatch": "核对未带入的本地改动，再重新派单或恢复一致的工作区",
}


def _text(value: object, *, multiline: bool = False) -> str:
    # 先去终端指令，再脱敏以覆盖被颜色转义打断的凭据。
    clean, _ = redact_secrets(_ANSI.sub("", str(value or "")))
    return "".join(
        char if (multiline and char in "\n\t") or unicodedata.category(char) not in {"Cc", "Cf", "Cs", "Zl", "Zp"}
        else (f"\\u{ord(char):04x}" if ord(char) < 0x10000 else f"\\U{ord(char):08x}")
        for char in clean
    )


def _next(payload: dict) -> str:
    return _NEXT.get(payload.get("next_action"), "")


def _render_list(payload: dict) -> list[str]:
    tasks = payload.get("tasks") or []
    lines = [f"工单列表 · 本页 {len(tasks)} 张" if tasks else "本页没有工单"]
    if payload.get("workspace"):
        lines.append(f"工作区  {_text(payload['workspace'])}")
    for task in tasks:
        status = task.get("status")
        status_label = _STATUS.get(status, _text(status) or "待核对")
        if task.get("next_action") == "review_legacy_diff":
            status_label = "旧版试改单"
        if task.get("recovery_required"):
            status_label = "待核对恢复包"
        elif task.get("sandbox_missing"):
            status_label = "隔离副本已丢失"
        elif task.get("next_action") == "inspect_sandbox":
            status_label = "隔离目录待核对"
        item_id = _text(task.get("exchange_id"))
        lines.extend(["", f"{status_label} · {_text(task.get('task_slug')) or item_id}"])
        detail = [part for part in (
            item_id,
            f"第 {_text(task['round_index'])} 轮" if task.get("round_index") else "",
            f"{len(task['changed_files'])} 个文件" if task.get("changed_files") else "",
        ) if part]
        if detail:
            lines.append("  " + " · ".join(detail))
        next_step = _next(task)
        if next_step:
            lines.append(f"  下一步  {next_step}")
        if task.get("workspace") and task["workspace"] != payload.get("workspace"):
            lines.append(f"  原工作区  {_text(task['workspace'])}")
        if task.get("recovery_path"):
            lines.append(f"  恢复包  {_text(task['recovery_path'])}")
    if any(task.get("next_action") in {"preview", "iterate"} for task in tasks):
        lines.extend(["", "用 review <工单 ID> 查看指定工单，保留原工作区参数。"])
    if not tasks and not payload.get("has_more"):
        lines.append("检查 --workspace 指向的目录。想先试用可运行 python3 -B -m threadline demo。")
    if payload.get("has_more"):
        offset = payload.get("next_offset")
        if type(offset) is int and offset >= 0:
            lines.extend(["", f"下一页  在当前命令加 --offset {offset}"])
        else:
            lines.extend(["", "还有工单，请继续翻页。"])
    return lines


def _render_preview(payload: dict) -> list[str]:
    if payload.get("can_apply") is True:
        title = "预览完成 · 待确认合入"
    elif payload.get("conflict") or payload.get("conflicting_files"):
        title = "发现冲突 · 暂缓合入"
    elif payload.get("next_action") == "review_legacy_diff":
        title = "旧版试改单 · 请核对原始差异"
    elif payload.get("sandbox_missing"):
        title = "隔离副本已丢失"
    elif payload.get("gate_passed") is False or payload.get("combined_verify_failed"):
        title = "验收受阻 · 暂缓合入"
    elif payload.get("next_action") == "discard":
        title = "预览完成 · 无需写回"
    else:
        title = "预览受阻"
    lines = [title]
    task = [_text(payload.get(key)) for key in ("task_slug", "exchange_id")]
    details = " · ".join(dict.fromkeys(value for value in task if value))
    if details:
        lines.append(details)
    if payload.get("reason"):
        lines.append(_text(payload["reason"]))
    if payload.get("recovery_path"):
        lines.append(f"恢复包  {_text(payload['recovery_path'])}")
    if payload.get("circuit_breaker"):
        lines.append(_STOP_REASONS.get(payload["circuit_breaker"], "已暂停自动返工"))
    if payload.get("gate_evidence"):
        lines.extend(["", "上次验收记录（节选）", _text(payload["gate_evidence"], multiline=True)])

    for label, key in (
        ("未能复验", "unverified_files"), ("禁止改动", "forbidden_hits"), ("超出范围", "out_of_scope_hits"),
        ("冲突", "conflicting_files"), ("新增", "added"), ("修改", "modified"), ("删除", "deleted"),
        ("主目录同期变化", "main_drifted_files"), ("已计算三方合并", "auto_merged"),
    ):
        files = payload.get(key) or []
        if files:
            lines.extend(["", f"{label} · {len(files)} 个文件"])
            lines.extend(f"  {_text(path)}" for path in files)
    permissions = payload.get("preserved_permissions") or {}
    if permissions:
        lines.extend(["", "保留主目录权限"])
        lines.extend(f"  {_text(path)}  {_text(mode)}" for path, mode in permissions.items())
    if payload.get("will_reverify"):
        lines.extend(["", f"确认合入时复验 {_text(payload.get('verify_command_count'))} 条命令。"])

    diff = _text(payload.get("diff_evidence"), multiline=True)
    if diff and diff.strip() != "<peer_context_evidence>\n\n</peer_context_evidence>":
        lines.extend(["", "差异预览", diff])
    if payload.get("diff_incomplete"):
        lines.append("差异预览为节选，部分内容已截断、脱敏或省略。")

    if next_step := _next(payload):
        lines.extend(["", f"下一步  {next_step}"])
    if payload.get("gate_passed") is False and re.fullmatch(r"ex-[a-f0-9]{12}", str(payload.get("exchange_id"))):
        lines.append(f"在原工作区运行  python3 -B -m threadline iterate '填写返工要求' --slug {payload['exchange_id']}")
    if payload.get("can_apply") is True and payload.get("review_token"):
        lines.append(f"确认值（review_token）  {_text(payload['review_token'])}")
    return lines


def render_review(payload: dict) -> str:
    """以稳定的中文文本显示服务回执，JSON 工单接口仍由 apply 提供。"""
    if payload.get("error"):
        message = _text(payload.get("message") or payload.get("reason"))
        if "旧版试改单" in message:
            title = "旧版试改单 · 请核对原始差异"
        elif payload["error"] == "PermissionError":
            title = "读取工单受阻 · 请核对工作区访问权限"
        else:
            title = "无法查看工单"
        return "\n".join(line for line in (title, message) if line)
    lines = _render_list(payload) if payload.get("action") == "list" else _render_preview(payload)
    if payload.get("inbox_pulse"):
        lines.extend(["", "有新的协作动态，可用 sync 和 jobs 查看。"])
    return "\n".join(lines)
