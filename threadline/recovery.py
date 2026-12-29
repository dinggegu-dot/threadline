"""替换文件前留下恢复点。仅在文件和账本均已明确收口时解除保护。"""
from __future__ import annotations

import json
from pathlib import Path
import re
from typing import Any

from .config import atomic_write_private_json


MARKER = ".recovery-required"


def begin(bundle: Path, operation: str, *, rollback: Path | None = None, saved: dict | None = None) -> None:
    state: dict[str, Any] = {"operation": operation}
    if rollback is not None:
        state["rollback"] = rollback.name
        state["before_undo"] = {
            rel: {"sha256": digest, "mode": mode} if digest else None
            for rel, (_, mode, digest) in (saved or {}).items()
        }
    atomic_write_private_json(bundle / MARKER, state)


def finish(bundle: Path) -> list[str]:
    try:
        (bundle / MARKER).unlink(missing_ok=True)
    except OSError:
        # 此时写入已提交。不能把清理错误当作写入失败再试一次。
        return [f"文件和账本已更新，恢复标记未能解除，请人工核对：{bundle}"]
    return []


def protected(bundle: Path) -> bool:
    marker = bundle / MARKER
    return marker.is_symlink() or marker.exists()


def pending(backups: Path) -> dict[str, Path]:
    """目录在私有账本外。只把恢复路径附给已经过项目鉴权的同一工单。"""
    result = {}
    if not backups.is_dir():
        return result
    for bundle in backups.glob("undo-*"):
        if bundle.is_symlink() or not bundle.is_dir() or not protected(bundle):
            continue
        # 名称由本地生成，末段是 mkdtemp 添加的后缀。即使清单损坏也拦住同一 ID。
        known = re.search(r"-(ex-[0-9a-f]{12})-[a-z0-9_]+$", bundle.name)
        if known:
            result[known.group(1)] = bundle
            continue
        manifest = bundle / "manifest.json"
        try:
            if manifest.is_symlink() or not manifest.is_file():
                continue
            data = json.loads(manifest.read_text(encoding="utf-8"))
            ident = data.get("exchange_id") if isinstance(data, dict) else None
            if isinstance(ident, str) and ident and f"-{ident}-" in bundle.name:
                result[ident] = bundle
        except (OSError, ValueError, RecursionError):
            # 受保护的损坏包同样禁止 GC，不能猜测它的归属。
            continue
    return result


def notice(bundle: Path) -> dict[str, Any]:
    return {
        "recovery_required": True, "recovery_path": str(bundle),
        "reason": "上次文件操作尚未确认完成。若没有其他窗口正在写入，请保留恢复包，人工核对文件和账本。",
        "next_action": "inspect_recovery", "can_undo": False,
    }


def require_resolved(bundle: Path | None) -> None:
    if bundle is not None:
        raise ValueError(f"{notice(bundle)['reason']} 恢复包：{bundle}")
