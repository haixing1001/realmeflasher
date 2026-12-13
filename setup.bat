@echo off
rem MTKFlasher 一键环境配置（Windows 10/11）
rem 用法：双击运行，或在 cmd / PowerShell 里运行 setup.bat
rem 优先用 uv（自动下载 Python 3.12 + 极速装依赖 + 国内镜像）
rem 没有 uv 时可选安装 uv，或回退到系统 Python + pip
rem 本脚本无需管理员权限（USB 驱动单独安装，见末尾提示）
setlocal EnableDelayedExpansion
cd /d "%~dp0"

set "VENV=.venv"
set "REQ=requirements.txt"

rem ---------- 国内镜像（下载慢时用；设 NO_MIRROR=1 关闭） ----------
if "%NO_MIRROR%"=="1" (
    echo [信息] 使用官方源（未启用国内镜像）
) else (
    if not defined PYPI_MIRROR set "PYPI_MIRROR=https://pypi.tuna.tsinghua.edu.cn/simple"
    if not defined PYTHON_MIRROR set "PYTHON_MIRROR=https://gh-proxy.org/https://github.com/astral-sh/python-build-standalone/releases/download"
    set "UV_DEFAULT_INDEX=!PYPI_MIRROR!"
    set "UV_PYTHON_INSTALL_MIRROR=!PYTHON_MIRROR!"
    echo [信息] 已启用国内镜像（设 NO_MIRROR=1 可关闭）
    echo         包源    : !PYPI_MIRROR!
    echo         Python源: !PYTHON_MIRROR!
)
echo.

echo ============================================================
echo  MTKFlasher 环境配置 (Windows)
echo ============================================================
echo.

rem ---------- 1. 查找 uv（PATH 或默认安装位置） ----------
set "UV_EXE=uv"
where uv >nul 2>nul
if not errorlevel 1 goto have_uv
if exist "%USERPROFILE%\.local\bin\uv.exe" (
    set "UV_EXE=%USERPROFILE%\.local\bin\uv.exe"
    goto have_uv
)

rem ---------- 2. 没有 uv：问是否安装 ----------
echo [提示] 未检测到 uv。uv 可自动下载 Python 3.12 并极速安装依赖（推荐）。
echo.
echo   [1] 安装 uv（PowerShell 一行命令）
echo   [2] 跳过 uv，用系统 Python + pip（需已装 Python 3.11 以上）
echo.
set /p "CHOICE=请选择 [1/2]（回车默认 1）： "
if "%CHOICE%"=="2" goto pip_fallback

echo [步骤] 安装 uv ...
powershell -ExecutionPolicy ByPass -NoProfile -c "irm https://astral.sh/uv/install.ps1 | iex"
if errorlevel 1 (
    echo [错误] uv 安装失败。可手动安装后重跑，或选 2 改用 pip。
    goto fail
)
set "UV_EXE=%USERPROFILE%\.local\bin\uv.exe"
if not exist "%UV_EXE%" set "UV_EXE=uv"
echo [信息] uv 已安装：!UV_EXE!

:have_uv
echo [信息] 使用 uv：!UV_EXE!
echo.

rem ---------- 3. uv 建 venv（自动下载 Python 3.12） ----------
if exist "%VENV%\Scripts\python.exe" (
    echo [步骤] 复用已存在的虚拟环境 %VENV%
) else (
    echo [步骤] uv 创建 Python 3.12 虚拟环境（必要时自动下载 Python）...
    "!UV_EXE!" venv --python 3.12 "%VENV%"
    if errorlevel 1 goto fail
)

rem ---------- 4. uv 安装依赖 ----------
echo [信息] uv sync 按 uv.lock 精确复现依赖...
"%UV_EXE%" sync
if errorlevel 1 (
    echo.
    echo [提示] 若依赖安装失败，多为 Python 版本过新；
    echo        上面已用 uv 固定 Python 3.12，一般可避免。也可重跑并设 NO_MIRROR=1。
    goto fail
)
goto done

rem ---------- pip 回退路径 ----------
:pip_fallback
where python >nul 2>nul
if errorlevel 1 (
    echo [错误] 未找到 python。请先安装 Python 3.11 以上并勾选“添加到 PATH”。
    goto fail
)
for /f "tokens=2" %%v in ('python --version 2^>^&1') do echo [信息] 检测到 Python %%v
if not exist "%VENV%\Scripts\python.exe" (
    echo [步骤] 创建虚拟环境 %VENV% ...
    python -m venv "%VENV%"
    if errorlevel 1 goto fail
)
call "%VENV%\Scripts\activate.bat"
echo [步骤] 升级 pip 并安装依赖 ...
python -m pip install -U pip wheel setuptools
python -m pip install -r "%REQ%"
if errorlevel 1 goto fail

:done
echo.
echo ============================================================
echo  环境配置完成！
echo ============================================================
echo  启动程序：  uv run main.py
echo ============================================================
echo.
echo [重要] Windows 访问 MTK USB 设备还需安装驱动（一次性，手动）：
echo   1）UsbDk 64 位：https://github.com/daynix/UsbDk/releases/
echo      装后用 "UsbDkController -n" 应能看到 0x0E8D 设备
echo   2）MTK 串口驱动（或用 Windows 默认 COM 口驱动，确保无黄色感叹号）
echo   3）可选（仅“分区挂载成目录”需要）：WinFsp https://winfsp.dev/rel/
echo   4）将 COM 口转为 WinUSB ：Zadig https://zadig.akeo.ie/
echo.
pause
exit /b 0

:fail
echo.
echo [失败] 环境配置未完成，请按上方提示处理。
pause
exit /b 1
