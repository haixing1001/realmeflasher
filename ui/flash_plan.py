# -*- coding: utf-8 -*-
"""scatter 固件包 → mtkclient 刷写序列 的编排层（纯逻辑，不碰设备、可离线测）。

职责：
    1. 解析固件包的 scatter，取 is_download 且有镜像的分区；
    2. 把每个分区关联到 IMAGES/ 下的实体镜像，并识别 sparse（需先展开）；
    3. 分类标记：引导链/基带/一机一码（借 backup 的语义分类）、危险（默认排除）、
       preloader（在 boot 硬件区，需 --parttype boot1/boot2）；
    4. preflight 校验（镜像存在/尺寸≤分区/sparse 已展开/重复分区）；
    5. 生成 mtkclient 刷写命令序列（w 按名，preloader 走 wo + --parttype）。

为什么按名 w 而非按 scatter 地址：
    地址由 GPT 重建页负责（见 gpt_page）。这里一律 `w <分区名> <镜像>`，让 mtkclient
    查设备实时 GPT 定位，不算偏移——故 scatter 的 linear_start_addr 在此不使用。

镜像来源：直接用 scatter 每个分区的 file_name（权威、逐分区），不依赖 img_list.txt
    （后者是 OPPO 内部"一镜像拆多分区"的映射，对 `w 按名` 非必需）。实测本方案下
    所有 is_download 分区的 file_name 都能在 IMAGES/ 找到实体文件。
"""
import os
import zipfile

from . import backup as bk
from .sparse import is_sparse   # sparse 判定（展开在 UI 层做，纯逻辑层只识别）

try:
    from mtk_gpt.scatter import parse_scatter
except Exception:  # pragma: no cover - 打包/路径异常时延迟到调用处报错
    parse_scatter = None


# 一机一码 / 危险分区：即使 scatter 标 is_download，也默认排除（防误刷变砖/丢数据）
# 说明：scatter 的 is_download 只表示"官方刷机会写它"，不代表"对二手设备安全"。
#   userdata      — 刷=清用户数据（等同恢复出厂）
#   oplusreserve2 — 一机一码防回滚计数，刷错可能锁死
DANGEROUS = {
    "userdata": "刷写会清空用户数据（等同恢复出厂），不可恢复",
    "oplusreserve2": "一机一码防回滚计数分区，刷错可能导致系统锁死",
}

# super 单独处理（需 oplus_super_packer 先合成 super.img，且 is_download=False）
SUPER_NAME = "super"


def find_scatter(pkg_dir: str):
    """在固件包 IMAGES/ 下找 scatter（.xml 优先，回退 .txt）。返回绝对路径或 None。"""
    images = os.path.join(pkg_dir, "IMAGES")
    for name in sorted(os.listdir(images)) if os.path.isdir(images) else []:
        low = name.lower()
        if "scatter" in low and low.endswith(".xml"):
            return os.path.join(images, name)
    for name in sorted(os.listdir(images)) if os.path.isdir(images) else []:
        low = name.lower()
        if "scatter" in low and low.endswith(".txt"):
            return os.path.join(images, name)
    return None


def find_image(pkg_dir: str, file_name: str):
    """按 scatter 的 file_name 在 IMAGES/（含其子目录）定位实体镜像，返回绝对路径或 None。

    多数镜像直接在 IMAGES/ 根；少数（my_stock 等）在 IMAGES/ 子目录，故递归查找。
    """
    images = os.path.join(pkg_dir, "IMAGES")
    direct = os.path.join(images, file_name)
    if os.path.isfile(direct):
        return direct
    for root, _dirs, files in os.walk(images):
        if file_name in files:
            return os.path.join(root, file_name)
    return None


def zip_has_payload(zip_path):
    """判断 zip 内是否含 payload.bin（只读 namelist，**不解压**）。

    用途：flash 页识别"选中的是含 payload.bin 的 ZIP"→ 引导到「payload 解包」页
    （payload 页已原生支持 zip，按 offset 直读、不落盘、无 zip-slip）。
    本工具不对 zip 做解压，故 scatter-in-zip 不在此处理范围。
    纯逻辑、可单测；损坏 zip 会抛 zipfile.BadZipFile，由调用方捕获提示。
    """
    with zipfile.ZipFile(zip_path) as z:
        return any(n.lower().split("/")[-1] == "payload.bin" for n in z.namelist())


# super 内部的动态逻辑分区：它们是 super 容器里的"子分区"，不是 GPT 上的独立分区，
# 不能按名 w（写 system 会把逻辑分区镜像盖到 super 容器上，毁掉整个动态分区）。
# 与 scatter 流的 super 容器不同：super 容器可以合成后整体 w，而这些逻辑分区不行。
LOGICAL_NAMES = {
    "system", "system_ext", "vendor", "product", "odm",
    "system_dlkm", "vendor_dlkm", "odm_dlkm",
}
LOGICAL_DANGER = "super 逻辑分区，不能按名 w（会毁 super 容器）——请走 Super 重组页或 fastbootd"


def is_logical(name):
    """判断是否 super 内部动态逻辑分区（不能按名直接刷）。"""
    n = (name or "").lower()
    return n in LOGICAL_NAMES or n.startswith("my_")


def payload_items(parts):
    """把 payload.scan() 的分区清单转成 list[FlashItem]。

    parts — payload.scan() 返回的 list[dict]：{partition_name, size_in_bytes, ...}
    返回项：pending=True（镜像尚未解包）、逻辑分区强制不可选并标 danger。
    非逻辑分区默认勾选（payload 里能刷的本就少且相对安全：boot/dtbo/vbmeta…）。
    """
    items = []
    for p in parts:
        name = p.get("partition_name") or ""
        logical = is_logical(name)
        # 逻辑分区标 LOGICAL_DANGER；非逻辑分区也查 DANGEROUS（userdata 刷了清数据等），
        # 让 payload 与 scatter 两条路径对危险分区的处理一致：默认不勾 + 标 danger。
        danger = LOGICAL_DANGER if logical else DANGEROUS.get(name, "")
        it = FlashItem(
            name, "", int(p.get("size_in_bytes") or 0),
            sparse=False, parttype=None,
            danger=danger,
            categories=bk.category_names(name))
        it.pending = True
        it.logical = logical
        it.selected = not logical and not danger   # 逻辑/危险分区默认不勾
        items.append(it)
    return items


class FlashItem:
    """一个待刷分区的全部信息（UI 表格行 + 命令生成的依据）。"""

    __slots__ = ("name", "image", "size", "sparse", "parttype", "danger",
                 "categories", "group", "selected", "needs_synth",
                 "pending", "logical")

    def __init__(self, name, image, size, sparse, parttype, danger, categories):
        self.name = name
        self.image = image
        self.size = size
        self.sparse = sparse
        self.parttype = parttype          # "boot1"/"boot2"/None（preloader 用）
        self.danger = danger              # 危险原因；空串 = 不危险
        self.categories = categories      # 语义分类名集合（基带/引导链/一机一码）
        self.group = _group_of(name, categories)
        self.needs_synth = False          # super 专用：镜像是否还需去 Super 页合成
        self.pending = False              # payload 来源：镜像尚未解包（image 暂为空）
        self.logical = False              # super 逻辑分区：不能按名 w（会毁 super 容器）
        # 默认勾选：非危险、非 sparse 未展开、非 preloader（preloader 走独立 slot 流程）
        self.selected = not danger and not sparse and not parttype

    def __repr__(self):
        return "<FlashItem %s img=%s sparse=%s pt=%s danger=%s>" % (
            self.name, os.path.basename(self.image) if self.image else None,
            self.sparse, self.parttype, self.danger or "-")


def _group_of(name, categories):
    """给 UI 分组列一个可读标签：优先语义分类，其次 backup 语义组，再次 boot/preloader/其它。

    不能只看 categories（它只有基带/引导链/一机一码三类）——否则 userdata/cache/
    metadata 会被兜底成"固件"，与 boot/system 混在一组，掩盖了 userdata 刷了清数据
    的危险属性。故先用 bk.group_of 取语义组（critical/boot/system/modem/userdata）。
    """
    if categories:
        return "/".join(sorted(categories))
    g = bk.group_of(name)
    if g != "other":
        return g
    if name.startswith("preloader"):
        return "preloader"
    return "固件"


def _parttype_for(region: str):
    """scatter region → mtkclient --parttype。boot 硬件区才需要，user 区按名即可。"""
    r = (region or "").upper()
    if r in ("EMMC_BOOT1", "UFS_LU0"):
        return "boot1"
    if r in ("EMMC_BOOT2", "UFS_LU1"):
        return "boot2"
    return None


def _boot_region_items(pkg_dir, scatter_path):
    """从原始 scatter XML 取 boot 硬件区的 download 分区（preloader_a/b）。

    parse_scatter 只返回 pgpt 所在 user 区（UFS_LU2），会把 boot 区的 preloader
    过滤掉。但完整固件刷写需要 preloader，故这里单独解析。返回 list[FlashItem]，
    默认不勾选（刷错槽会变砖，须配合分区表页的激活槽检测选槽写入）。
    """
    import xml.etree.ElementTree as ET
    items = []
    seen = set()
    root = ET.parse(scatter_path).getroot()
    for pi in root.iter("partition_index"):
        def gt(tag, default=""):
            el = pi.find(tag)
            return el.text.strip() if el is not None and el.text else default
        region = gt("region")
        pt = _parttype_for(region)
        if not pt:
            continue                      # 只关心 boot 硬件区
        if gt("storage").upper() not in ("HW_STORAGE_UFS", "HW_STORAGE_EMMC"):
            continue
        if gt("is_download", "false") != "true":
            continue
        name = gt("partition_name")
        if not name or name in seen:
            continue
        seen.add(name)
        fname = gt("file_name")
        image = find_image(pkg_dir, fname) if fname and fname != "NONE" else None
        if not image:
            continue
        cats = bk.category_names(name)
        it = FlashItem(name, image, int(gt("partition_size", "0x0"), 16),
                       is_sparse(image), pt,
                       "preloader 是第一级引导，刷写中断或损坏可能无法进入 preloader",
                       cats or {"preloader"})
        it.group = "preloader"
        it.selected = False
        items.append(it)
    # 去重：同一物理分区可能同时出现在 EMMC_* 和 UFS_LU* 两套 region 里
    uniq = {}
    for it in items:
        uniq.setdefault(it.parttype, it)   # 每个 boot 区取一条（A→boot1、B→boot2）
    return list(uniq.values())


def build_plan(pkg_dir: str, storage: str = "ufs"):
    """解析固件包，产出可刷分区清单。

    返回 (items, warnings)：
        items    — list[FlashItem]，按 scatter 顺序；仅含 is_download 且能定位到镜像的分区
        warnings — list[str]，解析过程中发现但未致命的问题（缺镜像、super 等）
    抛 ValueError/ParseError 由调用方捕获提示（scatter 缺失/无匹配分区等）。
    """
    if parse_scatter is None:
        raise RuntimeError("mtk_gpt.scatter 不可用")
    warnings = []
    scatter_path = find_scatter(pkg_dir)
    if not scatter_path:
        raise ValueError("固件包 IMAGES/ 下未找到 scatter 文件")
    images_dir = os.path.join(pkg_dir, "IMAGES")

    ents = parse_scatter(scatter_path, storage)
    items = []
    seen = set()

    for e in ents:
        name = e.name
        # 只刷"官方刷机会写"的分区；super 单独走 oplus_super_packer，此处跳过
        if not e.is_download:
            if name == SUPER_NAME:
                # super 是动态分区容器，scatter 标 is_download=False（本包不含现成
                # super.img）。但仍纳入清单（默认不勾），让用户在本页直接刷：
                # 若 IMAGES/super.img 已由「Super 重组」页合成则直接用，否则提示去生成。
                sup_img = os.path.join(images_dir, "super.img")
                it = FlashItem(
                    name, sup_img, e.partition_size,
                    is_sparse(sup_img) if os.path.isfile(sup_img) else False,
                    None, "", set())
                it.group = "super"
                it.selected = False            # 默认不勾：刷 super 风险高，用户显式勾选
                it.needs_synth = not os.path.isfile(sup_img)
                items.append(it)
                if it.needs_synth:
                    warnings.append(
                        "super 未找到合成的 super.img（%s），请先在「Super 重组」页生成后再勾选刷写。"
                        % sup_img)
                else:
                    warnings.append("检测到已合成的 super.img，可在本页勾选刷写。")
                continue
        if not e.file_name or e.file_name == "NONE":
            continue
        if name in seen:
            warnings.append("重复分区 %s，已跳过" % name)
            continue
        seen.add(name)

        image = find_image(pkg_dir, e.file_name)
        if not image:
            warnings.append("%s 的镜像 %s 未在 IMAGES/ 找到，已跳过" % (name, e.file_name))
            continue

        sparse = is_sparse(image)
        parttype = _parttype_for(e.region)
        danger = DANGEROUS.get(name, "")

        # sparse 镜像默认不勾（须先展开成 raw 才能 w，UI 提示用户先转换）
        # preloader 默认不勾（走分区表页的激活槽检测 + 选槽写入更安全）
        selected = not danger and not sparse and not parttype
        cats = bk.category_names(name)
        it = FlashItem(name, image, e.partition_size, sparse, parttype,
                       danger, cats)
        it.selected = selected
        items.append(it)

        if sparse:
            warnings.append("%s 是 sparse 镜像，需先展开成 raw 才能刷写" % name)
        if parttype:
            warnings.append(
                "%s 在 boot 硬件区（%s），须写对应 --parttype，建议用分区表页的"
                "激活槽检测后选槽写入" % (name, e.region))

    # boot 硬件区（preloader_a/b）被 parse_scatter 过滤，单独补进来（默认不勾）
    pre_items = _boot_region_items(pkg_dir, scatter_path)
    for it in pre_items:
        if it.name in seen:
            continue
        seen.add(it.name)
        items.append(it)
        warnings.append("%s 是第一级引导（--parttype %s），刷写中断/损坏会硬砖，"
                        "默认不勾；确需刷请单独勾选并确保镜像与本机匹配"
                        % (it.name, it.parttype))

    if not items:
        warnings.append("scatter 里没有可刷的分区（无非空的 is_download 项）")
    return items, warnings


def preflight(items):
    """刷写前校验，返回 (errors, warnings)。
    errors 非空则拒绝刷写；warnings 仅提示。
    镜像存在、镜像 ≤ 分区大小、sparse 已展开、重复分区、boot 区镜像 ≤ 引导区容量。
    """
    errors, warnings = [], []
    seen = set()
    for it in items:
        if not it.selected:
            continue
        if it.name in seen:
            errors.append("重复分区：%s" % it.name)
            continue
        seen.add(it.name)
        if not it.image or not os.path.isfile(it.image):
            errors.append("镜像不存在：%s" % it.name)
            continue
        if it.sparse:
            errors.append("%s 是 sparse 镜像且未展开，无法直接刷写" % it.name)
        # boot 区（preloader）走 wo 0x0 裸写、不 clamp 到引导区容量，镜像超过
        # 引导区实际大小会溢出覆盖相邻存储 => 硬砖。这是硬错误，直接拒绝刷写。
        # 引导区真实容量取实测值（boot1/boot2 各 4MB），与 scatter 标的
        # partition_size（常写 5MB）无关——后者不是硬件区真实容量。
        if it.parttype:
            img_size = os.path.getsize(it.image)
            if img_size > bk.PRELOADER_REGION_SIZE:
                errors.append(
                    "%s 镜像（%d 字节）超过引导区容量（%d 字节），"
                    "裸写会溢出覆盖相邻存储，已拒绝刷写"
                    % (it.name, img_size, bk.PRELOADER_REGION_SIZE))
        # 镜像(展开后)大于分区：raw 镜像按实际字节数比；此处用镜像文件大小粗校
        if it.size and os.path.getsize(it.image) > it.size and not it.sparse:
            warnings.append("%s 镜像大于分区容量，请确认镜像正确" % it.name)
        if it.danger:
            warnings.append("%s：%s" % (it.name, it.danger))
    return errors, warnings


def load_backup_names(manifest_path):
    """解析备份 manifest.json，返回备份里已有的分区名列表（用于联动取消勾选）。

    备份里已有的分区（尤其一机一码/nvram 等）应从用户备份恢复，不该用固件包的
    版本覆盖——故刷写时自动取消勾选这些分区。
    返回 list[str]（保留原始名，含 boot_a/boot_b 这类槽位变体，供 backup_covers 匹配）。
    manifest 解析失败抛异常由调用方提示。
    """
    import json
    with open(manifest_path, "r", encoding="utf-8") as f:
        m = json.load(f)
    names = []
    for it in m.get("items", []) or []:
        n = it.get("name")
        if n and n not in names:
            names.append(n)
    return names


# A/B 槽位设备：备份 manifest 常记 boot_a/boot_b，而 scatter/payload 用无后缀的
# boot。精确匹配会漏判（boot ≠ boot_a）→ 备份联动"看似失效"。这里做槽位感知匹配。
import re as _re
_SLOT_SUFFIX = _re.compile(r"_(a|b)$")


def _strip_slot_suffix(name):
    """去掉分区名末尾的 A/B 槽位后缀：boot_a → boot；misc → misc。"""
    return _SLOT_SUFFIX.sub("", name or "")


def backup_covers(part_name, backup_names):
    """判断备份是否覆盖某个待刷分区（槽位后缀感知）。

    命中任一即视为覆盖：
      1. 精确同名（vbmeta_system ↔ vbmeta_system）
      2. 备份含该分区的槽位变体（boot ↔ 备份里的 boot_a / boot_b）
    part_name 一般无后缀；backup_names 里可能带 _a/_b。
    """
    if part_name in backup_names:
        return True
    for bn in backup_names:
        if _strip_slot_suffix(bn) == part_name:
            return True
    return False


def resolve_flash_name(name, gpt_names, slot):
    """把 payload 的无后缀分区名解析成设备 GPT 上的实际分区名（用户选槽）。

    mtkclient 的 `w` 按 GPT 名字精确匹配、无自动槽位逻辑（da_write_partition 只做
    name==name 比较）。A/B 设备 GPT 是 boot_a/boot_b，而 payload 用 boot，直接
    `w boot` 定位不到。故按用户所选槽位补后缀：
      - name 精确在 GPT 里      → 原名（非 A/B 分区，或本就带后缀）
      - name_a / name_b 在 GPT → name_<slot>
      - 都不在                  → None（GPT 无此分区，调用方跳过并提示）
    slot 取 "a"/"b"（统一小写）；gpt_names 为设备 GPT 分区名集合。
    """
    s = (slot or "").lower()
    if name in gpt_names:
        return name
    cand = "%s_%s" % (name, s)
    if cand in gpt_names:
        return cand
    return None


def build_commands(items, expand_map=None, name_map=None):
    """把勾选的分区生成 mtkclient 命令序列。

    expand_map — {分区名: 已展开的 raw 镜像路径}，由 UI 在刷写前把 sparse 展开后传入；
                 没有则该分区用原镜像（sparse 会在 preflight 报错拦下）。
    name_map   — {原分区名: 设备 GPT 实际名}，payload 在 A/B 设备上把 boot 解析成
                 boot_a/boot_b 时传入；没有则按原分区名 w（scatter 名本就与 GPT 一致）。
    返回 list[(args, label)]，可直接喂 main.run_sequence。
    """
    expand_map = expand_map or {}
    name_map = name_map or {}
    steps = []
    for it in items:
        if not it.selected:
            continue
        if it.logical:
            # 硬 guard：super 逻辑分区绝不能按名 w（会毁 super 容器）。
            # 三层防护的最后一道——即使 UI 勾选漏拦，这里也发不出 w system。
            continue
        img = expand_map.get(it.name, it.image)
        target = name_map.get(it.name, it.name)   # payload A/B：boot → boot_a/b
        if it.parttype:
            # preloader 等 boot 区分区：按地址裸写 0x0 + --parttype，不能按名 w
            args = ["wo", "0x0", os.path.getsize(img), img, "--parttype", it.parttype]
        else:
            args = ["w", target, img]
        steps.append((args, it.name))
    return steps
