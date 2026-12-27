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
from urllib.parse import urlparse
import urllib.request

from .config import redact_secrets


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
    pid = proc.pid
    try:
        pgid = os.getpgid(pid)
    except OSError:
        pgid = None

    for sig, wait_s in ((signal.SIGTERM, 0.35), (signal.SIGKILL, 0.2)):
        if proc.poll() is not None:
            break
        try:
            if pgid is not None and pgid > 1:
                os.killpg(pgid, sig)
            else:
                proc.send_signal(sig)
        except OSError:
            pass
        try:
            proc.wait(timeout=wait_s)
        except subprocess.TimeoutExpired:
            continue
    # 兜底清理同进程组残余子进程
    if pgid is not None and pgid > 1:
        try:
            os.killpg(pgid, signal.SIGKILL)
        except OSError:
            pass


# ---------------------------------------------------------------------------
# 极简 RFC 6455 本地回环 WebSocket 客户端（纯标准库，支持 >64KB 截图帧）
# ---------------------------------------------------------------------------

class _LocalCdpSocket:
    def __init__(self, ws_url: str, *, timeout: float = 10.0):
        parsed = urlparse(ws_url)
        host = parsed.hostname or "127.0.0.1"
        port = parsed.port or 80
        path = parsed.path or "/"
        if parsed.query:
            path = f"{path}?{parsed.query}"

        self._sock = socket.create_connection((host, port), timeout=timeout)
        self._sock.settimeout(timeout)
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
        self._next_id = 1
        self.events: list[dict[str, Any]] = []

    def close(self) -> None:
        try:
            self._sock.close()
        except OSError:
            pass

    def _recv_exact(self, n: int) -> bytes:
        while len(self._rx_buf) < n:
            chunk = self._sock.recv(65536)
            if not chunk:
                raise EOFError("CDP WebSocket 读取中断")
            self._rx_buf.extend(chunk)
        out = bytes(self._rx_buf[:n])
        del self._rx_buf[:n]
        return out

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
        self._sock.sendall(bytes(header) + masked)

    def _recv_message(self) -> str:
        fragments: list[bytes] = []
        while True:
            b0, b1 = self._recv_exact(2)
            fin = bool(b0 & 0x80)
            opcode = b0 & 0x0F
            is_masked = bool(b1 & 0x80)
            length = b1 & 0x7F
            if length == 126:
                length = struct.unpack("!H", self._recv_exact(2))[0]
            elif length == 127:
                length = struct.unpack("!Q", self._recv_exact(8))[0]
            mask_key = self._recv_exact(4) if is_masked else b""
            data = self._recv_exact(length) if length else b""
            if is_masked:
                data = bytes(b ^ mask_key[i & 3] for i, b in enumerate(data))

            if opcode == 0x8:  # Close
                raise EOFError("CDP WebSocket 已关闭")
            if opcode == 0x9:  # Ping -> Pong
                self._send_frame(data, opcode=0xA)
                continue
            if opcode == 0xA:  # Pong
                continue
            fragments.append(data)
            if fin:
                return b"".join(fragments).decode("utf-8", errors="replace")

    def call(self, method: str, params: dict[str, Any] | None = None, *, timeout: float = 10.0) -> dict[str, Any]:
        req_id = self._next_id
        self._next_id += 1
        pkt = json.dumps({"id": req_id, "method": method, "params": params or {}}, ensure_ascii=False).encode("utf-8")
        self._sock.settimeout(timeout)
        self._send_frame(pkt)
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            raw = self._recv_message()
            msg = json.loads(raw)
            if msg.get("id") == req_id:
                if "error" in msg:
                    raise RuntimeError(f"CDP {method} 错误：{msg['error']}")
                return dict(msg.get("result") or {})
            if "method" in msg:
                self.events.append(msg)
        raise TimeoutError(f"CDP {method} 超时")

    def drain_events(self, duration_sec: float = 0.25, *, stop_on_event: str = "") -> None:
        end_ts = time.monotonic() + duration_sec
        while True:
            rem = end_ts - time.monotonic()
            if rem <= 0:
                break
            self._sock.settimeout(min(0.15, rem))
            try:
                raw = self._recv_message()
            except socket.timeout:
                continue
            except (EOFError, OSError):
                break
            try:
                msg = json.loads(raw)
            except ValueError:
                continue
            if "method" in msg:
                self.events.append(msg)
                if stop_on_event and msg["method"] == stop_on_event:
                    return


# ---------------------------------------------------------------------------
# 自适应三类网页预览入口启动器（静态 HTML / Python Web / Node 前端，用完即毁）
# ---------------------------------------------------------------------------

class _QuietStaticHandler(SimpleHTTPRequestHandler):
    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        return


def _infer_preview_spec(exec_cwd: Path, entry: str) -> tuple[str, str, Path]:
    """推断网页启动模式：返回 (mode: 'url'|'static'|'cmd', target_or_cmd, static_root)。"""
    cleaned = str(entry or "").strip()
    if cleaned.startswith(("http://127.0.0.1", "http://localhost")):
        return "url", cleaned, exec_cwd

    if cleaned.endswith((".html", ".htm")):
        html_p = (exec_cwd / cleaned).resolve()
        if html_p.is_file():
            rel = str(html_p.relative_to(exec_cwd.resolve())) if exec_cwd.resolve() in html_p.parents else html_p.name
            s_root = exec_cwd.resolve() if exec_cwd.resolve() in html_p.parents else html_p.parent
            return "static", f"/{rel.lstrip('/')}", s_root

    if cleaned:
        return "cmd", cleaned, exec_cwd

    # 未显式传 entry 时自动探测：1) package.json 前端工程 -> 2) 静态 index.html -> 3) Python FastAPI/Flask
    pkg_json = exec_cwd / "package.json"
    if pkg_json.is_file():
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
        if cand.is_file():
            return "static", f"/{rel_html}", exec_cwd

    for py_name in ("app.py", "main.py", "server.py"):
        py_f = exec_cwd / py_name
        if py_f.is_file():
            try:
                src = py_f.read_text(encoding="utf-8", errors="replace")[:8000]
            except OSError:
                continue
            mod = py_f.stem
            if "FastAPI(" in src:
                return "cmd", f"python3 -m uvicorn {mod}:app --host 127.0.0.1 --port {{port}}", exec_cwd
            if "Flask(" in src:
                return "cmd", f"python3 -m flask --app {mod} run --host 127.0.0.1 --port {{port}}", exec_cwd

    raise ValueError(
        f"未能在目录 {exec_cwd} 自动识别网页预览入口（未找到 index.html、package.json dev 脚本或 FastAPI/Flask 入口），请显式传入 entry。"
    )


@contextmanager
def _ephemeral_preview_url(
    exec_cwd: Path,
    entry: str,
    *,
    sandbox_meta: dict[str, Any] | None = None,
    home: Path | None = None,
) -> Iterator[str]:
    """在隔离沙箱内按需临时挂载本地页面预览 URL，退出上下文瞬间 100% 释放端口与进程组。"""
    mode, target_or_cmd, static_root = _infer_preview_spec(exec_cwd, entry)
    if mode == "url":
        yield target_or_cmd
        return

    if mode == "static":
        handler = functools.partial(_QuietStaticHandler, directory=str(static_root))
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        port = int(httpd.server_address[1])
        t = threading.Thread(target=httpd.serve_forever, daemon=True, name="tl-static-preview")
        t.start()
        try:
            yield f"http://127.0.0.1:{port}{target_or_cmd}"
        finally:
            httpd.shutdown()
            httpd.server_close()
        return

    # 动态进程服务：使用隔离环境变量 + 独立进程组启动，完事立即连根 killpg
    port = _pick_free_port()
    cmd_str = target_or_cmd.replace("{port}", str(port))
    meta = sandbox_meta or {}
    extra_bins: list[str] = []
    sb_root = Path(str(meta.get("sandbox_root") or exec_cwd)).resolve()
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
        "HOME": str(home or Path.home()),
        "PORT": str(port),
        "HOST": "127.0.0.1",
        "BROWSER": "none",
        "CI": "1",
        "PYTHONDONTWRITEBYTECODE": "1",
        "TMPDIR": str(meta.get("tmp_dir") or tempfile.gettempdir()),
    }
    if meta.get("pycache_dir"):
        env["PYTHONPYCACHEPREFIX"] = str(meta["pycache_dir"])

    proc: subprocess.Popen[bytes] | None = None
    try:
        proc = subprocess.Popen(
            ["/bin/sh", "-c", cmd_str],
            cwd=str(exec_cwd),
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            start_new_session=True,
        )
        if not _wait_tcp_ready(port, timeout_sec=12.0, proc=proc):
            err_tail = ""
            if proc.poll() is not None and proc.stderr is not None:
                err_tail = proc.stderr.read().decode("utf-8", errors="replace")[-500:]
            raise RuntimeError(f"本地预览服务启动失败或未监听端口 {port}（cmd={cmd_str!r}）：{err_tail}")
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
    title: document.title || "",
    viewport: `${vw}x${vh}`,
    overflow_px: overflowPx,
    clipped_controls: clippedControls,
    visible_text_chars: trimmedText.length,
    text_sample: trimmedText.slice(0, 220),
    visible_interactives: visibleInteractives,
    unlabeled_interactives: unlabeledInteractives,
    hidden_primary_elements: hiddenPrimaryCount
  };
})()
"""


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

    shots_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(shots_dir, 0o700)
    desktop_shot = shots_dir / f"{prefix}_desktop.png"
    mobile_shot = shots_dir / f"{prefix}_mobile.png"

    tmp_base = "/private/tmp" if Path("/private/tmp").is_dir() else None
    chrome_profile = Path(tempfile.mkdtemp(prefix="tl-chrome-", dir=tmp_base)).resolve()
    chrome_proc: subprocess.Popen[bytes] | None = None
    cdp: _LocalCdpSocket | None = None

    try:
        with _ephemeral_preview_url(exec_cwd, entry, sandbox_meta=sandbox_meta, home=home) as target_url:
            cdp_port = _pick_free_port()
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
                f"--remote-debugging-port={cdp_port}",
                "about:blank",
            ]
            chrome_proc = subprocess.Popen(
                chrome_argv,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
            if not _wait_tcp_ready(cdp_port, timeout_sec=6.0, proc=chrome_proc):
                raise RuntimeError("无头 Google Chrome 未能在 6 秒内就绪 CDP 调试端口")

            # 强制绕过系统 HTTP_PROXY 直连本机回环 CDP JSON 列表
            no_proxy_opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            ws_url = ""
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline and not ws_url:
                try:
                    with no_proxy_opener.open(f"http://127.0.0.1:{cdp_port}/json/list", timeout=1.5) as resp:
                        targets = json.loads(resp.read().decode("utf-8", errors="replace"))
                    for t in targets:
                        if isinstance(t, dict) and t.get("type") == "page" and t.get("webSocketDebuggerUrl"):
                            ws_url = str(t["webSocketDebuggerUrl"])
                            break
                except Exception:
                    time.sleep(0.1)
            if not ws_url:
                raise RuntimeError("未能获取无头 Chrome 页面 WebSocket 调试地址")

            cdp = _LocalCdpSocket(ws_url, timeout=min(12.0, float(timeout_sec)))
            for domain in ("Page.enable", "Runtime.enable", "Log.enable", "Network.enable"):
                cdp.call(domain)

            # 1. 标准桌面视口 (1280x800, 1x 紧凑体积)
            cdp.call(
                "Emulation.setDeviceMetricsOverride",
                {"width": 1280, "height": 800, "deviceScaleFactor": 1, "mobile": False},
            )
            cdp.call("Page.navigate", {"url": target_url})
            cdp.drain_events(4.0, stop_on_event="Page.loadEventFired")
            cdp.drain_events(0.30)

            desktop_eval = cdp.call("Runtime.evaluate", {"expression": _DOM_AUDIT_JS, "returnByValue": True})
            desktop_dom = dict(((desktop_eval.get("result") or {}).get("value")) or {})
            shot_d = cdp.call("Page.captureScreenshot", {"format": "png", "captureBeyondViewport": False})
            if shot_d.get("data"):
                raw_png = base64.b64decode(shot_d["data"])
                fd = os.open(str(desktop_shot), os.O_CREAT | os.O_WRONLY | os.O_TRUNC, 0o600)
                try:
                    os.write(fd, raw_png)
                finally:
                    os.close(fd)
                os.chmod(desktop_shot, 0o600)

            # 2. 手机窄屏视口 (390x844, 1x)
            cdp.call(
                "Emulation.setDeviceMetricsOverride",
                {"width": 390, "height": 844, "deviceScaleFactor": 1, "mobile": True},
            )
            cdp.drain_events(0.20)
            mobile_eval = cdp.call("Runtime.evaluate", {"expression": _DOM_AUDIT_JS, "returnByValue": True})
            mobile_dom = dict(((mobile_eval.get("result") or {}).get("value")) or {})
            shot_m = cdp.call("Page.captureScreenshot", {"format": "png", "captureBeyondViewport": False})
            if shot_m.get("data"):
                raw_m = base64.b64decode(shot_m["data"])
                fd = os.open(str(mobile_shot), os.O_CREAT | os.O_WRONLY | os.O_TRUNC, 0o600)
                try:
                    os.write(fd, raw_m)
                finally:
                    os.close(fd)
                os.chmod(mobile_shot, 0o600)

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
                elif m == "Runtime.consoleAPICalled" and p.get("type") == "error":
                    args = p.get("args") or []
                    joined = " ".join(str(a.get("value") or a.get("description") or "") for a in args if isinstance(a, dict)).strip()
                    if joined:
                        safe_j, _ = redact_secrets(joined[:220])
                        js_errors.append(safe_j)
                elif m == "Log.entryAdded":
                    entry_obj = p.get("entry") or {}
                    if entry_obj.get("level") == "error" and entry_obj.get("source") != "network":
                        safe_l, _ = redact_secrets(str(entry_obj.get("text") or "")[:220])
                        if safe_l:
                            js_errors.append(safe_l)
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
                "url": target_url,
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
        if cdp is not None:
            cdp.close()
        _kill_process_group(chrome_proc)
        shutil.rmtree(chrome_profile, ignore_errors=True)
