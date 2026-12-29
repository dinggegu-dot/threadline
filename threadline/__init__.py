"""Threadline 连接本机编程助手，在隔离区内协作、验收和审阅改动。"""
from __future__ import annotations

import re
import uuid

__version__ = "5.2.0"

BUILTIN_RUNTIMES = ("codex", "antigravity", "claude_code", "deepseek")
# 向后兼容旧导出名
RUNTIMES = BUILTIN_RUNTIMES

VALID_DEPTHS = ("fast", "standard", "deep")
VALID_OUTPUT_MODES = ("code", "prose")

SAFE_TASK_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,47}$")

RUNTIME_LABELS: dict[str, str] = {
    "codex": "OpenAI Codex",
    "antigravity": "Google Antigravity",
    "claude_code": "Anthropic Claude Code",
    "deepseek": "DeepSeek Harness",
}

RUNTIME_ALIASES: dict[str, str] = {
    "codex": "codex",
    "openai_codex": "codex",
    "openai-codex": "codex",
    "gpt": "codex",
    "antigravity": "antigravity",
    "agy": "antigravity",
    "claude_code": "claude_code",
    "claude-code": "claude_code",
    "claude": "claude_code",
    "claudecode": "claude_code",
    "deepseek": "deepseek",
    "dsh": "deepseek",
    "deepseek_harness": "deepseek",
    "deepseek-harness": "deepseek",
}


def normalize_runtime(runtime: str) -> str:
    """将常见别名归一化为标准 runtime 标识；自定义引擎原样保留小写标识。"""
    key = str(runtime or "").strip().lower()
    if not key:
        raise ValueError("runtime 不能为空")
    return RUNTIME_ALIASES.get(key, key)


def normalize_depth(depth: str | None) -> str:
    """将速度/深度档位归一化为 fast / standard / deep（默认 standard）。"""
    if not depth:
        return "standard"
    key = str(depth).strip().lower()
    aliases = {
        "fast": "fast",
        "quick": "fast",
        "flash": "fast",
        "low": "fast",
        "standard": "standard",
        "balanced": "standard",
        "default": "standard",
        "medium": "standard",
        "deep": "deep",
        "thorough": "deep",
        "high": "deep",
    }
    if key not in aliases:
        raise ValueError(f"depth 必须为 {VALID_DEPTHS} 之一，收到：{depth!r}")
    return aliases[key]


def normalize_output_mode(mode: str | None) -> str:
    """将输出通道模式归一化为 code（结构化工程契约）或 prose（无 JSON 束缚纯原稿）。"""
    if not mode:
        return "code"
    key = str(mode).strip().lower()
    aliases = {
        "code": "code",
        "json": "code",
        "structured": "code",
        "prose": "prose",
        "markdown": "prose",
        "text": "prose",
        "writing": "prose",
    }
    if key not in aliases:
        raise ValueError(f"output_mode 必须为 {VALID_OUTPUT_MODES} 之一，收到：{mode!r}")
    return aliases[key]


def normalize_task_slug(raw_slug: str | None, fallback_text: str = "") -> str:
    """校验或自动生成可读的工单短标识（小写字母、数字、连字符与下划线，最长 48 字符）。"""
    if raw_slug and str(raw_slug).strip():
        cand = re.sub(r"[^a-z0-9_-]+", "-", str(raw_slug).strip().lower()).strip("-_")
        if cand and cand[0] in "-_":
            cand = "t" + cand
        cand = cand[:48].rstrip("-_")
        if re.fullmatch(r"ex-[0-9a-f]{12}", cand):
            raise ValueError("task_slug 不能使用 exchange_id 的格式，请换一个工单名")
        if cand and cand not in ("latest", "all", "none") and SAFE_TASK_SLUG_RE.fullmatch(cand):
            return cand
        raise ValueError(
            f"task_slug 格式不合法（需为小写字母/数字及 _-，且不能为保留词 latest/all）：{raw_slug!r}"
        )
    ascii_tokens = re.findall(r"[a-z0-9]+", str(fallback_text or "").lower())
    prefix = "-".join(ascii_tokens[:4])[:28].strip("-")
    short_hex = uuid.uuid4().hex[:6]
    if prefix:
        return f"{prefix}-{short_hex}"
    return f"task-{short_hex}"


def runtime_label(runtime: str, custom_labels: dict[str, str] | None = None) -> str:
    norm = normalize_runtime(runtime)
    if custom_labels and norm in custom_labels:
        return custom_labels[norm]
    return RUNTIME_LABELS.get(norm, norm)


def peer_runtime(runtime: str) -> str:
    """向后兼容默认对端推导（多引擎场景优先由 BridgeService 按角色长板与实时可用性动态路由）。"""
    norm = normalize_runtime(runtime)
    if norm == "codex":
        return "antigravity"
    if norm == "antigravity":
        return "codex"
    if norm in BUILTIN_RUNTIMES:
        return "codex"
    raise ValueError(f"Unsupported runtime: {runtime!r}")
