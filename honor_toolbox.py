#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""荣耀笔记工具箱：Obsidian 同步 + PDF/Word 批量导出（合二为一）。"""
from __future__ import annotations

import html as html_lib
import json
import os
import queue
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import tkinter as tk
from datetime import datetime
from html.parser import HTMLParser
from pathlib import Path
from tkinter import filedialog, messagebox, ttk

import honor_core as hc
import lan_sync as ls

CONFIG = Path.home() / ".honor_toolbox.json"
EDGE_CANDIDATES = [
    r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
    r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
    r"C:\Program Files\Google\Chrome\Application\chrome.exe",
]


def load_config():
    try:
        c = json.loads(CONFIG.read_text(encoding="utf-8"))
    except Exception:
        c = {}
    c.setdefault("vault", "")
    c.setdefault("subdir", "荣耀笔记导入")
    c.setdefault("incremental", True)
    c.setdefault("out_dir", str(Path.home() / "Documents" / "荣耀笔记导出"))
    c.setdefault("format", "PDF")
    c.setdefault("scope", "全部笔记")
    c.setdefault("folder", "")
    c.setdefault("shutdown_after", False)
    c.setdefault("sync_scope", "全部笔记")
    # 兼容旧配置：原来是 scope="指定文件夹" + folder=具体路径
    if c.get("scope") == "指定文件夹" and c.get("folder"):
        c["scope"] = c["folder"]
    elif not c.get("scope"):
        c["scope"] = "全部笔记"
    return c


def save_config(c):
    try:
        CONFIG.write_text(json.dumps(c, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception:
        pass


def find_browser():
    for p in EDGE_CANDIDATES:
        if Path(p).is_file():
            return p
    return None


def html_document(title, body_html):
    return f"""<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">
<style>
@page {{ size: A4; margin: 18mm 16mm; }}
body {{ font-family: "Microsoft YaHei", "SimSun", serif; font-size: 12pt; line-height: 1.7; color:#222; }}
h1 {{ font-size: 20pt; border-bottom: 1px solid #ccc; padding-bottom: 8px; }}
img {{ max-width: 100%; height: auto; }}
p {{ margin: 6px 0; }}
</style></head><body><h1>{html_lib.escape(title)}</h1>{body_html}</body></html>"""


class DocHtml(HTMLParser):
    """把荣耀笔记 HTML 转成适合打印成 PDF 的 HTML 片段。"""
    TAGS = {"p", "div", "tr", "table", "ul", "ol", "li", "h1", "h2", "h3", "blockquote"}

    def __init__(self, img_cb):
        super().__init__(convert_charrefs=True)
        self.parts, self.img_cb, self.skip = [], img_cb, 0

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style", "svg"):
            self.skip += 1; return
        if self.skip:
            return
        if tag == "img":
            cid = re.match(r"cid:([0-9a-fA-F]+)", dict(attrs).get("src", ""))
            if cid:
                p = self.img_cb(cid.group(1))
                if p:
                    self.parts.append(f'<img src="{Path(p).as_uri()}">')
            return
        if tag == "br":
            self.parts.append("<br>"); return
        if tag in self.TAGS:
            self.parts.append(f"<{tag}>")

    def handle_endtag(self, tag):
        if tag in ("script", "style", "svg"):
            self.skip = max(0, self.skip - 1); return
        if not self.skip and tag in self.TAGS:
            self.parts.append(f"</{tag}>")

    def handle_data(self, data):
        if not self.skip and data:
            self.parts.append(html_lib.escape(data))

    def text(self):
        return "".join(self.parts)


class App:
    def __init__(self, root):
        self.root = root
        self.cfg = load_config()
        self.q, self.busy = queue.Queue(), False
        self._shutdown_pending = False
        self.lan_srv = None
        self.lan_cli = None
        self.folder_paths: list[str] = []
        root.title("荣耀笔记工具箱 v1.1 — Obsidian 同步 / PDF·Word 导出")
        root.geometry("1040x760")
        root.minsize(860, 640)
        root.protocol("WM_DELETE_WINDOW", self.on_close)
        # 窗口图标（exe 图标由 PyInstaller --icon 嵌入）
        try:
            base = getattr(sys, "_MEIPASS", str(Path(__file__).parent))
            self._icon_img = tk.PhotoImage(file=str(Path(base) / "app_icon.png"))
            root.iconphoto(True, self._icon_img)
        except Exception:
            pass

        top = ttk.Frame(root, padding=(12, 10, 12, 0))
        top.pack(fill="x")
        ttk.Label(top, text="荣耀笔记工具箱", font=("Microsoft YaHei", 14, "bold")).pack(side="left")
        ttk.Label(top, text="v1.1", font=("Microsoft YaHei", 9), foreground="#888").pack(side="left", padx=(6, 0), pady=(6, 0))
        self.env = tk.StringVar(value="正在检测荣耀笔记客户端...")
        ttk.Label(top, textvariable=self.env, foreground="#555").pack(side="right")
        self.root.after(100, self.detect)

        # 让选项卡更醒目：加大加粗字体 + 选中态高亮
        style = ttk.Style()
        style.configure("Bold.TNotebook.Tab", font=("Microsoft YaHei", 11, "bold"), padding=(16, 8))
        style.map("Bold.TNotebook.Tab",
                  foreground=[("selected", "#10233f")],
                  background=[("selected", "#d6e4ff")])
        nb = ttk.Notebook(root, style="Bold.TNotebook")
        nb.pack(fill="both", expand=True, padx=12, pady=10)
        self.tab_sync = ttk.Frame(nb, padding=10)
        self.tab_doc = ttk.Frame(nb, padding=10)
        self.tab_import = ttk.Frame(nb, padding=10)
        self.tab_lan = ttk.Frame(nb, padding=10)
        nb.add(self.tab_sync, text="①  荣耀笔记同步到Obsidian")
        nb.add(self.tab_doc, text="②  荣耀笔记导出Pdf/Word/md")
        nb.add(self.tab_import, text="③  导入到荣耀笔记")
        nb.add(self.tab_lan, text="④  Obsidian局域网同步")
        self.build_sync(self.tab_sync)
        self.build_doc(self.tab_doc)
        self.build_import(self.tab_import)
        self.build_lan(self.tab_lan)

        bottom = ttk.Frame(root, padding=(12, 4, 12, 12))
        bottom.pack(fill="both")
        ttk.Label(bottom, text="日志：").pack(anchor="w")
        self.log = tk.Text(bottom, height=12, wrap="word")
        self.log.pack(fill="both", expand=True)
        sb = ttk.Scrollbar(self.log, command=self.log.yview); sb.pack(side="right", fill="y")
        self.log.config(yscrollcommand=sb.set)
        self.status = tk.StringVar(value="就绪")
        ttk.Label(root, textvariable=self.status, anchor="w", padding=(12, 0, 12, 4)).pack(fill="x")
        ttk.Label(root, foreground="#888", justify="left", padding=(12, 0, 12, 6), wraplength=980,
                  text="免责声明：本工具仅用于个人笔记数据的同步、备份与导出，不修改荣耀笔记客户端的任何程序与文件；请遵守相关法律法规，妥善保管个人数据。").pack(fill="x")
        self.root.after(150, self.pump)
        self.emit("免责声明：本工具仅用于个人数据的同步/备份/导出，不修改荣耀笔记客户端的任何程序与文件。")

    # ---------- 界面构建 ----------
    def build_sync(self, f):
        row = ttk.Frame(f); row.pack(fill="x", pady=4)
        ttk.Label(row, text="Obsidian 库路径：").pack(side="left")
        self.vault = tk.StringVar(value=self.cfg["vault"])
        ttk.Entry(row, textvariable=self.vault).pack(side="left", fill="x", expand=True, padx=6)
        ttk.Button(row, text="浏览...", command=self.pick_vault).pack(side="left")

        row = ttk.Frame(f); row.pack(fill="x", pady=4)
        ttk.Label(row, text="导入子目录：").pack(side="left")
        self.subdir = tk.StringVar(value=self.cfg["subdir"])
        ttk.Entry(row, textvariable=self.subdir).pack(side="left", fill="x", expand=True, padx=6)

        # 同步范围：默认全部笔记，也可只同步某个文件夹
        row = ttk.Frame(f); row.pack(fill="x", pady=4)
        ttk.Button(row, text="读取文件夹列表", command=self.load_sync_folders).pack(side="left")
        ttk.Label(row, text="同步文件夹：").pack(side="left", padx=(16, 0))
        self.sync_scope = tk.StringVar(value=self.cfg.get("sync_scope", "全部笔记"))
        self.sync_scope_box = ttk.Combobox(row, textvariable=self.sync_scope,
                                           values=["全部笔记"], width=56, state="readonly")
        self.sync_scope_box.pack(side="left", fill="x", expand=True, padx=6)

        row = ttk.Frame(f); row.pack(fill="x", pady=8)
        self.inc = tk.BooleanVar(value=self.cfg["incremental"])
        ttk.Checkbutton(row, text="增量同步（只更新变化的笔记）", variable=self.inc).pack(side="left")

        row = ttk.Frame(f); row.pack(fill="x", pady=6)
        ttk.Button(row, text="立即同步", command=lambda: self.start("sync")).pack(side="left")
        ttk.Button(row, text="打开同步目录", command=self.open_vault).pack(side="left", padx=8)

        ttk.Label(f, text="说明：同步器会把荣耀笔记按原文件夹层级写成 Markdown，图片存入 _附件 子目录。\n"
                          "Obsidian 库路径由你指定；荣耀笔记客户端和附件目录由程序自动搜索。",
                  foreground="#666").pack(anchor="w", pady=10)

    def build_doc(self, f):
        row = ttk.Frame(f); row.pack(fill="x", pady=4)
        ttk.Label(row, text="导出目录：").pack(side="left")
        self.out = tk.StringVar(value=self.cfg["out_dir"])
        ttk.Entry(row, textvariable=self.out).pack(side="left", fill="x", expand=True, padx=6)
        ttk.Button(row, text="浏览...", command=self.pick_out).pack(side="left")

        # 导出格式放在读取文件夹列表上方
        row = ttk.Frame(f); row.pack(fill="x", pady=4)
        ttk.Label(row, text="导出格式：").pack(side="left")
        self.fmt = tk.StringVar(value=self.cfg["format"])
        ttk.Combobox(row, textvariable=self.fmt,
                     values=["PDF", "Word", "Markdown", "PDF+Word", "PDF+Word+Markdown"],
                     state="readonly", width=18).pack(side="left", padx=6)
        ttk.Label(row, text="并发线程：").pack(side="left", padx=(16, 0))
        self.export_workers = tk.StringVar(value=str(self.cfg.get("export_workers", 4)))
        ttk.Combobox(row, textvariable=self.export_workers, width=4, state="readonly",
                     values=["1", "2", "4", "8"]).pack(side="left", padx=6)

        # 与同步页一致：读取文件夹列表后，下拉里可选全部笔记或某个文件夹
        row = ttk.Frame(f); row.pack(fill="x", pady=4)
        ttk.Button(row, text="读取文件夹列表", command=self.load_folders).pack(side="left")
        ttk.Label(row, text="导出文件夹：").pack(side="left", padx=(16, 0))
        self.scope = tk.StringVar(value=self.cfg["scope"])
        self.folder_box = ttk.Combobox(row, textvariable=self.scope,
                                       values=["全部笔记"], width=58, state="readonly")
        self.folder_box.pack(side="left", fill="x", expand=True, padx=6)

        row = ttk.Frame(f); row.pack(fill="x", pady=8)
        self.btn_export = ttk.Button(row, text="开始导出", command=self._export_toggle)
        self.btn_export.pack(side="left")
        ttk.Button(row, text="打开导出目录", command=self.open_out).pack(side="left", padx=8)
        self.shutdown = tk.BooleanVar(value=self.cfg["shutdown_after"])
        ttk.Checkbutton(row, text="导出完成后自动关闭电脑（60 秒倒计时，可取消）",
                        variable=self.shutdown).pack(side="right")
        ttk.Label(f, text="说明：PDF 用系统 Edge/Chrome 生成；Word 用 python-docx；"
                          "Markdown 带 frontmatter 与图片（存于 _附件）。",
                  foreground="#666").pack(anchor="w", pady=10)

    def build_import(self, f):
        row = ttk.Frame(f); row.pack(fill="x", pady=4)
        ttk.Button(row, text="读取文件夹列表", command=self.load_import_folders).pack(side="left")
        ttk.Label(row, text="导入文件夹：").pack(side="left", padx=(12, 0))
        self.imp_folder = tk.StringVar(value="")
        self.imp_folder_box = ttk.Combobox(row, textvariable=self.imp_folder, width=62, state="readonly")
        self.imp_folder_box.pack(side="left", fill="x", expand=True, padx=6)

        row = ttk.Frame(f); row.pack(fill="x", pady=4)
        ttk.Button(row, text="选择文件（可多选）",
                   command=self.pick_import_files).pack(side="left")
        self.imp_files = tk.StringVar(value="尚未选择文件")
        ttk.Label(row, textvariable=self.imp_files,
                  foreground="#555").pack(side="left", padx=6)

        row = ttk.Frame(f); row.pack(fill="x", pady=8)
        ttk.Button(row, text="开始导入", command=lambda: self.start("import")).pack(side="left")

        ttk.Label(f, text="说明：.md 导入为文本笔记（正文里的 ![[图片]] 会一并导入）；\n"
                          ".docx 导入为文本笔记（含文档内图片）；.pdf 导入为 PDF 笔记。\n"
                          "导入前请先读取文件夹列表并选择导入文件夹。",
                  foreground="#666").pack(anchor="w", pady=10)

    def pick_import_files(self):
        paths = filedialog.askopenfilenames(
            title="选择要导入的文件",
            filetypes=[("笔记文件", "*.md *.markdown *.pdf *.docx"),
                       ("Markdown", "*.md *.markdown"), ("PDF", "*.pdf"),
                       ("Word", "*.docx"), ("所有文件", "*.*")])
        if paths:
            self._import_paths = list(paths)
            self.imp_files.set(f"已选 {len(paths)} 个文件：" + "、".join(Path(p).name for p in paths[:3]) +
                               ("..." if len(paths) > 3 else ""))
        else:
            self._import_paths = []
            self.imp_files.set("尚未选择文件")

    # ---------- 局域网同步 ----------
    def build_lan(self, f):
        import socket as _socket
        row = ttk.Frame(f); row.pack(fill="x", pady=4)
        ttk.Label(row, text="本机角色：").pack(side="left")
        self.lan_role = tk.StringVar(value="server")
        ttk.Radiobutton(row, text="服务端（中继站）", value="server",
                        variable=self.lan_role, command=self._lan_switch).pack(side="left", padx=6)
        ttk.Radiobutton(row, text="客户端", value="client",
                        variable=self.lan_role, command=self._lan_switch).pack(side="left")

        # 服务端区
        sf = self.lan_server_frame = ttk.Frame(f, padding=(0, 4, 0, 0))
        row = ttk.Frame(sf); row.pack(fill="x", pady=4)
        ttk.Label(row, text="同步库路径：").pack(side="left")
        self.lan_root = tk.StringVar(value=self.cfg.get("lan_root", self.cfg["vault"]))
        ttk.Entry(row, textvariable=self.lan_root).pack(side="left", fill="x", expand=True, padx=6)
        ttk.Button(row, text="浏览...", command=self._pick_lan_root).pack(side="left")
        row = ttk.Frame(sf); row.pack(fill="x", pady=4)
        ttk.Label(row, text="服务端口：").pack(side="left")
        self.lan_port = tk.StringVar(value=str(self.cfg.get("lan_port", 9433)))
        ttk.Entry(row, textvariable=self.lan_port, width=8).pack(side="left", padx=6)
        ttk.Button(row, text="启动服务", command=self._lan_server_toggle).pack(side="left", padx=6)
        self.btn_srv = row.winfo_children()[-1]
        self.lan_srv_info = tk.StringVar(value="")
        ttk.Label(sf, textvariable=self.lan_srv_info, foreground="#0a5",
                  justify="left").pack(anchor="w", pady=4)
        ttk.Label(sf, text="已连接设备：").pack(anchor="w")
        self.lan_devs = tk.StringVar(value="（尚未启动服务）")
        ttk.Label(sf, textvariable=self.lan_devs, foreground="#555",
                  justify="left").pack(anchor="w")

        # 客户端区
        cf = self.lan_client_frame = ttk.Frame(f, padding=(0, 4, 0, 0))
        row = ttk.Frame(cf); row.pack(fill="x", pady=4)
        ttk.Label(row, text="服务器地址：").pack(side="left")
        self.lan_addr = tk.StringVar(value=self.cfg.get("lan_addr", ""))
        ttk.Entry(row, textvariable=self.lan_addr, width=22).pack(side="left", padx=6)
        ttk.Label(row, text="如 192.168.1.10:9433", foreground="#888").pack(side="left")
        row = ttk.Frame(cf); row.pack(fill="x", pady=4)
        ttk.Label(row, text="设备名称：").pack(side="left")
        self.lan_dev_name = tk.StringVar(value=self.cfg.get("lan_dev_name", _socket.gethostname()))
        ttk.Entry(row, textvariable=self.lan_dev_name, width=18).pack(side="left", padx=6)
        ttk.Label(row, text="同步方向：").pack(side="left", padx=(16, 0))
        self.lan_dir = tk.StringVar(value=self.cfg.get("lan_direction", "双向同步"))
        ttk.Combobox(row, textvariable=self.lan_dir, width=24, state="readonly",
                     values=["双向同步", "只上传（本机→服务器）",
                             "只下载（服务器→本机）"]).pack(side="left", padx=6)
        row = ttk.Frame(cf); row.pack(fill="x", pady=4)
        ttk.Label(row, text="本机 Obsidian 库：").pack(side="left")
        self.lan_cli_vault = tk.StringVar(value=self.cfg.get("lan_cli_vault", self.cfg["vault"]))
        ttk.Entry(row, textvariable=self.lan_cli_vault).pack(side="left", fill="x", expand=True, padx=6)
        ttk.Button(row, text="浏览...", command=self._pick_lan_cli_vault).pack(side="left")
        row = ttk.Frame(cf); row.pack(fill="x", pady=4)
        ttk.Label(row, text="配对码（仅首次连接填）：").pack(side="left")
        self.lan_code = tk.StringVar(value="")
        ttk.Entry(row, textvariable=self.lan_code, width=8).pack(side="left", padx=6)
        ttk.Label(row, text="自动同步间隔（秒）：").pack(side="left", padx=(16, 0))
        self.lan_interval = tk.StringVar(value=str(self.cfg.get("lan_interval", 30)))
        ttk.Entry(row, textvariable=self.lan_interval, width=6).pack(side="left", padx=6)
        row = ttk.Frame(cf); row.pack(fill="x", pady=8)
        self.btn_connect = ttk.Button(row, text="连接服务端", command=self._lan_client_toggle)
        self.btn_connect.pack(side="left")
        ttk.Button(row, text="立即同步", command=self._lan_client_sync_once).pack(side="left", padx=8)
        self.btn_auto = ttk.Button(row, text="开启自动同步", command=self._lan_auto_toggle)
        self.btn_auto.pack(side="left")
        self.lan_cli_status = tk.StringVar(value="")
        ttk.Label(cf, textvariable=self.lan_cli_status, foreground="#0a5").pack(anchor="w", pady=4)

        ttk.Label(f, text="说明：一台电脑选「服务端」启动中继，其他电脑选「客户端」填服务器 IP 与配对码连接。\n"
                          "方向可选双向 / 只上传 / 只下载；冲突时新版本为正文，旧版本存为「（冲突·设备名·时间）」副本，不丢数据。\n"
                          "首次启动服务时 Windows 防火墙弹窗请选择「允许访问」。",
                  foreground="#666", justify="left").pack(anchor="w", pady=10)
        self._lan_switch()

    def _lan_switch(self):
        if self.lan_role.get() == "server":
            self.lan_client_frame.pack_forget()
            self.lan_server_frame.pack(fill="x")
        else:
            self.lan_server_frame.pack_forget()
            self.lan_client_frame.pack(fill="x")

    def _pick_lan_root(self):
        p = filedialog.askdirectory(initialdir=self.lan_root.get() or None)
        if p: self.lan_root.set(p)

    def _pick_lan_cli_vault(self):
        p = filedialog.askdirectory(initialdir=self.lan_cli_vault.get() or None)
        if p: self.lan_cli_vault.set(p)

    def _dir_value(self):
        return {"双向同步": "both", "只上传（本机→服务器）": "push",
                "只下载（服务器→本机）": "pull"}.get(self.lan_dir.get(), "both")

    def _lan_save_cfg(self):
        self.cfg.update(lan_root=self.lan_root.get(),
                        lan_port=int(self.lan_port.get() or 9433),
                        lan_addr=self.lan_addr.get(),
                        lan_dev_name=self.lan_dev_name.get(),
                        lan_interval=int(self.lan_interval.get() or 30),
                        lan_direction=self.lan_dir.get(),
                        lan_cli_vault=self.lan_cli_vault.get())
        save_config(self.cfg)

    def _lan_server_toggle(self):
        if self.lan_srv:
            self._lan_server_stop()
            self.btn_srv.config(text="启动服务")
        elif self._lan_server_start():
            self.btn_srv.config(text="停止服务")

    def _lan_server_start(self) -> bool:
        try:
            port = int(self.lan_port.get())
        except ValueError:
            messagebox.showerror("错误", "端口必须是数字")
            return False
        root = self.lan_root.get().strip()
        if not Path(root).is_dir():
            messagebox.showerror("错误", "同步库路径不存在")
            return False
        self._lan_save_cfg()
        if self.lan_srv:
            self.lan_srv.stop()
        self.lan_srv = ls.SyncServer(root, port, self.emit)
        self.lan_srv.start()
        ips = "、".join(self.lan_srv.lan_ips()) or "（未获取到局域网 IP）"
        self.lan_srv_info.set(f"本机 IP：{ips}（端口 {port}）\n"
                              f"配对码：{self.lan_srv.pair_code}（每次重启服务会重新生成）")
        self.lan_devs.set(self.lan_srv.devices_text())
        self._lan_dev_refresh()
        return True

    def _lan_dev_refresh(self):
        if self.lan_srv and self.lan_srv.httpd:
            self.lan_devs.set(self.lan_srv.devices_text())
            self.root.after(5000, self._lan_dev_refresh)

    def _lan_server_stop(self):
        if self.lan_srv:
            self.lan_srv.stop()
            self.lan_srv = None
            self.lan_srv_info.set("")
            self.lan_devs.set("（服务已停止）")

    def _lan_client_toggle(self):
        if getattr(self, "_lan_connecting", False):
            messagebox.showinfo("提示", "正在连接/首轮同步中，请稍候（可看日志进度）。")
            return
        if self.lan_cli:
            self._lan_client_disconnect()
        else:
            self._lan_client_connect()

    def _lan_client_disconnect(self):
        if self.lan_cli:
            self.lan_cli.stop_auto()
            self.lan_cli = None
            self.emit("[局域网] 已断开与服务端的连接")
        self.btn_connect.config(text="连接服务端")
        self.btn_auto.config(text="开启自动同步")
        self.lan_cli_status.set("未连接")

    def _lan_client_connect(self):
        addr = self.lan_addr.get().strip()
        vault = self.lan_cli_vault.get().strip()
        if not addr or ":" not in addr:
            messagebox.showerror("错误", "请填写服务器地址，如 192.168.1.10:9433")
            return
        if not Path(vault).is_dir():
            messagebox.showerror("错误", "本机 Obsidian 库路径不存在")
            return
        self._lan_connecting = True
        self._lan_save_cfg()
        self.root.after(0, lambda: self.lan_cli_status.set(f"连接中 {addr}…"))

        def work():
            try:
                cli = ls.SyncClient(addr, vault, self.emit)
                cli.direction = self._dir_value()
                cli.ping()
                if not cli.device:
                    code = self.lan_code.get().strip()
                    if not code:
                        raise RuntimeError("该库尚未配对过，请填写服务端显示的配对码")
                    r = cli.pair(code, self.lan_dev_name.get().strip() or "未命名设备")
                    if not r.get("ok"):
                        raise RuntimeError(r.get("error") or "配对失败")
                    self.emit(f"[局域网] 配对成功，已连接 {addr}")
                if self.lan_cli:
                    self.lan_cli.stop_auto()
                self.lan_cli = cli
                cli.direction = self._dir_value()
                self.emit(f"[局域网] 已连接 {addr}（{cli.device['name']}），未同步数据；"
                          f"点「立即同步」或「开启自动同步」开始传输")
                self.root.after(0, lambda: (
                    self.btn_connect.config(text="断开服务端"),
                    self.lan_cli_status.set(
                        f"已连接 {addr}（{cli.device['name']}）· 方向：{self.lan_dir.get()} · 未同步")))
            except Exception as e:
                self.emit(f"[局域网] 连接失败：{type(e).__name__}: {e}")
                self.root.after(0, lambda: self.lan_cli_status.set(f"连接失败：{e}"))
            finally:
                self._lan_connecting = False
        threading.Thread(target=work, daemon=True).start()

    def _lan_client_sync_once(self):
        cli = self.lan_cli
        if not cli:
            messagebox.showinfo("提示", "请先连接服务端")
            return
        if getattr(self, "_lan_syncing", False):
            self.emit("[局域网] 上一轮同步还在进行中，请等它完成再试")
            return
        self._lan_syncing = True

        def work():
            try:
                cli.direction = self._dir_value()
                summary = cli.sync_round()
                self.emit(f"[局域网] 手动同步完成：{summary}")
            except Exception as e:
                self.emit(f"[局域网] 同步失败：{type(e).__name__}: {e}")
            finally:
                self._lan_syncing = False
        threading.Thread(target=work, daemon=True).start()

    def _lan_auto_toggle(self):
        cli = self.lan_cli
        if not cli:
            messagebox.showinfo("提示", "请先连接服务端")
            return
        if cli.auto:
            cli.stop_auto()
            self.btn_auto.config(text="开启自动同步")
            self.lan_cli_status.set("自动同步已停止（连接仍保留）")
        else:
            try:
                interval = max(5, int(self.lan_interval.get() or 30))
            except ValueError:
                interval = 30
            cli.direction = self._dir_value()
            cli.start_auto(interval)
            self.btn_auto.config(text="停止自动同步")
            self.lan_cli_status.set(f"自动同步中（每 {interval} 秒）· 方向：{self.lan_dir.get()}")

    # ---------- 通用 UI ----------
    def detect(self):
        exe = hc.discover_honor_exe()
        res = hc.discover_resources()
        text = f"已检测到荣耀笔记：{Path(exe).name}" if exe else "未检测到荣耀笔记客户端"
        if res:
            text += f" ｜ 附件目录已找到"
        self.env.set(text)

    def pick_vault(self):
        p = filedialog.askdirectory(initialdir=self.vault.get() or None)
        if p: self.vault.set(p)

    def pick_out(self):
        p = filedialog.askdirectory(initialdir=self.out.get() or None)
        if p: self.out.set(p)

    def open_vault(self):
        p = Path(self.vault.get()) / self.subdir.get()
        if p.exists(): os.startfile(str(p))
        else: messagebox.showinfo("提示", "导入目录还不存在，先同步一次吧。")

    def open_out(self):
        p = Path(self.out.get())
        if p.exists(): os.startfile(str(p))
        else: messagebox.showinfo("提示", "导出目录还不存在。")

    def on_close(self):
        """窗口关闭：客户端保持当前状态继续运行。

        调试端口（9222）只存在于工具箱带参数启动的实例上，
        下次手动重启笔记客户端后端口即自动关闭。
        """
        self.root.destroy()

    def emit(self, line):
        self.q.put(line)

    def pump(self):
        while True:
            try: line = self.q.get_nowait()
            except queue.Empty: break
            self.log.insert("end", line + "\n"); self.log.see("end")
        self.root.after(150, self.pump)

    def load_folders(self):
        if self.busy: return
        threading.Thread(target=self._load_folders, daemon=True).start()

    # 三个页面的“读取文件夹列表”共用同一逻辑
    load_sync_folders = load_folders
    load_import_folders = load_folders

    def _load_folders(self):
        try:
            if not hc.ensure_debug(self.emit):
                raise RuntimeError("无法连接荣耀笔记客户端")
            data = hc.fetch_all(self.emit)
            path_of = hc.build_folder_map(data["folders"], data.get("i18n"))
            paths = sorted({"/".join(path_of(f["uuid"])) for f in data["folders"]})
            self._folder_name_to_uuid = {"/".join(path_of(f["uuid"])): f["uuid"]
                                         for f in data["folders"]}

            def cb():
                # 同步页、导出页：全部笔记 + 各文件夹
                self.sync_scope_box["values"] = ["全部笔记"] + paths
                self.folder_box["values"] = ["全部笔记"] + paths
                # 导入页：目标文件夹（不含“全部笔记”）
                self.imp_folder_box["values"] = paths
                if paths and not self.imp_folder.get():
                    self.imp_folder.set(paths[0])
                self.status.set(f"已读取 {len(paths)} 个文件夹，三个页面均已更新")
                self.emit(f"已读取 {len(paths)} 个文件夹，同步/导出/导入三个页面的下拉均已更新")
            self.root.after(0, cb)
        except Exception as e:
            self.emit(f"[错误] {e}")

    def _export_toggle(self):
        if self.busy:
            # 正在导出 → 请求停止
            self._export_stop = True
            self.btn_export.config(text="正在停止…", state="disabled")
            self.emit("[导出] 收到停止请求，正在处理完当前任务后停止…")
            return
        self.start("doc")

    def start(self, kind):
        if self.busy: return
        self.cfg.update(vault=self.vault.get(), subdir=self.subdir.get(), incremental=self.inc.get(),
                        out_dir=self.out.get(), format=self.fmt.get(),
                        scope=self.scope.get(), shutdown_after=self.shutdown.get(),
                        export_workers=max(1, int(self.export_workers.get() or 4)),
                        sync_scope=self.sync_scope.get())
        save_config(self.cfg)
        if kind == "sync" and not Path(self.cfg["vault"]).is_dir():
            messagebox.showerror("错误", "Obsidian 库路径不存在，请重新选择。")
            return
        if kind == "import":
            if not getattr(self, "_import_paths", None):
                messagebox.showerror("错误", "请先选择要导入的文件。")
                return
            if not getattr(self, "_folder_name_to_uuid", None) or not self.imp_folder.get():
                messagebox.showerror("错误", "请先读取文件夹列表并选择导入文件夹。")
                return
        self.busy = True
        self.status.set("运行中...")
        if kind == "doc":
            self._export_stop = False
            self.root.after(0, lambda: self.btn_export.config(text="停止导出", state="normal"))
        threading.Thread(target=self.worker, args=(kind,), daemon=True).start()

    def worker(self, kind):
        try:
            {"sync": self.sync, "doc": self.export, "import": self.import_notes}[kind]()
            self.status.set("完成")
        except Exception as e:
            self.emit(f"[错误] {type(e).__name__}: {e}")
            self.status.set("失败")
        finally:
            self.busy = False
            if kind == "doc":
                self.root.after(0, lambda: self.btn_export.config(text="开始导出", state="normal"))

    # ---------- 同步 ----------
    def sync(self):
        emit = self.emit
        out = Path(self.cfg["vault"]) / self.cfg["subdir"]
        out.mkdir(parents=True, exist_ok=True)
        mf = out / ".honor_sync_manifest.json"
        manifest = json.loads(mf.read_text(encoding="utf-8")) if mf.exists() else {}
        if not hc.ensure_debug(emit):
            raise RuntimeError("无法启动荣耀笔记调试接口，请确认已安装客户端。")
        data = hc.fetch_all(emit)
        path_of = hc.build_folder_map(data["folders"], data.get("i18n"))
        notes = data["notes"]
        scope = self.cfg.get("sync_scope", "全部笔记")
        if scope and scope != "全部笔记":
            notes = [n for n in notes if "/".join(path_of(n.get("folder_uuid") or "")) == scope]
        emit(f"同步范围：{scope}，共 {len(notes)} 篇笔记")
        store = hc.AttachmentStore(data["attachments"], out / "_附件", data.get("resource_dir"))
        created = updated = skipped = 0
        used: dict[tuple, set] = {}
        for i, n in enumerate(notes, 1):
            try:
                fp = path_of(n.get("folder_uuid") or "")
                d = out.joinpath(*[hc.safe_name(x) for x in fp])
                title = (n.get("title") or "无标题").strip()
                base = hc.safe_name(title)
                key = tuple(fp); names = used.setdefault(key, set())
                old = manifest.get(n["uuid"], {})
                rel = old.get("file")
                if rel and (out / rel).exists():
                    pass
                else:
                    rel = str((d / (base + ".md")).relative_to(out))
                    if rel.replace("\\", "/") in names or (out / rel).exists():
                        rel = str((d / (base + "_" + n["uuid"][:8] + ".md")).relative_to(out))
                names.add(rel.replace("\\", "/"))
                dest = out / rel
                sig = f"{n.get('modify_time')}|{len(n.get('html_content') or '')}"
                if self.cfg["incremental"] and dest.exists() and old.get("sig") == sig:
                    skipped += 1; continue
                p = hc.HtmlToMd(store.wiki); p.feed(n.get("html_content") or "")
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_text(hc.note_frontmatter(n) + p.text() + "\n", encoding="utf-8")
                manifest[n["uuid"]] = {"sig": sig, "file": rel, "title": title, "folder": "/".join(fp),
                                       "updated": datetime.now().isoformat(timespec="seconds")}
                if dest.exists() and old:
                    updated += 1
                else:
                    created += 1
            except Exception as e:
                emit(f"[警告] {n.get('title','')[:30]} 处理失败：{e}")
            if i % 200 == 0: emit(f"进度 {i}/{len(notes)}")
        mf.write_text(json.dumps(manifest, ensure_ascii=False, indent=1), encoding="utf-8")
        emit(f"同步完成：新增 {created}，更新 {updated}，跳过 {skipped}；图片 {len(store.copied)} 张，"
             f"缺失引用 {len(store.missing)} 条。")

    # ---------- 导出 ----------
    def export(self):
        emit = self.emit
        fmt = self.cfg["format"]
        out = Path(self.cfg["out_dir"]); out.mkdir(parents=True, exist_ok=True)
        work = Path(tempfile.mkdtemp(prefix="honor_export_"))
        try:
            if not hc.ensure_debug(emit):
                raise RuntimeError("无法连接荣耀笔记客户端")
            data = hc.fetch_all(emit)
            path_of = hc.build_folder_map(data["folders"], data.get("i18n"))
            store = hc.AttachmentStore(data["attachments"], work / "images", data.get("resource_dir"))
            md_store = (hc.AttachmentStore(data["attachments"], out / "_附件", data.get("resource_dir"))
                        if "Markdown" in fmt else None)
            notes = data["notes"]
            scope = self.cfg.get("scope", "全部笔记")
            if scope and scope != "全部笔记":
                notes = [n for n in notes if "/".join(path_of(n.get("folder_uuid") or "")) == scope]
            emit(f"导出范围：{scope}，待导出 {len(notes)} 篇（{fmt}）")
            browser = find_browser() if "PDF" in fmt else None
            if "PDF" in fmt and not browser:
                raise RuntimeError("没找到 Edge/Chrome，无法导出 PDF")
            workers = max(1, int(self.cfg.get("export_workers", 4)))
            printers = []
            if "PDF" in fmt:
                printers = [hc.PdfPrinter(browser, work / f"pdf_profile_{i}", emit)
                            for i in range(workers)]
                emit(f"PDF 打印引擎已就绪（{workers} 个浏览器实例并发打印）")
            try:
                from docx import Document
                from docx.shared import Inches
            except ImportError:
                if "Word" in fmt: raise RuntimeError("缺少 python-docx，无法导出 Word")

            class Collector(HTMLParser):
                def __init__(self):
                    super().__init__(convert_charrefs=True); self.items=[]; self.buf=[]; self.skip=0
                def flush(self):
                    t = "".join(self.buf).strip()
                    if t: self.items.append(("text", t))
                    self.buf = []
                def handle_starttag(self, tag, attrs):
                    if tag in ("script","style","svg"): self.skip+=1; return
                    if self.skip: return
                    if tag == "img":
                        m = re.match(r"cid:([0-9a-fA-F]+)", dict(attrs).get("src",""))
                        if m:
                            p = store.source_path(m.group(1))
                            if p and p.exists(): self.flush(); self.items.append(("img", p))
                    elif tag in ("p","div","br","tr","li"): self.flush()
                def handle_endtag(self, tag):
                    if tag in ("script","style","svg"): self.skip=max(0,self.skip-1); return
                    if not self.skip and tag in ("p","div","tr","li"): self.flush()
                def handle_data(self, data):
                    if not self.skip and data: self.buf.append(data)

            from concurrent.futures import ThreadPoolExecutor
            cnt_lock = threading.Lock()
            prog = [0]
            total = len(notes)

            def do_one(item):
                idx, n = item
                if self._export_stop:
                    return 0, 0, 0, 0        # 收到停止请求：剩余任务直接跳过
                n_pdf = n_word = n_md = n_fail = 0
                try:
                    title = (n.get("title") or "无标题").strip()
                    safe = hc.safe_name(title)
                    target = out.joinpath(*[hc.safe_name(x) for x in path_of(n.get("folder_uuid") or "")])
                    target.mkdir(parents=True, exist_ok=True)
                    src = n.get("html_content") or ""
                    if "PDF" in fmt:
                        d = DocHtml(lambda cid: str(store.source_path(cid)) if store.source_path(cid) else None)
                        d.feed(src)
                        hf = work / f"page_{idx}.html"
                        hf.write_text(html_document(title, d.text()), encoding="utf-8")
                        pdf = target / (safe + ".pdf")
                        if pdf.exists(): pdf.unlink()
                        try:
                            printers[idx % len(printers)].print_to_pdf(hf, pdf)
                        except Exception as e:
                            emit(f"[警告] PDF 失败：{title[:30]} — {str(e)[:100]}")
                        if pdf.exists() and pdf.stat().st_size > 500:
                            n_pdf = 1
                        else:
                            n_fail = 1
                    if "Word" in fmt:
                        doc = Document(); doc.add_heading(title, level=1)
                        c = Collector(); c.feed(src); c.flush()
                        for kind, v in c.items:
                            if kind == "text": doc.add_paragraph(v)
                            else:
                                try: doc.add_picture(str(v), width=Inches(5.5))
                                except Exception: pass
                        doc.save(target / (safe + ".docx")); n_word = 1
                    if "Markdown" in fmt:
                        def md_image(cid):
                            token = md_store.wiki(cid)
                            m = re.match(r"!\[\[_附件/([^\]]+)\]\]", token)
                            if m:
                                rel = os.path.relpath(out / "_附件" / m.group(1), target).replace("\\", "/")
                                return f"![]({rel})"
                            return token
                        p = hc.HtmlToMd(md_image); p.feed(src)
                        (target / (safe + ".md")).write_text(
                            hc.note_frontmatter(n) + p.text() + "\n", encoding="utf-8")
                        n_md = 1
                except Exception as e:
                    emit(f"[警告] {(n.get('title') or '')[:30]} 处理失败：{e}")
                    n_fail = 1
                with cnt_lock:
                    prog[0] += 1
                    if total > 20 and (prog[0] % 50 == 0 or prog[0] == total):
                        emit(f"导出进度 {prog[0]}/{total}")
                return n_pdf, n_word, n_md, n_fail

            n_pdf = n_word = n_md = n_fail = 0
            with ThreadPoolExecutor(max_workers=workers) as ex:
                for a, b, c2, d4 in ex.map(do_one, enumerate(notes)):
                    n_pdf += a; n_word += b; n_md += c2; n_fail += d4
            skipped = total - prog[0]
            extra = f"，Markdown {n_md} 份" if "Markdown" in fmt else ""
            extra += f"；最终失败 {n_fail} 篇（重试后仍失败，可再导一次）" if n_fail else ""
            if self._export_stop and skipped > 0:
                extra += f"；已手动停止，跳过 {skipped} 篇（未导出的下次导出会补上）"
            emit(f"导出完成：PDF {n_pdf} 份，Word {n_word} 份{extra}（{workers} 线程并发）。导出目录：{out}")
            if self.cfg["shutdown_after"] and not self._export_stop:
                self._shutdown_pending = True
                emit("[关机] 60 秒后自动关闭电脑；如需取消，请在运行框执行 shutdown -a")
                try:
                    subprocess.run(["shutdown", "/s", "/t", "60",
                                    "/c", "荣耀笔记工具箱导出完成，60 秒后关机"],
                                   capture_output=True, timeout=15)
                except Exception as e:
                    emit(f"[关机] 执行失败：{e}")
        finally:
            for printer in printers:
                try:
                    printer.close()
                except Exception:
                    pass
            shutil.rmtree(work, ignore_errors=True)


    # ---------- 导入 ----------
    def import_notes(self):
        emit = self.emit
        if not hc.ensure_debug(emit):
            raise RuntimeError("无法连接荣耀笔记客户端")
        c = hc.attach_suits()
        try:
            folder_uuid = self._folder_name_to_uuid.get(self.imp_folder.get())
            if not folder_uuid:
                raise RuntimeError("导入文件夹无效，请重新读取列表")
            importer = hc.NoteImporter(c, folder_uuid, emit)
            total = len(self._import_paths)
            ok = 0
            for i, p in enumerate(self._import_paths, 1):
                path = Path(p)
                try:
                    ext = path.suffix.lower()
                    if ext in (".md", ".markdown"):
                        importer.import_markdown(path)
                    elif ext == ".pdf":
                        importer.import_pdf(path)
                    elif ext == ".docx":
                        importer.import_docx(path)
                    else:
                        emit(f"[跳过] 不支持的格式：{path.name}")
                        continue
                    ok += 1
                    emit(f"[{i}/{total}] 已导入 {path.name}")
                except Exception as e:
                    emit(f"[失败] {path.name}：{type(e).__name__}: {e}")
            emit(f"导入完成：成功 {ok} / {total}，导入文件夹：{self.imp_folder.get()}")
        finally:
            c.close()


def main():
    root = tk.Tk()
    App(root)
    root.mainloop()


if __name__ == "__main__":
    main()
