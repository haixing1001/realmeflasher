#!/usr/bin/env bash
# 安装 MTKFlasher 自带的 Linux udev 规则（需 root/sudo）。
# 让普通用户无需 sudo 即可访问 MTK USB 设备（Preloader / BROM 模式）。
# 用法：bash install_udev_rules.sh
# 装完需重启（或重新插拔 USB + 重新登录）让组权限生效。
set -euo pipefail

cd "$(dirname "$0")"
RULES_DIR="mtkclient/Setup/Linux"

if [ ! -d "$RULES_DIR" ] || ! ls "$RULES_DIR"/*.rules >/dev/null 2>&1; then
  echo "!! 找不到 udev 规则：$RULES_DIR/*.rules"
  exit 1
fi

if [ "$(id -u)" -ne 0 ]; then
  echo "==> 需要 root 安装 udev 规则，下面用 sudo（可能提示输入密码）"
  exec sudo "$0"
fi

echo "==> 拷贝 udev 规则到 /etc/udev/rules.d/"
for f in "$RULES_DIR"/*.rules; do
  echo "    cp $(basename "$f")"
  cp "$f" /etc/udev/rules.d/
done

echo "==> 重新加载 udev 规则"
udevadm control --reload-rules
udevadm trigger

USER_TARGET="${SUDO_USER:-$USER}"
echo "==> 将 ${USER_TARGET} 加入 dialout / plugdev / uucp 组"
usermod -aG dialout "$USER_TARGET" || true
usermod -aG plugdev "$USER_TARGET" || true
usermod -aG uucp "$USER_TARGET" || true

echo
echo "==> udev 规则安装完成。"
echo "    重要：需重启电脑（或重新插拔 USB + 重新登录）让组权限生效。"
echo "    验证：手机进 Preloader/BROM 后，设备应能被打开而无需 sudo。"
