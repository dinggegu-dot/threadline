"""极轻无头 Chrome 视觉与 DOM 探针（纯 Python 3.9+ 标准库 CDP 直连 · 阅后即焚零残留）。

核心设计准则：
1. 零项目依赖污染：不向用户项目安装 Playwright / Puppeteer 或任何 npm 包，直接复用本机正式 Google Chrome；
2. 单页一次采齐三态（低负载）：仅输出 2 张 1x 紧凑截图（桌面 1280x800 + 窄屏 390x844），并在同一页面会话内用 15ms JS 脚本完成
   `console.error` / 未捕获异常 / 404 资源 / 横向溢出 / `prefers-reduced-motion: reduce` 关闭动效可见性断言；
3. 阅后即焚零垃圾：Chrome 临时 `--user-data-dir` 与任何临时预览服务均以独立进程组（`start_new_session=True`）启动，
   在 `finally` 块内当场 `killpg` 连根收割并 `rmtree` 物理删除浏览器缓存目录，主工作区与 `/tmp` 零字节残留。
"""
from __future__ import annotations

import base64
from contextlib import contextmanager
import functools
import hashlib
from http.client import HTTPConnection, HTTPException
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import shutil
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any, Iterator
from urllib.parse import quote, urlparse

from .config import redact_secrets
from .sandbox import _build_verify_seatbelt_policy


_SANDBOX_EXEC = Path("/usr/bin/sandbox-exec")
_DEFAULT_CHROME_CANDIDATES = (
    Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"),
    Path("/Applications/Google Chrome Canary.app/Contents/MacOS/Google Chrome Canary"),
    Path("/Applications/Chromium.app/Contents/MacOS/Chromium"),
)


def find_chrome_executable() -> Path | None:
    override = os.environ.get("THREADLINE_CHROME_EXECUTABLE", "").strip()
    if override:
        p = Path(override).expanduser()
        return p if p.is_file() and os.access(p, os.X_OK) else None
    for cand in _DEFAULT_CHROME_CANDIDATES:
        if cand.is_file() and os.access(cand, os.X_OK):
            return cand
    which_hit = shutil.which("google-chrome") or shutil.which("chromium")
    return Path(which_hit) if which_hit else None


def _pick_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        return int(s.getsockname()[1])


def _wait_tcp_ready(port: int, *, timeout_sec: float = 10.0, proc: subprocess.Popen[bytes] | None = None) -> bool:
    deadline = time.monotonic() + timeout_sec
    while time.monotonic() < deadline:
        if proc is not None and proc.poll() is not None:
            return False
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.35):
                return True
        except OSError:
            time.sleep(0.12)
    return False


def _kill_process_group(proc: subprocess.Popen[Any] | None) -> None:
    """按进程组连根收割子进程树，绝不留孤儿 node / python / chrome 辅助进程。"""
    if proc is None:
        return
    # start_new_session=True 保证 PGID 等于初始 PID。即使组长已被 poll 回收，
    # 仍须清理该组的预览服务子进程，不再通过 getpgid 查询已退出的组长。
    pgid = proc.pid
    if pgid <= 1 or pgid == os.getpgrp():
        raise RuntimeError("预览进程未处于独立进程组")
    try:
        for sig, grace in ((signal.SIGTERM, 0.5), (signal.SIGKILL, 0.25)):
            deadline = time.monotonic() + grace
            sent = False
            while True:
                proc.poll()
                try:
                    if not sent:
                        os.killpg(pgid, sig)
                        sent = True
                    os.killpg(pgid, 0)
                except PermissionError:
                    # macOS 回收退出中的子进程时，组探测可能短暂返回 EPERM。
                    # 仅在本轮宽限期内复查，持续权限错误仍需报告。
                    if time.monotonic() >= deadline:
                        raise
                if time.monotonic() >= deadline:
                    break
                time.sleep(0.025)
        raise TimeoutError("预览进程组未在清理期限内退出")
    except ProcessLookupError:
        pass
    finally:
        proc.wait(timeout=1)


def _remaining(deadline: float) -> float:
    seconds = deadline - time.monotonic()
    if seconds <= 0:
        raise socket.timeout("视觉探针超时")
    return seconds


# ---------------------------------------------------------------------------
# 极简 RFC 6455 本地回环 WebSocket 客户端（纯标准库，支持 >64KB 截图帧）
# ---------------------------------------------------------------------------

_MAX_CDP_MESSAGE = 8 * 1024 * 1024


class _LocalCdpSocket:
    def __init__(self, ws_url: str, *, timeout: float = 10.0):
        parsed = urlparse(ws_url)
        if parsed.scheme != "ws" or parsed.hostname != "127.0.0.1" or parsed.username is not None:
            raise ValueError("仅允许本机 CDP WebSocket")
        host = parsed.hostname
        port = parsed.port or 80
        path = parsed.path or "/"
        if parsed.query:
            path = f"{path}?{parsed.query}"

        self.deadline = float("inf")
        self._deadline = time.monotonic() + timeout
        self._sock = socket.create_connection((host, port), timeout=timeout)
        try:
            self._handshake(host, port, path)
        except BaseException:
            self.close()
            raise

    def _handshake(self, host: str, port: int, path: str) -> None:
        self._sock.settimeout(_remaining(self._deadline))
        raw_key = base64.b64encode(os.urandom(16)).decode("ascii")
        req = (
            f"GET {path} HTTP/1.1\r\n"
            f"Host: {host}:{port}\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {raw_key}\r\n"
            "Sec-WebSocket-Version: 13\r\n\r\n"
        )
        self._sock.sendall(req.encode("ascii"))
        header_buf = b""
        while b"\r\n\r\n" not in header_buf:
            if len(header_buf) >= 16384:
                raise RuntimeError("CDP 握手头过大")
            self._sock.settimeout(_remaining(self._deadline))
            chunk = self._sock.recv(4096)
            if not chunk:
                raise RuntimeError("CDP WebSocket 握手提前断开")
            header_buf += chunk
        head_part, leftover = header_buf.split(b"\r\n\r\n", 1)
        if b" 101 " not in head_part.splitlines()[0]:
            raise RuntimeError(f"CDP WebSocket 握手失败：{head_part[:120]!r}")
        expected_accept = base64.b64encode(
            hashlib.sha1((raw_key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode("ascii")).digest()
        )
        if expected_accept not in head_part:
            raise RuntimeError("CDP WebSocket Sec-WebSocket-Accept 校验失败")
        self._rx_buf = bytearray(leftover)
        self._fragments = bytearray()
        self._parts = 0
        self._next_id = 1
        self.events: list[dict[str, Any]] = []

    def close(self) -> None:
        try:
            self._sock.close()
        except OSError:
            pass

    def _ensure(self, n: int) -> None:
        # 收齐完整帧才移动缓冲区。drain_events 超时后 call 能继续读取同一帧。
        while len(self._rx_buf) < n:
            self._sock.settimeout(_remaining(self._deadline))
            chunk = self._sock.recv(65536)
            if not chunk:
                raise EOFError("CDP WebSocket 读取中断")
            self._rx_buf.extend(chunk)

    def _send_frame(self, payload: bytes, opcode: int = 0x1) -> None:
        mask_key = os.urandom(4)
        length = len(payload)
        header = bytearray([0x80 | (opcode & 0x0F)])
        if length <= 125:
            header.append(0x80 | length)
        elif length <= 65535:
            header.append(0x80 | 126)
            header.extend(struct.pack("!H", length))
        else:
            header.append(0x80 | 127)
            header.extend(struct.pack("!Q", length))
        header.extend(mask_key)
        masked = bytes(b ^ mask_key[i & 3] for i, b in enumerate(payload))
        self._sock.settimeout(_remaining(self._deadline))
        self._sock.sendall(bytes(header) + masked)

    def _recv_message(self) -> str:
        while True:
            _remaining(self._deadline)
            self._ensure(2)
            b0, b1 = self._rx_buf[:2]
            fin, opcode = bool(b0 & 0x80), b0 & 15
            if b0 & 0x70 or b1 & 0x80 or opcode not in (0, 1, 8, 9, 10):
                raise RuntimeError("无效 CDP 帧")
            length, offset = b1, 2
            if length >= 126:
                offset = 4 if length == 126 else 10
                self._ensure(offset)
                length = int.from_bytes(self._rx_buf[2:offset], "big")
            if opcode >= 8:
                if not fin or length > 125:
                    raise RuntimeError("无效 CDP 控制帧")
            elif (opcode == 0) != bool(self._parts):
                raise RuntimeError("CDP 分片顺序错误")
            elif len(self._fragments) + length > _MAX_CDP_MESSAGE or self._parts >= 4096:
                raise RuntimeError("CDP 消息过大")
            self._ensure(offset + length)
            data = self._rx_buf[offset:offset + length]
            del self._rx_buf[:offset + length]
            if opcode == 8:
                raise EOFError("CDP WebSocket 已关闭")
            if opcode == 9:
                self._send_frame(data, opcode=10)
                continue
            if opcode == 10:
                continue
            self._fragments.extend(data)
            self._parts += 1
            if fin:
                message = self._fragments.decode("utf-8")
                self._fragments.clear()
                self._parts = 0
                return message

    def _record(self, msg: dict[str, Any]) -> None:
        # 只保留判定门禁所需的错误，避免网络响应头、请求体与运行时对象在内存中累积。
        if len(self.events) >= 64:
            return
        method = msg["method"]
        params = msg.get("params") or {}
        if method == "Network.responseReceived":
            response = params.get("response") or {}
            status = int(response.get("status") or 0)
            url = str(response.get("url") or "").split("?", 1)[0]
            if status < 400 or url.endswith("/favicon.ico"):
                return
            params = {"response": {"status": status, "url": redact_secrets(url[-100:])[0]}}
        else:
            if method == "Runtime.exceptionThrown":
                details = params.get("exceptionDetails") or {}
                text = (details.get("exception") or {}).get("description") or details.get("text")
            elif method == "Runtime.consoleAPICalled" and params.get("type") == "error":
                text = " ".join(str(a.get("value") or a.get("description") or "")[:220]
                                for a in (params.get("args") or [])[:10] if isinstance(a, dict))
            elif method == "Log.entryAdded":
                entry = params.get("entry") or {}
                if entry.get("level") != "error" or entry.get("source") == "network":
                    return
                text = entry.get("text")
            else:
                return
            method = "Runtime.exceptionThrown"
            params = {"exceptionDetails": {"text": str(text or "JS error")[:220]}}
        self.events.append({"method": method, "params": params})

    def call(self, method: str, params: dict[str, Any] | None = None, *, timeout: float = 10.0) -> dict[str, Any]:
        req_id = self._next_id
        self._next_id += 1
        pkt = json.dumps({"id": req_id, "method": method, "params": params or {}}, ensure_ascii=False).encode("utf-8")
        self._deadline = min(self.deadline, time.monotonic() + timeout)
        self._send_frame(pkt)
        while time.monotonic() < self._deadline:
            raw = self._recv_message()
            msg = json.loads(raw)
            if msg.get("id") == req_id:
                if "error" in msg:
                    error, _ = redact_secrets(str(msg["error"])[:300])
                    raise RuntimeError(f"CDP {method} 错误：{error}")
                return dict(msg.get("result") or {})
            if "method" in msg:
                self._record(msg)
        raise TimeoutError(f"CDP {method} 超时")

    def drain_events(self, duration_sec: float = 0.25, *, stop_on_event: str = "") -> None:
        self._deadline = min(self.deadline, time.monotonic() + duration_sec)
        while time.monotonic() < self._deadline:
            try:
                raw = self._recv_message()
            except socket.timeout:
                break
            try:
                msg = json.loads(raw)
            except ValueError:
                continue
            if "method" in msg:
                self._record(msg)
                if stop_on_event and msg["method"] == stop_on_event:
                    return


# ---------------------------------------------------------------------------
# 自适应三类网页预览入口启动器（静态 HTML / Python Web / Node 前端，用完即毁）
# ---------------------------------------------------------------------------

class NoPreviewEntry(ValueError):
    """没有可识别的网页入口时，上游可降级为纯文本处理。"""


class _QuietStaticHandler(SimpleHTTPRequestHandler):
    timeout = 3.0

    def translate_path(self, path: str) -> str:
        candidate = Path(super().translate_path(path))
        root = Path(self.directory)
        # 禁止目录列表、隐藏文件与指向隔离区外的水合链接。
        if candidate.is_dir():
            candidate /= "index.html"
        if (any(part.startswith(".") for part in candidate.relative_to(root).parts)
                or candidate.resolve() != candidate or not candidate.is_file()):
            return os.devnull + "/unavailable"
        return str(candidate)

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        return


def _infer_preview_spec(exec_cwd: Path, entry: str) -> tuple[str, str, Path]:
    """推断网页启动模式：返回 (mode: 'url'|'static'|'cmd', target_or_cmd, static_root)。"""
    cleaned = str(entry or "").strip()
    exec_cwd = exec_cwd.resolve(strict=True)
    if "://" in cleaned.split(" ", 1)[0]:
        parsed = urlparse(cleaned)
        if (parsed.scheme != "http" or parsed.hostname not in ("127.0.0.1", "localhost")
                or parsed.username is not None or "\\" in cleaned):
            raise ValueError("预览 URL 仅允许本机回环地址")
        return "url", cleaned, exec_cwd

    if cleaned.endswith((".html", ".htm")):
        html_p = (exec_cwd / cleaned).resolve()
        if exec_cwd not in html_p.parents or not html_p.is_file():
            raise ValueError("HTML 入口必须位于隔离区内")
        return "static", "/" + quote(str(html_p.relative_to(exec_cwd))), exec_cwd

    if cleaned:
        return "cmd", cleaned, exec_cwd

    # 未显式传 entry 时自动探测：1) package.json 前端工程 -> 2) 静态 index.html -> 3) Python FastAPI/Flask
    pkg_json = exec_cwd / "package.json"
    if pkg_json.is_file() and pkg_json.resolve() == pkg_json and pkg_json.stat().st_size <= 1048576:
        try:
            pkg = json.loads(pkg_json.read_text(encoding="utf-8", errors="replace"))
            scripts = (pkg.get("scripts") or {}) if isinstance(pkg, dict) else {}
            dev_script = str(scripts.get("dev") or scripts.get("start") or "")
            if "vite" in dev_script:
                return "cmd", "npx vite --host 127.0.0.1 --port {port} --strictPort", exec_cwd
            if "next" in dev_script:
                return "cmd", "npx next dev -H 127.0.0.1 -p {port}", exec_cwd
            if dev_script:
                return "cmd", "PORT={port} HOST=127.0.0.1 BROWSER=none npm run dev", exec_cwd
        except (OSError, ValueError):
            pass

    for rel_html in ("index.html", "public/index.html", "dist/index.html", "web/index.html"):
        cand = exec_cwd / rel_html
        if cand.is_file() and cand.resolve() == cand:
            return "static", f"/{rel_html}", exec_cwd

    for py_name in ("app.py", "main.py", "server.py"):
        py_f = exec_cwd / py_name
        if py_f.is_file() and py_f.resolve() == py_f:
            try:
                with py_f.open(encoding="utf-8", errors="replace") as stream:
                    src = stream.read(8000)
            except OSError:
                continue
            mod = py_f.stem
            if "FastAPI(" in src:
                return "cmd", f"python3 -m uvicorn {mod}:app --host 127.0.0.1 --port {{port}}", exec_cwd
            if "Flask(" in src:
                return "cmd", f"python3 -m flask --app {mod} run --host 127.0.0.1 --port {{port}}", exec_cwd

    raise NoPreviewEntry(
        f"未能在目录 {exec_cwd} 自动识别网页预览入口（未找到 index.html、package.json dev 脚本或 FastAPI/Flask 入口），请显式传入 entry。"
    )


@contextmanager
def _ephemeral_preview_url(
    exec_cwd: Path,
    entry: str,
    *,
    sandbox_meta: dict[str, Any] | None = None,
    home: Path | None = None,
    deadline: float = float("inf"),
) -> Iterator[str]:
    """在隔离沙箱内按需临时挂载本地页面预览 URL，退出上下文瞬间 100% 释放端口与进程组。"""
    meta = sandbox_meta or {}
    sb_root = Path(meta.get("sandbox_root") or exec_cwd).absolute()
    if sb_root.resolve(strict=True) != sb_root or not exec_cwd.resolve(strict=True).is_relative_to(sb_root):
        raise ValueError("预览目录已离开隔离区")
    mode, target_or_cmd, static_root = _infer_preview_spec(exec_cwd, entry)
    if mode == "url":
        yield target_or_cmd
        return

    if mode == "static":
        handler = functools.partial(_QuietStaticHandler, directory=str(static_root))
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        port = int(httpd.server_address[1])
        t = threading.Thread(target=httpd.serve_forever, daemon=True, name="tl-static-preview")
        try:
            t.start()
            yield f"http://127.0.0.1:{port}{target_or_cmd}"
        finally:
            if t.is_alive():
                httpd.shutdown()
                t.join(timeout=1)
            httpd.server_close()
        return

    # 动态进程服务：使用隔离环境变量 + 独立进程组启动，完事立即连根 killpg
    port = _pick_free_port()
    cmd_str = target_or_cmd.replace("{port}", str(port))
    if sys.platform != "darwin" or not _SANDBOX_EXEC.is_file():
        raise RuntimeError("动态预览要求 macOS Seatbelt")
    extra_bins: list[str] = []
    for item in meta.get("hydrated_links") or []:
        rel = item.get("rel_path") or ""
        if rel:
            for sub in ("bin", ".bin"):
                bp = sb_root / rel / sub
                if bp.is_dir():
                    extra_bins.append(str(bp))
    base_path = os.environ.get("PATH", "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin")
    env = {
        "PATH": (":".join([*extra_bins, base_path]) if extra_bins else base_path),
        "THREADLINE_DEPTH": "1",
        "npm_config_offline": "true",
        "PORT": str(port),
        "HOST": "127.0.0.1",
        "BROWSER": "none",
        "CI": "1",
        "PYTHONDONTWRITEBYTECODE": "1",
    }
    # 动态入口与自动发现的 npm 脚本均属于待验代码，复用验收阶段的系统隔离策略。
    with tempfile.TemporaryDirectory(prefix="tl-preview-") as temp:
        staging = Path(temp).resolve()
        env.update(HOME=str(staging), TMPDIR=str(staging))
        policy = _build_verify_seatbelt_policy(
            sb_root, staging, home=home or Path.home(),
            primary_root=Path(meta.get("primary_root") or sb_root),
            hydrated_targets=[],
        )
        proc = subprocess.Popen(
            [str(_SANDBOX_EXEC), "-p", policy, "/bin/sh", "-c", cmd_str],
            cwd=str(exec_cwd),
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        try:
            if not _wait_tcp_ready(port, timeout_sec=min(12.0, _remaining(deadline)), proc=proc):
                raise RuntimeError(f"本地预览服务启动失败或未监听端口 {port}")
            # 端口探测和绑定之间可能被其他软件抢占，只接受本次进程组的监听器。
            owner = subprocess.run(
                ["/usr/sbin/lsof", "-nP", "-t", "-a", "-g", str(proc.pid),
                 "-iTCP:" + str(port), "-sTCP:LISTEN"],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                timeout=min(2.0, _remaining(deadline)), check=False,
            )
            if owner.returncode or proc.poll() is not None:
                raise RuntimeError("预览端口不属于本次进程组")
            yield f"http://127.0.0.1:{port}/"
        finally:
            _kill_process_group(proc)


# ---------------------------------------------------------------------------
# DOM 视觉与交互健康度一次性评估脚本（15ms 完成溢出、空屏、无标签控件与关动效可见性体检）
# ---------------------------------------------------------------------------

_DOM_AUDIT_JS = """
(() => {
  const docEl = document.documentElement;
  const body = document.body;
  const vw = window.innerWidth || 1;
  const vh = window.innerHeight || 1;
  const scrollW = Math.max(docEl ? docEl.scrollWidth : 0, body ? body.scrollWidth : 0);
  const overflowPx = Math.max(0, Math.round(scrollW - vw));

  const visibleText = (body ? body.innerText : "") || "";
  const trimmedText = visibleText.replace(/\\s+/g, " ").trim();

  const interactives = Array.from(document.querySelectorAll('button, a[href], input, select, textarea, [role="button"]'));
  let visibleInteractives = 0;
  let unlabeledInteractives = 0;
  let clippedControls = 0;

  for (const el of interactives.slice(0, 120)) {
    const st = window.getComputedStyle(el);
    const rect = el.getBoundingClientRect();
    if (st.display === "none" || st.visibility === "hidden" || parseFloat(st.opacity || "1") < 0.05 || rect.width < 2 || rect.height < 2) {
      continue;
    }
    visibleInteractives += 1;
    if (rect.right > vw + 4 || rect.left < -4) {
      clippedControls += 1;
    }
    const label = (
      el.innerText ||
      el.getAttribute("aria-label") ||
      el.getAttribute("placeholder") ||
      el.getAttribute("title") ||
      el.value ||
      ""
    ).trim();
    if (!label && el.tagName !== "INPUT") {
      unlabeledInteractives += 1;
    }
  }

  const headings = Array.from(document.querySelectorAll("h1, h2, h3, main, [role='main']"));
  let hiddenPrimaryCount = 0;
  for (const h of headings.slice(0, 20)) {
    const st = window.getComputedStyle(h);
    if (parseFloat(st.opacity || "1") < 0.08 || st.visibility === "hidden") {
      hiddenPrimaryCount += 1;
    }
  }

  return {
    viewport: `${vw}x${vh}`,
    overflow_px: overflowPx,
    clipped_controls: clippedControls,
    visible_text_chars: trimmedText.length,
    visible_interactives: visibleInteractives,
    unlabeled_interactives: unlabeledInteractives,
    hidden_primary_elements: hiddenPrimaryCount
  };
})()
"""


def _connect_chrome(profile: Path, proc: subprocess.Popen, deadline: float) -> _LocalCdpSocket:
    # 由 Chrome 分配端口，从本次独占 profile 读取，避免先探空闲端口再绑定的竞态。
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            raise RuntimeError("Chrome 在 CDP 就绪前退出")
        try:
            port = int((profile / "DevToolsActivePort").read_text().splitlines()[0])
            conn = HTTPConnection("127.0.0.1", port, timeout=min(1.5, _remaining(deadline)))
            try:
                conn.request("GET", "/json/list")
                response = conn.getresponse()
                targets = json.loads(response.read(262145))
            finally:
                conn.close()
            for target in targets:
                if target.get("type") == "page" and target.get("webSocketDebuggerUrl"):
                    url = target["webSocketDebuggerUrl"]
                    if urlparse(url).port != port:
                        raise RuntimeError("CDP 端口不匹配")
                    return _LocalCdpSocket(url, timeout=min(3.0, _remaining(deadline)))
        except (OSError, HTTPException, ValueError, IndexError):
            pass
        time.sleep(0.08)
    raise TimeoutError("Chrome 调试端口超时")


def _save_png(target: Path, data: str) -> None:
    png = base64.b64decode(data, validate=True)
    if not png.startswith(b"\x89PNG\r\n\x1a\n") or len(png) > 5 * 1024 * 1024:
        raise RuntimeError("CDP 截图为空、损坏或过大")
    # 每次复验都重新核验目录。原子替换也不会截断旧截图的软链或硬链目标。
    if target.parent.resolve(strict=True) != target.parent:
        raise ValueError("截图目录不可经由软链")
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    parent = os.open("/", flags)
    try:
        for component in target.parent.parts[1:]:
            child = os.open(component, flags, dir_fd=parent)
            os.close(parent)
            parent = child
        tmp = ".shot-" + os.urandom(12).hex()
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=parent)
        try:
            with os.fdopen(fd, "wb") as stream:
                stream.write(png)
            os.replace(tmp, target.name, src_dir_fd=parent, dst_dir_fd=parent)
        except BaseException:
            os.unlink(tmp, dir_fd=parent)
            raise
    finally:
        os.close(parent)


def capture_visual_reality(
    exec_cwd: Path,
    *,
    shots_dir: Path,
    prefix: str = "before",
    entry: str = "",
    sandbox_meta: dict[str, Any] | None = None,
    home: Path | None = None,
    timeout_sec: int = 25,
) -> dict[str, Any]:
    """启动阅后即焚无头 Chrome，单轮采齐桌面(1280x800) + 窄屏(390x844) 1x 紧凑截图与三态 DOM/Console 体检。"""
    chrome_exe = find_chrome_executable()
    if chrome_exe is None:
        return {
            "captured": False,
            "reason": "未检测到本机 Google Chrome，跳过无头视觉截图探针",
            "passed": True,
            "screenshots": [],
        }

    deadline = time.monotonic() + timeout_sec
    shots_dir = shots_dir.absolute()
    sb_root = Path((sandbox_meta or {}).get("sandbox_root") or exec_cwd).absolute()
    if (not prefix or Path(prefix).name != prefix or shots_dir.resolve() != shots_dir
            or sb_root.resolve(strict=True) != sb_root or sb_root not in shots_dir.parents
            or not exec_cwd.resolve(strict=True).is_relative_to(sb_root)):
        raise ValueError("截图或执行目录越出隔离区")
    shots_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(shots_dir, 0o700)
    desktop_shot = shots_dir / f"{prefix}_desktop.png"
    mobile_shot = shots_dir / f"{prefix}_mobile.png"

    tmp_base = "/private/tmp" if Path("/private/tmp").is_dir() else None
    chrome_profile = Path(tempfile.mkdtemp(prefix="tl-chrome-", dir=tmp_base)).resolve()
    chrome_proc: subprocess.Popen[bytes] | None = None
    cdp: _LocalCdpSocket | None = None

    try:
        with _ephemeral_preview_url(exec_cwd, entry, sandbox_meta=sandbox_meta, home=home, deadline=deadline) as target_url:
            chrome_argv = [
                str(chrome_exe),
                "--headless=new",
                "--disable-gpu",
                "--no-first-run",
                "--no-default-browser-check",
                "--disable-extensions",
                "--disable-sync",
                "--disable-background-networking",
                "--disable-component-update",
                "--disable-default-apps",
                "--disable-dev-shm-usage",
                "--mute-audio",
                "--hide-scrollbars",
                f"--user-data-dir={chrome_profile}",
                "--remote-debugging-port=0",
                "about:blank",
            ]
            chrome_proc = subprocess.Popen(
                chrome_argv,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
            cdp = _connect_chrome(chrome_profile, chrome_proc, min(deadline, time.monotonic() + 10.0))
            cdp.deadline = deadline
            for domain in ("Page.enable", "Runtime.enable", "Log.enable", "Network.enable"):
                cdp.call(domain)

            # 1. 标准桌面视口 (1280x800, 1x 紧凑体积)
            cdp.call(
                "Emulation.setDeviceMetricsOverride",
                {"width": 1280, "height": 800, "deviceScaleFactor": 1, "mobile": False},
            )
            navigation = cdp.call("Page.navigate", {"url": target_url})
            if navigation.get("errorText"):
                raise RuntimeError("预览页面导航失败")
            cdp.drain_events(4.0, stop_on_event="Page.loadEventFired")
            cdp.drain_events(0.30)

            desktop_eval = cdp.call("Runtime.evaluate", {"expression": _DOM_AUDIT_JS, "returnByValue": True})
            desktop_dom = dict(((desktop_eval.get("result") or {}).get("value")) or {})
            shot_d = cdp.call("Page.captureScreenshot", {"format": "png", "captureBeyondViewport": False})
            _save_png(desktop_shot, shot_d.get("data", ""))

            # 2. 手机窄屏视口 (390x844, 1x)
            cdp.call(
                "Emulation.setDeviceMetricsOverride",
                {"width": 390, "height": 844, "deviceScaleFactor": 1, "mobile": True},
            )
            cdp.drain_events(0.20)
            mobile_eval = cdp.call("Runtime.evaluate", {"expression": _DOM_AUDIT_JS, "returnByValue": True})
            mobile_dom = dict(((mobile_eval.get("result") or {}).get("value")) or {})
            shot_m = cdp.call("Page.captureScreenshot", {"format": "png", "captureBeyondViewport": False})
            _save_png(mobile_shot, shot_m.get("data", ""))

            # 3. 关闭动效态 (prefers-reduced-motion: reduce) 静止可读性断言（不额外落盘第 3 张图片，省磁盘与 Token）
            cdp.call(
                "Emulation.setDeviceMetricsOverride",
                {"width": 1280, "height": 800, "deviceScaleFactor": 1, "mobile": False},
            )
            cdp.call(
                "Emulation.setEmulatedMedia",
                {"features": [{"name": "prefers-reduced-motion", "value": "reduce"}]},
            )
            cdp.drain_events(0.15)
            rm_eval = cdp.call("Runtime.evaluate", {"expression": _DOM_AUDIT_JS, "returnByValue": True})
            rm_dom = dict(((rm_eval.get("result") or {}).get("value")) or {})

            # 汇总控制台 JS 报错与 404 失败资源
            js_errors: list[str] = []
            bad_assets: list[str] = []
            for ev in cdp.events:
                m = ev.get("method")
                p = ev.get("params") or {}
                if m == "Runtime.exceptionThrown":
                    details = p.get("exceptionDetails") or {}
                    exc_obj = details.get("exception") or {}
                    txt = str(exc_obj.get("description") or details.get("text") or "Uncaught JS exception").strip()
                    safe_txt, _ = redact_secrets(txt[:220])
                    js_errors.append(safe_txt)
                elif m == "Network.responseReceived":
                    resp = p.get("response") or {}
                    st = int(resp.get("status") or 200)
                    u = str(resp.get("url") or "")
                    if st >= 400 and not u.endswith("/favicon.ico"):
                        bad_assets.append(f"HTTP {st}: {u.split('?', 1)[0][-100:]}")

            js_errors = list(dict.fromkeys(js_errors))[:8]
            bad_assets = list(dict.fromkeys(bad_assets))[:6]

            desktop_overflow = int(desktop_dom.get("overflow_px") or 0) > 4
            mobile_overflow = int(mobile_dom.get("overflow_px") or 0) > 4 or int(mobile_dom.get("clipped_controls") or 0) > 0
            blank_screen = int(desktop_dom.get("visible_text_chars") or 0) == 0 and int(desktop_dom.get("visible_interactives") or 0) == 0
            reduced_motion_broken = (
                int(rm_dom.get("visible_text_chars") or 0) == 0 and int(desktop_dom.get("visible_text_chars") or 0) > 0
            ) or (int(rm_dom.get("hidden_primary_elements") or 0) > int(desktop_dom.get("hidden_primary_elements") or 0))

            issues: list[str] = []
            if blank_screen:
                issues.append("页面首屏为空白（未检测到可见文本与交互控件）")
            if js_errors:
                issues.append(f"控制台存在 {len(js_errors)} 条 JS 报错：{js_errors[0]}")
            if bad_assets:
                issues.append(f"存在资源加载失败：{bad_assets[0]}")
            if desktop_overflow:
                issues.append(f"桌面视口(1280x800)出现横向非预期溢出（+{desktop_dom.get('overflow_px')}px）")
            if mobile_overflow:
                issues.append(
                    f"手机窄屏(390x844)出现横向溢出或控件裁切（overflow=+{mobile_dom.get('overflow_px')}px, clipped={mobile_dom.get('clipped_controls')}）"
                )
            if reduced_motion_broken:
                issues.append("开启关闭动效（prefers-reduced-motion: reduce）后主标题或核心内容不可见（疑似卡在动画初始隐藏态）")

            shots = [str(p) for p in (desktop_shot, mobile_shot) if p.is_file()]
            return {
                "captured": True,
                "url": redact_secrets(target_url.split("?", 1)[0].split("#", 1)[0][:300])[0],
                "passed": len(issues) == 0,
                "issues": issues,
                "js_errors": js_errors,
                "bad_assets": bad_assets,
                "desktop": {
                    "screenshot": str(desktop_shot) if desktop_shot.is_file() else "",
                    "overflow_px": int(desktop_dom.get("overflow_px") or 0),
                    "visible_interactives": int(desktop_dom.get("visible_interactives") or 0),
                    "unlabeled_interactives": int(desktop_dom.get("unlabeled_interactives") or 0),
                    "visible_text_chars": int(desktop_dom.get("visible_text_chars") or 0),
                },
                "mobile": {
                    "screenshot": str(mobile_shot) if mobile_shot.is_file() else "",
                    "overflow_px": int(mobile_dom.get("overflow_px") or 0),
                    "clipped_controls": int(mobile_dom.get("clipped_controls") or 0),
                },
                "reduced_motion_ok": not reduced_motion_broken,
                "screenshots": shots,
            }
    finally:
        try:
            if cdp is not None:
                cdp.close()
        finally:
            try:
                _kill_process_group(chrome_proc)
            finally:
                for attempt in range(3):
                    try:
                        shutil.rmtree(chrome_profile)
                        break
                    except FileNotFoundError:
                        break
                    except OSError:
                        if attempt == 2:
                            raise
                        time.sleep(0.1)
