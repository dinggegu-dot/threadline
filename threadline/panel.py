"""汇总同一批对端的审阅结果，区分共同提及的位置和单一来源的判断。"""
from __future__ import annotations

from collections import Counter
from typing import Any


def synthesize_panel(
    panelists: list[dict[str, Any]], errors: list[dict[str, str]], *,
    mode: str, norm_depth: str, targets: list[str],
) -> dict[str, Any]:
    file_counter: Counter[str] = Counter()
    file_by_runtime: dict[str, list[str]] = {}
    verdicts: dict[str, str] = {}
    severity_counts: dict[str, dict[str, int]] = {}
    recommended_approaches: dict[str, str] = {}

    for p in panelists:
        rt = str(p.get("audited_by") or p.get("optimized_by") or "")
        engine_files: set[str] = set()
        if mode == "audit":
            rep = p.get("report") or {}
            verdicts[rt] = str(rep.get("verdict") or "unknown")
            sev = {"P0": 0, "P1": 0, "P2": 0}
            for f in rep.get("findings") or []:
                if isinstance(f, dict):
                    s_key = str(f.get("severity") or "")
                    if s_key in sev:
                        sev[s_key] += 1
                    loc = str(f.get("location") or "").split(":")[0].strip()
                    if loc:
                        engine_files.add(loc)
            if not engine_files:
                for vf in rep.get("verified_files") or []:
                    if isinstance(vf, str) and vf.strip():
                        engine_files.add(vf.strip())
            severity_counts[rt] = sev
        else:
            opt = p.get("optimization") or {}
            recommended_approaches[rt] = str(opt.get("recommended_approach") or "")
            for rf in opt.get("referenced_files") or []:
                if isinstance(rf, str) and rf.strip():
                    engine_files.add(rf.strip())
        for ef in engine_files:
            file_counter[ef] += 1
            file_by_runtime.setdefault(ef, []).append(rt)

    consensus_hotspots = [f for f, cnt in file_counter.most_common(10) if cnt >= 2]
    divergent_hotspots = (
        [{"file": f, "flagged_only_by": file_by_runtime[f][0]} for f, cnt in file_counter.most_common(10) if cnt == 1]
        if len(panelists) >= 2 else []
    )
    verdict_set = set(verdicts.values())
    verdict_agreement = (
        "single" if len(verdicts) == 1 else ("unanimous" if len(verdict_set) == 1 else "split")
    ) if verdicts else None

    return {
        "mode": mode,
        "depth": norm_depth,
        "requested_runtimes": targets,
        "succeeded_runtimes": [str(p.get("audited_by") or p.get("optimized_by")) for p in panelists],
        "failed_runtimes": errors,
        "verdicts_by_runtime": verdicts if mode == "audit" else None,
        "verdict_agreement": verdict_agreement,
        "severity_by_runtime": severity_counts if mode == "audit" else None,
        "recommended_by_runtime": recommended_approaches if mode == "optimize" else None,
        "consensus_hotspot_files": consensus_hotspots,
        "divergent_hotspot_files": divergent_hotspots,
    }
