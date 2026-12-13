#!/usr/bin/env bash
# MTKFlasher 一键环境配置（Linux）
#
# 用法：
#   bash setup.sh                 # 默认：uv(若可用) + Python 3.12 venv + 装依赖
#   PYTHON=3.13 bash setup.sh     # 指定 Python 版本
#   SKIP_UDEV=1 bash setup.sh     # 不打印 udev 提示
#
# 本脚本不需要 root。udev 规则单独执行 install_udev_rules.sh（需 root）。
set -euo pipefail

PYTHON="${PYTHON:-3.12}"
VENV=".venv"
REQ="requirements.txt"
cd "$(dirname "$0")"

# ---------- 国内镜像（下载慢时用；NO_MIRROR=1 关闭走官方源） ----------
# 包源：PyPI 国内镜像；Python 源：uv 从 GitHub 下 Python，用代理镜像加速。
if [ "${NO_MIRROR:-0}" != "1" ]; then
  PYPI_MIRROR="${PYPI_MIRROR:-https://pypi.tuna.tsinghua.edu.cn/simple}"
  PYTHON_MIRROR="${PYTHON_MIRROR:-https://gh-proxy.org/https://github.com/astral-sh/python-build-standalone/releases/download}"
  export UV_DEFAULT_INDEX="$PYPI_MIRROR"
  export UV_PYTHON_INSTALL_MIRROR="$PYTHON_MIRROR"
  echo "==> 已启用国内镜像（NO_MIRROR=1 可关闭）"
  echo "    包源    : $PYPI_MIRROR"
  echo "    Python源: $PYTHON_MIRROR"
else
  echo "==> 使用官方源（未启用国内镜像）"
fi

echo "==> MTKFlasher 环境配置"
echo "    Python 目标版本: ${PYTHON}"
echo "    虚拟环境目录  : ${VENV}"

# ---------- 1. 选择包管理器（优先 uv，回退 pip） ----------
USE_UV=0
if command -v uv >/dev/null 2>&1; then
  USE_UV=1
  echo "==> 检测到 uv ($(uv --version))：用它建 venv 并极速安装"
else
  echo "==> 未检测到 uv，回退 python3 -m venv + pip"
  echo "    （可选加速：curl -LsSf https://astral.sh/uv/install.sh | sh）"
fi

# ---------- 2. 检查编译工具链（capstone/keystone 可能需源码编译） ----------
MISS=0
for c in gcc git; do
  if ! command -v "$c" >/dev/null 2>&1; then
    echo "    [缺失] $c"
    MISS=1
  fi
done
if [ "${MISS}" = "1" ]; then
  echo "!! 缺少工具"
  echo "   sudo apt install -y build-essential git libusb-1.0-0-dev libxcb-cursor0  # Debian/Ubuntu"
  echo "   sudo pacman -S  python python-pip python-pipenv git libusb fuse2         # Arch Linux"
  echo "   sudo dnf install python3 git libusb1 fuse-libs                           # Fedora"
  echo "   完整系统依赖见 README.md「系统依赖」。"
  exit 1
fi

# ---------- 3. 建虚拟环境 ----------
if [ "$USE_UV" = "1" ]; then
  # uv 路径：用 pyproject.toml + uv.lock 精确复现环境。
  # uv sync 自动建 .venv（必要时下载 Python）、严格按 uv.lock 装依赖（多退少补）。
  # 锁文件 uv.lock 提交进 git，保证跨机器版本一致。
  echo "==> uv sync：按 uv.lock 精确复现依赖（pyproject.toml + uv.lock）"
  uv sync
else
  if ! python3 -c "import sys; sys.exit(0 if sys.version_info >= (3,11) else 1)"; then
    echo "!! 系统 python3 < 3.11（mtk_gpt 需 tomllib）。请装 Python 3.11+ 或安装 uv。"
    exit 1
  fi
  if [ ! -d "$VENV" ]; then
    echo "==> python3 -m venv ${VENV}"
    python3 -m venv "$VENV"
  fi
  # shellcheck disable=SC1091
  source "$VENV/bin/activate"
  echo "==> pip 安装依赖（${REQ}）"
  pip install -r "$REQ"
fi

echo
echo "==> 完成。激活环境：source ${VENV}/bin/activate"
echo "    启动：uv run main.py"

if [ "${SKIP_UDEV:-0}" != "1" ]; then
  echo
  echo "==> Linux 访问 MTK USB 需装 udev 规则（需 root，一次性）："
  echo "    bash install_udev_rules.sh"
  echo "    装完重启（或重新插拔 USB / 重新登录）生效。"
fi
