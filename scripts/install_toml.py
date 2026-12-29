"""受限 TOML 1.0 解析与保留原格式的 MCP 表更新，兼容 Python 3.9。"""
from __future__ import annotations

from datetime import date, datetime, time
import re
from typing import NamedTuple


class Token(NamedTuple):
    kind: str
    text: str
    start: int
    end: int


class DocumentError(ValueError):
    pass


_TOKEN = re.compile(
    r'(?P<gap>[ \t]+|\#[^\r\n]*)|(?P<line>\r?\n)|'
    r'(?P<punct>[\[\]{},=.])|(?P<bare>[^ \t\r\n\[\]{},=.#"\']+)'
)
_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_ESCAPES = {"b": "\b", "t": "\t", "n": "\n", "f": "\f", "r": "\r", '"': '"', "\\": "\\"}
_DIGITS = r"(?:0|[1-9](?:_?[0-9])*)"
_NUMBER = re.compile(
    rf"(?:[+-]?(?:{_DIGITS}(?:\.[0-9](?:_?[0-9])*)?(?:[eE][+-]?[0-9](?:_?[0-9])*)?|inf|nan)"
    r"|0x[0-9a-fA-F](?:_?[0-9a-fA-F])*|0o[0-7](?:_?[0-7])*|0b[01](?:_?[01])*)"
)
_DATE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
_TIME = r"[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]+)?"
_DATETIME = re.compile(rf"{_DATE.pattern}[Tt ]{_TIME}(?:[Zz]|[+-][0-9]{{2}}:[0-9]{{2}})?")


def _string(text: str, start: int) -> Token:
    quote = text[start]
    multiline = text.startswith(quote * 3, start)
    i = start + (3 if multiline else 1)
    pieces = []
    while i < len(text):
        char = text[i]
        if char == quote:
            if not multiline:
                return Token("string", "".join(pieces), start, i + 1)
            end = i
            while end < len(text) and text[end] == quote:
                end += 1
            if end - i >= 3:
                if end - i > 5:
                    raise DocumentError("多行字符串结束引号过多")
                return Token("multiline", "".join(pieces) + quote * (end - i - 3), start, end)
        if char == "\\" and quote == '"':
            if multiline:
                continuation = re.match(r"[ \t]*\r?\n[ \t\r\n]*", text[i + 1:])
                if continuation:
                    i += 1 + continuation.end()
                    continue
            escape = text[i + 1:i + 2]
            if escape in _ESCAPES:
                pieces.append(_ESCAPES[escape])
                i += 2
                continue
            if escape in ("u", "U"):
                size = 4 if escape == "u" else 8
                digits = text[i + 2:i + 2 + size]
                if len(digits) == size and re.fullmatch(r"[0-9A-Fa-f]+", digits):
                    point = int(digits, 16)
                    if point <= 0x10ffff and not 0xd800 <= point <= 0xdfff:
                        pieces.append(chr(point))
                        i += size + 2
                        continue
            raise DocumentError("不支持的字符串转义")
        if char in "\r\n":
            if not multiline or (char == "\r" and text[i + 1:i + 2] != "\n"):
                raise DocumentError("字符串内换行不合法")
        elif _CONTROL.fullmatch(char):
            raise DocumentError("字符串含字面控制字符")
        pieces.append(char)
        i += 1
    raise DocumentError("字符串缺少结束引号")


def _tokens(text: str) -> list[Token]:
    tokens = []
    i = 0
    while i < len(text):
        if text[i] in "'\"":
            token = _string(text, i)
            tokens.append(token)
            i = token.end
            continue
        match = _TOKEN.match(text, i)
        if match is None or _CONTROL.search(match[0]):
            raise DocumentError("有无法识别的字符")
        if match.lastgroup != "gap":
            kind = match[0] if match.lastgroup == "punct" else match.lastgroup
            tokens.append(Token(kind, match[0], i, match.end()))
        i = match.end()
    tokens.append(Token("eof", "", i, i))
    return tokens


class Table:
    def __init__(self, declaration: str = "implicit") -> None:
        self.declaration = declaration
        self.children = {}


class Document:
    def __init__(self, text: str) -> None:
        self.text = text
        self.tokens = _tokens(text)
        self.index = 0
        self.root = Table("root")
        self.sections = []
        self.parse()

    @property
    def token(self) -> Token:
        return self.tokens[self.index]

    def take(self, kind: str) -> bool:
        if self.token.kind != kind:
            return False
        self.index += 1
        return True

    def require(self, kind: str) -> None:
        if not self.take(kind):
            raise DocumentError("表头、赋值或集合格式不合法")

    def key(self) -> tuple[str, ...]:
        parts = []
        while True:
            token = self.token
            if not self.take("string"):
                if token.kind != "bare" or not re.fullmatch(r"[A-Za-z_0-9-]+", token.text):
                    raise DocumentError("键名格式不合法")
                self.index += 1
            parts.append(token.text)
            if not self.take("."):
                return tuple(parts)

    def declare_table(self, path: tuple[str, ...], array: bool) -> Table:
        table = self.root
        for key in path[:-1]:
            child = table.children.setdefault(key, Table())
            if isinstance(child, list):
                child = child[-1]
            if not isinstance(child, Table) or child.declaration == "dotted":
                raise DocumentError("表路径与现有值冲突或使用了不支持的点分声明")
            table = child
        existing = table.children.get(path[-1])
        if array:
            if existing is None:
                existing = table.children[path[-1]] = []
            if not isinstance(existing, list):
                raise DocumentError("数组表路径与现有声明冲突")
            member = Table("array")
            existing.append(member)
            return member
        if existing is not None and (not isinstance(existing, Table) or existing.declaration != "implicit"):
            raise DocumentError("同一个表被重复声明")
        member = existing if existing is not None else Table()
        member.declaration = "explicit"
        table.children[path[-1]] = member
        return member

    def assign(self, table: Table, key: tuple[str, ...]) -> None:
        for part in key[:-1]:
            child = table.children.setdefault(part, Table("dotted"))
            if not isinstance(child, Table) or child.declaration != "dotted":
                raise DocumentError("点分键与表或现有值冲突")
            table = child
        if key[-1] in table.children:
            raise DocumentError("同一个键被重复赋值或与表冲突")
        table.children[key[-1]] = True

    def scalar(self) -> None:
        start = self.token.start
        while self.token.kind in ("bare", "."):
            self.index += 1
        end = self.tokens[self.index - 1].end
        value = self.text[start:end]
        if value in ("true", "false") or _NUMBER.fullmatch(value):
            return
        # Python 3.9 的 fromisoformat 接受的分秒位数比 TOML 少。
        value = re.sub(r"\.([0-9]+)", lambda m: "." + (m[1] + "000000")[:6], value)
        try:
            if _DATE.fullmatch(value):
                date.fromisoformat(value)
                return
            if re.fullmatch(_TIME, value):
                time.fromisoformat(value)
                return
            if _DATETIME.fullmatch(value):
                offset = value[-6:]
                if offset[0] in "+-" and (int(offset[1:3]) > 23 or int(offset[4:]) > 59):
                    raise ValueError
                datetime.fromisoformat(re.sub("[Zz]$", "+00:00", value))
                return
        except ValueError:
            pass
        raise DocumentError("不支持的 TOML 值或值格式不合法")

    def value(self, depth: int = 0) -> None:
        if depth > 64:
            raise DocumentError("嵌套值过深")
        if self.take("string") or self.take("multiline"):
            return
        if self.take("["):
            while self.take("line"):
                pass
            while not self.take("]"):
                self.value(depth + 1)
                while self.take("line"):
                    pass
                if self.take("]"):
                    return
                self.require(",")
                while self.take("line"):
                    pass
            return
        if self.take("{"):
            inline = Table()
            start = self.tokens[self.index - 1].start
            if not self.take("}"):
                while True:
                    self.assign(inline, self.key())
                    self.require("=")
                    self.value(depth + 1)
                    if self.take("}"):
                        break
                    self.require(",")
            if "\n" in self.text[start:self.tokens[self.index - 1].end]:
                raise DocumentError("行内表跨行，保留原文件")
            return
        if self.token.kind != "bare":
            raise DocumentError("缺少赋值内容")
        self.scalar()

    def parse(self) -> None:
        scope = ()
        table = self.root
        managed = {("mcp_servers", name) for name in ("threadline", "autoloop_bridge")}
        while self.token.kind != "eof":
            if self.take("line"):
                continue
            indent_end = self.token.start
            start = self.text.rfind("\n", 0, indent_end) + 1
            if self.take("["):
                array = self.token.kind == "[" and self.token.start == self.tokens[self.index - 1].end
                if array:
                    self.require("[")
                scope = self.key()
                self.require("]")
                if array:
                    if self.token.start != self.tokens[self.index - 1].end:
                        raise DocumentError("数组表结束括号格式不合法")
                    self.require("]")
                if scope[:2] in managed and (array or scope[2:] not in ((), ("env",))):
                    raise DocumentError("受管 MCP 服务含不支持的子表或数组表")
                if scope == ("mcp_servers",) and array:
                    raise DocumentError("mcp_servers 须为普通表")
                table = self.declare_table(scope, array)
            else:
                key = self.key()
                absolute = scope + key
                if scope[:2] not in managed and (absolute == ("mcp_servers",) or absolute[:2] in managed):
                    raise DocumentError("受管 MCP 服务使用行内表或点分键声明")
                self.assign(table, key)
                self.require("=")
                self.value()
            if self.token.kind not in ("line", "eof"):
                raise DocumentError("语句结束处有多余字符")
            if scope[:2] in managed:
                tail = self.text[self.tokens[self.index - 1].end:self.token.start].lstrip(" \t")
                comment = ""
                if tail.startswith("#"):
                    newline = self.text[self.token.start:self.token.end]
                    comment = self.text[start:indent_end] + tail + newline
                self.sections.append((start, self.token.end, comment))


def update_codex_toml(text: str, block: str) -> str:
    try:
        import tomllib
    except ImportError:  # macOS 系统 Python 3.9 走下方受限语法检查。
        tomllib = None
    if tomllib is not None:
        tomllib.loads(text)
    original = Document(text)
    newline = "\r\n" if "\r\n" in text else "\n"
    block = block.replace("\n", newline)
    owned = original.sections
    if "".join(text[start:end] for start, end, _ in owned).splitlines() == [
        line for line in block.splitlines() if line
    ]:
        return text
    parts = []
    cursor = 0
    for start, end, comment in owned:
        parts.append(text[cursor:start])
        parts.append(comment)
        cursor = end
    parts.append(text[cursor:])
    kept = "".join(parts)
    # 保留原文件所有未受管字节，只补分隔和注册表。
    if kept and not kept.endswith("\n"):
        kept += newline
    if kept and not kept.endswith(newline * 2):
        kept += newline
    updated = kept + block
    Document(updated)
    if tomllib is not None:
        tomllib.loads(updated)
    return updated
