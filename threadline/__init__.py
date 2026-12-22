"""Threadline — 多软件通用原生直连协同总线（Universal Coding-Agent Interop Bus）。

v4.0.0 在严守零套壳 UI、零中转云 API、macOS S2 Seatbelt 与严格项目隔离红线的前提下，
全面升级为 100× 极速直连引擎：
1. 极速本地底座：零拷贝 SQLite WAL 直读、倒序尾部截断、惰性凭据脱敏、(inode,mtime) 签名核验缓存、
   单进程 Git 真相、账本 project_key + FTS5 全文索引与并行多引擎检索；
2. 跨端推理提速与无阻塞协同：小文件智能预内联（带行号与 SHA-256）、原生续聊纯增量 Delta Diff、
   三档 depth（fast / standard / deep）推理路由、反幻觉证据核验与 async_mode 异步后台单（peer_jobs）；
3. 零摩擦日常体验与试改闭环：可选 workspace + 短别名、global 全局记忆与广播、pin upsert/batch_upsert、
   紧凑报文与未读脉冲、Dirty-Aware 隔离试改与带备份安全合入闭环。
"""
from __future__ import annotations

__version__ = "4.0.0"

BUILTIN_RUNTIMES = ("codex", "antigravity", "claude_code", "deepseek")
# 向后兼容旧导出名
RUNTIMES = BUILTIN_RUNTIMES

VALID_DEPTHS = ("fast", "standard", "deep")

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


def runtime_label(runtime: str, custom_labels: dict[str, str] | None = None) -> str:
    norm = normalize_runtime(runtime)
    if custom_labels and norm in custom_labels:
        return custom_labels[norm]
    return RUNTIME_LABELS.get(norm, norm)


def peer_runtime(runtime: str) -> str:
    """向后兼容默认对端推导（多引擎场景优先由 BridgeService 按实时可用性与活跃度动态路由）。"""
    norm = normalize_runtime(runtime)
    if norm == "codex":
        return "antigravity"
    if norm == "antigravity":
        return "codex"
    if norm in BUILTIN_RUNTIMES:
        return "codex"
    raise ValueError(f"Unsupported runtime: {runtime!r}")
