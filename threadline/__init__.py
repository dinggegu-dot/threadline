"""Threadline — 前店定方案、后厂隔离施工与双层自动监工的多软件原生协同引擎。

v5.0.0 在 100% 兼容 v4 全部 12 项工具与安全红线的基础上，完成核心工作流跃迁：
1. 契约化隔离派单与双层自动监工（peer_delegate / peer_iterate / peer_apply）：
   5+3 施工契约（目标/禁区/文件边界/原样锁死文案/实测命令 + AST 符号切片/实时 AGENTS.md/环境清单），
   底层 Seatbelt 独立跑测试 + 文件越界与文案核验自动打回（累计自动返工 <=2 轮 + 智能熔断）；
2. 统一隔离沙箱（IsolatedWorkspace）：Git 仓库自动挂载只读虚拟环境软链（.venv / node_modules）跑真实测试，
   非 Git 目录（如简历、独立方案文件夹）自动构建 APFS 写时复制隔离区，统一支持多轮返工、沙箱预追平合体测试与 0600 逐文件 undo；
3. 双向长板释放与零冷卡顿：新增 output_mode='prose' 纯原稿通道保住文字活人味，探测缓存过期秒回 + 后台静默刷新，
   脱离父进程的独立后台 Worker，以及 Antigravity always_on 常驻协同规则与父子嵌套仓状态感知。
"""
from __future__ import annotations

import re
import uuid

__version__ = "5.1.0"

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
