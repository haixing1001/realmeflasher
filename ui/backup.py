# -*- coding: utf-8 -*-
"""关键分区备份 / 还原：清单、校验和、恢复计划。
备份   → 读关键分区 + GPT(pgpt/sgpt)，写 manifest.json（含每分区 SHA256）
恢复前 → 校验 manifest / SHA256 / 扇区 / 容量 / GUID，不一致直接拒绝
设备读写由 UI 层通过 mtkclient 的 r / w / wo 命令执行。
"""
import hashlib
import json
import os
import re
import struct
import time

FORMAT = "MTKFLASH_DEEP_BACKUP"
VERSION = 1
GPT_FORMAT = "MTKFLASH_GPT_BACKUP"

# 关键分区（变砖/丢 IMEI/丢校准的高危区），默认勾选
CRITICAL = (
    "nvram", "nvdata", "persist", "proinfo", "seccfg", "frp", "misc",
    "protect1", "protect2", "nvcfg",
    # OPPO / OnePlus 机器专属数据：
    # 丢了无法从官方固件重新获得，故纳入默认备份。
    "oplus_custom", "splash_odm",
    "oplusreserve1", "oplusreserve2", "oplusreserve3",
    "oplusreserve5", "oplusreserve6",   # 无 oplusreserve4
    "ocdt", "otp", "flashinfo", "vb", "para",
    # 一机一码 / 基带净缺口：固件包永不发、出厂逐台写入、丢失不可再生，
    # 体积均极小（KB 级），纳入默认 CRITICAL 零成本。
    "sec1",                              # 平台安全数据（原属 other，默认漏备）
    "md_sec",                            # 基带安全校准（原错放 MODEM 组，随大镜像默认漏备）
    "connsys_bt", "connsys_wifi",        # WiFi/BT 射频校准 A/B 槽（原属 other，丢=MAC 变/信号差）
)
BOOT = (
    "boot", "init_boot", "vendor_boot", "dtbo", "vbmeta",
    "vbmeta_system", "vbmeta_vendor", "lk", "bootloader", "tee", "gz",
    # preloader 是 BootROM 加载的第一级，刷错即死、救砖必备，纳入默认备份。
    # 注意：本机型 scatter 只有 preloader_a/b（GPT 命名分区，UFS 在 LU0/LU1），
    "preloader", "preloader_a", "preloader_b",
)
SYSTEM = ("super", "system", "vendor", "product", "odm", "system_ext",
          "vendor_dlkm", "system_dlkm")
MODEM = ("modem", "md1img", "md1dsp", "dsp", "spmfw", "scp",
         "sspm", "mcupm", "ccu", "vcp", "gpueb", "apusys", "connsys")
USERDATA = ("userdata", "metadata", "cache")
# 恢复出厂会清、含用户数据的分区。读写/擦除前二次确认；备份/GPT 全选时默认排除。
# 注意：persist 不在此列——MTK 上它存基带/RF 持久数据（传感器校准、调制解调器配置），
# 属一机一码、清了可能无信号，归 CRITICAL 侧保护，绝不当 userdata 处理。
FACTORY_RESET = ("userdata", "cache", "metadata")

GROUP_ORDER = ("gpt", "critical", "boot", "system", "modem", "userdata", "other")

# ---------------- 语义分类（供备份页快速勾选，与上面的 group 是两套口径）----------------
# 分类是"横切"的：一个分区可同时属于多个分类（如 nvram 既属基带又属一机一码）。
# 成员写的是不含 _a/_b 槽后缀的基名，匹配时用 _slot_base 归一化。
# 基带/射频校准（固件包不发，丢=无信号/丢 IMEI/MAC 变）：
BASEBAND = (
    "nvram", "nvdata", "nvcfg", "md_sec",
    "connsys_bt", "connsys_wifi", "connsys_gnss",   # A/B 槽射频校准
)
# 引导链（A+B 槽完整启动链，刷错=开不了机，救砖必备）：
BOOTCHAIN = (
    "preloader", "lk", "bootloader", "boot", "init_boot", "vendor_boot",
    "dtbo", "tee", "gz", "vbmeta", "vbmeta_system", "vbmeta_vendor",
    # 引导相关的小结构分区：misc/para = A/B 槽标志、vb = verified boot、
    # flashinfo = flash 参数。不属基带/一机一码，归这里凑成完整推荐集，
    # 体积极小、救砖有用，纳入「选基带+引导链+一机一码」不会漏。
    "misc", "para", "vb", "flashinfo",
)
# 一机一码（固件包永不发、出厂逐台写入、丢了不可再生）：
ONECODE = (
    # OPPO/MTK 专属 + 安全身份（含防回滚计数，刷错可能锁死）
    "oplus_custom", "splash_odm",
    "oplusreserve1", "oplusreserve2", "oplusreserve3",
    "oplusreserve5", "oplusreserve6",
    "ocdt", "seccfg", "sec1", "proinfo", "frp", "otp",
    "persist", "protect1", "protect2",
    # 基带身份同属一机一码
    "nvram", "nvdata",
)
CATEGORIES = {
    "baseband": BASEBAND,
    "bootchain": BOOTCHAIN,
    "onecode": ONECODE,
}
CATEGORY_LABEL = {
    "baseband": "基带",
    "bootchain": "引导链",
    "onecode": "一机一码",
}


class BackupError(Exception):
    pass


# ---------------- 分组 ----------------
def _slot_base(name):
    return re.sub(r"_[ab]$", "", name or "", flags=re.I)


def group_of(name):
    base = _slot_base(name).lower()
    if base in CRITICAL:
        return "critical"
    if base in BOOT:
        return "boot"
    if base in SYSTEM:
        return "system"
    if base in MODEM:
        return "modem"
    if base in USERDATA:
        return "userdata"
    return "other"


def is_critical(name):
    return group_of(name) == "critical"


def default_selected(name):
    """默认勾选 critical + boot（救砖最需要的）。"""
    return group_of(name) in ("critical", "boot")


def is_recommended(name):
    """「选基带+引导链+一机一码」按钮的推荐集：三个语义分类的并集。

    misc/vb/para/flashinfo 等引导相关的小结构分区已并入 BOOTCHAIN，故推荐集就是
    三个分类的并集，无需再单列结构集。
    """
    return bool(category_names(name))


def is_factory_reset(name):
    """是否为「恢复出厂」会清的用户数据类分区（userdata/cache/metadata/persist）。

    用于：读写/擦除前二次确认、备份/GPT 全选时默认排除。
    基名匹配（去 _a/_b 槽后缀），故 persist_b 也命中 persist。
    """
    return _slot_base(name).lower() in FACTORY_RESET


def in_category(name, category):
    """分区是否属于某个语义分类（基带/引导链/一机一码）。

    成员按基名（去 _a/_b 槽后缀、转小写）匹配，故 preloader_a 命中 preloader。
    """
    members = CATEGORIES.get(category, ())
    if not members:
        return False
    return _slot_base(name).lower() in members


def category_names(name):
    """返回分区所属的所有分类 key 集合。"""
    return {c for c in CATEGORIES if in_category(name, c)}


def safe_filename(name):
    return re.sub(r"[^A-Za-z0-9_.-]+", "_", name or "partition") + ".bin"


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


# ---------------- GPT 备份元数据 ----------------
def _guid_is_valid(g):
    """判断 GUID 是否为可用于校验的有效值。

    空串，或全 0（"00000000-0000-0000-0000-000000000000"）都视为无效。MTK 设备的
    GPT 磁盘 GUID 字段恒为全 0（实测），若当有效值去比对，会把原机备份误判成
    "GUID 不一致" 而拒绝恢复。故全 0 和空串一样跳过 GUID 校验。
    """
    if not g:
        return False
    return g.replace("-", "").replace(" ", "") != "" and \
        set(g.replace("-", "").replace(" ", "")) != {"0"}


def disk_guid_from_pgpt(pgpt_path):
    """从 pgpt.bin 解析磁盘 GUID。

    PGPT 镜像布局：保护 MBR(偏移 0) + 主 GPT 头(LBA1，即偏移=扇区大小) + 表项。
    扇区大小未知，故在偏移 512 / 4096 处搜索 "EFI PART" 签名定位 GPT 头，
    磁盘 GUID 在头内偏移 56（16 字节）。解析失败或 GUID 为全 0（MTK 设备该字段
    恒为 0）均返回空串（恢复时跳过 GUID 校验，避免原机备份被误拒）。
    """
    try:
        with open(pgpt_path, "rb") as f:
            data = f.read()
        hdr_off = None
        for ss in (512, 4096):
            if len(data) >= ss + 72 and data[ss:ss + 8] == b"EFI PART":
                hdr_off = ss
                break
        if hdr_off is None:
            return ""
        raw = data[hdr_off + 56:hdr_off + 72]
        if len(raw) != 16:
            return ""
        # GUID 混合端序：前 3 字段小端，后 2 字段大端
        d1, d2, d3 = struct.unpack("<IHH", raw[0:8])
        d4 = raw[8:10][::-1].hex()
        d5 = raw[10:16].hex()
        guid = "%08x-%04x-%04x-%s-%s" % (d1, d2, d3, d4, d5)
        return guid if _guid_is_valid(guid) else ""
    except Exception:
        return ""


def active_slot_from_misc(misc_path):
    """从 misc（或 para）分区镜像解析当前激活槽。

    与 mtkclient 的 get_current_slot() 一致：槽位标志在偏移 0x800 处读 2 字节。
    实测（MT6991 真机）这 2 字节是 "_a" / "_b"——**下划线 + 槽位字母都存进去了**
    （misc.bin @0x800 = 5f 61 = "_a"），不是裸 "a"/"b"。所以直接 utf-8 解码后
    去掉尾随 \\x00，匹配 "_a"/"_b"（兼容只有 "a"/"b" 的固件变体）。
    全 \\x00 表示无槽位信息。返回 "_a" / "_b"，无法识别返回 ""。
    """
    try:
        with open(misc_path, "rb") as f:
            f.seek(0x800)
            raw = f.read(2)
        if len(raw) != 2:
            return ""
        s = raw.decode("utf-8", "replace").rstrip("\x00")
        if s in ("_a", "a"):
            return "_a"
        if s in ("_b", "b"):
            return "_b"
    except Exception:
        pass
    return ""


# 槽位 -> preloader 引导区映射。
# preloader 物理上不在 GPT user 区，而在独立 boot 硬件区：A 槽 = boot1、B 槽 = boot2。
# mtkclient 写 boot 区必须用 --parttype boot1/boot2（走裸写路径，不查 GPT），
# 所以刷 preloader 到激活槽就是「写当前槽对应的 boot 区」。
SLOT2BOOT = {"_a": "boot1", "_b": "boot2"}

# preloader 引导区备份项：备份/恢复时用特殊命名标记「这是 boot 区裸镜像，不是
# GPT user 区分区」。恢复时这类项不能用 `w <名>`（查 GPT 会失败），必须
# `wo 0x0 <len> <file> --parttype boot1/2`，且要写当前激活槽。
PRELOADER_RAW_PREFIX = "preloader_raw_"
# preloader 引导区大小：真机（MT6991 UFS）实测 boot 区为 0x400000（4MB）。
# scatter 里 preloader_a/b 的 partition_size 写的是 0x500000（5MB），但那不是
# boot 硬件区真实大小；mtkclient `ro --parttype boot1` 会按 boot 区实际容量把
# 读取 clamp 到 0x400000（实测日志 /0x400000)。这里取实测值，请求 5MB 也会被
# clamp 到 4MB，备份照样完整（真机 preloader 数据尾部仅 ~1.05MB）。
PRELOADER_REGION_SIZE = 0x400000


def is_preloader_raw(name):
    """判断是否 preloader 引导区备份项（preloader_raw_boot1/boot2）。"""
    return str(name or "").startswith(PRELOADER_RAW_PREFIX)


def preloader_raw_boot(name):
    """从 preloader_raw 项名取 boot 区（boot1/boot2），非此类项返回 ""。"""
    if not is_preloader_raw(name):
        return ""
    return name[len(PRELOADER_RAW_PREFIX):]


def gpt_has_entries(pgpt_path):
    """判断一份主 GPT 镜像是否**有效且含分区条目**（用于检测设备 GPT 是否损坏）。

    在偏移 512 / 4096 搜 "EFI PART" 定位 GPT 头，再解析分区条目数
    （头内偏移 80 = NumberOfPartitionEntries）。条目数 > 0 视为可用。
    返回 True = GPT 可读且有分区；False = 损坏/空/签名错。
    """
    try:
        with open(pgpt_path, "rb") as f:
            data = f.read()
        for ss in (512, 4096):
            if len(data) >= ss + 92 and data[ss:ss + 8] == b"EFI PART":
                num = struct.unpack_from("<I", data, ss + 80)[0]
                return num > 0
    except Exception:
        pass
    return False


def backup_lba_from_pgpt(pgpt_path):
    """从主 GPT 镜像解析 BackupLBA（备份 GPT 所在 LBA）。

    GPT 头定位同 disk_guid_from_pgpt（在偏移 512/4096 搜 "EFI PART"）。
    BackupLBA 在头内偏移 0x20（8 字节小端）。这是备份 GPT 的权威位置，
    比用 "Total disk size" 反推盘尾可靠——部分 UFS 的备份 GPT 落在 DA
    可寻址范围之外，用 disk_size-read_len 会越过 DA 边界报
    "base address is larger than partition max size"。
    解析失败返回 0（调用方回退到本地重建）。
    """
    try:
        with open(pgpt_path, "rb") as f:
            data = f.read()
        hdr_off = None
        for ss in (512, 4096):
            if len(data) >= ss + 72 and data[ss:ss + 8] == b"EFI PART":
                hdr_off = ss
                break
        if hdr_off is None:
            return 0
        raw = data[hdr_off + 0x20:hdr_off + 0x28]
        if len(raw) != 8:
            return 0
        return struct.unpack("<Q", raw)[0]
    except Exception:
        return 0


def rebuild_sgpt_from_pgpt(pgpt_data, total_sectors):
    """由主 GPT 原始数据在本地重建备份 GPT 原始数据（纯函数，返回 bytes）。
    """
    import struct
    from zlib import crc32
    try:
        sec = 0
        for candidate in (512, 4096):
            if len(pgpt_data) >= candidate + 92 \
                    and pgpt_data[candidate:candidate + 8] == b"EFI PART":
                sec = candidate
                break
        if not sec:
            raise BackupError("主 GPT 头未找到（EFI PART 签名）")
        hdr = pgpt_data[sec:sec + 92]
        if len(hdr) < 92:
            raise BackupError("主 GPT 头不完整")
        header_size = struct.unpack("<I", hdr[12:16])[0] or 92
        num_entries = struct.unpack("<I", hdr[80:84])[0]
        entry_size = struct.unpack("<I", hdr[84:88])[0]
        entry_lba = struct.unpack("<Q", hdr[72:80])[0]
        h = bytearray(pgpt_data[sec:sec + header_size])
        entries = pgpt_data[entry_lba * sec:
                            entry_lba * sec + num_entries * entry_size]
        if len(entries) != num_entries * entry_size:
            raise BackupError("主 GPT 分区数组不完整")
        total = int(total_sectors or 0)
        if total <= 0:
            raise BackupError("缺少总扇区数，无法定位备份 GPT")
        # 三个指针：备份头的 current=盘尾、backup=主头(LBA1)、entry=备份数组
        struct.pack_into("<Q", h, 24, total - 1)       # current_lba
        struct.pack_into("<Q", h, 32, 1)               # backup_lba
        struct.pack_into("<Q", h, 72, total - 33)      # entry_lba
        h[16:20] = b"\x00" * 4                          # 头 CRC 置零后重算
        struct.pack_into("<I", h, 16, crc32(bytes(h)))
        backup_len = 33 * sec
        out = bytearray(backup_len)
        out[:len(entries)] = entries
        out[-sec:-sec + header_size] = h
        return bytes(out)
    except BackupError:
        raise
    except Exception as e:
        raise BackupError("重建备份 GPT 失败：%s" % e)


def save_gpt_backup(directory, pgpt_path, sgpt_path, meta):
    """把主/备 GPT 复制进备份目录并写 gpt.json（含双份 SHA256）。

    pgpt_path/sgpt_path 现指向 primary.bin/backup.bin（由 `ro` 按地址读到
    gpt/ 目录），本函数复制为规范名并写 gpt.json。
    meta 需含 sector_size / total_sectors / disk_size；disk_guid 从主 GPT 解析。
    返回 gpt.json 里的字典。
    """
    os.makedirs(directory, exist_ok=True)
    dst_p = os.path.join(directory, "primary.bin")
    dst_b = os.path.join(directory, "backup.bin")
    with open(pgpt_path, "rb") as f:
        pdata = f.read()
    with open(sgpt_path, "rb") as f:
        bdata = f.read()
    with open(dst_p, "wb") as f:
        f.write(pdata)
    with open(dst_b, "wb") as f:
        f.write(bdata)

    info = {
        "format": GPT_FORMAT,
        "version": 1,
        "sector_size": int(meta.get("sector_size") or 0),
        "total_sectors": int(meta.get("total_sectors") or 0),
        "disk_size": int(meta.get("disk_size") or 0),
        "disk_guid": disk_guid_from_pgpt(dst_p),
        "primary_sha256": hashlib.sha256(pdata).hexdigest(),
        "backup_sha256": hashlib.sha256(bdata).hexdigest(),
        "primary_length": len(pdata),
        "backup_length": len(bdata),
    }
    with open(os.path.join(directory, "gpt.json"), "w", encoding="utf-8") as f:
        json.dump(info, f, ensure_ascii=False, indent=2)
    return info


def load_gpt_backup(directory):
    """读取并校验 GPT 备份（gpt.json + primary.bin + backup.bin 的 SHA256/长度）。"""
    m = os.path.join(directory, "gpt.json")
    p = os.path.join(directory, "primary.bin")
    b = os.path.join(directory, "backup.bin")
    missing = [os.path.basename(x) for x in (m, p, b) if not os.path.isfile(x)]
    if missing:
        raise BackupError("GPT 备份缺少：" + "、".join(missing))
    with open(m, "r", encoding="utf-8") as f:
        info = json.load(f)
    if info.get("format") != GPT_FORMAT or int(info.get("version") or 0) != 1:
        raise BackupError("不支持的 GPT 备份格式")
    with open(p, "rb") as f:
        pdata = f.read()
    with open(b, "rb") as f:
        bdata = f.read()
    if hashlib.sha256(pdata).hexdigest() != info.get("primary_sha256"):
        raise BackupError("pgpt.bin SHA256 校验失败")
    if hashlib.sha256(bdata).hexdigest() != info.get("backup_sha256"):
        raise BackupError("sgpt.bin SHA256 校验失败")
    if len(pdata) != info.get("primary_length") or \
            len(bdata) != info.get("backup_length"):
        raise BackupError("GPT 备份长度与元数据不一致")
    return info


# ---------------- 清单 ----------------
class BackupItem(object):
    __slots__ = ("name", "file", "size", "sha256", "start_lba",
                 "size_bytes", "group")

    def __init__(self, name, file, size=0, sha256="", start_lba=0,
                 size_bytes=0, group="other"):
        self.name = name
        self.file = file
        self.size = int(size or 0)
        self.sha256 = sha256
        self.start_lba = int(start_lba or 0)
        self.size_bytes = int(size_bytes or 0)
        self.group = group

    def as_dict(self):
        return {"name": self.name, "file": self.file, "size": self.size,
                "sha256": self.sha256, "start_lba": self.start_lba,
                "size_bytes": self.size_bytes, "group": self.group}


class Manifest(object):
    def __init__(self, created="", model="", platform="", sector_size=0,
                 total_sectors=0, disk_size=0, disk_guid="", items=None,
                 gpt=None, notes=None):
        self.created = created
        self.model = model
        self.platform = platform
        self.sector_size = int(sector_size or 0)
        self.total_sectors = int(total_sectors or 0)
        self.disk_size = int(disk_size or 0)
        self.disk_guid = disk_guid
        self.items = list(items or [])
        self.gpt = dict(gpt or {})
        self.notes = list(notes or [])

    def as_dict(self):
        return {
            "format": FORMAT, "version": VERSION, "created": self.created,
            "model": self.model, "platform": self.platform,
            "sector_size": self.sector_size,
            "total_sectors": self.total_sectors,
            "disk_size": self.disk_size, "disk_guid": self.disk_guid,
            "gpt": self.gpt, "notes": self.notes,
            "items": [i.as_dict() for i in self.items],
        }


def make_manifest(meta, partitions, directory, selected=None, gpt=None,
                  notes=None):
    """由已落盘的分区镜像生成清单并校验文件。

    meta:       {model, platform, sector_size, total_sectors, disk_size, disk_guid}
    partitions: 每项 {name, start_lba, size_bytes}
    selected:   要纳入清单的分区名集合；None = 全部
    """
    wanted = set(selected) if selected is not None else None
    items = []
    for p in partitions:
        name = str(p.get("name") or "")
        if not name:
            continue
        if wanted is not None and name not in wanted:
            continue
        fname = safe_filename(name)
        path = os.path.join(directory, fname)
        if not os.path.isfile(path):
            raise BackupError("缺少备份文件：" + path)
        items.append(BackupItem(
            name=name, file=fname, size=os.path.getsize(path),
            sha256=sha256_file(path),
            start_lba=int(p.get("start_lba") or 0),
            size_bytes=int(p.get("size_bytes") or os.path.getsize(path)),
            group=group_of(name),
        ))
    if not items:
        raise BackupError("没有可备份的分区")
    return Manifest(
        created=time.strftime("%Y-%m-%d %H:%M:%S"),
        model=str(meta.get("model") or ""),
        platform=str(meta.get("platform") or ""),
        sector_size=int(meta.get("sector_size") or 0),
        total_sectors=int(meta.get("total_sectors") or 0),
        disk_size=int(meta.get("disk_size") or 0),
        disk_guid=str(meta.get("disk_guid") or ""),
        items=items, gpt=dict(gpt or {}), notes=list(notes or []),
    )


def save_manifest(manifest, directory):
    path = os.path.join(directory, "manifest.json")
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(manifest.as_dict(), f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)
    return path


def load_manifest(directory):
    path = os.path.join(directory, "manifest.json")
    if not os.path.isfile(path):
        raise BackupError("备份目录缺少 manifest.json")
    with open(path, "r", encoding="utf-8") as f:
        d = json.load(f)
    if d.get("format") != FORMAT or int(d.get("version") or 0) != VERSION:
        raise BackupError("不支持的备份格式")
    items = []
    for x in d.get("items") or []:
        name = str(x.get("name") or "")
        fname = str(x.get("file") or "")
        if not name or not fname or os.path.basename(fname) != fname:
            raise BackupError("备份清单包含非法文件名")
        items.append(BackupItem(
            name=name, file=fname, size=int(x.get("size") or 0),
            sha256=str(x.get("sha256") or ""),
            start_lba=int(x.get("start_lba") or 0),
            size_bytes=int(x.get("size_bytes") or 0),
            group=str(x.get("group") or group_of(name)),
        ))
    return Manifest(
        created=str(d.get("created") or ""),
        model=str(d.get("model") or ""),
        platform=str(d.get("platform") or ""),
        sector_size=int(d.get("sector_size") or 0),
        total_sectors=int(d.get("total_sectors") or 0),
        disk_size=int(d.get("disk_size") or 0),
        disk_guid=str(d.get("disk_guid") or ""),
        items=items, gpt=dict(d.get("gpt") or {}),
        notes=list(d.get("notes") or []),
    )


# ---------------- 恢复前校验 ----------------
def verify_backup(manifest, directory):
    """校验备份文件本身：存在 + 大小 + SHA256。返回错误列表。"""
    errors = []
    for item in manifest.items:
        path = os.path.join(directory, item.file)
        if not os.path.isfile(path):
            errors.append("缺少文件：" + item.name)
            continue
        if item.size and os.path.getsize(path) != item.size:
            errors.append("大小不一致：" + item.name)
        if item.sha256 and sha256_file(path) != item.sha256:
            errors.append("SHA256 不一致：" + item.name)
    return errors


def match_target(manifest, target):
    """校验备份与目标设备是否匹配：扇区 / 容量 / GUID / 机型。

    target: {sector_size, total_sectors, disk_guid, model}（缺项则跳过该项）
    返回错误列表；非空表示应拒绝恢复。
    """
    errors = []
    if manifest.sector_size and target.get("sector_size") and \
            manifest.sector_size != int(target["sector_size"]):
        errors.append("扇区大小不一致（备份 %d / 设备 %d）"
                      % (manifest.sector_size, int(target["sector_size"])))
    if manifest.total_sectors and target.get("total_sectors") and \
            manifest.total_sectors != int(target["total_sectors"]):
        errors.append("磁盘容量不一致（备份 %d 扇区 / 设备 %d 扇区）"
                      % (manifest.total_sectors, int(target["total_sectors"])))
    if _guid_is_valid(manifest.disk_guid) and _guid_is_valid(target.get("disk_guid", "")) and \
            manifest.disk_guid.upper() != str(target["disk_guid"]).upper():
        errors.append("磁盘 GUID 不一致（换卡/非原机，恢复会破坏数据）")
    if manifest.model and target.get("model") and \
            manifest.model.upper() != str(target["model"]).upper():
        errors.append("机型不一致")
    return errors


def select_items(manifest, groups=None, names=None):
    if names is not None:
        wanted = set(names)
        return [i for i in manifest.items if i.name in wanted]
    if not groups:
        return list(manifest.items)   # 不指定分组 = 全部
    gs = set(groups)
    return [i for i in manifest.items if i.group in gs]


def restore_plan(manifest, directory, groups=None, names=None, target=None):
    """生成恢复计划：先校验备份完整性，再校验目标匹配；任一不符直接抛错。"""
    errors = verify_backup(manifest, directory)
    if errors:
        raise BackupError("备份文件校验失败：" + "；".join(errors))
    if target:
        errs = match_target(manifest, target)
        if errs:
            raise BackupError("与当前设备不匹配，已拒绝恢复：" + "；".join(errs))
    items = select_items(manifest, groups, names)
    if not items:
        raise BackupError("没有选择任何恢复项")
    return [{"name": i.name, "file": os.path.join(directory, i.file),
             "size": i.size, "group": i.group,
             "start_lba": i.start_lba, "size_bytes": i.size_bytes}
            for i in items]
