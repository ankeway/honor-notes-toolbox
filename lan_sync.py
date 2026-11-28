#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""局域网 Obsidian 同步：中心中继站模式（纯标准库，不引第三方依赖）。

一台机器的工具箱以服务端模式运行（保管主副本，监听端口），
其他机器以客户端模式连接，定时推送/拉取差异。

同步算法：清单对比 + 三方合并
- 每个文件记录 {size, mtime, sha1}；
- 服务端为每个设备保存"上次同步基线"（该设备上次看到的库状态）；
- 对比 当前客户端清单 / 服务端主副本 / 客户端基线：
  * 仅客户端变  → 客户端推送
  * 仅服务端变  → 客户端拉取
  * 两边都变    → 冲突：新 mtime 为正文，旧内容存为「（冲突·设备名·时间）」副本
  * 一方删除    → 按 mtime/基线判断传播删除，或保留被修改的一方
- 删除通过基线差异传播，永不产生"文件复活"。
"""
from __future__ import annotations

import base64
import hashlib
import json
import secrets
import socket
import threading
import time
import urllib.request
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

PROTO = 1
META_DIR = ".obsidian_sync"
STATE_FILE = "state.json"
CLIENT_FILE = "client.json"
EXCLUDE_DIRS = {META_DIR, ".trash", ".git", ".smart-env"}


def _now():
    return int(time.time() * 1000)


def sha1_file(p: Path) -> str:
    h = hashlib.sha1()
    with open(p, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def excluded(rel: str, name: str) -> bool:
    parts = rel.split("/")
    if any(x in EXCLUDE_DIRS for x in parts):
        return True
    if name == ".honor_sync_manifest.json" or name.endswith(".tmp"):
        return True
    if parts[0] == ".obsidian" and name.startswith("workspace"):
        return True
    return False


def conflict_target(local_path: Path, rel: str, dev_name: str) -> Path:
    """为本机文件生成不重名的冲突副本路径。"""
    p = Path(rel)
    ts = time.strftime("%Y%m%d-%H%M%S")
    cand = local_path.with_name(f"{p.stem}（冲突·{dev_name}·{ts}）{p.suffix}")
    i = 2
    while cand.exists():
        cand = local_path.with_name(f"{p.stem}（冲突·{dev_name}·{ts}·{i}）{p.suffix}")
        i += 1
    return cand


class ManifestCache:
    """按 size+mtime 缓存哈希值，避免每轮全量重算。"""

    def __init__(self):
        self._c: dict[str, tuple[tuple[int, int], str]] = {}

    def scan(self, root: Path) -> dict:
        root = Path(root)
        m = {}
        for p in sorted(root.rglob("*")):
            if not p.is_file():
                continue
            rel = p.relative_to(root).as_posix()
            if excluded(rel, p.name):
                continue
            st = p.stat()
            key = (st.st_size, int(st.st_mtime * 1000))
            old = self._c.get(rel)
            if old and old[0] == key:
                sha = old[1]
            else:
                sha = sha1_file(p)
                self._c[rel] = (key, sha)
            m[rel] = {"size": key[0], "mtime": key[1], "sha": sha}
        for rel in list(self._c):
            if rel not in m:
                del self._c[rel]
        return m


# ---------------------------------------------------------------------------
# 服务端（中继站）
# ---------------------------------------------------------------------------
class SyncServer:
    def __init__(self, root, port: int, emit=None):
        self.root = Path(root)
        self.port = int(port)
        self.emit = emit or (lambda s: None)
        self.cache = ManifestCache()
        self.lock = threading.RLock()
        self.httpd = None
        self.thread = None
        self.pair_code = f"{secrets.randbelow(10000):04d}"
        try:
            self.state = json.loads((self.root / META_DIR / STATE_FILE).read_text("utf-8"))
        except Exception:
            self.state = {}
        self.state.setdefault("devices", {})

    # ---- 状态持久化 ----
    def _save_state(self):
        try:
            (self.root / META_DIR).mkdir(parents=True, exist_ok=True)
            (self.root / META_DIR / STATE_FILE).write_text(
                json.dumps(self.state, ensure_ascii=False), "utf-8")
        except Exception as e:
            self.emit(f"[局域网] 保存服务端状态失败：{e}")

    def lan_ips(self) -> list[str]:
        ips = set()
        try:
            for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
                ip = info[4][0]
                if not ip.startswith("127."):
                    ips.add(ip)
        except Exception:
            pass
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            s.connect(("223.5.5.5", 80))
            ips.add(s.getsockname()[0])
            s.close()
        except Exception:
            pass
        return sorted(ips)

    def devices_text(self) -> str:
        lines = []
        for d in self.state["devices"].values():
            ts = d.get("last_sync") or 0
            t = time.strftime("%m-%d %H:%M:%S", time.localtime(ts / 1000)) if ts else "从未"
            lines.append(f"  · {d.get('name', '?')}  最近同步：{t}")
        return "\n".join(lines) if lines else "  （还没有设备连接）"

    # ---- 启停 ----
    def start(self):
        if self.httpd:
            return
        self.root.mkdir(parents=True, exist_ok=True)
        srv = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _json(self, obj, code=200):
                body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def _read(self):
                n = int(self.headers.get("Content-Length") or 0)
                if n <= 0 or n > 1024 * 1024 * 1024:
                    return {}
                return json.loads(self.rfile.read(n).decode("utf-8"))

            def _auth(self, payload) -> str | None:
                tok = payload.get("token") or self.headers.get("X-Token")
                devid = payload.get("device_id") or ""
                dev = srv.state["devices"].get(devid)
                if dev and tok and secrets.compare_digest(dev["token"], tok):
                    return devid
                return None

            def do_GET(self):
                if self.path == "/ping":
                    self._json({"ok": True, "service": "honor-lan-sync",
                                "proto": PROTO, "code_required": True})
                else:
                    self._json({"ok": False, "error": "not found"}, 404)

            def do_POST(self):
                try:
                    payload = self._read()
                    if self.path == "/pair":
                        self._json(srv.api_pair(payload))
                    elif self.path == "/sync":
                        devid = self._auth(payload)
                        if not devid:
                            self._json({"ok": False, "error": "未配对或令牌无效"}, 403)
                            return
                        self._json(srv.api_sync(devid, payload))
                    elif self.path == "/fetch":
                        devid = self._auth(payload)
                        if not devid:
                            self._json({"ok": False, "error": "未配对或令牌无效"}, 403)
                            return
                        self._json(srv.api_fetch(payload))
                    elif self.path == "/store":
                        devid = self._auth(payload)
                        if not devid:
                            self._json({"ok": False, "error": "未配对或令牌无效"}, 403)
                            return
                        self._json(srv.api_store(devid, payload))
                    else:
                        self._json({"ok": False, "error": "not found"}, 404)
                except Exception as e:
                    try:
                        self._json({"ok": False, "error": f"{type(e).__name__}: {e}"}, 500)
                    except Exception:
                        pass

        self.httpd = ThreadingHTTPServer(("0.0.0.0", self.port), H)
        self.httpd.daemon_threads = True
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()
        self.emit(f"[局域网] 服务端已启动，监听 0.0.0.0:{self.port}，配对码 {self.pair_code}")

    def stop(self):
        if self.httpd:
            self.httpd.shutdown()
            self.httpd.server_close()
            self.httpd = None
            self.emit("[局域网] 服务端已停止")

    # ---- API 实现 ----
    def api_pair(self, payload: dict) -> dict:
        with self.lock:
            if str(payload.get("code") or "") != self.pair_code:
                return {"ok": False, "error": "配对码不正确"}
            devid = uuid.uuid4().hex[:12]
            token = secrets.token_hex(16)
            name = str(payload.get("name") or "未命名设备")[:40]
            self.state["devices"][devid] = {"name": name, "token": token,
                                            "last_sync": 0, "base": {}}
            self._save_state()
            self.emit(f"[局域网] 设备「{name}」已配对")
            return {"ok": True, "device_id": devid, "token": token,
                    "server_name": socket.gethostname()}

    def _server_delete(self, p: str, dev_name: str, logs: list):
        f = self.root.joinpath(*p.split("/"))
        if f.exists():
            f.unlink()
            logs.append(f"已删除（来自 {dev_name}）：{p}")

    def _server_conflict_copy(self, p: str, dev_name: str, logs: list):
        f = self.root.joinpath(*p.split("/"))
        if f.exists():
            host = (socket.gethostname() or "服务端")[:20]
            cp = conflict_target(f, p, host)
            f.rename(cp)
            logs.append(f"冲突（{dev_name} 版本较新），本机旧版存为：{cp.name}")

    def api_sync(self, devid: str, payload: dict) -> dict:
        with self.lock:
            dev = self.state["devices"][devid]
            direction = payload.get("direction") or "both"
            cm = payload.get("manifest") or {}
            base = payload.get("base") or {}
            sm = self.cache.scan(self.root)
            dev_name = dev.get("name", "未知设备")
            pull, push, del_local, conflict_local, logs = [], [], [], [], []
            for p in sorted(set(cm) | set(sm)):
                c, s, b = cm.get(p), sm.get(p), base.get(p)
                if c and s and c["sha"] == s["sha"]:
                    continue
                if direction == "push":
                    # 单向：本机 → 服务器。客户端是主体，忽略服务端自身的变更。
                    if c and not s:
                        push.append(p)                       # 新文件 / 恢复被删文件
                    elif c and s:
                        if b and c["sha"] == b["sha"]:
                            pass                             # 客户端未动，不覆盖服务端
                        else:
                            if b and s["sha"] != b["sha"]:
                                self._server_conflict_copy(p, dev_name, logs)
                            push.append(p)                   # 客户端改动 → 覆盖
                    elif s and not c and b:
                        if s["sha"] != b["sha"]:
                            self._server_conflict_copy(p, dev_name, logs)  # 保留服务端改动
                        else:
                            self._server_delete(p, dev_name, logs)  # 客户端删了 → 传播
                    continue
                if direction == "pull":
                    # 单向：服务器 → 本机。服务端是主体（镜像），忽略客户端的变更。
                    if s and not c:
                        pull.append(p)                       # 服务端新文件
                    elif c and not s:
                        if b:
                            if c["sha"] != b["sha"]:
                                conflict_local.append(p)     # 本机改过 → 转副本保留
                            else:
                                del_local.append(p)          # 服务端删了 → 镜像删除
                    elif b and c["sha"] == b["sha"]:
                        pull.append(p)                       # 本机没改，直接覆盖
                    else:
                        conflict_local.append(p)             # 本机改过 → 转副本再覆盖
                        pull.append(p)
                    continue
                # 双向
                if c and not s:
                    if b and c["sha"] == b["sha"]:
                        del_local.append(p)      # 客户端未改、服务端已删
                    else:
                        push.append(p)           # 客户端新文件 / 改动了被删文件（恢复）
                elif s and not c:
                    if b and s["sha"] == b["sha"]:
                        self._server_delete(p, dev_name, logs)   # 客户端删、服务端没变
                    else:
                        pull.append(p)           # 服务端新文件 / 改动了被客户端删的文件
                else:
                    if b and c["sha"] == b["sha"]:
                        pull.append(p)           # 仅服务端改
                    elif b and s["sha"] == b["sha"]:
                        push.append(p)           # 仅客户端改
                    else:
                        if c["mtime"] >= s["mtime"]:
                            self._server_conflict_copy(p, dev_name, logs)
                            push.append(p)       # 客户端版更新：覆盖主副本
                        else:
                            conflict_local.append(p)
                            pull.append(p)       # 服务端版更新：客户端本地转冲突副本
            dev["last_sync"] = _now()
            # 基线更新：push 模式客户端状态不变；pull 模式客户端=服务端快照
            if direction == "push":
                dev["base"] = cm
            elif direction == "pull":
                dev["base"] = sm
            self._save_state()
            return {"ok": True, "pull": pull, "push": push,
                    "delete_local": del_local, "conflict_local": conflict_local,
                    "server_manifest": sm, "log": logs, "direction": direction}

    def api_fetch(self, payload: dict) -> dict:
        files = []
        for p in payload.get("paths") or []:
            f = self.root.joinpath(*p.split("/"))
            if f.is_file():
                st = f.stat()
                files.append({"path": p, "mtime": int(st.st_mtime * 1000),
                              "data_b64": base64.b64encode(f.read_bytes()).decode()})
        return {"ok": True, "files": files}

    def api_store(self, devid: str, payload: dict) -> dict:
        with self.lock:
            n = 0
            for item in payload.get("items") or []:
                f = self.root.joinpath(*item["path"].split("/"))
                f.parent.mkdir(parents=True, exist_ok=True)
                f.write_bytes(base64.b64decode(item["data_b64"]))
                mt = int(item.get("mtime") or 0)
                if mt:
                    ts = mt / 1000
                    try:
                        import os
                        os.utime(f, (ts, ts))
                    except Exception:
                        pass
                n += 1
            sm = self.cache.scan(self.root)
            if payload.get("direction") != "push":
                # push 模式的基线在 /sync 时已按客户端清单更新，这里不覆盖
                self.state["devices"][devid]["base"] = sm
            self.state["devices"][devid]["last_sync"] = _now()
            self._save_state()
            return {"ok": True, "applied": n, "server_manifest": sm}


# ---------------------------------------------------------------------------
# 客户端
# ---------------------------------------------------------------------------
class SyncClient:
    def __init__(self, addr: str, vault, emit=None):
        self.addr = addr.strip()
        self.vault = Path(vault)
        self.emit = emit or (lambda s: None)
        self.cache = ManifestCache()
        self.lock = threading.Lock()
        self.device: dict = {}
        self.base: dict = {}
        self.direction = "both"          # both / push / pull
        self.auto = False
        self.thread = None
        self.interval = 30
        self._load_state()

    # ---- 客户端状态（按库存放，换库不串线）----
    @property
    def state_path(self):
        return self.vault / META_DIR / CLIENT_FILE

    def _load_state(self):
        try:
            st = json.loads(self.state_path.read_text("utf-8"))
            entry = st.get("servers", {}).get(self.addr, {})
            self.device = entry.get("device") or {}
            self.base = entry.get("base") or {}
        except Exception:
            self.device, self.base = {}, {}

    def _save_state(self):
        try:
            st = {}
            if self.state_path.exists():
                st = json.loads(self.state_path.read_text("utf-8"))
            servers = st.setdefault("servers", {})
            servers[self.addr] = {"device": self.device, "base": self.base}
            self.state_path.parent.mkdir(parents=True, exist_ok=True)
            self.state_path.write_text(json.dumps(st, ensure_ascii=False), "utf-8")
        except Exception as e:
            self.emit(f"[局域网] 保存客户端状态失败：{e}")

    # ---- HTTP ----
    def _post(self, path: str, payload: dict, timeout: int = 180) -> dict:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(f"http://{self.addr}{path}", data=data,
                                     headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read().decode("utf-8"))

    def ping(self) -> dict:
        with urllib.request.urlopen(f"http://{self.addr}/ping", timeout=8) as r:
            return json.loads(r.read().decode("utf-8"))

    def pair(self, code: str, name: str) -> dict:
        r = self._post("/pair", {"code": str(code).strip(), "name": name})
        if r.get("ok"):
            self.device = {"device_id": r["device_id"], "token": r["token"], "name": name}
            self._save_state()
        return r

    def _local(self, rel: str) -> Path:
        return self.vault.joinpath(*rel.split("/"))

    def _batches(self, paths: list[str], limit_bytes: int = 8 << 20,
                 limit_files: int = 40) -> list[list[str]]:
        """按大小/个数把待传文件分批，避免单请求过大导致卡顿或超时。"""
        batches, cur, cur_bytes = [], [], 0
        for p in paths:
            try:
                sz = self._local(p).stat().st_size
            except OSError:
                sz = 0
            if cur and (cur_bytes + sz > limit_bytes or len(cur) >= limit_files):
                batches.append(cur)
                cur, cur_bytes = [], 0
            cur.append(p)
            cur_bytes += max(sz, 1)
        if cur:
            batches.append(cur)
        return batches

    # ---- 一轮同步 ----
    def sync_round(self) -> str:
        with self.lock:
            if not self.device:
                raise RuntimeError("尚未配对，请先连接服务端")
            cm = self.cache.scan(self.vault)
            r = self._post("/sync", {"device_id": self.device["device_id"],
                                     "token": self.device["token"],
                                     "direction": self.direction,
                                     "manifest": cm, "base": self.base})
            if not r.get("ok"):
                raise RuntimeError(r.get("error") or "服务端返回错误")
            for line in r.get("log") or []:
                self.emit(f"[局域网] {line}")
            # 1) 冲突：本机版本较旧 → 先把本地文件转成冲突副本，再拉取新版本
            n_conf = 0
            for p in r.get("conflict_local") or []:
                f = self._local(p)
                if f.exists():
                    cp = conflict_target(f, p, self.device["name"])
                    f.rename(cp)
                    n_conf += 1
            # 2) 删除
            n_del = 0
            for p in r.get("delete_local") or []:
                f = self._local(p)
                if f.exists():
                    f.unlink()
                    n_del += 1
            # 3) 拉取（分批 + 多线程并发传输，避免 UI 卡顿并提速）
            n_pull = 0
            pull_paths = list(r.get("pull") or [])
            if pull_paths:
                import os
                fb = self._batches(pull_paths)
                cnt_lock = threading.Lock()

                def pull_worker(batch: list[str]) -> int:
                    fr = self._post("/fetch", {"device_id": self.device["device_id"],
                                               "token": self.device["token"],
                                               "paths": batch})
                    k = 0
                    for item in fr.get("files") or []:
                        f = self._local(item["path"])
                        f.parent.mkdir(parents=True, exist_ok=True)
                        f.write_bytes(base64.b64decode(item["data_b64"]))
                        mt = int(item.get("mtime") or 0)
                        if mt:
                            ts = mt / 1000
                            try:
                                os.utime(f, (ts, ts))
                            except Exception:
                                pass
                        k += 1
                    return k

                n_pull = self._transfer(fb, pull_worker, len(pull_paths), "拉取", cnt_lock)
            # 4) 推送（分批 + 多线程并发）
            n_push = 0
            push_paths = [p for p in (r.get("push") or []) if self._local(p).is_file()]
            if push_paths:
                pb = self._batches(push_paths)
                cnt_lock2 = threading.Lock()

                def push_worker(batch: list[str]) -> int:
                    items = []
                    for p in batch:
                        f = self._local(p)
                        st = f.stat()
                        items.append({"path": p, "mtime": int(st.st_mtime * 1000),
                                      "data_b64": base64.b64encode(f.read_bytes()).decode()})
                    sr = self._post("/store", {"device_id": self.device["device_id"],
                                               "token": self.device["token"],
                                               "direction": self.direction,
                                               "items": items})
                    return sr.get("applied") or 0

                n_push = self._transfer(pb, push_worker, len(push_paths), "推送", cnt_lock2)
            if self.direction == "push":
                self.base = cm            # 单向推送：本机状态不变，基线=本机清单
            elif push_paths:
                # 并发推送后各响应的服务端清单有竞态，用一次轻量 /sync 拿最终服务端状态
                try:
                    r2 = self._post("/sync", {"device_id": self.device["device_id"],
                                              "token": self.device["token"],
                                              "direction": self.direction,
                                              "manifest": cm, "base": cm})
                    self.base = r2.get("server_manifest") or r.get("server_manifest") or self.base
                except Exception:
                    self.base = r.get("server_manifest") or self.base
            else:
                self.base = r.get("server_manifest") or self.base
            self._save_state()
            parts = [f"推送 {n_push}", f"拉取 {n_pull}", f"删除 {n_del}"]
            if n_conf:
                parts.append(f"冲突副本 {n_conf}")
            return "、".join(parts)

    def _transfer(self, batches: list[list[str]], worker, total: int,
                  label: str, cnt_lock: threading.Lock) -> int:
        """多线程并发传输各批次，输出进度日志；返回成功处理文件数。"""
        n_done = 0
        nb = len(batches)
        workers = min(4, nb)
        if total > 1:
            self.emit(f"[局域网] {label} {total} 个文件"
                      + (f"，分 {nb} 批、{workers} 线程并发传输…" if nb > 1 else "…"))
        from concurrent.futures import ThreadPoolExecutor

        def run(batch):
            nonlocal n_done
            k = worker(batch)
            with cnt_lock:
                n_done += k
                if total > 1 and n_done < total:
                    self.emit(f"[局域网] {label}进度 {n_done}/{total} 个")
            return k

        with ThreadPoolExecutor(max_workers=workers) as ex:
            list(ex.map(run, batches))
        return n_done

    # ---- 定时同步 ----
    def start_auto(self, interval: int):
        self.interval = max(5, int(interval))
        self.auto = True
        if self.thread and self.thread.is_alive():
            return

        def run():
            while self.auto:
                waited = 0
                while self.auto and waited < self.interval:
                    time.sleep(0.5)
                    waited += 0.5
                if not self.auto:
                    break
                try:
                    summary = self.sync_round()
                    if summary != "推送 0、拉取 0、删除 0":
                        self.emit(f"[局域网] 自动同步完成：{summary}")
                except Exception as e:
                    self.emit(f"[局域网] 自动同步失败：{type(e).__name__}: {e}")

        self.thread = threading.Thread(target=run, daemon=True)
        self.thread.start()
        self.emit(f"[局域网] 自动同步已开启，每 {self.interval} 秒一轮")

    def stop_auto(self) -> bool:
        """停止定时同步；返回是否原本处于运行状态（仅此时才打日志）。"""
        was = self.auto
        self.auto = False
        if was:
            self.emit("[局域网] 自动同步已停止")
        return was


def ping_server(addr: str, timeout: int = 8) -> dict:
    with urllib.request.urlopen(f"http://{addr.strip()}/ping", timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))
