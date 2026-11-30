#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""荣耀笔记数据读取与转换的公共模块。

不修改荣耀笔记的数据，只在需要时临时用调试端口重启客户端，
读取完之后可以恢复普通启动。全部依赖 Python 标准库。
"""
from __future__ import annotations

import base64
import ctypes
import json
import os
import re
import socket
import struct
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request
from datetime import datetime
from html.parser import HTMLParser
from pathlib import Path

CDP_PORT = 9222
WINDOW_TITLE = "荣耀超级工作台"
_HONOR_EXE: str | None = None
_RESOURCES: Path | None = None


def discover_honor_exe() -> str | None:
    """自动搜索荣耀笔记客户端主程序，不依赖写死路径。"""
    global _HONOR_EXE
    if _HONOR_EXE and Path(_HONOR_EXE).is_file():
        return _HONOR_EXE
    candidates: list[str] = []
    # 1) 正在运行的进程命令行
    try:
        import ctypes.wintypes as wt
        snap = ctypes.windll.kernel32.CreateToolhelp32Snapshot(0x00000002, 0)  # TH32CS_SNAPPROCESS
        class PROCESSENTRY32(ctypes.Structure):
            _fields_ = [("dwSize", wt.DWORD), ("cntUsage", wt.DWORD), ("th32ProcessID", wt.DWORD),
                        ("th32DefaultHeapID", ctypes.POINTER(ctypes.c_ulong)), ("th32ModuleID", wt.DWORD),
                        ("cntThreads", wt.DWORD), ("th32ParentProcessID", wt.DWORD), ("pcPriClassBase", ctypes.c_long),
                        ("dwFlags", wt.DWORD), ("szExeFile", ctypes.c_char * 260)]
        pe = PROCESSENTRY32(); pe.dwSize = ctypes.sizeof(PROCESSENTRY32)
        ok = ctypes.windll.kernel32.Process32First(snap, ctypes.byref(pe))
        while ok:
            name = pe.szExeFile.decode("utf-8", "ignore")
            if "hihonornote" in name.lower():
                pid = pe.th32ProcessID
                h = ctypes.windll.kernel32.OpenProcess(0x1000, False, pid)  # QUERY_LIMITED_INFORMATION
                if h:
                    buf = ctypes.create_unicode_buffer(1024); size = wt.DWORD(1024)
                    if ctypes.windll.kernel32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(size)):
                        candidates.append(buf.value)
                    ctypes.windll.kernel32.CloseHandle(h)
            ok = ctypes.windll.kernel32.Process32Next(snap, ctypes.byref(pe))
        ctypes.windll.kernel32.CloseHandle(snap)
    except Exception:
        pass
    # 2) 常见安装路径
    roots = [os.environ.get("PROGRAMFILES", ""), os.environ.get("PROGRAMFILES(X86)", ""),
             os.environ.get("LOCALAPPDATA", ""), os.environ.get("USERPROFILE", "")]
    for root in roots:
        if not root:
            continue
        candidates += [
            str(Path(root) / "Hihonornote" / "Hihonornote.exe"),
            str(Path(root) / "Programs" / "Hihonornote" / "Hihonornote.exe"),
        ]
    for p in candidates:
        if p and Path(p).is_file():
            _HONOR_EXE = p
            return p
    return None


def discover_resources(from_setting=None) -> Path | None:
    """自动搜索笔记附件目录：优先用客户端内部设置，其次搜索用户目录。"""
    global _RESOURCES
    if from_setting:
        p = Path(str(from_setting))
        if p.is_dir():
            _RESOURCES = p
            return p
    if _RESOURCES and _RESOURCES.is_dir():
        return _RESOURCES
    home = Path.home()
    candidates = [home / ".config" / "hihonornote" / "resources",
                  home / "AppData" / "Roaming" / "hihonornote" / "resources"]
    for base in (home, home / ".config", home / "AppData" / "Roaming"):
        try:
            for d in base.iterdir():
                if d.is_dir() and "hihonornote" in d.name.lower():
                    candidates.append(d / "resources")
                    candidates.append(d / "resource")
        except Exception:
            pass
    for p in candidates:
        if p.is_dir():
            _RESOURCES = p
            return p
    return None

I18N = {
    "default_mynote": "我的文件夹",
    "default_unclassified": "未分类",
    "default_Uncategary": "未分类",
    "default_note_work": "工作",
    "default_note_life": "生活",
    "default_note_travel": "旅游",
    "default_note_personal": "个人",
    "default_task_shop": "购物清单",
    "default_task_work": "工作任务",
    "default_task_personal": "个人任务",
    "default_global_collect": "收集箱",
}
INVALID = re.compile(r'[\\/:*?"<>|\r\n\t]')


def log(msg: str, emit=None):
    line = f"[{datetime.now():%H:%M:%S}] {msg}"
    if emit:
        emit(line)
    else:
        print(line, flush=True)
    return line


def safe_name(s: str, limit: int = 90) -> str:
    s = INVALID.sub("_", s or "").strip().strip(".")
    s = re.sub(r"\s+", " ", s)
    return s[:limit] or "无标题"


# ---------------------------------------------------------------------------
# 客户端进程管理
# ---------------------------------------------------------------------------
def honor_processes() -> list[int]:
    try:
        out = subprocess.run(
            ["tasklist", "/FI", "IMAGENAME eq Hihonornote.exe", "/FO", "CSV", "/NH"],
            capture_output=True, timeout=10,
        ).stdout.decode("utf-8", "replace")
        ids = []
        for line in out.splitlines():
            m = re.search(r'"Hihonornote\.exe","(\d+)"', line, re.I)
            if m:
                ids.append(int(m.group(1)))
        return ids
    except Exception:
        return []


def _window_handle():
    found = []
    CB = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)

    def cb(hwnd, _):
        buf = ctypes.create_unicode_buffer(512)
        ctypes.windll.user32.GetWindowTextW(hwnd, buf, 512)
        if WINDOW_TITLE in buf.value:
            found.append(hwnd)
        return True
    try:
        ctypes.windll.user32.EnumWindows(CB(cb), None)
    except Exception:
        pass
    return found[0] if found else None


def close_honor(emit=None) -> bool:
    """优雅关闭客户端。返回是否已全部退出。"""
    h = _window_handle()
    if h:
        ctypes.windll.user32.PostMessageW(h, 0x0010, 0, 0)  # WM_CLOSE
    for _ in range(30):
        if not honor_processes():
            return True
        time.sleep(0.4)
    # 用户已授权重启，超时则强制结束
    for pid in honor_processes():
        subprocess.run(["taskkill", "/PID", str(pid), "/F"], capture_output=True)
    time.sleep(1)
    return not honor_processes()


def _clean_env():
    env = os.environ.copy()
    env.pop("ELECTRON_RUN_AS_NODE", None)
    env.pop("NODE_OPTIONS", None)
    return env


def start_honor(debug_port: int | None = None):
    exe = discover_honor_exe()
    if not exe:
        raise RuntimeError("没有找到荣耀笔记客户端，请确认已安装荣耀超级工作台/荣耀笔记。")
    args = [exe]
    if debug_port:
        args.append(f"--remote-debugging-port={debug_port}")
    # CREATE_NEW_PROCESS_GROUP，避免随调用方退出
    return subprocess.Popen(
        args, env=_clean_env(),
        creationflags=subprocess.CREATE_NEW_PROCESS_GROUP,
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )


def cdp_alive(port: int = CDP_PORT, timeout: float = 2.0) -> bool:
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/json/version", timeout=timeout) as r:
            data = json.loads(r.read().decode("utf-8"))
            return "Hihonornote" in data.get("Browser", "") or "Electron" in data.get("User-Agent", "")
    except Exception:
        return False


def ensure_debug(emit=None, allow_restart: bool = True) -> bool:
    """确保调试端口可用；必要时重启客户端。"""
    if cdp_alive():
        log("调试接口已就绪", emit)
        return True
    if not allow_restart:
        return False
    log("需要临时重启荣耀笔记客户端以读取数据...", emit)
    if honor_processes():
        if not close_honor(emit):
            log("关闭客户端失败", emit)
            return False
        time.sleep(1)
    start_honor(CDP_PORT)
    for _ in range(40):
        if cdp_alive():
            log("调试接口已就绪", emit)
            time.sleep(1.5)
            return True
        time.sleep(0.5)
    log("调试接口启动超时", emit)
    return False


def restore_honor(emit=None, want_running: bool = True, minimized: bool = True):
    """结束调试实例并恢复普通启动。

    minimized=True 时把客户端窗口最小化（且不抢焦点），
    恢复数据的同时不会弹出笔记窗口打扰桌面。
    """
    try:
        close_honor(emit)
    except Exception:
        pass
    time.sleep(0.8)
    if want_running:
        start_honor(None)
        hwnd = None
        for _ in range(30):
            hwnd = _window_handle()
            if hwnd:
                break
            time.sleep(0.5)
        if minimized and hwnd:
            try:
                # SW_SHOWMINNOACTIVE = 7：最小化但不激活，不会弹到前台
                ctypes.windll.user32.ShowWindow(hwnd, 7)
                log("客户端已恢复（最小化运行，未打开笔记窗口）", emit)
                return
            except Exception:
                pass
        log("客户端已恢复普通启动", emit)


# ---------------------------------------------------------------------------
# 极简 CDP 客户端
# ---------------------------------------------------------------------------
class CDP:
    def __init__(self, ws_url, timeout=120):
        u = urllib.parse.urlparse(ws_url)
        self.host, self.port = u.hostname, u.port or 80
        self.path = u.path + ("?" + u.query if u.query else "")
        self.sock = socket.create_connection((self.host, self.port), timeout=timeout)
        self.sock.settimeout(timeout)
        key = base64.b64encode(os.urandom(16)).decode()
        req = (f"GET {self.path} HTTP/1.1\r\nHost: {self.host}:{self.port}\r\n"
               "Upgrade: websocket\r\nConnection: Upgrade\r\n"
               f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n")
        self.sock.sendall(req.encode())
        buf = b""
        while b"\r\n\r\n" not in buf:
            chunk = self.sock.recv(4096)
            if not chunk:
                raise RuntimeError("websocket handshake failed")
            buf += chunk
        head, self.buf = buf.split(b"\r\n\r\n", 1)
        if b"101" not in head.split(b"\r\n")[0]:
            raise RuntimeError("bad websocket handshake")
        self.mid = 0

    def _exact(self, n):
        while len(self.buf) < n:
            chunk = self.sock.recv(max(4096, n - len(self.buf)))
            if not chunk:
                raise RuntimeError("socket closed")
            self.buf += chunk
        out, self.buf = self.buf[:n], self.buf[n:]
        return out

    def _frame(self, payload, opcode=1):
        data = payload.encode() if isinstance(payload, str) else payload
        n = len(data)
        h = bytearray([0x80 | opcode])
        if n < 126:
            h.append(0x80 | n)
        elif n < 65536:
            h.append(0x80 | 126); h += struct.pack(">H", n)
        else:
            h.append(0x80 | 127); h += struct.pack(">Q", n)
        mask = os.urandom(4)
        h += mask
        self.sock.sendall(bytes(h) + bytes(b ^ mask[i % 4] for i, b in enumerate(data)))

    def _message(self):
        parts = []
        while True:
            b0, b1 = self._exact(2)
            opcode, fin = b0 & 0x0F, b0 & 0x80
            n = b1 & 0x7F
            if n == 126:
                n = struct.unpack(">H", self._exact(2))[0]
            elif n == 127:
                n = struct.unpack(">Q", self._exact(8))[0]
            mask = self._exact(4) if b1 & 0x80 else None
            data = self._exact(n)
            if mask:
                data = bytes(b ^ mask[i % 4] for i, b in enumerate(data))
            if opcode == 0x8:
                raise RuntimeError("websocket closed")
            if opcode == 0x9:
                self._frame(data, 0xA); continue
            parts.append(data)
            if fin:
                return b"".join(parts).decode("utf-8", "replace")

    def call(self, method, params=None):
        self.mid += 1
        mid = self.mid
        self._frame(json.dumps({"id": mid, "method": method, "params": params or {}}))
        while True:
            raw = self._message()
            try:
                msg = json.loads(raw)
            except Exception:
                continue          # 环境消息/坏包，跳过继续等响应
            if msg.get("id") == mid:
                if "error" in msg:
                    raise RuntimeError(str(msg["error"]))
                return msg.get("result", {})

    def eval(self, expr):
        r = self.call("Runtime.evaluate", {
            "expression": expr, "returnByValue": True, "awaitPromise": True, "userGesture": True,
        })
        if "exceptionDetails" in r:
            raise RuntimeError(json.dumps(r["exceptionDetails"], ensure_ascii=False)[:500])
        return r.get("result", {}).get("value")

    def close(self):
        try:
            self.sock.close()
        except Exception:
            pass


def attach_suits() -> CDP:
    for _ in range(20):
        try:
            pages = json.load(urllib.request.urlopen("http://127.0.0.1:9222/json/list", timeout=5))
            for p in pages:
                if "app-suits" in p.get("url", ""):
                    c = CDP(p["webSocketDebuggerUrl"])
                    # 点击左侧笔记入口（老版 title=笔记，新版 title=荣耀笔记），让笔记模型初始化
                    c.eval('(()=>{if(document.body&&document.body.innerText.includes("全部笔记"))return true;'
                           'const e=[...document.querySelectorAll("*")].find('
                           'x=>x.title==="笔记"||x.title==="荣耀笔记");'
                           'if(e)e.click();return true})()')
                    for _ in range(20):
                        v = c.eval('document.body.innerText.includes("全部笔记")')
                        if v:
                            return c
                        time.sleep(0.5)
                    c.close()
                    raise RuntimeError("笔记界面未加载（请确认已登录并能看到侧边栏）")
        except RuntimeError:
            raise
        except Exception:
            time.sleep(0.5)
    raise RuntimeError("无法连接客户端页面")


# ---------------------------------------------------------------------------
# 数据读取
# ---------------------------------------------------------------------------
NOTE_ATTRS = ["uuid", "title", "html_content", "search_content", "folder_uuid", "type",
              "create_time", "modify_time", "has_attachment", "summary", "is_top", "delete_flag"]
FOLDER_ATTRS = ["uuid", "display_name", "parent_uuid", "type", "delete_flag", "user_order", "is_top", "color"]
ATT_ATTRS = ["uuid", "parent_uuid", "filename", "hash", "mimetype", "size", "create_time"]


def js_arr(items):
    return json.dumps(items, ensure_ascii=False)


def fetch_all(emit=None) -> dict:
    c = attach_suits()
    try:
        log("读取文件夹...", emit)
        # 用客户端侧边栏实际展示的文件夹树（findFolderTreeFlat），
        # 而不是数据库里的全部记录——后者包含未被客户端显示/使用的预设文件夹。
        tree = c.eval('HBridge.Note.Folder.findFolderTreeFlat("presetFolder")') or []
        folders = tree
        log("读取笔记...", emit)
        notes = c.eval(
            f"HBridge.Note.Note.findAllSync({{attributes:{js_arr(NOTE_ATTRS)},where:{{delete_flag:0}}}})"
        ) or []
        log("读取附件索引...", emit)
        atts = c.eval(f"HBridge.Note.Attachment.findAllSync({{attributes:{js_arr(ATT_ATTRS)}}})") or []
        setting = c.eval("HBridge.Note.Setting.getValue('resourceDir')")
        res = discover_resources(setting)
        # 从客户端读取预设文件夹的真实本地化名称，避免硬编码与界面不一致
        defaults = sorted({f["display_name"] for f in folders
                           if str(f.get("display_name", "")).startswith("default_")})
        i18n_map = {}
        if defaults:
            expr = "JSON.stringify({" + ",".join(
                json.dumps(k) + ":HBridge.Note.i18n._(" + json.dumps(k) + ")" for k in defaults
            ) + "})"
            try:
                raw = c.eval(expr)
                i18n_map = json.loads(raw) if isinstance(raw, str) else (raw or {})
            except Exception:
                i18n_map = {}
        log(f"读取完成：{len(folders)} 个文件夹 / {len(notes)} 篇笔记 / {len(atts)} 个附件", emit)
        return {"folders": folders, "notes": notes, "attachments": atts,
                "resource_dir": str(res) if res else None, "i18n": i18n_map}
    finally:
        c.close()


def build_folder_map(folders, i18n=None):
    fmap = {f["uuid"]: f for f in folders}
    paths: dict[str, list[str]] = {}
    names_map = dict(I18N)
    if i18n:
        names_map.update({k: v for k, v in i18n.items() if v and not str(v).startswith("default_")})

    def path(uuid):
        if uuid in paths:
            return paths[uuid]
        names, seen, cur = [], set(), uuid
        while cur and cur in fmap and cur not in seen:
            seen.add(cur)
            f = fmap[cur]
            if f.get("delete_flag"):
                break
            names.append(names_map.get(f["display_name"], f["display_name"]))
            cur = f.get("parent_uuid")
            if cur == "presetFolder":
                break
        result = list(reversed(names)) or ["未分类"]
        paths[uuid] = result
        return result

    return path


# ---------------------------------------------------------------------------
# HTML → Markdown
# ---------------------------------------------------------------------------
class HtmlToMd(HTMLParser):
    BLOCK = {"p", "div", "tr", "table", "ul", "ol", "li", "h1", "h2", "h3",
             "h4", "h5", "h6", "blockquote", "section"}
    SKIP = {"script", "style", "svg"}

    def __init__(self, image_cb):
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self.image_cb = image_cb
        self.skip_depth = 0
        self.link_href = None

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag in self.SKIP:
            self.skip_depth += 1
            return
        if self.skip_depth:
            return
        if tag == "br":
            self.parts.append("\n")
        elif tag in self.BLOCK:
            self.parts.append("\n")
        elif tag == "img":
            src = a.get("src", "")
            m = re.match(r"cid:([0-9a-fA-F]+)", src)
            if m:
                self.parts.append(self.image_cb(m.group(1)))
            elif src.startswith("http"):
                self.parts.append(f"![]({src})")
        elif tag == "a":
            self.link_href = a.get("href")

    def handle_endtag(self, tag):
        if tag in self.SKIP:
            self.skip_depth = max(0, self.skip_depth - 1)
            return
        if self.skip_depth:
            return
        if tag in self.BLOCK:
            self.parts.append("\n")
        elif tag == "a" and self.link_href:
            self.parts.append(f"({self.link_href})")
            self.link_href = None

    def handle_data(self, data):
        if not self.skip_depth and data:
            self.parts.append(data)

    def text(self):
        s = "".join(self.parts)
        s = s.replace("\u00a0", " ").replace("\u200b", "")
        s = re.sub(r"[ \t]+\n", "\n", s)
        s = re.sub(r"\n[ \t]+", "\n", s)
        s = re.sub(r"\n{3,}", "\n\n", s)
        return "\n".join(ln.rstrip() for ln in s.split("\n")).strip()


class HtmlToText(HtmlToMd):
    """导出 Word / PDF 用的纯文本版：图片回调返回空串。"""
    def __init__(self):
        super().__init__(lambda cid: "")


# ---------------------------------------------------------------------------
# 附件复制
# ---------------------------------------------------------------------------
class AttachmentStore:
    def __init__(self, attachments, dest_dir: Path, resource_dir: Path | str | None = None):
        self.amap = {a["uuid"]: a for a in attachments}
        self.dest = dest_dir
        self.dest.mkdir(parents=True, exist_ok=True)
        self.root = Path(resource_dir) if resource_dir else discover_resources()
        if not self.root:
            raise RuntimeError("没有找到荣耀笔记附件目录，请确认客户端数据完整。")
        self.copied: dict[str, str] = {}
        self.missing: list[str] = []
        self._lock = threading.Lock()

    def wiki(self, cid: str) -> str:
        with self._lock:
            if cid in self.copied:
                return f"![[_附件/{self.copied[cid]}]]"
            a = self.amap.get(cid)
            if not a:
                self.missing.append(cid)
                return f"[缺失图片:{cid[:8]}]"
            folder = self.root / a["parent_uuid"]
            fn = a["filename"]
            ext = os.path.splitext(fn)[1] or ".png"
            original = folder / (fn[:-len(ext)] + "_original" + ext)
            src = original if original.exists() else folder / fn
            if not src.exists():
                self.missing.append(cid)
                return f"[缺失图片:{cid[:8]}]"
            name = f"{cid[:12]}_{a['parent_uuid'][:8]}{ext}"
            target = self.dest / name
            if not target.exists():
                import shutil
                shutil.copy2(src, target)
            self.copied[cid] = name
            return f"![[_附件/{name}]]"

    def source_path(self, cid: str) -> Path | None:
        a = self.amap.get(cid)
        if not a:
            return None
        folder = self.root / a["parent_uuid"]
        fn = a["filename"]
        ext = os.path.splitext(fn)[1] or ".png"
        original = folder / (fn[:-len(ext)] + "_original" + ext)
        return original if original.exists() else folder / fn


def note_frontmatter(n) -> str:
    def ts(v):
        try:
            return datetime.fromtimestamp((v or 0) / 1000).strftime("%Y-%m-%d %H:%M:%S")
        except Exception:
            return ""
    return ("---\n"
            f"title: {json.dumps(n.get('title') or '无标题', ensure_ascii=False)}\n"
            f"created: {ts(n.get('create_time'))}\n"
            f"updated: {ts(n.get('modify_time'))}\n"
            "source: 荣耀笔记\n"
            f"honor_uuid: {n['uuid']}\n"
            "---\n\n")


# ---------------------------------------------------------------------------
# 导入笔记（写入荣耀笔记）
# ---------------------------------------------------------------------------
def esc_html(s: str) -> str:
    return (s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
             .replace('"', "&quot;"))


def md_to_honor_html(md_text: str, image_cb) -> str:
    """把 Markdown 文本转成荣耀笔记的 html_content 格式。"""
    lines = md_text.splitlines()
    out: list[str] = []
    i = 0
    para: list[str] = []

    def flush():
        if para:
            text = " ".join(x.strip() for x in para if x.strip())
            if text:
                out.append('<p class="Nb h_n"><h-text><font hsize="16">' +
                           esc_html(text) + "</font></h-text></p>")
            para.clear()

    while i < len(lines):
        line = lines[i].rstrip()
        if not line.strip():
            flush(); i += 1; continue
        if line.lstrip().startswith("---") and i == 0:
            # 跳过 YAML frontmatter
            i += 1
            while i < len(lines) and lines[i].strip() != "---":
                i += 1
            i += 1
            continue
        m = re.match(r"^\s*!\[\[([^\]]+)\]\]\s*$", line)
        if not m:
            m = re.match(r'^\s*!\[[^\]]*\]\(([^)]+)\)\s*$', line)
        if m:
            flush()
            ref = m.group(1).strip()
            token = image_cb(ref)
            if token:
                out.append(token)
            i += 1
            continue
        heading = re.match(r"^(#{1,6})\s+(.*)$", line)
        if heading:
            flush()
            out.append('<p class="Nb h_n"><h-text><font hsize="18"><b>' +
                       esc_html(heading.group(2)) + "</b></font></h-text></p>")
            i += 1
            continue
        if re.match(r"^\s*[-*+]\s+", line):
            flush()
            out.append('<p class="Nb h_n"><h-text><font hsize="16">• ' +
                       esc_html(re.sub(r"^\s*[-*+]\s+", "", line)) + "</font></h-text></p>")
            i += 1
            continue
        para.append(line)
        i += 1
    flush()
    return "".join(out)


def image_token(uid: str, filename: str | None = None) -> str:
    """荣耀笔记内嵌图片 HTML 片段。"""
    return ('<div class="Nk h_n Ai"><div class="Ni h_n" void="1" hid="' + uid +
            '" style="min-width:56px;width:526px;flex:initial;">'
            '<div spacer="1" style="height:0;color:transparent;outline:none;position:absolute;">'
            '<br v="1"></div><div><img src="cid:' + uid +
            '" style="width:100%;height:auto;"></div></div></div>')


def file_token(uid: str, name: str, ext: str, size: int) -> str:
    return ('<div class="Nx h_n" void="1" hid="' + uid + '"><div spacer="1" '
            'style="height:0;color:transparent;outline:none;position:absolute;"><br v="1">'
            '</div><div><div class="upload-file"><div class="upload-title">'
            '<span class="first-title">' + esc_html(name) + '</span><span class="upload-type">' +
            esc_html(ext.upper()) + '</span></div><span class="upload-size">' +
            f"{size // 1024}KB" + '</span></div><div class="upload-icon"></div></div></div>')


class NoteImporter:
    def __init__(self, c: CDP, folder_uuid: str, emit=None):
        self.c = c
        self.folder_uuid = folder_uuid
        self.emit = emit
        _res = discover_resources()
        self.root = Path(_res) if _res else None
        if not self.root:
            raise RuntimeError("没有找到荣耀笔记附件目录")
        self.created: list[str] = []

    def _uuid(self):
        return self.c.eval("HBridge.Note.Utils.createUuid()")

    def _hash(self, data: bytes):
        try:
            return self.c.eval("HBridge.Note.Utils.computedHmacHash(" +
                               json.dumps(data.decode("latin1")) + ")") or ""
        except Exception:
            return hashlib_sha256(data)

    def _save_note(self, note: dict):
        expr = "HBridge.Note.Note.save(" + json.dumps(note, ensure_ascii=False) + ", {isNew:true})"
        return self.c.eval(expr)

    def _save_attachment(self, att: dict):
        expr = ("HBridge.Note.Attachment.save(" + json.dumps(att, ensure_ascii=False) +
                ", {isNew:true,ignoreModifyTime:true})")
        return self.c.eval(expr)

    def _copy_file(self, note_uuid: str, src: Path, suffix: str = "_import") -> tuple[str, str, bytes]:
        aid = self._uuid()
        folder = self.root / note_uuid
        folder.mkdir(parents=True, exist_ok=True)
        ext = src.suffix.lower() or ".bin"
        fname = f"{aid}_{int(time.time()*1000)}{suffix}{ext}"
        data = src.read_bytes()
        (folder / fname).write_bytes(data)
        return aid, fname, data

    def import_markdown(self, path: Path, title: str | None = None) -> str:
        note_id = self._uuid()
        now = int(time.time() * 1000)
        text = path.read_text(encoding="utf-8", errors="replace")
        att_models: list[dict] = []

        def image_cb(ref: str) -> str:
            ref = ref.split("|")[0].strip()
            img = path.parent / ref
            if not img.exists():
                img = path.parent / "_附件" / Path(ref).name
            if not img.exists() or not img.is_file():
                return ""
            mime = "image/" + (img.suffix.lower().lstrip(".") or "png")
            aid, fname, data = self._copy_file(note_id, img)
            att_models.append({"uuid": aid, "filename": fname,
                               "attachment_type": 2, "mimetype": mime,
                               "parent_uuid": note_id, "attachment_details": "",
                               "size": len(data), "hash": self._hash(data)})
            return image_token(aid)

        html = md_to_honor_html(text, image_cb)
        plain = re.sub(r"<[^>]+>", "", html)
        note = {"uuid": note_id, "folder_uuid": self.folder_uuid,
                "title": title or path.stem, "type": 2, "create_time": now,
                "modify_time": now, "slate_modify_time": now, "html_content": html,
                "search_content": plain, "summary": plain[:200],
                "has_attachment": 1 if att_models else 0,
                "first_attach_uuid": att_models[0]["uuid"] if att_models else "",
                "dirty": 1}
        self._save_note(note)
        for a in att_models:
            self._save_attachment(a)
        self.created.append(note_id)
        return note_id

    def import_docx(self, path: Path, title: str | None = None) -> str:
        from docx import Document
        doc = Document(str(path))
        note_id = self._uuid()
        now = int(time.time() * 1000)
        att_models: list[dict] = []
        parts: list[str] = []
        for p in doc.paragraphs:
            t = p.text.strip()
            if t:
                parts.append('<p class="Nb h_n"><h-text><font hsize="16">' + esc_html(t) +
                             "</font></h-text></p>")
        # 文档内图片
        try:
            import zipfile
            with zipfile.ZipFile(path) as z:
                images = sorted(n for n in z.namelist() if n.startswith("word/media/"))
                for idx, img_name in enumerate(images):
                    ext = Path(img_name).suffix.lower() or ".png"
                    aid = self._uuid()
                    folder = self.root / note_id
                    folder.mkdir(parents=True, exist_ok=True)
                    fname = f"{aid}_{int(time.time()*1000)+idx}_import{ext}"
                    data = z.read(img_name)
                    (folder / fname).write_bytes(data)
                    att_models.append({"uuid": aid, "filename": fname, "attachment_type": 2,
                                       "mimetype": "image/" + ext.lstrip("."),
                                       "parent_uuid": note_id, "attachment_details": "",
                                       "size": len(data), "hash": self._hash(data)})
                    parts.insert(min(idx + 1, len(parts)), image_token(aid))
        except Exception as e:
            if self.emit:
                self.emit(f"[警告] 读取 Word 图片失败：{e}")
        html = "".join(parts)
        plain = re.sub(r"<[^>]+>", "", html)
        note = {"uuid": note_id, "folder_uuid": self.folder_uuid,
                "title": title or path.stem, "type": 2, "create_time": now,
                "modify_time": now, "slate_modify_time": now, "html_content": html,
                "search_content": plain, "summary": plain[:200],
                "has_attachment": 1 if att_models else 0,
                "first_attach_uuid": att_models[0]["uuid"] if att_models else "", "dirty": 1}
        self._save_note(note)
        for a in att_models:
            self._save_attachment(a)
        self.created.append(note_id)
        return note_id

    def import_pdf(self, path: Path, title: str | None = None) -> str:
        note_id = self._uuid()
        now = int(time.time() * 1000)
        att_id = self._uuid()
        folder = self.root / note_id
        folder.mkdir(parents=True, exist_ok=True)
        att_id, fname, data = self._copy_file(note_id, path, "_import")
        note = {"uuid": note_id, "folder_uuid": self.folder_uuid,
                "title": title or path.stem, "type": 5, "create_time": now,
                "modify_time": now, "slate_modify_time": now, "html_content": "",
                "search_content": "", "summary": "", "has_attachment": 1,
                "first_attach_uuid": att_id, "dirty": 1}
        self._save_note(note)
        att = {"uuid": att_id, "filename": fname, "attachment_type": 5,
               "mimetype": "application/pdf", "parent_uuid": note_id,
               "attachment_details": "", "size": len(data), "hash": self._hash(data)}
        self._save_attachment(att)
        self.created.append(note_id)
        return note_id


def hashlib_sha256(data: bytes) -> str:
    import hashlib
    return hashlib.sha256(data).hexdigest()


# ---------------------------------------------------------------------------
# 批量 PDF 打印：复用一个浏览器实例，避免每篇笔记都启动一次进程
# ---------------------------------------------------------------------------
class PdfPrinter:
    def __init__(self, browser: str, profile_dir: Path, emit=None):
        self.browser = browser
        self.profile = Path(profile_dir)
        self.emit = emit
        self.proc = None
        self.cdp = None
        self._launch()

    def _launch(self):
        self.profile.mkdir(parents=True, exist_ok=True)
        # 选一个空闲端口
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        self.port = s.getsockname()[1]
        s.close()
        env = os.environ.copy()
        env.pop("ELECTRON_RUN_AS_NODE", None)
        env.pop("NODE_OPTIONS", None)
        cmd = [self.browser, "--headless=new", "--disable-gpu", "--no-first-run",
               "--no-default-browser-check", "--allow-file-access-from-files",
               f"--remote-debugging-port={self.port}",
               f"--user-data-dir={self.profile}", "about:blank"]
        self.proc = subprocess.Popen(cmd, env=env, stdout=subprocess.DEVNULL,
                                     stderr=subprocess.DEVNULL,
                                     creationflags=subprocess.CREATE_NEW_PROCESS_GROUP)
        ws = None
        for _ in range(80):
            try:
                pages = json.load(urllib.request.urlopen(
                    f"http://127.0.0.1:{self.port}/json/list", timeout=1))
                for p in pages:
                    if p.get("type") == "page":
                        ws = p["webSocketDebuggerUrl"]
                        break
                if ws:
                    break
            except Exception:
                pass
            time.sleep(0.2)
        if not ws:
            raise RuntimeError("PDF 打印浏览器启动失败")
        self.cdp = CDP(ws, timeout=180)
        self.cdp.call("Page.enable")

    def _restart(self):
        """崩溃/失联后重启浏览器实例。"""
        try:
            if self.cdp:
                self.cdp.close()
        except Exception:
            pass
        try:
            if self.proc:
                self.proc.terminate()
        except Exception:
            pass
        self.cdp = None
        self.proc = None
        time.sleep(0.5)
        self._launch()

    def _print_once(self, html_file: Path, pdf_path: Path) -> int:
        self.cdp.call("Page.navigate", {"url": html_file.as_uri()})
        for _ in range(150):
            try:
                if self.cdp.eval("document.readyState") == "complete":
                    break
            except Exception:
                pass
            time.sleep(0.02)
        time.sleep(0.05)
        r = self.cdp.call("Page.printToPDF", {
            "printBackground": True, "preferCSSPageSize": True,
            "displayHeaderFooter": False,
        })
        data = base64.b64decode(r["data"])
        pdf_path.write_bytes(data)
        return len(data)

    def print_to_pdf(self, html_file: Path, pdf_path: Path) -> int:
        """打印；实例崩溃或调用失败时自动重启实例重试（最多 3 次尝试）。"""
        last = None
        for attempt in range(3):
            try:
                if attempt == 0 and self.proc and self.proc.poll() is None:
                    return self._print_once(html_file, pdf_path)
                self._restart()
                return self._print_once(html_file, pdf_path)
            except Exception as e:
                last = e
                time.sleep(0.3)
        raise last

    def close(self):
        try:
            if self.cdp:
                self.cdp.close()
        except Exception:
            pass
        try:
            if self.proc:
                self.proc.terminate()
        except Exception:
            pass
