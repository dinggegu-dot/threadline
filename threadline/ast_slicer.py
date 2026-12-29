"""AST 符号级代码切片器、跨文件调用点索引与隔离区运行环境探测器（纯 Python 3.9+ 标准库）。

解决 v4 `build_focus_slices` 从文件第 1 行硬截断 18KB 的盲区：
1. 对小体积文件（<=320 行且 <=14KB）直接内联完整带行号文本与 SHA-256；
2. 对大体积 Python 文件使用标准库 `ast` 抽取全文件类/方法/函数签名行号大纲（Symbol Outline），
   并围绕显式点名的符号（如 `service.py:peer_delegate`）及 Git Diff 变动行，精准截取完整函数/方法窗口；
3. 对大体积非 Python 文本文件（Markdown / TS / JS / Go 等）抽取标题或声明大纲 + Diff Hunk 上下文窗口；
4. 对核心复用或修改符号快速扫描同仓引用行（Callers / References），避免重复造轮子与漏改调用方。
"""
from __future__ import annotations

import ast
import hashlib
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
from typing import Any, Iterable

from .config import is_forbidden_path, redact_secrets


_HUNK_HEADER_RE = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@")
_NON_PY_OUTLINE_RE = re.compile(
    r"^(?:#{1,4}\s+.+|(?:export\s+)?(?:async\s+)?(?:function|class|interface|type|def|fn|struct|enum)\s+[A-Za-z0-9_]+)"
)
_BINARY_SUFFIXES = frozenset({
    ".png", ".jpg", ".jpeg", ".webp", ".gif", ".ico", ".bmp", ".svgz",
    ".pdf", ".zip", ".tar", ".gz", ".bz2", ".xz", ".zst", ".zstd", ".7z", ".rar",
    ".mp3", ".mp4", ".mov", ".wav", ".woff", ".woff2", ".ttf", ".otf",
    ".sqlite", ".db", ".pyc", ".pyo", ".so", ".dylib", ".dll", ".exe", ".bin", ".class", ".o", ".a",
})
_SKIP_DIRS = frozenset({
    ".git", "node_modules", "__pycache__", ".venv", "venv", ".next", "dist", "build", ".cache", ".pytest_cache",
    ".threadline-tmp", ".threadline-pycache", ".threadline-baseline",
})


def _is_text_file(path: Path) -> bool:
    if path.suffix.lower() in _BINARY_SUFFIXES:
        return False
    try:
        with path.open("rb") as fh:
            sample = fh.read(2048)
        return b"\x00" not in sample
    except OSError:
        return False


def parse_file_symbol_spec(raw: str) -> tuple[str, str]:
    """解析 `path/to/file.py:symbol_name` 或纯路径 `path/to/file.py`，返回 (path_part, symbol_name)。"""
    cleaned = str(raw or "").strip()
    if not cleaned:
        return "", ""
    # 兼容路径中无冒号，或末尾 `: identifier`
    m = re.match(r"^(.+?):([A-Za-z_][A-Za-z0-9_.]*)$", cleaned)
    if m:
        return m.group(1).strip(), m.group(2).strip()
    return cleaned, ""


def _git_changed_line_ranges(git_root: Path, rel_path: str) -> list[tuple[int, int]]:
    """通过 `git diff -U0 HEAD -- <rel_path>` 获取目标文件当前脏改动的精确新行号区间。"""
    try:
        res = subprocess.run(
            ["git", "diff", "-U0", "HEAD", "--", rel_path],
            cwd=str(git_root),
            capture_output=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return []
    if res.returncode != 0 or not res.stdout:
        return []
    ranges: list[tuple[int, int]] = []
    for line in res.stdout.decode("utf-8", errors="replace").splitlines():
        m = _HUNK_HEADER_RE.match(line)
        if not m:
            continue
        start = max(1, int(m.group(1)))
        count = int(m.group(2)) if m.group(2) is not None else 1
        end = start + max(1, count) - 1
        ranges.append((start, end))
    return ranges


def _extract_python_ast_index(source: str) -> tuple[list[str], list[dict[str, Any]]]:
    """解析 Python 源码，返回 (紧凑大纲行列表, 符号节点元数据列表)。"""
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return [], []

    outline: list[str] = []
    nodes: list[dict[str, Any]] = []

    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            start = getattr(node, "lineno", 1)
            end = getattr(node, "end_lineno", start)
            prefix = "async def" if isinstance(node, ast.AsyncFunctionDef) else "def"
            outline.append(f"  L{start}-L{end}: {prefix} {node.name}(...)")
            nodes.append({"name": node.name, "qualname": node.name, "kind": "function", "start": start, "end": end})
        elif isinstance(node, ast.ClassDef):
            c_start = getattr(node, "lineno", 1)
            c_end = getattr(node, "end_lineno", c_start)
            methods: list[str] = []
            nodes.append({"name": node.name, "qualname": node.name, "kind": "class", "start": c_start, "end": c_end, "header_end": min(c_end, c_start + 18)})
            for item in node.body:
                if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    m_start = getattr(item, "lineno", c_start)
                    m_end = getattr(item, "end_lineno", m_start)
                    methods.append(f"{item.name}(L{m_start}-{m_end})")
                    nodes.append({
                        "name": item.name,
                        "qualname": f"{node.name}.{item.name}",
                        "kind": "method",
                        "class_start": c_start,
                        "start": m_start,
                        "end": m_end,
                    })
            method_summary = f" -> {', '.join(methods[:14])}{' ...' if len(methods) > 14 else ''}" if methods else ""
            outline.append(f"  L{c_start}-L{c_end}: class {node.name}{method_summary}")

    return outline[:60], nodes


def _merge_line_windows(windows: list[tuple[int, int]], total_lines: int) -> list[tuple[int, int]]:
    if not windows or total_lines <= 0:
        return []
    clamped = sorted((max(1, s), min(total_lines, e)) for s, e in windows if s <= total_lines and e >= 1)
    if not clamped:
        return []
    merged: list[tuple[int, int]] = [clamped[0]]
    for s, e in clamped[1:]:
        prev_s, prev_e = merged[-1]
        if s <= prev_e + 4:
            merged[-1] = (prev_s, max(prev_e, e))
        else:
            merged.append((s, e))
    return merged


def slice_single_file_smart(
    file_path: Path,
    *,
    label: str,
    requested_symbols: Iterable[str] = (),
    changed_ranges: Iterable[tuple[int, int]] = (),
    max_chars: int = 16000,
) -> tuple[str, dict[str, Any], list[str]]:
    """对单文件生成带行号与 SHA-256 的智能切片，返回 (格式化切片文本, manifest, 命中的符号名列表)。"""
    raw_bytes = file_path.read_bytes()
    sha16 = hashlib.sha256(raw_bytes).hexdigest()[:16]
    raw_text = raw_bytes.decode("utf-8", errors="replace")
    safe_text, _ = redact_secrets(raw_text)
    lines = safe_text.splitlines()
    total_lines = len(lines)

    req_syms = [s.strip() for s in requested_symbols if s and s.strip()]
    chg_ranges = list(changed_ranges)

    base_manifest = {"path": label, "abs_path": str(file_path), "sha256": sha16}
    source_line_count = len(raw_text.splitlines())
    if total_lines != source_line_count:
        # 多行凭据集体脱敏后不能沿用错位的源文件行号。
        header = f"### 文件: {label}（多行内容已脱敏，行号不可用）"
        block = (header + "\n" + safe_text)[:max_chars] if len(header) <= max_chars else ""
        return block, {
            **base_manifest, "lines": source_line_count, "mode": "redacted", "complete": False, "line_ranges": [],
        }, []

    # 小文件直接全量带行号内联，文件头也计入发送预算。
    full_numbered = "\n".join(f"{i + 1}: {ln}" for i, ln in enumerate(lines))
    full_block = (
        f"### 文件: {label} (sha256={sha16}, lines={total_lines}, mode=full, complete=yes)\n"
        f"{full_numbered}"
    )
    if total_lines <= 320 and len(full_block) <= min(14000, max_chars):
        return full_block, {
            **base_manifest, "lines": total_lines, "mode": "full", "complete": True,
            "line_ranges": [(1, total_lines)] if total_lines else [],
        }, req_syms

    matched_symbols: list[str] = []
    windows: list[tuple[int, int]] = []
    outline_lines: list[str] = []

    if file_path.suffix.lower() == ".py":
        outline_lines, ast_nodes = _extract_python_ast_index(safe_text)
        # 1. 保留文件头部 import 与常量区（前 35 行）
        windows.append((1, min(total_lines, 35)))

        # 2. 匹配显式点名符号
        for sym in req_syms:
            for node in ast_nodes:
                if sym in (node["name"], node["qualname"]):
                    matched_symbols.append(node["name"])
                    if node["kind"] == "method" and node.get("class_start"):
                        windows.append((node["class_start"], min(total_lines, node["class_start"] + 6)))
                    span = node["end"] - node["start"]
                    if span <= 140:
                        windows.append((max(1, node["start"] - 2), node["end"]))
                    else:
                        windows.append((max(1, node["start"] - 2), min(total_lines, node["start"] + 120)))

        # 3. 匹配 Git Diff 改动行所属的 AST 函数/方法
        for c_start, c_end in chg_ranges:
            enclosing = [
                n for n in ast_nodes
                if n["kind"] in ("function", "method") and n["start"] <= c_end and n["end"] >= c_start
            ]
            if enclosing:
                for node in enclosing:
                    if node["name"] not in matched_symbols:
                        matched_symbols.append(node["name"])
                    span = node["end"] - node["start"]
                    if span <= 130:
                        windows.append((max(1, node["start"] - 2), node["end"]))
                    else:
                        windows.append((node["start"], min(total_lines, node["start"] + 12)))
                        windows.append((max(1, c_start - 25), min(total_lines, c_end + 30)))
            else:
                windows.append((max(1, c_start - 25), min(total_lines, c_end + 25)))

        # 若既无点名符号又无脏改动，附带文件尾部最新方法区避免只看头部
        if not req_syms and not chg_ranges and total_lines > 80:
            windows.append((max(1, total_lines - 85), total_lines))
    else:
        # 非 Python 大文件：抽标题/声明大纲 + 改动窗口
        for idx, ln in enumerate(lines):
            if _NON_PY_OUTLINE_RE.match(ln.strip()):
                outline_lines.append(f"  L{idx + 1}: {ln.strip()[:100]}")
                if len(outline_lines) >= 45:
                    break
        windows.append((1, min(total_lines, 40)))
        for sym in req_syms:
            sym_low = sym.lower()
            for idx, ln in enumerate(lines):
                if sym_low in ln.lower():
                    matched_symbols.append(sym)
                    windows.append((max(1, idx + 1 - 12), min(total_lines, idx + 1 + 38)))
                    break
        for c_start, c_end in chg_ranges:
            windows.append((max(1, c_start - 25), min(total_lines, c_end + 25)))
        if not req_syms and not chg_ranges and total_lines > 90:
            windows.append((max(1, total_lines - 70), total_lines))

    merged_wins = _merge_line_windows(windows, total_lines)
    parts: list[str] = [
        f"### 文件: {label} (sha256={sha16}, lines={total_lines}, mode=ast_smart_slice, complete=partial)"
    ]
    if outline_lines:
        outline = "[符号/结构大纲]\n" + "\n".join(outline_lines)
        if len(outline) + len(parts[0]) + 200 <= max_chars:
            parts.append(outline)

    used = sum(len(p) + 1 for p in parts) - 1
    line_ranges = []
    for w_start, w_end in merged_wins:
        # 只登记确实发送的完整源代码行。剩余预算不足时停止整个窗口。
        body = []
        width = len(f"[切片 L{w_start}-L{w_end}]") + 1
        for ln_no in range(w_start, w_end + 1):
            numbered = f"{ln_no}: {lines[ln_no - 1]}"
            if used + width + len(numbered) + 1 > max_chars:
                break
            body.append(numbered)
            width += len(numbered) + 1
        if not body:
            break
        sent_end = w_start + len(body) - 1
        block = f"[切片 L{w_start}-L{sent_end}]\n" + "\n".join(body)
        parts.append(block)
        used += len(block) + 1
        line_ranges.append((w_start, sent_end))
        if sent_end < w_end:
            break

    block = "\n".join(parts) if len(parts[0]) <= max_chars else ""
    return block, {
        **base_manifest, "lines": total_lines, "mode": "ast_smart_slice", "complete": False,
        "symbols": matched_symbols[:12], "line_ranges": line_ranges,
    }, matched_symbols


def find_symbol_references(
    root: Path,
    symbols: Iterable[str],
    *,
    home: Path | None = None,
    max_hits: int = 10,
    max_files_scanned: int = 450,
) -> list[str]:
    """在工作区内极速检索目标符号的跨文件调用点（字节级预筛，跳过大文件与依赖目录）。"""
    clean_syms = [
        s.split(".")[-1].strip()
        for s in symbols
        if s and len(s.split(".")[-1].strip()) >= 4 and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", s.split(".")[-1].strip())
    ]
    unique_syms = list(dict.fromkeys(clean_syms))[:5]
    if not unique_syms:
        return []

    patterns = [(sym, sym.encode("utf-8"), re.compile(rf"\b{re.escape(sym)}\b")) for sym in unique_syms]
    hits: list[str] = []
    scanned = 0
    root_resolved = root.resolve()

    for dirpath, dirnames, filenames in os.walk(root_resolved):
        dirnames[:] = [
            d for d in dirnames
            if d not in _SKIP_DIRS and not d.startswith(".") and not d.startswith(".venv")
        ]
        cur_dir = Path(dirpath)
        for fname in sorted(filenames):
            if fname.startswith(".") or Path(fname).suffix.lower() in _BINARY_SUFFIXES:
                continue
            scanned += 1
            if scanned > max_files_scanned or len(hits) >= max_hits:
                break
            fp = cur_dir / fname
            try:
                if fp.is_symlink() or is_forbidden_path(fp, home=home):
                    continue
                st = fp.lstat()
                if not stat.S_ISREG(st.st_mode) or st.st_size > 256 * 1024:
                    continue
                raw = fp.read_bytes()
            except OSError:
                continue
            if not any(b_tok in raw for _, b_tok, _ in patterns):
                continue
            text = raw.decode("utf-8", errors="replace")
            rel = str(fp.relative_to(root_resolved))
            for idx, ln in enumerate(text.splitlines()):
                for _, _, regex in patterns:
                    if regex.search(ln):
                        safe_ln, _ = redact_secrets(ln.strip()[:140])
                        hits.append(f"- {rel}:{idx + 1}: {safe_ln}")
                        break
                if len(hits) >= max_hits:
                    break
        if scanned > max_files_scanned or len(hits) >= max_hits:
            break
    return hits


def build_smart_context_slices(
    workspace: Path,
    *,
    focus_files: Iterable[str | Path] = (),
    touch_files: Iterable[str] = (),
    must_reuse: Iterable[str] = (),
    dirty_files: list[dict[str, Any]] | None = None,
    git_root: Path | None = None,
    home: Path | None = None,
    max_total_chars: int = 34000,
    max_file_chars: int = 16000,
) -> tuple[str, list[dict[str, Any]]]:
    """统一组装支持 AST 符号大纲、Diff Hunk 定位与跨文件调用引用的高信噪比预内联切片。"""
    ws_resolved = workspace.resolve()
    base_root = (git_root or ws_resolved).resolve()

    # file_path -> [requested_symbol, ...]
    ordered_files: list[Path] = []
    symbols_by_file: dict[Path, list[str]] = {}
    explicit_syms_for_grep: list[str] = []

    def _register(raw_entry: str | Path, *, explicit=False) -> None:
        raw_str = str(raw_entry).strip()
        if not raw_str:
            return
        p_part, sym_part = parse_file_symbol_spec(raw_str)
        if not p_part:
            return
        cand = Path(p_part).expanduser()
        if not cand.is_absolute():
            cand_ws = (ws_resolved / cand)
            cand = cand_ws if cand_ws.exists() else (base_root / cand)
        try:
            rp = cand.resolve()
        except OSError:
            return
        if not explicit and base_root not in rp.parents:
            return
        if is_forbidden_path(rp, home=home):
            return
        if rp.is_file() and _is_text_file(rp):
            if rp not in symbols_by_file:
                symbols_by_file[rp] = []
                ordered_files.append(rp)
            if sym_part and sym_part not in symbols_by_file[rp]:
                symbols_by_file[rp].append(sym_part)
                explicit_syms_for_grep.append(sym_part)

    for item in must_reuse:
        _register(item)
    for item in touch_files:
        _register(item)
    for item in focus_files:
        _register(item, explicit=True)
    for df in (dirty_files or [])[:12]:
        rel = str(df.get("path") or "")
        if rel:
            _register(base_root / rel)

    if not ordered_files:
        return "", []

    blocks: list[str] = []
    manifest: list[dict[str, Any]] = []
    discovered_syms: list[str] = list(explicit_syms_for_grep)
    used_chars = 0

    for rp in ordered_files:
        if used_chars >= max_total_chars:
            break
        try:
            if rp.stat().st_size > 512 * 1024:
                continue
        except OSError:
            continue
        try:
            label = str(rp.relative_to(ws_resolved))
        except ValueError:
            # 两个工作区可能有同名文件。显示绝对路径可直接用于审阅定位。
            label = str(rp)

        chg_ranges: list[tuple[int, int]] = []
        if git_root is not None:
            try:
                git_rel = str(rp.relative_to(git_root.resolve()))
                chg_ranges = _git_changed_line_ranges(git_root.resolve(), git_rel)
            except ValueError:
                chg_ranges = []

        separator_chars = 2 if blocks else 0
        rem = min(max_file_chars, max_total_chars - used_chars - separator_chars)
        if rem < 400:
            break
        try:
            block_txt, meta, hit_syms = slice_single_file_smart(
                rp,
                label=label,
                requested_symbols=symbols_by_file.get(rp) or (),
                changed_ranges=chg_ranges,
                max_chars=rem,
            )
        except OSError:
            continue
        if not block_txt:
            continue
        blocks.append(block_txt)
        manifest.append(meta)
        for s in hit_syms:
            if s not in discovered_syms:
                discovered_syms.append(s)
        used_chars += separator_chars + len(block_txt)

    if discovered_syms and (max_total_chars - used_chars) > 800:
        ref_lines = find_symbol_references(base_root, discovered_syms, home=home, max_hits=10)
        if ref_lines:
            refs = "### 同仓关键符号调用/引用索引\n" + "\n".join(ref_lines)
            if len(refs) + used_chars + 2 <= max_total_chars:
                blocks.append(refs)

    return "\n\n".join(blocks), manifest


def detect_sandbox_env_manifest(
    sandbox_root: Path,
    *,
    hydrated_links: list[dict[str, str]] | None = None,
    tmp_dir: Path | None = None,
) -> str:
    """生成隔离沙箱内的确定性运行环境清单，免除执行端开局盲探环境。"""
    py_candidates = [
        sandbox_root / ".venv" / "bin" / "python3",
        sandbox_root / "venv" / "bin" / "python3",
    ]
    for item in hydrated_links or []:
        rel = item.get("rel_path") or ""
        if rel.startswith(".venv") or rel == "venv":
            py_candidates.insert(0, sandbox_root / rel / "bin" / "python3")

    chosen_py = sys.executable
    for cand in py_candidates:
        if cand.exists():
            chosen_py = str(cand)
            break

    hydrated_names = [item.get("rel_path", "") for item in (hydrated_links or []) if item.get("rel_path")]
    hydrated_note = f"已挂载只读运行依赖软链：{', '.join(hydrated_names)}" if hydrated_names else "无外部虚拟环境软链（使用系统标准库环境）"
    tmp_note = str(tmp_dir or (sandbox_root / ".threadline-tmp"))
    return (
        f"- 隔离工作目录：{sandbox_root}\n"
        f"- 推荐 Python 解释器：{chosen_py}（{hydrated_note}）\n"
        f"- 沙箱边界：仅当前隔离目录与专属 TMPDIR（{tmp_note}）可写，主工作区只读锁死，禁外网连接。"
    )
