"""单次隔离施工的验收与有限返工，不负责选择项目、落账或合入。"""
from __future__ import annotations

from pathlib import Path
from typing import Any

from .config import fence_untrusted_history
from .drivers import PeerRunResult
from .sandbox import (
    check_delivery_unchanged, check_file_scope_and_locks, compute_sandbox_changeset, load_sandbox_metadata,
    run_isolated_verify_cmds,
)


def _format_gate_bounce_prompt(
    *,
    round_no: int,
    scope_locks: dict[str, Any],
    verify_report: dict[str, Any],
    empty_change: bool,
) -> str:
    issues: list[str] = []
    if empty_change:
        issues.append("- 本轮没有产生可交付的新改动，请核对要求并在当前隔离目录内完成修改。")
    if scope_locks.get("forbidden_hits"):
        issues.append(
            f"- 触碰了契约严禁修改的文件：{', '.join(scope_locks['forbidden_hits'])}（请立即将其恢复至基线原状）。"
        )
    if scope_locks.get("out_of_scope_hits"):
        issues.append(
            f"- 修改了超出 touch_files 授权范围的文件：{', '.join(scope_locks['out_of_scope_hits'])}（请立即回滚越界文件，仅在授权范围内实现）。"
        )
    if scope_locks.get("missing_verbatim_locks"):
        locks_txt = "\n  ".join(repr(s) for s in scope_locks["missing_verbatim_locks"])
        issues.append(f"- 以下契约锁死的原样文案/字面量未在目标文件中原封不动保留（一字不许改）：\n  {locks_txt}")
    if not verify_report.get("passed"):
        for r in verify_report.get("results") or []:
            if not r.get("passed"):
                issues.append(
                    f"- 硬验收命令未通过：`{r['command']}` (exit_code={r['exit_code']})\n"
                    f"  报错输出尾部：\n```\n{r.get('output_tail') or '(无输出)'}\n```"
                )
    return (
        f"【Threadline 第 1 层硬门禁自动打回 · 第 {round_no} 轮修补】\n"
        "你上一轮在隔离区的产出未通过确定性验收门禁，请在当前原会话与同一隔离目录内直接修复以下问题：\n\n"
        + fence_untrusted_history("\n".join(issues))
        + "\n\n修复完成后请重新输出符合原契约的结果。"
    )

def run_supervised_rounds(
    driver: Any,
    home: Path,
    *,
    target: str,
    sb_root: Path,
    sb_meta: dict[str, Any],
    ws: Path,
    initial_prompt: str,
    schema: dict[str, Any] | None,
    output_mode: str,
    model: str | None,
    depth: str,
    extra_read_paths: tuple[Path, ...],
    image_paths: tuple[Path, ...],
    initial_resume_sid: str | None,
    touch_files: list[str],
    forbidden_files: list[str],
    verbatim_locks: list[str],
    verify_cmds: list[str],
    max_auto_fix: int,
    timeout_sec: int,
    cooperative_files: tuple[str, ...] = (),
    revision: bool = False,
    progress_cb=None,
) -> dict[str, Any]:
    """在隔离沙箱内执行首轮调用 + 最多 max_auto_fix 轮确定性硬门禁自动打回（带环境死卡与无进展熔断）。"""
    exec_cwd = Path(str(sb_meta.get("exec_cwd") or sb_root)).resolve()
    primary_root = Path(str(sb_meta.get("primary_root") or sb_root)).resolve()

    curr_prompt = initial_prompt
    curr_resume = initial_resume_sid
    total_duration_ms = 0
    bounces_used = 0
    prev_err_sig = ""
    circuit_breaker = ""
    round_traces: list[dict[str, Any]] = []
    last_run: PeerRunResult | None = None
    last_cs: dict[str, Any] = {}
    last_scope: dict[str, Any] = {}
    last_verify: dict[str, Any] = {}

    # 返工沿用旧副本，不能把前一次的成果算作本次交付。
    before = (compute_sandbox_changeset(sb_root, sb_meta, max_diff_chars=0)["digest"]
              if revision and output_mode == "code" else None)
    start_digest = before
    while True:
        attempt_idx = bounces_used + 1
        if progress_cb is not None:
            progress_cb(f"driver_round_{attempt_idx}", f"呼叫 {target} 执行第 {attempt_idx} 轮隔离施工")
        run: PeerRunResult = driver.invoke(
            workspace=exec_cwd,
            prompt=curr_prompt,
            schema=schema,
            sandbox="workspace-write",
            model=model,
            depth=depth,
            extra_read_paths=extra_read_paths,
            image_paths=image_paths,
            persist_thread=True,
            resume_session_id=curr_resume,
            timeout_sec=timeout_sec,
        )
        last_run = run
        total_duration_ms += run.duration_ms
        if run.session_id:
            curr_resume = run.session_id

        if load_sandbox_metadata(sb_root) != sb_meta:
            raise ValueError("执行期间隔离区元数据已变化")
        last_cs = compute_sandbox_changeset(sb_root, sb_meta)
        last_scope = check_file_scope_and_locks(
            sb_root,
            last_cs,
            primary_root=primary_root,
            workspace=ws,
            touch_files=touch_files,
            cooperative_files=cooperative_files,
            forbidden_files=forbidden_files,
            verbatim_locks=verbatim_locks,
        )
        if progress_cb is not None and verify_cmds:
            progress_cb(f"verify_round_{attempt_idx}", f"在 Seatbelt 隔离沙箱内执行 {len(verify_cmds)} 条硬验收命令")
        last_verify = run_isolated_verify_cmds(
            sb_root,
            verify_cmds,
            meta=sb_meta,
            home=home,
            timeout_sec=min(180, max(20, timeout_sec)),
        )

        if verify_cmds:
            check_delivery_unchanged(sb_root, sb_meta, last_cs["digest"], "验收命令")

        pushback_txt = str((run.structured or {}).get("pushback") or "").strip() if output_mode == "code" else ""
        has_changes = bool(last_cs["modified_or_added"] or last_cs["deleted"])
        round_changed = last_cs["digest"] != before if before is not None else has_changes
        before = last_cs["digest"]
        empty_change = output_mode == "code" and (
            not has_changes or not round_changed or last_cs["digest"] == start_digest
        )
        gate_passed = last_scope["passed"] and last_verify["passed"] and not empty_change and not pushback_txt

        round_traces.append({
            "attempt": attempt_idx,
            "round_changed": round_changed,
            "duration_ms": run.duration_ms,
            "changed_files_count": len(last_cs["modified_or_added"]) + len(last_cs["deleted"]),
            "scope_ok": last_scope["scope_ok"],
            "locks_ok": last_scope["locks_ok"],
            "verify_passed": last_verify["passed"],
            "has_pushback": bool(pushback_txt),
            "gate_passed": gate_passed,
        })

        if pushback_txt:
            circuit_breaker = "architectural_pushback"
            break
        if gate_passed:
            break
        if last_verify.get("failure_kind") == "env_blocked":
            circuit_breaker = "env_blocked"
            break
        curr_sig = "|".join([
            str(last_verify.get("error_signature") or ""),
            ",".join(last_scope.get("forbidden_hits") or []),
            ",".join(last_scope.get("out_of_scope_hits") or []),
            ",".join(last_scope.get("missing_verbatim_locks") or []),
            "empty" if output_mode == "code" and not has_changes else "",
        ])
        if prev_err_sig and curr_sig == prev_err_sig:
            circuit_breaker = "identical_error_no_progress"
            break
        if bounces_used >= max_auto_fix:
            circuit_breaker = "budget_exhausted"
            break

        prev_err_sig = curr_sig
        bounces_used += 1
        curr_prompt = _format_gate_bounce_prompt(
            round_no=bounces_used,
            scope_locks=last_scope,
            verify_report=last_verify,
            empty_change=empty_change,
        )

    assert last_run is not None
    return {
        "run": last_run,
        "changeset": last_cs,
        "gate_report": {
            "passed": gate_passed,
            "round_changed": last_cs["digest"] != start_digest if start_digest is not None else round_changed,
            "auto_bounces_used": bounces_used,
            "circuit_breaker": circuit_breaker,
            "scope_and_locks": last_scope,
            "verification": last_verify,
            "round_traces": round_traces,
        },
        "total_duration_ms": total_duration_ms,
    }
