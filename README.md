<div align="center">
  <img src="assets/hero.svg" alt="MTKFlasher — MediaTek 设备的图形化刷机、备份与救砖工具" width="100%">
</div>

> [!WARNING]
> **刷机、写分区、擦除、重建 GPT 均有变砖与数据丢失风险。** 操作前请务必备份
> `nvram` / `nvdata` / `persist` / `seccfg` / `frp` 等关键分区。作者不对变砖、
> 数据丢失、IMEI 或校准数据丢失负责。仅用于**你自己拥有或获授权的设备**。

<div align="center">
  <a href="#安装"><img alt="License: GPL v3" src="https://img.shields.io/badge/License-GPLv3-blue.svg"></a>
  <img alt="Platform" src="https://img.shields.io/badge/platform-Windows%20%7C%20Linux-lightgrey">
  <img alt="Python" src="https://img.shields.io/badge/python-3.12%2B-blue">
</div>

## 它能做什么

把设备重启到 preloader/BROM 模式连上电脑，MTKFlasher 就能完成一台 MTK 手机的**全流程维护**：读取分区表、一键备份、按名读写擦除、重建损坏的 GPT、解包并重刷固件、合成 super.img，以及救砖。

底层基于 [bkerler/mtkclient](https://github.com/bkerler/mtkclient) 引擎，用 PySide6 + Fluent 设计封装成带安全护栏的图形界面，支持 Windows / Linux。

![MTKFlasher 设备连接页：已连接 MT6991，显示芯片、HW Code、模式等设备概览](assets/conn.png)

## 为什么是它

刷一台 MTK 设备，通常要在命令行、多个独立工具和零散教程之间来回折腾。MTKFlasher 把整条链路整合进一个图形界面，装好即用：

- **一站式，不拼工具**：分区读写、备份恢复、GPT 重建、scatter/payload 刷写、super.img 重组、exploit 救砖——过去要分别用 mtkclient 命令行、payload-dumper、mtk-gpt-tool、oplus_super_packer 等多个工具完成的活，现在一个界面全部打通。
- **外部工具已内置**：`payload_dumper`、`oplus_super_packer`（含 lpmake 等 partition tools）、GPT 生成器都 vendored 进项目，装好就能用，不必自己找版本、配环境、敲命令。
- **把多步手工流程自动化**：备份自动按"基带 / 引导链 / 一机一码"分组并生成含 SHA256 的还原点；GPT 重建自动从 scatter 算布局、还能 Patch 保留原 GUID；super 重组自动解析 `super_def.json`、处理 Virtual A/B——原本要手算偏移、手动排序的步骤都替你做掉。
- **安全护栏**：危险分区默认不勾、擦除 / crash / 写入二次确认、恢复前校验 manifest / SHA256 / 容量 / GUID，任一不符直接拒绝。

## 功能与界面

### 分区表

读取设备 GPT，列出全部分区（偏移 / 大小 / 类型），按名勾选读 / 写 / 擦除，支持搜索过滤、危险分区标记、A/B 槽检测与切换。

![分区表页：97 个分区、勾选读写擦除、激活槽检测与切换](assets/partitions.png)

### 备份 / 恢复

关键分区 + GPT + preloader 引导区备份，按"基带 / 引导链 / 一机一码"语义分组勾选，生成含每分区 SHA256 的 `manifest.json`。恢复前校验 manifest / SHA256 / 扇区 / 容量 / GUID，任一不符直接拒绝。

![备份恢复页：按基带/引导链/一机一码分组勾选，含每分区 SHA256](assets/backup.png)

### GPT 重建

从 scatter XML 纯本地计算生成 PGPT/SGPT 镜像（不连设备），用于分区表损坏后救砖；也支持分析已有 PGPT.img、Patch 重建布局但保留原 GUID。

![GPT 重建页：解析 scatter XML 生成镜像，支持 Patch 保留原 GUID](assets/gpt.png)

### 常用操作

读取 Target Config（SBC/DAA/SLA）、设备日志、Crypto Footer，Dump BootROM / Preloader，Crash Preloader，以及重启到 Bootloader / 工厂 / Meta 等多种模式（通过 DA/BROM，不依赖 adb/fastboot）。

![常用操作页：读取安全配置、Dump BootROM/Preloader、多种重启目标](assets/tools.png)

<details>
<summary><b>Super 重组</b> — 把 ColorOS/OPLUS 固件包的逻辑分区合成可刷写的 super.img</summary>

调用内置 `oplus_super_packer`（纯本地、不碰设备），按官方 `super_def.json` 布局把散落的逻辑分区镜像（system/vendor/odm/my_* 等）合成 `super.img`，支持 Virtual A/B、full OTA、my_preload / my_company 覆盖。

![Super 重组页：解析 super_def.json 布局，合成可刷写的 super.img](assets/super.png)

</details>

<details>
<summary><b>payload 解包</b> — 把 Android OTA 的 payload.bin 解成分区镜像</summary>

进程内调用 payload_dumper，把 `payload.bin`（或含它的 ZIP 整包）解成各分区镜像（system/vendor/boot/dtbo…），纯本地、不碰设备，解出的 .img 可拿去刷写。支持本地路径或 http(s) 远程 URL。

![payload 解包页：解包 payload.bin 为分区镜像，支持本地/URL](assets/payload.png)

</details>

<details>
<summary><b>raw 读写</b> — 自定义绝对地址读写</summary>

GPT 损坏时按物理偏移直接读写 flash，用于救回关键数据。写入前二次确认。
</details>

底层引擎 mtkclient 还提供完整的 bootrom/preloader exploit（kamakiri / amonet / carbonara / heapbait 等）、DA 命令、RPMB / seccfg / vbmeta 等高级操作，均可通过命令行 `mtk.py` 直接调用。

## 安装

推荐使用 [uv](https://github.com/astral-sh/uv) 管理环境（自动解析并锁定依赖版本，保证可复现）。

### Windows

双击运行 `setup.bat`，脚本会自动安装 uv（若缺失）、创建 Python 3.12 虚拟环境并按 `uv.lock` 装好依赖。

### Linux

```bash
bash setup.sh
```

脚本默认使用国内镜像源加速（`NO_MIRROR=1` 可关闭）。

<details>
<summary>系统依赖（编译 capstone / keystone 可能需要）</summary>

```bash
# Debian / Ubuntu
sudo apt install -y build-essential git libusb-1.0-0-dev libxcb-cursor0
# Arch Linux
sudo pacman -S python python-pip git libusb fuse2
# Fedora
sudo dnf install python3 git libusb1 fuse-libs
```
</details>

### 手动安装（pip 回退）

```bash
python3 -m venv .venv
source .venv/bin/activate      # Windows: .venv\Scripts\activate.bat
pip install -r requirements.txt
```

### 打包成 exe（可选）

项目用 **PyInstaller onedir** 打包（不用 onefile：引擎以子进程方式跑，onefile 会让每个子进程重新解压到临时缓存）。打包配置在 `MTKFlasher.spec`。

```bash
# 装打包工具
uv sync --group dev                 # 或: pip install pyinstaller

# 打包
uv run pyinstaller MTKFlasher.spec --noconfirm --clean	# uv
pyinstaller MTKFlasher.spec --noconfirm --clean 		# pip
```

产物在 `dist/MTKFlasher/`，主程序 `MTKFlasher.exe`（Windows）或 `MTKFlasher`（Linux）。

> [!NOTE]
> **`data/` 不会被打进包里**，打包只包含只读资源（DA/Auth、payloads、helper 工具等，落在 `_internal/`）；可写的 `data/`（存备份、日志）由程序在**首次运行时自动创建在 exe 旁边**，属于用户数据，删掉也会在下次使用时重建。
>
> 此打包方式已在 **Windows 10/11 真机**验证：exe 正常启动、UAC 自动申请管理员权限、libusb 驱动路径、`data/` 落在 exe 旁均确认可用。

## 测试

项目自带一套离线单测，覆盖刷机流程里出错代价最高的纯逻辑（绝对地址计算、GPT 生成与解析、输出解析器、刷写计划、备份校验、sparse 展开、DA/Auth 自动探测与运行时路径），全部不碰设备、不碰 GUI，秒级跑完。

```bash
uv sync --group dev        # 装 pytest（dev 依赖组）
uv run pytest              # 跑全部测试
```

测试分三档，按"出错代价"排序：

| 档位 | 覆盖模块 | 重点 |
|---|---|---|
| 变砖风险 | `rawaddr`、`gpt`、`backup` | 绝对地址校验、GPT 生成与 round-trip、备份 SHA256/容量/GUID 校验、危险分区分类 |
| 核心逻辑 | `session`、`flash_plan` | mtkclient 输出解析、刷写计划与 preflight 拒绝路径 |
| 数据处理 | `sparse`、`scatter` | sparse 判定与四种 chunk 展开、错误分支 |
| 环境/配置 | `config` | DA/Auth 自动探测、`data/` 路径（源码 vs 冻结）、`ensure_dirs` |

测试用真实数据驱动：解析器跑的是实机 mtkclient 日志，刷写计划跑的是一份真实 ColorOS 深刷包，备份校验跑的是真机 `misc.bin`。

> [!NOTE]
> 部分集成测试依赖一份真实固件包，通过环境变量 `MTKFLASHER_PKG` 指向包含 scatter 与镜像的目录；未设置时这些用例自动跳过，其余测试不受影响。

## 使用

```bash
# 启动图形界面（uv 会自动使用 .venv 里锁定的环境）
uv run main.py

# 无界面自检（验证解析器，CI / 排查用，不连设备）
uv run main.py --selftest
```

Windows 下程序会自动请求管理员权限（UAC）；Linux 需先安装 udev 规则：

```bash
sudo bash install_udev_rules.sh
```

连接设备：让设备进入重启状态，在 preloader/BROM 的短暂握手窗口（约 0.3s）内点击连接。

> [!NOTE]
> 首次使用建议先做一次**完整备份**（备份 / 恢复页，勾选"关键 + 引导链 + 一机一码 + preloader 引导区"），生成带 SHA256 的还原点。

## Windows USB 驱动（COM 转 WinUSB）

Windows 下 mtkclient 通过 libusb 直接访问 MTK 的 USB 设备，这要求设备绑定 **WinUSB** 驱动。但 MTK 设备默认可能被识别成 **COM 串口**，libusb 打不开它，需要用 **Zadig** 换驱动。

> [!IMPORTANT]
> 换驱动前**先装 UsbDk**，否则 libusb 可能仍枚举不到设备。装完用 `UsbDkController -n` 确认能看到 VID `0x0E8D`（MediaTek）的设备。

1. 让设备进入 preloader/BROM 模式连上电脑。
2. 下载并运行 [Zadig](https://zadig.akeo.ie/)，勾选 **Options → List All Devices**。
3. 选中 MTK 设备（USB ID `0E8D xxxx`），右侧驱动选 **WinUSB**，点 **Install Driver**。
4. 完成后改用工具的 **USB(libusb) 模式**连接（不再是 COM 串口）。

### 串口（COM）模式的局限

项目默认走 WinUSB / USB(libusb)，COM 串口只是没条件换驱动时的后备。除了口号漂移、握手窗口（约 0.3s）更难抓、带宽低（串口 460800 波特 ≈ 46KB/s，远低于 USB 批量传输）之外，**exploit 救砖能力也受传输限制**：

| exploit（`--ptype`） | 依赖 | COM 串口可用 |
|---|---|---|
| `kamakiri` / `kamakiri2`（**默认**）/ `kamakiripl` | USB 控制传输（`ctrl_transfer` / `usb.core` / CDC） | 仅 USB |
| `amonet` / `hashimoto` | 只用绑定的读写接口，无裸 USB 调用 | 代码层面串口可用 |

底层 mtkclient 默认 payload 为 `kamakiri2`（见 `mtkclient/config/mtk_config.py`），而 kamakiri 家族靠 USB 控制传输实现内核写原语，协议上就离不开裸 USB 端点，串口的 `SerialClass` 没有对应的 CDC 控制通道。因此**要在 Windows 上做 exploit 救砖，请务必走 USB(libusb) 模式**；

串口下只有`amonet` / `hashimoto` 两条路径在代码上不依赖 USB，可显式 `--ptype amonet` / `--ptype hashimoto`指定，但实际成功率仍以真机为准。

## 架构

```text
main.py                 # 入口：GUI 启动 / --selftest 自检 / Windows 自动提权
├── ui/                 # PySide6 + Fluent 界面层
│   ├── main.py         #   主窗口、连接设置、设备概览、运行日志
│   ├── fluent.py       #   Fluent 控件适配层（明暗主题、非阻塞通知）
│   ├── worker.py       #   mtkclient 子进程会话（常驻 server，一次握手多命令）
│   └── pages/          #   分区表 / 备份 / GPT / 刷写 / payload / super / 工具 各功能页
├── mtk.py              # mtkclient 引擎命令行包装（含常驻 server 模式）
├── mtkclient/          # 上游 bkerler/mtkclient 引擎（vendored）
├── mtk_gpt/            # scatter → GPT 镜像生成
├── oplus_super_packer/ # super.img 重组（内置 lpmake 等工具）
└── payload_dumper/     # payload.bin 解包
```

## 免责声明

本项目是社区维护工具，**不是** MediaTek / OPPO / OnePlus / 小米 等厂商的官方工具，与这些公司无关联。

- 仅用于**你自己拥有或获授权的设备**的维护、备份和恢复。
- 不得用于绕过他人设备的安全机制、盗取数据或非法维修。
- 刷机有风险，操作前务必备份，使用即表示你理解并承担全部风险。

## 许可证

[GPL-3.0](LICENSE) © 基于 [bkerler/mtkclient](https://github.com/bkerler/mtkclient)

第三方组件：Qt / PySide6（LGPLv3）、QFluentWidgets、payload-dumper、AOSP lp 工具等，详见各组件许可。
