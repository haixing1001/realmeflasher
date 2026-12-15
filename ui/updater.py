# -*- coding: utf-8 -*-
"""iMTKFlasher 手动在线更新器：最小化增量包 + 完整包双层机制。

设计要点：
1. 不在启动时自动弹窗检查；完全由用户点击 UI "检查更新" 手动触发。
2. 优先拉取 Release 中的 `manifest.json`（~1 KB），对比本地 `_internal/version.json`
   的 `deps_hash`（依赖/PyInstaller spec/Loader/partition_tools 指纹）：
   - 指纹一致 → 仅下载轻量 `iMTKFlasher-app-x64.zip`（仅含 exe 与轻资源，显著省流量）；
   - 指纹变化或缺失 → 下载完整 `iMTKFlasher-Windows-x64.zip`。
3. 后台 QThread 检查/下载，不阻塞 Qt 主线程；校验 SHA256 与 Zip 路径安全（防 Zip Slip）。
4. 仅在 `sys.frozen` 打包态下执行自替换（staging → .bat 等待退出 → robocopy 覆盖，不碰 `data/`）；
   源码运行态仅检测并提示最新版本。
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import urllib.error
import urllib.request
import zipfile

OWNER = "haixing1001"
REPO = "realmeflasher"
APP_NAME = "iMTKFlasher"

MANIFEST_URL_LATEST = (
    f"https://github.com/{OWNER}/{REPO}/releases/latest/download/manifest.json"
)
API_LATEST = f"https://api.github.com/repos/{OWNER}/{REPO}/releases/latest"
RELEASE_PAGE_LATEST = f"https://github.com/{OWNER}/{REPO}/releases/latest"

APP_ASSET_NAME = "iMTKFlasher-app-x64.zip"
FULL_ASSET_NAME = "iMTKFlasher-Windows-x64.zip"
LEGACY_FULL_ASSET_NAME = "MTKFlasher-Windows-x64.zip"

REQ_TIMEOUT = 20
DOWNLOAD_TIMEOUT = 120
CHUNK = 256 * 1024


# ------------------------------------------------------------------ 路径与本地状态
def _config():
    from ui import config as cfg
    return cfg


def install_dir() -> str:
    """onedir 安装根目录（exe 所在目录，源码态为项目根目录）。"""
    try:
        return _config().BASE
    except Exception:
        return (
            os.path.dirname(sys.executable)
            if getattr(sys, "frozen", False)
            else os.getcwd()
        )


def resource_dir() -> str:
    """PyInstaller 资源目录（onedir 下为 `_internal`，源码态为项目根目录）。"""
    try:
        return _config().RES
    except Exception:
        return install_dir()


def update_dir() -> str:
    # 更新临时文件夹放在软件根目录（exe 同级），不放在 data/ 下。
    # 原因：data/ 是运行时可写目录，可能被用户清理/重置；且 robocopy 覆盖
    # 安装目录时若 staging 在 data/ 内会与自身目录嵌套，导致复制/清理异常。
    path = os.path.join(install_dir(), "update")
    os.makedirs(path, exist_ok=True)
    return path


def exe_path() -> str:
    if getattr(sys, "frozen", False):
        return sys.executable
    return os.path.join(install_dir(), "MTKFlasher.exe")


def _version_json_candidates() -> list[str]:
    base = install_dir()
    res = resource_dir()
    candidates = [
        os.path.join(res, "version.json"),
        os.path.join(base, "_internal", "version.json"),
        os.path.join(base, "version.json"),
    ]
    seen = []
    for path in candidates:
        norm = os.path.normpath(path)
        if norm not in seen:
            seen.append(norm)
    return seen


def _read_pyproject_version(root_dir: str) -> str:
    pyproject = os.path.join(root_dir, "pyproject.toml")
    try:
        with open(pyproject, "r", encoding="utf-8") as handle:
            text = handle.read()
    except OSError:
        return "1.0.0"
    match = re.search(r'^version\s*=\s*"([^"]+)"', text, re.MULTILINE)
    return match.group(1).strip() if match else "1.0.0"


def local_version_info() -> dict:
    """读取本地版本与依赖指纹。

    返回字段：`app`, `version`, `tag`, `deps_hash`, `source`。
    打包版优先读 `_internal/version.json`；源码调试态回落到 `pyproject.toml`。
    """
    for candidate in _version_json_candidates():
        if not os.path.isfile(candidate):
            continue
        try:
            with open(candidate, "r", encoding="utf-8") as handle:
                data = json.load(handle)
            if isinstance(data, dict) and (data.get("tag") or data.get("version")):
                ver = str(data.get("version") or "").strip().lstrip("vV")
                tag = str(data.get("tag") or (f"v{ver}" if ver else "")).strip()
                if not ver and tag:
                    ver = tag.lstrip("vV")
                return {
                    "app": str(data.get("app") or APP_NAME),
                    "version": ver,
                    "tag": tag,
                    "deps_hash": str(data.get("deps_hash") or "").strip(),
                    "source": "version.json",
                }
        except Exception:
            continue

    ver = _read_pyproject_version(resource_dir())
    return {
        "app": APP_NAME,
        "version": ver,
        "tag": f"v{ver}-dev",
        "deps_hash": "",
        "source": "pyproject",
    }


def local_version_display() -> str:
    """用于 UI 展示的简短版本号（如 `v1.0.1` 或 `v0.3.0-dev`）。"""
    info = local_version_info()
    return info.get("tag") or f"v{info.get('version', '0.0.0')}"


# ------------------------------------------------------------------ 版本比较与包选择
def parse_version(tag: str) -> tuple[int, ...]:
    """将版本 tag（如 `v1.0.12`、`v0.3.0-win-b22`）解析为可比较的整数元组。"""
    nums = re.findall(r"\d+", str(tag or ""))
    return tuple(int(n) for n in nums)


def is_newer(remote_tag: str, local_tag: str) -> bool:
    """判断远端版本是否严格高于本地版本。"""
    remote_nums = parse_version(remote_tag)
    if not remote_nums:
        return False
    local_nums = parse_version(local_tag)
    if not local_nums:
        return bool(remote_tag and remote_tag != local_tag)
    return remote_nums > local_nums


def choose_package(local_info: dict, remote_manifest: dict) -> tuple[str, dict | None]:
    """根据 `deps_hash` 选择最省流量的更新包。

    返回 `(kind, asset_dict)`：
    - `("app", app_asset)`：依赖指纹匹配时仅更新轻量 app 层；
    - `("full", full_asset)`：依赖变化、缺失本地指纹或无 app 包时走完整包；
    - `("none", None)`：远端清单缺少可用资产。
    """
    if not isinstance(remote_manifest, dict):
        return ("none", None)

    local_hash = str((local_info or {}).get("deps_hash") or "").strip()
    remote_hash = str(remote_manifest.get("deps_hash") or "").strip()
    app_asset = remote_manifest.get("app_asset")
    full_asset = remote_manifest.get("full_asset")

    has_app = isinstance(app_asset, dict) and bool(app_asset.get("url"))
    has_full = isinstance(full_asset, dict) and bool(full_asset.get("url"))

    if local_hash and remote_hash and local_hash == remote_hash and has_app:
        return ("app", app_asset)
    if has_full:
        return ("full", full_asset)
    if has_app:
        return ("app", app_asset)
    return ("none", None)


def _format_size(num_bytes: int | float) -> str:
    size = float(max(0, num_bytes or 0))
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024 or unit == "GB":
            return f"{size:.1f} {unit}" if unit != "B" else f"{int(size)} B"
        size /= 1024.0
    return f"{size:.1f} GB"


# ------------------------------------------------------------------ 网络与清单解析
def _http_get_bytes(url: str, timeout: int = REQ_TIMEOUT) -> bytes:
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": f"{APP_NAME}-Updater/1.0",
            "Accept": "application/json, application/octet-stream, */*",
        },
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read()


def _http_get_json(url: str, timeout: int = REQ_TIMEOUT) -> dict:
    raw = _http_get_bytes(url, timeout=timeout)
    data = json.loads(raw.decode("utf-8"))
    if not isinstance(data, dict):
        raise ValueError("更新清单格式无效（非 JSON 对象）")
    return data


def _is_manifest_dict(data: dict) -> bool:
    return bool(
        isinstance(data, dict)
        and data.get("tag")
        and (isinstance(data.get("app_asset"), dict) or isinstance(data.get("full_asset"), dict))
    )


def normalize_release_to_manifest(release_data: dict, fetch_json=_http_get_json) -> dict:
    """把 GitHub Releases API 响应转换为统一的 manifest 结构。"""
    if _is_manifest_dict(release_data):
        return release_data

    assets = release_data.get("assets") or []
    by_name = {
        str(a.get("name") or ""): a
        for a in assets
        if isinstance(a, dict) and a.get("name")
    }

    manifest_asset = by_name.get("manifest.json")
    if manifest_asset and manifest_asset.get("browser_download_url"):
        try:
            loaded = fetch_json(manifest_asset["browser_download_url"])
            if _is_manifest_dict(loaded):
                if not loaded.get("notes") and release_data.get("body"):
                    loaded["notes"] = str(release_data.get("body") or "")
                return loaded
        except Exception:
            pass

    tag = str(release_data.get("tag_name") or release_data.get("name") or "").strip()

    def _pack_asset(asset_obj: dict | None) -> dict | None:
        if not asset_obj or not asset_obj.get("browser_download_url"):
            return None
        digest = str(asset_obj.get("digest") or "").strip()
        if digest.lower().startswith("sha256:"):
            digest = digest.split(":", 1)[1].strip()
        return {
            "name": str(asset_obj.get("name") or ""),
            "url": str(asset_obj.get("browser_download_url") or ""),
            "size": int(asset_obj.get("size") or 0),
            "sha256": digest,
        }

    app_packed = _pack_asset(by_name.get(APP_ASSET_NAME))
    full_packed = _pack_asset(
        by_name.get(FULL_ASSET_NAME) or by_name.get(LEGACY_FULL_ASSET_NAME)
    )

    return {
        "app": APP_NAME,
        "version": tag.lstrip("vV"),
        "tag": tag,
        "deps_hash": "",
        "app_asset": app_packed,
        "full_asset": full_packed,
        "notes": str(release_data.get("body") or ""),
        "html_url": str(release_data.get("html_url") or RELEASE_PAGE_LATEST),
    }


def fetch_latest_manifest() -> dict:
    """获取最新更新清单（优先直接下载 ~1 KB manifest.json，失败回退 Releases API）。"""
    override = os.environ.get("MTKFLASHER_UPDATE_URL", "").strip()
    if override:
        data = _http_get_json(override)
        return normalize_release_to_manifest(data)

    try:
        data = _http_get_json(MANIFEST_URL_LATEST)
        if _is_manifest_dict(data):
            data.setdefault("html_url", RELEASE_PAGE_LATEST)
            return data
    except (urllib.error.HTTPError, urllib.error.URLError, ValueError, OSError):
        pass

    release = _http_get_json(API_LATEST)
    return normalize_release_to_manifest(release)


# ------------------------------------------------------------------ 校验与安全解压
def verify_sha256(file_path: str, expected_sha256: str) -> bool:
    """计算文件 SHA256 并与期望值比对（不区分大小写）。"""
    expected = (expected_sha256 or "").strip().lower()
    if not expected:
        return False
    hasher = hashlib.sha256()
    with open(file_path, "rb") as handle:
        while True:
            chunk = handle.read(CHUNK)
            if not chunk:
                break
            hasher.update(chunk)
    return hasher.hexdigest().lower() == expected


def safe_zip_relpath(name: str) -> str:
    """校验 zip 成员相对路径，拦截绝对路径、盘符和 `..`（Zip Slip 防护）。"""
    raw = str(name or "").replace("\\", "/")
    if not raw or raw.startswith("/") or raw.startswith("//"):
        raise ValueError(f"非法压缩包路径：{name!r}")
    if len(raw) >= 2 and raw[1] == ":" and raw[0].isalpha():
        raise ValueError(f"压缩包包含盘符路径：{name!r}")
    parts = []
    for part in raw.split("/"):
        if part in ("", "."):
            continue
        if part == "..":
            raise ValueError(f"压缩包包含越界路径：{name!r}")
        parts.append(part)
    if not parts:
        return ""
    return "/".join(parts)


def extract_staging(zip_path: str, staging_dir: str) -> list[str]:
    """安全解压更新包到 staging 目录；若整体包在 `MTKFlasher/` 子目录内则自动剥离。"""
    if os.path.exists(staging_dir):
        shutil.rmtree(staging_dir)
    os.makedirs(staging_dir, exist_ok=True)
    staging_real = os.path.realpath(staging_dir)

    extracted: list[str] = []
    with zipfile.ZipFile(zip_path, "r") as zf:
        infos = [info for info in zf.infolist() if not info.is_dir()]
        validated: list[tuple[zipfile.ZipInfo, str]] = []
        for info in infos:
            rel = safe_zip_relpath(info.filename)
            if rel:
                validated.append((info, rel))

        # 仅当顶层是 MTKFlasher/ 或 iMTKFlasher/ 且根目录没有 MTKFlasher.exe 时剥离顶层目录
        rels = {rel for _, rel in validated}
        strip_prefix = ""
        for wrapper in ("MTKFlasher/", "iMTKFlasher/"):
            if (
                rels
                and "MTKFlasher.exe" not in rels
                and all(r.startswith(wrapper) for r in rels)
                and f"{wrapper}MTKFlasher.exe" in rels
            ):
                strip_prefix = wrapper
                break

        for info, rel in validated:
            out_rel = rel[len(strip_prefix):] if strip_prefix else rel
            if not out_rel:
                continue
            target = os.path.realpath(os.path.join(staging_real, *out_rel.split("/")))
            if os.path.commonpath([staging_real, target]) != staging_real:
                raise ValueError(f"解压目标逃逸暂存目录：{out_rel!r}")
            os.makedirs(os.path.dirname(target), exist_ok=True)
            with zf.open(info, "r") as src, open(target, "wb") as dst:
                shutil.copyfileobj(src, dst, CHUNK)
            extracted.append(out_rel)

    return extracted


def _write_apply_script(staging_dir: str, target_dir: str, launch_exe: str, pid: int) -> str:
    """生成退出后替换安装目录并重启的批处理脚本（绝不删除 `data/` 或既有 DLL）。

    诊断：全过程写到 update/apply.log，成功/失败各写一个标记文件，便于失败时定位。
    注意 bat 内保持纯 ASCII，避免不同代码页下中文注释导致解析错乱。
    """
    bat_path = os.path.join(update_dir(), "apply_update.bat")
    log_path = os.path.join(update_dir(), "apply.log")
    ok_flag = os.path.join(update_dir(), "APPLIED_OK")
    fail_flag = os.path.join(update_dir(), "APPLIED_FAIL")
    lines = [
        "@echo off",
        "setlocal EnableExtensions",
        f'set "SRC={os.path.abspath(staging_dir)}"',
        f'set "DST={os.path.abspath(target_dir)}"',
        f'set "EXE={os.path.abspath(launch_exe)}"',
        f'set "LOG={os.path.abspath(log_path)}"',
        f'set "OKFLAG={os.path.abspath(ok_flag)}"',
        f'set "FAILFLAG={os.path.abspath(fail_flag)}"',
        f"set PID={int(pid)}",
        'set TRIES=0',
        'echo apply script started > "%LOG%"',
        'echo SRC=%SRC% >> "%LOG%"',
        'echo DST=%DST% >> "%LOG%"',
        'echo EXE=%EXE% >> "%LOG%"',
        'echo PID=%PID% >> "%LOG%"',
        ":wait_pid",
        'tasklist /FI "PID eq %PID%" 2>nul | find "%PID%" >nul',
        "if errorlevel 1 goto do_copy",
        "set /A TRIES+=1",
        "if %TRIES% GEQ 60 goto pid_timeout",
        # timeout /t needs a console and fails under no-window/detached;
        # ping-based delay works everywhere (approx 1s).
        'ping -n 2 127.0.0.1 >nul 2>&1',
        "goto wait_pid",
        ":pid_timeout",
        'echo WARN: pid %PID% still alive after 60s, continue anyway >> "%LOG%"',
        ":do_copy",
        'echo copy start >> "%LOG%"',
        # /E /IS /IT: only overwrite files present in the package, keep other deps and data/.
        'robocopy "%SRC%" "%DST%" /E /IS /IT /R:8 /W:1 >> "%LOG%" 2>&1',
        "set RC=%ERRORLEVEL%",
        'echo robocopy rc=%RC% >> "%LOG%"',
        "if %RC% GEQ 8 goto copy_fail",
        'if exist "%FAILFLAG%" del "%FAILFLAG%" >nul 2>&1',
        'echo ok > "%OKFLAG%"',
        'echo copy ok, cleaning staging >> "%LOG%"',
        'rmdir /s /q "%SRC%" >nul 2>&1',
        'if exist "%EXE%" (',
        '    echo launching EXE >> "%LOG%"',
        '    start "" "%EXE%"',
        ') else (',
        '    echo WARN: EXE not found: %EXE% >> "%LOG%"',
        ')',
        'echo apply done >> "%LOG%"',
        'del "%~f0" >nul 2>&1',
        "exit /b 0",
        ":copy_fail",
        'echo copy failed, rc=%RC% >> "%LOG%"',
        'echo failed rc=%RC% > "%FAILFLAG%"',
        'del "%~f0" >nul 2>&1',
        "exit /b %RC%",
    ]
    with open(bat_path, "w", encoding="ascii", errors="replace") as handle:
        handle.write("\r\n".join(lines) + "\r\n")
    return bat_path


def launch_apply_and_exit(staging_dir: str) -> None:
    """启动隐藏批处理脚本并在当前进程退出后应用更新。"""
    bat = _write_apply_script(staging_dir, install_dir(), exe_path(), os.getpid())
    # 只用 CREATE_NO_WINDOW：DETACHED_PROCESS 会让 cmd 脱离控制台，导致
    # tasklist/find/重定向等在该环境下行为异常，是"点了更新只退出不安装"的根因。
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000) | getattr(
        subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200
    )
    subprocess.Popen(
        ["cmd.exe", "/c", bat],
        creationflags=flags,
        close_fds=True,
    )
    from PySide6.QtWidgets import QApplication
    app = QApplication.instance()
    if app is not None:
        app.quit()


# ------------------------------------------------------------------ Qt 异步更新流程
def check_for_updates_manual(win) -> None:
    """UI 点击"检查更新"入口：异步查 manifest → 确认 → 最小包下载 → 自替换重启。"""
    from PySide6.QtCore import QThread, QUrl, Qt, Signal
    from PySide6.QtGui import QDesktopServices
    from PySide6.QtWidgets import QDialog, QHBoxLayout, QVBoxLayout
    from .fluent import (
        BodyLabel,
        CaptionLabel,
        ProgressBar,
        PushButton,
        SubtitleLabel,
        confirm,
        notify_error,
        notify_info,
        notify_success,
        notify_warning,
    )

    if os.environ.get("MTKFLASHER_NO_UPDATE") == "1":
        notify_info(win, "更新已禁用", "环境变量 MTKFLASHER_NO_UPDATE=1 已启用，跳过在线检查。")
        return

    if getattr(win, "_update_busy", False):
        notify_info(win, "正在检查更新", "更新任务正在进行中，请稍候。")
        return

    win._update_busy = True
    btn = getattr(win, "btn_update", None)
    if btn is not None:
        btn.setEnabled(False)
        btn.setText("检查中...")

    def _finish_idle():
        win._update_busy = False
        if btn is not None:
            btn.setEnabled(True)
            btn.setText("检查更新")

    class _CheckWorker(QThread):
        succeeded = Signal(dict)
        failed = Signal(str)

        def run(self):
            try:
                manifest = fetch_latest_manifest()
                self.succeeded.emit(manifest)
            except Exception as exc:
                self.failed.emit(str(exc))

    class _DownloadWorker(QThread):
        progress = Signal(int, int)
        stage = Signal(str)
        succeeded = Signal(str)
        failed = Signal(str)

        def __init__(self, asset: dict, parent=None):
            super().__init__(parent)
            self._asset = asset
            self._cancelled = False

        def cancel(self):
            self._cancelled = True

        def run(self):
            zip_path = ""
            try:
                url = str(self._asset.get("url") or "")
                name = str(self._asset.get("name") or "update.zip")
                expected_sha = str(self._asset.get("sha256") or "").strip()
                expected_size = int(self._asset.get("size") or 0)
                if not url:
                    raise ValueError("更新清单中缺少下载地址")

                upd_root = update_dir()
                zip_path = os.path.join(upd_root, name)
                part_path = zip_path + ".part"
                staging = os.path.join(upd_root, "staging")

                self.stage.emit(f"正在下载 {name}...")
                req = urllib.request.Request(
                    url,
                    headers={"User-Agent": f"{APP_NAME}-Updater/1.0"},
                )
                with urllib.request.urlopen(req, timeout=DOWNLOAD_TIMEOUT) as resp:
                    total = expected_size or int(resp.headers.get("Content-Length") or 0)
                    done = 0
                    with open(part_path, "wb") as dst:
                        while True:
                            if self._cancelled:
                                raise RuntimeError("用户取消了下载")
                            buf = resp.read(CHUNK)
                            if not buf:
                                break
                            dst.write(buf)
                            done += len(buf)
                            self.progress.emit(done, total)

                if os.path.exists(zip_path):
                    os.remove(zip_path)
                os.replace(part_path, zip_path)

                if expected_sha:
                    self.stage.emit("正在校验 SHA256...")
                    if not verify_sha256(zip_path, expected_sha):
                        raise ValueError("更新包 SHA256 校验失败，已中止安装")

                self.stage.emit("正在解压暂存更新文件...")
                files = extract_staging(zip_path, staging)
                if not files:
                    raise ValueError("更新包为空，未包含可更新文件")
                try:
                    os.remove(zip_path)
                except OSError:
                    pass
                self.succeeded.emit(staging)
            except Exception as exc:
                for leftover in (zip_path + ".part" if zip_path else "",):
                    if leftover and os.path.exists(leftover):
                        try:
                            os.remove(leftover)
                        except OSError:
                            pass
                self.failed.emit(str(exc))

    def _start_download(remote_tag: str, kind: str, asset: dict):
        dlg = QDialog(win)
        dlg.setWindowTitle(f"下载 {APP_NAME} {remote_tag}")
        dlg.setMinimumWidth(420)
        dlg.setModal(True)

        lay = QVBoxLayout(dlg)
        lay.setContentsMargins(20, 18, 20, 18)
        lay.setSpacing(10)

        mode_desc = "增量热更包（仅程序主体）" if kind == "app" else "完整更新包"
        lbl_title = SubtitleLabel(f"正在获取 {remote_tag} · {mode_desc}")
        lbl_stage = BodyLabel("准备连接下载服务器...")
        bar = ProgressBar()
        bar.setRange(0, 100)
        bar.setValue(0)
        lbl_bytes = CaptionLabel("0 B")

        btn_cancel = PushButton("取消")
        row = QHBoxLayout()
        row.addWidget(lbl_bytes, 1)
        row.addWidget(btn_cancel)

        lay.addWidget(lbl_title)
        lay.addWidget(lbl_stage)
        lay.addWidget(bar)
        lay.addLayout(row)

        dl_worker = _DownloadWorker(asset, win)
        win._update_dl_worker = dl_worker

        def _on_progress(done: int, total: int):
            if total > 0:
                pct = min(100, int(done * 100 / total))
                bar.setRange(0, 100)
                bar.setValue(pct)
                lbl_bytes.setText(f"{_format_size(done)} / {_format_size(total)} ({pct}%)")
            else:
                bar.setRange(0, 0)
                lbl_bytes.setText(_format_size(done))

        def _on_done(staging_dir: str):
            dlg.accept()
            _finish_idle()
            if confirm(
                win,
                "更新包就绪",
                f"{APP_NAME} {remote_tag} 已完成校验并解压，是否立即重启软件完成更新？",
                yes="立即重启更新",
                cancel="稍后手动重启",
            ):
                try:
                    launch_apply_and_exit(staging_dir)
                except Exception as exc:
                    notify_error(win, "启动更新器失败", str(exc))

        def _on_dl_fail(err: str):
            dlg.reject()
            _finish_idle()
            if "取消" in err:
                notify_info(win, "已取消更新", "未对当前安装做任何修改。")
            else:
                notify_error(win, "下载更新失败", err)

        btn_cancel.clicked.connect(lambda: (btn_cancel.setEnabled(False), dl_worker.cancel()))
        dl_worker.stage.connect(lbl_stage.setText)
        dl_worker.progress.connect(_on_progress)
        dl_worker.succeeded.connect(_on_done)
        dl_worker.failed.connect(_on_dl_fail)
        dl_worker.start()
        dlg.exec()

    def _on_checked(manifest: dict):
        local_info = local_version_info()
        local_tag = local_info.get("tag") or "v0.0.0"
        remote_tag = str(manifest.get("tag") or "").strip()

        if not remote_tag:
            _finish_idle()
            notify_warning(win, "更新检查异常", "远端清单未包含有效版本号。")
            return

        if not is_newer(remote_tag, local_tag):
            _finish_idle()
            notify_success(win, "已是最新版本", f"当前 {local_tag} 已是最新版本。")
            return

        kind, asset = choose_package(local_info, manifest)
        if not asset:
            _finish_idle()
            notify_warning(win, "未找到更新包", f"已发现新版本 {remote_tag}，但尚未发布 Windows 安装包。")
            return

        size_str = _format_size(int(asset.get("size") or 0))
        if kind == "app":
            mode_text = f"最小增量更新（仅程序主体，约 {size_str}；依赖与固件库未变更）"
        else:
            mode_text = f"完整更新（含依赖或固件库变更，约 {size_str}）"

        notes = str(manifest.get("notes") or "").strip()
        if len(notes) > 280:
            notes = notes[:280].rstrip() + "..."
        notes_block = f"\n\n更新说明：\n{notes}" if notes else ""

        if not getattr(sys, "frozen", False):
            _finish_idle()
            msg = (
                f"当前版本：{local_tag}（源码运行态）\n"
                f"最新版本：{remote_tag}\n"
                f"对应更新方式：{mode_text}\n\n"
                "源码运行不支持自动替换 exe；是否前往浏览器打开发布页？"
                f"{notes_block}"
            )
            if confirm(win, f"发现新版本 {remote_tag}", msg, yes="打开发布页", cancel="关闭"):
                QDesktopServices.openUrl(
                    QUrl(str(manifest.get("html_url") or RELEASE_PAGE_LATEST))
                )
            return

        msg = (
            f"当前版本：{local_tag}\n"
            f"最新版本：{remote_tag}\n"
            f"更新方式：{mode_text}"
            f"{notes_block}"
        )
        if not confirm(win, f"发现新版本 {remote_tag}", msg, yes="立即下载更新", cancel="暂不更新"):
            _finish_idle()
            return

        _start_download(remote_tag, kind, asset)

    def _on_check_fail(err: str):
        _finish_idle()
        notify_error(win, "检查更新失败", f"无法获取最新版本信息：{err}")

    worker = _CheckWorker(win)
    win._update_check_worker = worker
    worker.succeeded.connect(_on_checked)
    worker.failed.connect(_on_check_fail)
    worker.start()
