# -*- coding: utf-8 -*-
"""在线更新：查 GitHub Releases → 提示 → 下载 → 暂存 → 退出后替换并重启。

设计上的几个约束（都绕开了才不折腾）
------------------------------------
1. **不依赖额外库**：只用标准库 + PySide6；打包后同样可用。
2. **不改 CI**：版本判定不靠"把 build 号烘进 exe"，而是
   a) 优先读 `data/update.json` 里上次装上的 tag（最可靠）；
   b) 没有则用 exe 的 mtime 与 release 的 published_at 比（解压保留 mtime）。
3. **能替换正在运行的 exe**：Windows 锁住运行中的文件，所以
   - 先把 zip 下载 + 解压到 `data/update/staging`（这一步在当前进程里做，出错马上知道）；
   - 再写一个 .bat：等本进程退出 → robocopy 覆盖安装目录 → 重新拉起 → 自删。
4. **可关**：环境变量 `MTKFLASHER_NO_UPDATE=1` 完全不检查；`MTKFLASHER_UPDATE_URL`
   可指向别的仓库（fork/镜像）。

安装目录取自 ui.config（onedir 下就是 exe 所在目录）。
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
import zipfile

OWNER = "haixing1001"
REPO = "realmeflasher"
API_LATEST = f"https://api.github.com/repos/{OWNER}/{REPO}/releases/latest"
ASSET_NAME = "MTKFlasher-Windows-x64.zip"

REQ_TIMEOUT = 20
CHUNK = 256 * 1024


# ------------------------------------------------------------------ 路径
def _config():
    from ui import config as cfg
    return cfg


def install_dir() -> str:
    """onedir 安装根目录（exe 所在目录）。"""
    try:
        return _config().BASE
    except Exception:
        return os.path.dirname(sys.executable) if getattr(sys, "frozen", False) else os.getcwd()


def update_dir() -> str:
    base = install_dir()
    path = os.path.join(base, "data", "update")
    os.makedirs(path, exist_ok=True)
    return path


def state_path() -> str:
    return os.path.join(update_dir(), "update.json")


def exe_path() -> str:
    if getattr(sys, "frozen", False):
        return sys.executable
    cfg = _config()
    return os.path.join(cfg.BASE, "MTKFlasher.exe")


# ------------------------------------------------------------------ 版本
def read_state() -> dict:
    try:
        with open(state_path(), "r", encoding="utf-8") as handle:
            data = json.load(handle)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def write_state(**kwargs) -> None:
    state = read_state()
    state.update(kwargs)
    try:
        with open(state_path(), "w", encoding="utf-8") as handle:
            json.dump(state, handle, ensure_ascii=False, indent=2)
    except Exception:
        pass


def local_build_time() -> float:
    """exe 的修改时间；onedir 解压会保留 zip 里的构建时间。"""
    try:
        return os.path.getmtime(exe_path())
    except Exception:
        return 0.0


def local_version() -> str:
    """给界面显示的当前版本：已装 tag 优先，否则 pyproject 的版本。"""
    state = read_state()
    if state.get("installed_tag"):
        return str(state["installed_tag"])
    try:
        import tomllib
        with open(os.path.join(_config().RES, "pyproject.toml"), "rb") as handle:
            return str(tomllib.load(handle).get("project", {}).get("version", "?"))
    except Exception:
        return "?"


# ------------------------------------------------------------------ 查询
def _request(url: str) -> bytes:
    req = urllib.request.Request(url, headers={
        "User-Agent": "MTKFlasher-updater",
        "Accept": "application/vnd.github+json",
    })
    with urllib.request.urlopen(req, timeout=REQ_TIMEOUT) as resp:
        return resp.read()


def latest_release() -> dict:
    """返回 {tag, name, notes, published_at, asset_url, asset_size}。"""
    url = os.environ.get("MTKFLASHER_UPDATE_URL", API_LATEST)
    payload = json.loads(_request(url).decode("utf-8", "replace"))
    assets = payload.get("assets") or []
    chosen = None
    for item in assets:
        if item.get("name") == ASSET_NAME:
            chosen = item
            break
    if chosen is None and assets:
        chosen = assets[0]
    return {
        "tag": payload.get("tag_name", ""),
        "name": payload.get("name", ""),
        "notes": payload.get("body", "") or "",
        "published_at": payload.get("published_at", ""),
        "asset_url": (chosen or {}).get("browser_download_url", ""),
        "asset_size": int((chosen or {}).get("size", 0) or 0),
        "prerelease": bool(payload.get("prerelease")),
    }


def _published_ts(text: str) -> float:
    """RFC3339 → 时间戳；失败返回 0。"""
    try:
        return time.mktime(time.strptime(text.replace("Z", "").split("+")[0], "%Y-%m-%dT%H:%M:%S"))
    except Exception:
        return 0.0


def has_update(info: dict) -> bool:
    state = read_state()
    installed = str(state.get("installed_tag") or "")
    tag = str(info.get("tag") or "")
    if not tag:
        return False
    if installed:
        return tag != installed
    # 没有记录时用发布时间与 exe mtime 比，留 60s 余量避免时区/取整误判
    return _published_ts(str(info.get("published_at") or "")) > local_build_time() + 60


# ------------------------------------------------------------------ 下载与暂存
def download(url: str, dest: str, progress=None) -> str:
    """下载到 dest，progress(done, total) 可回调。返回本地路径。"""
    req = urllib.request.Request(url, headers={"User-Agent": "MTKFlasher-updater"})
    with urllib.request.urlopen(req, timeout=60) as resp, open(dest, "wb") as out:
        total = int(resp.headers.get("Content-Length") or 0)
        done = 0
        while True:
            chunk = resp.read(CHUNK)
            if not chunk:
                break
            out.write(chunk)
            done += len(chunk)
            if progress:
                progress(done, total)
    return dest


def _zip_root(names: list[str]) -> str:
    """若所有条目同属一个顶层目录，返回该目录名（带/），否则空串。"""
    tops = {name.split("/", 1)[0] for name in names if name and not name.endswith("/")}
    if len(tops) == 1:
        top = tops.pop()
        if all(name == top or name.startswith(top + "/") for name in names):
            return top + "/"
    return ""


def extract_staging(zip_path: str, staging: str) -> str:
    """解压到 staging（先清空）。返回真正的"安装内容根"。"""
    if os.path.isdir(staging):
        for name in os.listdir(staging):
            target = os.path.join(staging, name)
            if os.path.isdir(target):
                import shutil
                shutil.rmtree(target, ignore_errors=True)
            else:
                try:
                    os.remove(target)
                except OSError:
                    pass
    os.makedirs(staging, exist_ok=True)
    with zipfile.ZipFile(zip_path) as bundle:
        names = bundle.namelist()
        bundle.extractall(staging)
    root = _zip_root(names)
    return os.path.join(staging, root.rstrip("/")) if root else staging


APPLY_TEMPLATE = """@echo off
setlocal
set "PID={pid}"
set "SRC={src}"
set "DST={dst}"
set "EXE={exe}"
rem 等原进程退出（最多 120 秒）
for /l %%i in (1,1,120) do (
  tasklist /FI "PID eq %PID%" 2>nul | find "%PID%" >nul || goto ready
  timeout /t 1 /nobreak >nul
)
:ready
timeout /t 1 /nobreak >nul
robocopy "%SRC%" "%DST%" /E /NFL /NDL /NJH /NJS /R:2 /W:1 >nul
if errorlevel 8 (
  echo [update] robocopy failed: %ERRORLEVEL%
  pause
  exit /b 1
)
start "" "%DST%\\%EXE%"
(goto) 2>nul & del "%~f0"
"""


def stage_and_schedule(info: dict, progress=None) -> str:
    """下载 + 解压 + 写替换脚本。返回脚本路径（调用方退出后它接管）。"""
    work = update_dir()
    zip_path = os.path.join(work, ASSET_NAME if info.get("asset_url") else "update.zip")
    download(info["asset_url"], zip_path, progress=progress)
    staging = os.path.join(work, "staging")
    src = extract_staging(zip_path, staging)
    dst = install_dir()
    exe = os.path.basename(exe_path())
    script = os.path.join(work, "apply_update.bat")
    with open(script, "w", encoding="gbk", newline="\r\n") as handle:
        handle.write(APPLY_TEMPLATE.format(pid=os.getpid(), src=src, dst=dst, exe=exe))
    write_state(pending_tag=info.get("tag", ""), pending_at=int(time.time()))
    return script


def launch_apply(script: str) -> None:
    """脱离当前进程启动替换脚本。"""
    flags = getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    subprocess.Popen(["cmd", "/c", "start", "", script], close_fds=True,
                     creationflags=flags, cwd=os.path.dirname(script))


# ------------------------------------------------------------------ 界面
def _fmt_size(value: int) -> str:
    if value <= 0:
        return "未知大小"
    size = float(value)
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024 or unit == "GB":
            return f"{size:.1f} {unit}"
        size /= 1024
    return f"{size:.1f} GB"


def _notes(text: str, limit: int = 900) -> str:
    text = (text or "").strip()
    return text if len(text) <= limit else text[:limit] + "\n…（更新说明过长，已截断）"


def check_and_prompt(win) -> None:
    """阻塞式检查 + 提示（应在后台线程或启动后调用）。"""
    from PySide6.QtWidgets import QMessageBox, QProgressDialog
    from PySide6.QtCore import Qt

    try:
        info = latest_release()
    except Exception as exc:  # noqa: BLE001
        QMessageBox.information(win, "检查更新", f"无法获取更新信息（可能没联网）：\n{type(exc).__name__}: {exc}")
        return

    if not has_update(info):
        QMessageBox.information(
            win, "检查更新",
            f"已是最新版本。\n当前：{local_version()}\n最新：{info.get('tag') or '?'}")
        return

    box = QMessageBox(win)
    box.setWindowTitle("发现新版本")
    box.setIcon(QMessageBox.Information)
    box.setText(
        f"当前：{local_version()}\n"
        f"最新：{info.get('tag')}（{_fmt_size(info.get('asset_size', 0))}）\n\n"
        f"{_notes(info.get('notes', ''))}")
    box.setStandardButtons(QMessageBox.Yes | QMessageBox.Cancel)
    box.button(QMessageBox.Yes).setText("下载并安装")
    box.button(QMessageBox.Cancel).setText("以后再说")
    if box.exec() != QMessageBox.Yes:
        return

    dialog = QProgressDialog("正在下载更新…", "取消", 0, 100, win)
    dialog.setWindowTitle("在线更新")
    dialog.setWindowModality(Qt.WindowModal)
    dialog.setMinimumDuration(0)
    dialog.setAutoClose(False)
    dialog.setAutoReset(False)
    dialog.setValue(0)

    state = {"cancel": False}

    def on_progress(done: int, total: int) -> None:
        if dialog.wasCanceled():
            state["cancel"] = True
            raise RuntimeError("用户取消")
        if total > 0:
            dialog.setValue(min(99, done * 100 // total))
        dialog.setLabelText(f"正在下载更新… {_fmt_size(done)} / {_fmt_size(total)}")

    try:
        dialog.show()
        from PySide6.QtWidgets import QApplication
        QApplication.processEvents()
        script = stage_and_schedule(info, progress=on_progress)
    except Exception as exc:  # noqa: BLE001
        dialog.close()
        QMessageBox.warning(win, "更新失败",
                            f"下载或解压失败：\n{type(exc).__name__}: {exc}")
        return
    dialog.setValue(100)
    dialog.close()

    QMessageBox.information(
        win, "准备完成",
        "更新已下载并解压到 data/update/staging。\n"
        "点击确定后程序会关闭，自动替换文件并重新启动。")
    launch_apply(script)
    from PySide6.QtWidgets import QApplication
    QApplication.quit()


def start_background_check(win) -> None:
    """启动后异步检查；有更新才提示，查不到就静默。"""
    if os.environ.get("MTKFLASHER_NO_UPDATE") == "1":
        return
    from PySide6.QtCore import QThread, Signal

    class _CheckThread(QThread):
        found = Signal(object)

        def run(self):
            try:
                info = latest_release()
            except Exception:
                return
            if has_update(info):
                self.found.emit(info)

    thread = _CheckThread()
    thread.found.connect(lambda _info: check_and_prompt(win))
    # 挂着 win，避免线程对象被回收
    win._update_thread = thread
    thread.start()


def main() -> int:
    """命令行入口：python -m ui.updater --check（CI/自检用，不启 GUI）。"""
    if "--check" in sys.argv:
        try:
            info = latest_release()
        except Exception as exc:  # noqa: BLE001
            print(f"[update] 查询失败：{type(exc).__name__}: {exc}")
            return 2
        print(f"当前版本: {local_version()}")
        print(f"最新 tag : {info.get('tag')}  资产 {_fmt_size(info.get('asset_size', 0))}")
        print(f"有新版本 : {has_update(info)}")
        return 0
    print(__doc__)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
