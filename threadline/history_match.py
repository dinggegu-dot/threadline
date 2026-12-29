"""账本和本地会话共用的字面子串匹配。"""
from __future__ import annotations

import json


def ascii_fold_suffices(text: str) -> bool:
    """ASCII 小写与 Unicode 折叠一致时，SQLite 可直接检索这段只写入一次的原文。"""
    return text.isascii() or text.casefold().encode() == text.encode().lower()


class LiteralQuery:
    def __init__(self, query: str):
        self.text = query.strip().casefold()
        self._has_case = self.text.upper() != self.text
        self._encoded = json.dumps(self.text, ensure_ascii=False)[1:-1]

    def response_pattern(self) -> str | None:
        """含 JSON 转义的查询需要核对原文。长模式也交给 Python，避开 LIKE 长度限制。"""
        if len(self.text) > 4096 or self._encoded != self.text:
            return None
        escaped = self.text.replace("!", "!!").replace("%", "!%").replace("_", "!_")
        return f"%{escaped}%"

    def matches(self, text: str) -> bool:
        if not isinstance(text, str) or not self.text:
            return False
        return self.text in text or (self._has_case and self.text in text.casefold())

    def json_candidate(self, raw: str) -> bool:
        """预筛允许多选。JSON 的混合 Unicode 转义需解码后再检查实际可见正文。"""
        if not isinstance(raw, str):
            return False
        if r"\u" in raw or self.matches(raw):
            return True
        return self._encoded != self.text and self._encoded in raw.casefold()

    def matches_response(self, raw: str) -> bool:
        if not self.json_candidate(raw):
            return False
        # 区分正文中的引号、路径、换行和 JSON 自身的分隔符、转义符。
        try:
            pending = [json.loads(raw)]
        except (TypeError, ValueError, RecursionError):
            # 损坏的旧记录仍可通过可见的普通原文定位。
            return self._encoded == self.text and self.matches(raw)
        while pending:
            value = pending.pop()
            if isinstance(value, dict):
                pending.extend(value.values())
            elif isinstance(value, list):
                pending.extend(value)
            elif isinstance(value, str) and self.matches(value):
                return True
        return False
