"""脱离宿主父进程的独立后台执行器（Detached OS Worker + 有界并发槽位锁 + 0600 阶段心跳日志）。

解决 v4 `ThreadPoolExecutor` 依附于 MCP stdio 进程生命周期、关窗口即变僵尸单的问题：
1. `spawn_detached_job` 将任务规格原子落盘至 `~/.local/share/threadline/runs/<job_id>.spec.json`（0600），
   通过 `start_new_session=True` 拉起独立 `python3 -B -m threadline.worker` 子进程并在账本记录真实 `worker_pid`；
2. 写入类任务（delegate / iterate / try_worktree）通过 `fcntl.flock` 槽位文件限制本机最大并发写沙箱数（默认 2），
   超出自动排队并在 `stage` 显示 `waiting_slot`；
3. 执行全程向 `<job_id>.jsonl`（0600）实时追加阶段心跳，跑完自动更新 `async_jobs` 并投递收件箱完成提醒。
"""
from __future__ import annotations

import argparse
from contextlib import contextmanager
from datetime import datetime, timezone
import fcntl
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import threading
import time
from typing import Any, Iterator

from .config import BridgePaths, atomic_write_private_json, redact_secrets
from .drivers import DriverInvocationError
from .ledger import BridgeLedger
from .tools import operation_failed


_WRITE_JOB_KINDS = frozenset({"delegate", "iterate", "try_worktree", "elevate"})


def _max_rw_slots() -> int:
    raw = os.environ.get("THREADLINE_MAX_CONCURRENT_RW", "2").strip()
    try:
        return max(1, min(2, int(raw)))
    except ValueError:
        return 2


def append_run_event(log_path: Path, stage: str, detail: str = "", **extra: Any) -> None:
    """向 0600 任务运行日志追加一行 JSONL 阶段心跳。"""
    try:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        os.chmod(log_path.parent, 0o700)
        entry = {
            "ts_iso": datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds"),
            "pid": os.getpid(),
            "stage": stage,
            "detail": redact_secrets(detail)[0][:1600],
            **extra,
        }
        line = (json.dumps(entry, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
        fd = os.open(str(log_path), os.O_CREAT | os.O_WRONLY | os.O_APPEND | os.O_NOFOLLOW, 0o600)
        try:
            os.fchmod(fd, 0o600)
            os.write(fd, line)
        finally:
            os.close(fd)
    except OSError:
        pass


def read_recent_run_events(log_path: str | Path, *, limit: int = 12) -> list[dict[str, Any]]:
    p = Path(log_path) if log_path else None
    if p is None or not p.is_file():
        return []
    try:
        if limit <= 0 or p.is_symlink():
            return []
        with p.open("rb") as stream:
            stream.seek(max(0, os.fstat(stream.fileno()).st_size - 65536))
            lines = stream.read(65536).decode("utf-8", errors="replace").splitlines()[-limit:]
    except OSError:
        return []
    out: list[dict[str, Any]] = []
    for ln in lines:
        try:
            obj = json.loads(ln)
            if isinstance(obj, dict):
                out.append(obj)
        except ValueError:
            continue
    return out


@contextmanager
def _acquire_rw_slot(runs_dir: Path, on_waiting=None) -> Iterator[int]:
    """使用非阻塞轮询 flock 获取本机写沙箱并发槽位（0 .. max_slots-1）。"""
    runs_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(runs_dir, 0o700)
    max_slots = _max_rw_slots()
    notified_wait = False
    while True:
        for slot_idx in range(max_slots):
            slot_file = runs_dir / f".rw-slot-{slot_idx}.lock"
            fd = os.open(str(slot_file), os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
            try:
                os.fchmod(fd, 0o600)
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    continue
                # 只有争锁可以重试，业务层 BlockingIOError 必须原样传出。
                yield slot_idx
                return
            finally:
                os.close(fd)  # 最后一个描述符关闭即释放 flock
        if not notified_wait and on_waiting is not None:
            notified_wait = True
            on_waiting()
        time.sleep(0.25)


def spawn_detached_job(
    paths: BridgePaths,
    *,
    job_id: str,
    host_runtime: str,
    method_name: str,
    method_kwargs: dict[str, Any],
) -> tuple[int, Path]:
    """写下 0600 任务规格文件并拉起 start_new_session=True 独立后台进程，返回 (worker_pid, run_log_path)。"""
    paths.runs_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(paths.runs_dir, 0o700)
    spec_path = paths.runs_dir / f"{job_id}.spec.json"
    log_path = paths.runs_dir / f"{job_id}.jsonl"

    atomic_write_private_json(
        spec_path,
        {
            "job_id": job_id,
            "host_runtime": host_runtime,
            "home": str(paths.home),
            "ledger_dir": str(paths.ledger_dir),
            "method_name": method_name,
            "method_kwargs": method_kwargs,
        },
    )
    append_run_event(log_path, "spawned", f"后台任务已创建：{method_name}")

    repo_root = Path(__file__).resolve().parents[1]
    env = dict(os.environ)
    existing_pp = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = f"{repo_root}:{existing_pp}" if existing_pp else str(repo_root)
    env["THREADLINE_HOME"] = str(paths.home)
    env["THREADLINE_STATE_DIR"] = str(paths.ledger_dir)
    env["PYTHONDONTWRITEBYTECODE"] = "1"

    try:
        proc = subprocess.Popen(
            [sys.executable, "-B", "-m", "threadline.worker", "--spec", str(spec_path)],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            cwd=str(repo_root),
            env=env,
            start_new_session=True,
        )
    except Exception:
        spec_path.unlink(missing_ok=True)
        raise
    # start_new_session 不改变父子关系，长驻 MCP 需要主动收尸。
    threading.Thread(target=proc.wait, name="tl-worker-reaper", daemon=True).start()
    return int(proc.pid), log_path


def finish_job(ledger: BridgeLedger, job: dict, result: dict, duration_ms: int, *,
               log_path: Path | None = None) -> int:
    """进程和线程共用的终态。保留未通过验收的报告及 ID，供用户继续返工。"""
    job_id = job["job_id"]
    ex_id = str(result.get("exchange_id") or result.get("panel_exchange_id") or "")
    failed = operation_failed(result)
    status = "failed" if failed else "completed"
    detail = result.get("status")
    stage = detail if detail in ("partial", "needs_revision") else status
    label = {"partial": "部分完成", "needs_revision": "待返工", "failed": "失败", "completed": "已完成"}[stage]
    error = {"code": stage, "message": "请查看结果中的验收报告或对端失败原因。"} if failed else None
    committed = ledger.update_job(job_id, status=status, result_exchange_id=ex_id or None, result=result,
                                  error=error, duration_ms=duration_ms, stage=stage)
    if not committed:
        stored = ledger.get_job(job_id)
        return int(stored is None or stored["status"] != "completed")
    if log_path:
        append_run_event(log_path, stage, f"{label} {ex_id} ({duration_ms}ms)")
    slug = f" [{result['task_slug']}]" if result.get("task_slug") else ""
    try:
        ledger.post_message(
            Path(job["workspace"]), from_runtime=str(job["target_runtime"]).split(",")[0] or "system",
            to_runtime=job["source_runtime"], subject=f"后台任务 {job_id}{slug} ({job['kind']}) {label}",
            body=f"耗时 {duration_ms}ms。用 peer_jobs(action='get', job_id='{job_id}') 查看结果 {ex_id}。",
            related_exchange_id=ex_id,
        )
    except (OSError, ValueError, sqlite3.Error):
        # 主结果已经持久化。信箱故障不能改写终态或触发第二次执行。
        if log_path:
            append_run_event(log_path, "notification_failed", "信箱提醒未送达，可用任务 ID 查询。")
    return int(failed)


def fail_job(ledger: BridgeLedger, job_id: str, error: dict, duration_ms: int, *,
             log_path: Path | None = None) -> int:
    if ledger.defer_job_result_if_recorded(job_id):
        if log_path:
            append_run_event(log_path, "result_recovery_pending", "主交流已保存，可按工单 ID 恢复回执。")
    elif ledger.update_job(job_id, status="failed", error=error, duration_ms=duration_ms, stage="failed"):
        if log_path:
            append_run_event(log_path, "failed", f"{error['code']}: {error['message']}")
        return 1
    stored = ledger.get_job(job_id)
    return int(stored is None or stored["status"] != "completed")


def run_worker_from_spec(spec_path: Path) -> int:
    """独立后台 Worker 主入口：读取 spec -> 领并发槽位 -> 调 BridgeService -> 落账与投递脉冲。"""
    from .service import BridgeService

    try:
        raw = json.loads(spec_path.read_text(encoding="utf-8"))
    finally:
        spec_path.unlink(missing_ok=True)

    job_id = str(raw["job_id"])
    host_runtime = str(raw["host_runtime"])
    paths = BridgePaths.detect(home=Path(raw["home"]), ledger_dir=Path(raw["ledger_dir"]))
    method_name = str(raw["method_name"])
    method_kwargs: dict[str, Any] = dict(raw["method_kwargs"] or {})
    log_path = paths.runs_dir / f"{job_id}.jsonl"

    svc = BridgeService(host_runtime=host_runtime, paths=paths)
    if not svc.ledger.claim_job(job_id, worker_pid=os.getpid(), run_log_path=str(log_path)):
        return 1
    job = svc.ledger.get_job(job_id)
    if job is None:
        return 1
    kind = str(job["kind"])
    started = time.monotonic()

    def _progress(stage_name: str, detail: str = "") -> None:
        append_run_event(log_path, stage_name, detail)
        svc.ledger.update_job(job_id, stage=stage_name)

    def _execute() -> dict[str, Any]:
        fn = getattr(svc, method_name)
        if method_name in ("peer_delegate", "peer_iterate", "peer_elevate"):
            method_kwargs["_progress_cb"] = _progress
        _progress("running", f"正在执行 {method_name}")
        with svc.ledger.track_job_exchange(job_id):
            return fn(**method_kwargs)

    try:
        if kind in _WRITE_JOB_KINDS:
            with _acquire_rw_slot(
                paths.runs_dir,
                on_waiting=lambda: _progress("waiting_slot", "等待本机写沙箱并发空位"),
            ):
                res = _execute()
        else:
            res = _execute()

        dur = int((time.monotonic() - started) * 1000)
        return finish_job(svc.ledger, job, res, dur, log_path=log_path)
    except DriverInvocationError as exc:
        dur = int((time.monotonic() - started) * 1000)
        return fail_job(svc.ledger, job_id, {
            "code": exc.code, "message": redact_secrets(str(exc))[0][:1600],
            "detail": redact_secrets(str(exc.detail))[0][:1600],
        }, dur, log_path=log_path)
    except Exception as exc:
        dur = int((time.monotonic() - started) * 1000)
        return fail_job(svc.ledger, job_id, {
            "code": type(exc).__name__, "message": redact_secrets(str(exc))[0][:1600],
        }, dur, log_path=log_path)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Threadline v5 独立后台任务执行进程")
    parser.add_argument("--spec", required=True, help="0600 任务规格 JSON 路径")
    args = parser.parse_args(argv)
    return run_worker_from_spec(Path(args.spec).expanduser().resolve(strict=True))


if __name__ == "__main__":
    raise SystemExit(main())
