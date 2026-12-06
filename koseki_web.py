#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Aviutl戸籍謄本のHTML描画フロントエンド用バックエンド。

画面は ui/index.html（HTML/CSS/JavaScript）で描画し、.aup の解析や
ファイル移動などの処理は aviutl_koseki.py の中核ロジックを使う。
ローカルホストだけに小さなHTTPサーバーを立て、Edgeのアプリモードで
開く。外部ネットワークには公開しない。
"""

from __future__ import annotations

import io
import json
import mimetypes
import os
import secrets
import shutil
import subprocess
import sys
import threading
import time
import urllib.parse
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import aviutl_koseki as core


APP_DIR = Path(__file__).resolve().parent


def _is_windows() -> bool:
    return os.name == "nt"


def _powershell_pick(kind: str, initial: str, title: str) -> str:
    env = os.environ.copy()
    env["KOSEKI_PICK_INITIAL"] = initial or ""
    env["KOSEKI_PICK_TITLE"] = title
    if kind == "folder":
        script = r"""
Add-Type -AssemblyName System.Windows.Forms
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
$d = New-Object System.Windows.Forms.FolderBrowserDialog
$d.Description = $env:KOSEKI_PICK_TITLE
$d.ShowNewFolderButton = $true
if ($env:KOSEKI_PICK_INITIAL -and [IO.Directory]::Exists($env:KOSEKI_PICK_INITIAL)) {
  $d.SelectedPath = $env:KOSEKI_PICK_INITIAL
}

$owner = New-Object System.Windows.Forms.Form
$owner.TopMost = $true
$owner.ShowInTaskbar = $false
$owner.FormBorderStyle = [System.Windows.Forms.FormBorderStyle]::None
$owner.StartPosition = [System.Windows.Forms.FormStartPosition]::CenterScreen
$owner.Width = 1
$owner.Height = 1
$owner.Opacity = 0
$owner.Show()
$owner.Activate()
if ($d.ShowDialog($owner) -eq [System.Windows.Forms.DialogResult]::OK) {
  Write-Output $d.SelectedPath
}
$owner.Close()
"""
    else:
        filter_text = (
            "AviUtlプロジェクト (*.aup;*.aup2)|*.aup;*.aup2|すべてのファイル (*.*)|*.*"
            if kind == "aup" else
            "exedit.ini (*.ini)|*.ini|すべてのファイル (*.*)|*.*")
        env["KOSEKI_PICK_FILTER"] = filter_text
        script = r"""
Add-Type -AssemblyName System.Windows.Forms
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
$d = New-Object System.Windows.Forms.OpenFileDialog
$d.Title = $env:KOSEKI_PICK_TITLE
$d.Filter = $env:KOSEKI_PICK_FILTER
$d.CheckFileExists = $true
$initial = $env:KOSEKI_PICK_INITIAL
if ($initial -and [IO.File]::Exists($initial)) {
  $d.InitialDirectory = [IO.Path]::GetDirectoryName($initial)
  $d.FileName = [IO.Path]::GetFileName($initial)
} elseif ($initial -and [IO.Directory]::Exists($initial)) {
  $d.InitialDirectory = $initial
}

$owner = New-Object System.Windows.Forms.Form
$owner.TopMost = $true
$owner.ShowInTaskbar = $false
$owner.FormBorderStyle = [System.Windows.Forms.FormBorderStyle]::None
$owner.StartPosition = [System.Windows.Forms.FormStartPosition]::CenterScreen
$owner.Width = 1
$owner.Height = 1
$owner.Opacity = 0
$owner.Show()
$owner.Activate()
if ($d.ShowDialog($owner) -eq [System.Windows.Forms.DialogResult]::OK) {
  Write-Output $d.FileName
}
$owner.Close()
"""
    result = subprocess.run(
        ["powershell.exe", "-NoProfile", "-STA", "-Command", script],
        capture_output=True, text=True, encoding="utf-8",
        errors="replace", env=env,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    lines = [line.strip() for line in result.stdout.splitlines()
             if line.strip()]
    return lines[-1] if lines else ""


def _tk_pick(kind: str, initial: str, title: str) -> str:
    import tkinter as tk
    from tkinter import filedialog

    root = tk.Tk()
    root.withdraw()
    try:
        if kind == "folder":
            return filedialog.askdirectory(
                title=title, initialdir=initial or None) or ""
        filetypes = ([("AviUtlプロジェクト", "*.aup *.aup2"), ("すべて", "*.*")]
                     if kind == "aup" else
                     [("exedit.ini", "*.ini"), ("すべて", "*.*")])
        initialdir = initial if os.path.isdir(initial or "") else None
        return filedialog.askopenfilename(
            title=title, initialdir=initialdir, filetypes=filetypes) or ""
    finally:
        root.destroy()


def pick_path(kind: str, initial: str = "", title: str = "") -> str:
    if _is_windows():
        return _powershell_pick(kind, initial, title)
    return _tk_pick(kind, initial, title)


class KosekiWebApp:
    def __init__(self):
        self.config_path = core.resolve_config_path()
        self.config = core.load_config_file(self.config_path)
        if int(self.config.get("version", 1) or 1) < 2:
            # AviUtl2風デザインへの移行として、既定テーマをダークにする。
            self.config = core.save_config_file(
                self.config_path, version=2, dark=True)
        self.exedit_ini_path = core.apply_saved_exedit(
            self.config, self.config_path)
        self.lock = threading.RLock()
        self.aup_path = ""
        self.assets = []
        self.deps = {"fonts": [], "scripts": []}
        self.edit_time = ""
        self.dest = ""
        self.dedicated = ""
        self.scan = {
            "running": False,
            "done": 0,
            "total": 0,
            "results": [],
            "error": "",
            "scanned": 0,
        }
        self.thumb_cache = {}

    @property
    def base_dir(self) -> str:
        if not self.aup_path:
            return ""
        return os.path.dirname(os.path.abspath(self.aup_path))

    def save_config(self, **kwargs):
        self.config = core.save_config_file(self.config_path, **kwargs)
        return self.config

    def open_aup(self, path: str):
        if not path:
            raise ValueError(".aup が選ばれていない。")
        with open(path, "rb") as f:
            data = f.read()
        base_dir = os.path.dirname(os.path.abspath(path))
        assets = core.resolve_missing_assets(core.scan_aup(data), base_dir)
        with self.lock:
            self.aup_path = path
            self.assets = assets
            self.deps = core.parse_exedit_dependencies(data)
            self.edit_time = core.format_edit_time(
                core.parse_koseki_metadata(data))
            self.thumb_cache.clear()
            if not self.dest:
                self.dest = os.path.join(base_dir, "素材")
            if not self.dedicated:
                stem = os.path.splitext(os.path.basename(path))[0]
                self.dedicated = os.path.join(base_dir, stem)

    def asset_json(self, index: int, asset) -> dict:
        resolved = asset.resolved(self.base_dir)
        exists = os.path.isfile(resolved)
        size = os.path.getsize(resolved) if exists else 0
        return {
            "id": index,
            "name": asset.name,
            "path": asset.path,
            "refPath": asset.ref_path or asset.path,
            "resolved": resolved,
            "folder": asset.folder,
            "kind": asset.kind,
            "ext": asset.ext,
            "exists": exists,
            "risky": asset.risky,
            "size": size,
            "sizeLabel": core.human_size(size) if exists else "見つからない",
            "refs": len(asset.occurrences),
            "candidates": list(asset.candidates),
        }

    def state_json(self) -> dict:
        with self.lock:
            config = dict(self.config)
            assets = [self.asset_json(i, asset)
                      for i, asset in enumerate(self.assets)]
            layout = []
            if self.assets:
                entries = core.project_layout(self.assets, self.base_dir)
                index_by_id = {id(asset): i
                               for i, asset in enumerate(self.assets)}
                for entry in entries:
                    layout.append({
                        "assetId": index_by_id[id(entry.asset)],
                        "name": entry.asset.name,
                        "topLabel": entry.top_label,
                        "relpath": entry.relpath,
                        "src": entry.asset.resolved(self.base_dir),
                        "exists": entry.asset.exists(self.base_dir),
                    })
            return {
                "config": {
                    "aviutlPath": config.get("aviutl_path", ""),
                    "editFolder": config.get("edit_folder", ""),
                    "exeditIniPath": self.exedit_ini_path or
                    config.get("exedit_ini_path", ""),
                    "dark": bool(config.get("dark", True)),
                    "scanTarget": config.get("scan_target") or
                    os.path.join(os.path.expanduser("~"), "Downloads"),
                    "scanSearch": config.get("edit_folder") or
                    config.get("scan_search") or
                    os.path.join(os.path.expanduser("~"), "Documents"),
                },
                "aupPath": self.aup_path,
                "aupName": os.path.basename(self.aup_path),
                "baseDir": self.base_dir,
                "editTime": self.edit_time,
                "dest": self.dest,
                "dedicated": self.dedicated,
                "assets": assets,
                "deps": self.deps,
                "layout": layout,
                "scan": dict(self.scan),
            }

    def selected_assets(self, ids):
        selected = []
        for asset_id in ids or []:
            try:
                index = int(asset_id)
            except (TypeError, ValueError):
                continue
            if 0 <= index < len(self.assets):
                selected.append(self.assets[index])
        return selected

    def execute_and_report(self, plans, verb: str, dest: str,
                           copy_only: bool) -> str:
        search_roots = [self.config.get("edit_folder") or self.base_dir]
        moved, errors, other_rewritten = core.execute_moves(
            self.aup_path, plans, copy_only=copy_only,
            search_roots=search_roots)
        lines = []
        if moved:
            lines.append(f"{len(moved)}件を{verb}して参照パスを書き換えた。")
            if other_rewritten:
                lines.append(
                    "同じファイルを参照していた他の編集ファイル "
                    f"{other_rewritten}件の参照パスも書き換えた。")
            for plan in moved:
                if dest and plan.dst != os.path.join(dest, plan.asset.name):
                    lines.append(
                        f"同名のため改名: {plan.asset.name} → "
                        f"{os.path.basename(plan.dst)}")
        if errors:
            lines.append("")
            lines.append("できなかったもの:")
            lines.extend(f"・{error}" for error in errors)
        if moved:
            self.open_aup(self.aup_path)
        return "\n".join(lines) or "何も起きなかった。"

    def move_selected(self, ids, dest: str, copy_only: bool) -> str:
        if not self.aup_path:
            raise ValueError("先に .aup を開いてほしい。")
        selected = self.selected_assets(ids)
        if not selected:
            raise ValueError("移動する素材が選ばれていない。")
        if not dest:
            raise ValueError("移動先フォルダを指定してほしい。")
        self.dest = dest
        plans = core.plan_moves(selected, self.base_dir, dest)
        verb = "コピー" if copy_only else "移動"
        return self.execute_and_report(plans, verb, dest, copy_only)

    def rename_asset(self, asset_id, new_name: str,
                     copy_only: bool) -> str:
        selected = self.selected_assets([asset_id])
        if len(selected) != 1:
            raise ValueError("名前を変える素材が選ばれていない。")
        asset = selected[0]
        new_name = (new_name or "").strip()
        if not new_name or new_name in (".", "..") or \
                any(c in new_name for c in '\\/:*?"<>|'):
            raise ValueError("ファイル名に使えない文字が含まれている。")
        if new_name == asset.name:
            return "名前は変わっていない。"
        src = asset.resolved(self.base_dir)
        dst = os.path.join(os.path.dirname(src), new_name)
        if os.path.exists(dst):
            raise ValueError(f"同じ名前のファイルが既にある。\n{dst}")
        plan = core.MovePlan(asset=asset, src=src, dst=dst)
        return self.execute_and_report([plan], "改名", "", copy_only)

    def project_move(self, dedicated: str, copy_only: bool) -> str:
        if not self.aup_path:
            raise ValueError("先に .aup を開いてほしい。")
        if not dedicated:
            raise ValueError("専用フォルダを指定してほしい。")
        self.dedicated = dedicated
        verb = "コピー" if copy_only else "移動"
        search_roots = [self.config.get("edit_folder") or self.base_dir]
        result = core.execute_project_move(
            self.aup_path, self.assets, dedicated, copy_only=copy_only,
            copy_all_contents=False, search_roots=search_roots)
        lines = []
        if result.moved or (not result.errors and result.new_aup_path):
            lines.append(f"素材 {len(result.moved)}件を{verb}した。")
            lines.append(f"編集ファイル: {result.new_aup_path}")
            lines.append(f"{core.BAT_FILENAME} を配置した。")
            if result.other_rewritten:
                lines.append(
                    "同じファイルを参照していた他の編集ファイル "
                    f"{result.other_rewritten}件の参照パスも書き換えた。")
            if result.missing:
                lines.append(
                    f"見つからない素材 {len(result.missing)}件は参照のみ書き換え。")
        if result.errors:
            lines.append("")
            lines.append("できなかったもの:")
            lines.extend(f"・{error}" for error in result.errors)
        if not result.errors and os.path.isfile(result.new_aup_path):
            self.dest = dedicated
            self.dedicated = dedicated
            self.open_aup(result.new_aup_path)
        return "\n".join(lines) or "何も起きなかった。"

    def save_settings(self, payload: dict) -> str:
        edit_folder = str(payload.get("editFolder", "")).strip()
        ini_path = str(payload.get("exeditIniPath", "")).strip()
        dark = bool(payload.get("dark"))
        updates = {"edit_folder": edit_folder, "dark": dark}
        if edit_folder:
            updates["scan_search"] = edit_folder
        if ini_path and ini_path != self.exedit_ini_path:
            ext_map = core.load_exedit_ini(ini_path)
            if not ext_map:
                raise ValueError("[extension] セクションが見つからなかった。")
            core.set_extensions(ext_map)
            self.exedit_ini_path = ini_path
            updates["exedit_ini_path"] = ini_path
        self.save_config(**updates)
        if ini_path and self.aup_path:
            self.open_aup(self.aup_path)
        return "設定を保存した。"

    def start_scan(self, target: str, search: str):
        if self.scan["running"]:
            return
        if not target or not search:
            raise ValueError("対象フォルダと検索フォルダを指定してほしい。")
        if not os.path.isdir(search):
            raise ValueError("プロジェクト検索フォルダが見つからない。")
        self.save_config(scan_target=target, scan_search=search)
        self.scan = {
            "running": True, "done": 0, "total": 0,
            "results": [], "error": "", "scanned": 0,
        }

        def progress(done, total):
            self.scan["done"] = done
            self.scan["total"] = total

        def worker():
            try:
                results, scanned = core.find_projects_referencing(
                    search, target, progress=progress)
                self.scan["results"] = [{
                    "aupPath": aup_path,
                    "name": os.path.basename(aup_path),
                    "refs": refs,
                    "count": len(refs),
                } for aup_path, refs in results]
                self.scan["scanned"] = scanned
            except Exception as exc:  # UIへそのまま返す
                self.scan["error"] = str(exc)
            finally:
                self.scan["running"] = False

        threading.Thread(target=worker, daemon=True).start()

    def thumbnail(self, asset_id: int, large: bool):
        if not (0 <= asset_id < len(self.assets)):
            return None, "image/png"
        asset = self.assets[asset_id]
        resolved = asset.resolved(self.base_dir)
        try:
            mtime = os.path.getmtime(resolved)
        except OSError:
            mtime = 0
        key = (asset_id, large, mtime)
        if key in self.thumb_cache:
            return self.thumb_cache[key]
        size = (720, 480) if large else (336, 208)
        image = core.make_thumbnail(asset, self.base_dir, size=size)
        result = (None, "image/png")
        if image is not None:
            if isinstance(image, str):
                try:
                    data = Path(image).read_bytes()
                    mime = mimetypes.guess_type(image)[0] or "image/png"
                    result = (data, mime)
                except OSError:
                    pass
            else:
                buf = io.BytesIO()
                image.save(buf, format="PNG")
                result = (buf.getvalue(), "image/png")
        self.thumb_cache[key] = result
        return result

    def open_asset(self, asset_id):
        selected = self.selected_assets([asset_id])
        if not selected:
            raise ValueError("素材が選ばれていない。")
        path = selected[0].resolved(self.base_dir)
        if not os.path.isfile(path):
            raise ValueError("ファイルが見つからない。")
        if _is_windows():
            os.startfile(path)  # type: ignore[attr-defined]
        elif sys.platform == "darwin":
            subprocess.Popen(["open", path])
        else:
            subprocess.Popen(["xdg-open", path])


class KosekiRequestHandler(BaseHTTPRequestHandler):
    server_version = "AviutlKoseki"
    app: KosekiWebApp
    token: str
    last_heartbeat: float
    heartbeat_seen: bool

    def log_message(self, format, *args):
        pass

    def authorized(self, parsed) -> bool:
        query = urllib.parse.parse_qs(parsed.query)
        token = self.headers.get("X-Koseki-Token") or \
            (query.get("token") or [""])[0]
        return secrets.compare_digest(token, self.token)

    def send_bytes(self, data: bytes, content_type: str,
                   status: int = 200):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def send_json(self, payload: dict, status: int = 200):
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_bytes(data, "application/json; charset=utf-8", status)

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        if not self.authorized(parsed):
            self.send_json({"ok": False, "error": "unauthorized"}, 403)
            return
        try:
            if parsed.path in ("/", "/index.html"):
                html_path = APP_DIR / "ui/index.html"
                data = html_path.read_bytes()
                self.send_bytes(data, "text/html; charset=utf-8")
            elif parsed.path == "/logo.png":
                for candidate in (
                        APP_DIR / "koseki_logo.png",
                        APP_DIR / "installer/assets/koseki_logo.png"):
                    if candidate.is_file():
                        self.send_bytes(candidate.read_bytes(), "image/png")
                        return
                self.send_json({"ok": False, "error": "logo not found"}, 404)
            elif parsed.path == "/api/state":
                self.send_json({"ok": True, "state": self.app.state_json()})
            elif parsed.path.startswith("/thumb/"):
                asset_id = int(parsed.path.rsplit("/", 1)[1])
                query = urllib.parse.parse_qs(parsed.query)
                large = (query.get("size") or [""])[0] == "large"
                data, mime = self.app.thumbnail(asset_id, large)
                if data is None:
                    self.send_json(
                        {"ok": False, "error": "thumbnail not found"}, 404)
                else:
                    self.send_bytes(data, mime)
            else:
                self.send_json({"ok": False, "error": "not found"}, 404)
        except Exception as exc:
            self.send_json({"ok": False, "error": str(exc)}, 500)

    def do_POST(self):
        parsed = urllib.parse.urlparse(self.path)
        if not self.authorized(parsed):
            self.send_json({"ok": False, "error": "unauthorized"}, 403)
            return
        try:
            length = int(self.headers.get("Content-Length") or 0)
            payload = {}
            if length:
                payload = json.loads(
                    self.rfile.read(length).decode("utf-8"))
            message = self.handle_action(parsed.path, payload)
            self.send_json({
                "ok": True,
                "message": message,
                "state": self.app.state_json(),
            })
            if parsed.path == "/api/close":
                threading.Thread(
                    target=self.server.shutdown, daemon=True).start()
        except Exception as exc:
            self.send_json({"ok": False, "error": str(exc)}, 400)

    def handle_action(self, path: str, payload: dict) -> str:
        app = self.app
        if path == "/api/heartbeat":
            self.__class__.last_heartbeat = time.time()
            self.__class__.heartbeat_seen = True
            return ""
        if path == "/api/close":
            return ""
        if path == "/api/pick-aup":
            initial = app.config.get("edit_folder") or app.base_dir
            picked = pick_path("aup", initial, ".aup / .aup2 ファイルを選ぶ")
            if picked:
                app.open_aup(picked)
                return "プロジェクトを開いた。"
            return ""
        if path == "/api/open-aup":
            app.open_aup(str(payload.get("path", "")))
            return "プロジェクトを開いた。"
        if path == "/api/pick-folder":
            picked = pick_path(
                "folder", str(payload.get("initial", "")),
                str(payload.get("title", "フォルダを選ぶ")))
            return picked
        if path == "/api/pick-ini":
            initial = app.exedit_ini_path or app.config.get(
                "aviutl_path", "")
            return pick_path("ini", initial, "exedit.ini を選ぶ")
        if path == "/api/save-settings":
            return app.save_settings(payload)
        if path == "/api/move-selected":
            return app.move_selected(
                payload.get("ids", []),
                str(payload.get("dest", "")).strip(),
                bool(payload.get("copyOnly")))
        if path == "/api/rename":
            return app.rename_asset(
                payload.get("id"), str(payload.get("newName", "")),
                bool(payload.get("copyOnly")))
        if path == "/api/project-move":
            return app.project_move(
                str(payload.get("dedicated", "")).strip(),
                bool(payload.get("copyOnly")))
        if path == "/api/scan":
            app.start_scan(
                str(payload.get("target", "")).strip(),
                str(payload.get("search", "")).strip())
            return "チェックを開始した。"
        if path == "/api/open-asset":
            app.open_asset(payload.get("id"))
            return ""
        raise ValueError("unknown action")


def _find_edge() -> str:
    candidates = []
    for env_name in ("ProgramFiles(x86)", "ProgramFiles", "LOCALAPPDATA"):
        base = os.environ.get(env_name)
        if base:
            candidates.append(os.path.join(
                base, "Microsoft", "Edge", "Application", "msedge.exe"))
    found = shutil.which("msedge")
    if found:
        candidates.append(found)
    for candidate in candidates:
        if os.path.isfile(candidate):
            return candidate
    return ""


def _launch_browser(url: str):
    if os.environ.get("KOSEKI_NO_BROWSER") == "1":
        print(url, flush=True)
        return
    edge = _find_edge() if _is_windows() else ""
    if edge:
        profile_base = os.environ.get("LOCALAPPDATA") or \
            os.path.expanduser("~")
        profile = os.path.join(profile_base, "AviutlKoseki", "edge-profile")
        os.makedirs(profile, exist_ok=True)
        subprocess.Popen([
            edge,
            f"--app={url}",
            "--window-size=1320,880",
            "--no-first-run",
            "--disable-extensions",
            f"--user-data-dir={profile}",
        ], creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    else:
        webbrowser.open(url)


def run_web_gui(initial_aup: str = "") -> int:
    app = KosekiWebApp()
    if initial_aup:
        app.open_aup(initial_aup)
    token = secrets.token_urlsafe(24)
    handler = type("BoundKosekiRequestHandler", (KosekiRequestHandler,), {
        "app": app,
        "token": token,
        "last_heartbeat": time.time(),
        "heartbeat_seen": False,
    })
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    port = server.server_address[1]
    url = f"http://127.0.0.1:{port}/?token={urllib.parse.quote(token)}"

    def monitor():
        while True:
            time.sleep(5)
            if handler.heartbeat_seen and \
                    time.time() - handler.last_heartbeat > 45:
                server.shutdown()
                return

    threading.Thread(target=monitor, daemon=True).start()
    _launch_browser(url)
    try:
        server.serve_forever(poll_interval=0.5)
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0
