#!/usr/bin/python3
# -*- coding: utf-8 -*-
# (c) B.Kerler 2018-2025 GPLv3 License
import logging
import os
import re
import sys
import time
from struct import pack, unpack
from queue import Queue
from threading import Thread
from typing import Tuple, Optional

from Cryptodome.Util.number import long_to_bytes
from Cryptodome.Cipher import PKCS1_OAEP
from Cryptodome.Hash import SHA256
from Cryptodome.PublicKey import RSA
from Cryptodome.Util.number import size, bytes_to_long
from mtkclient.Library.DA.xmlflash.xml_param import DataType, FtSystemOSE, LogLevel
from mtkclient.Library.gui_utils import logsetup, LogBase, progress
from mtkclient.Library.error import ErrorHandler
from mtkclient.Library.partition import Partition
from mtkclient.config.payloads import PathConfig
from mtkclient.Library.thread_handling import writedata
from mtkclient.Library.DA.xmlflash.xml_cmd import XMLCmd, BootModes
from mtkclient.Library.DA.xmlflash.extension.v6 import XmlFlashExt
from mtkclient.Library.Auth.sla import generate_da_sla_signature
from mtkclient.Library.Exploit.carbonara import Carbonara
from mtkclient.Library.Exploit.heapbait import Heapbait


class ShutDownModes:
    TEST = 3
    META = 4
    NORMAL = 0
    HOME_SCREEN = 1
    FASTBOOT = 2


def get_field(data, fieldname):
    if isinstance(data, bytes) or isinstance(data, bytearray):
        data = data.decode('utf-8')
    start = data.find(f"<{fieldname}>")
    if start != -1:
        end = data.find(f"</{fieldname}>", start + len(fieldname) + 2)
        if start != -1 and end != -1:
            return data[start + len(fieldname) + 2:end]
    return ""


class FileSysOp:
    key = None
    file_path = None

    def __init__(self, key, file_path):
        self.key = key
        self.file_path = file_path


class UpFile:
    checksum = None
    info = None
    source_file = None
    packet_length = None

    def __init__(self, checksum, info, target_file, packet_length):
        self.checksum = checksum
        self.info = info
        self.target_file = target_file
        self.packet_length = packet_length


class DwnFile:
    checksum = None
    info = None
    source_file = None
    packet_length = None

    def __init__(self, checksum: str, info: str, source_file: str, packet_length: int):
        self.checksum = checksum
        self.info = info
        self.source_file = source_file
        self.packet_length = packet_length


class DAXML(metaclass=LogBase):
    def __init__(self, mtk, daconfig, loglevel=logging.INFO):
        self.__logger, self.info, self.debug, self.warning, self.error = logsetup(self, self.__logger,
                                                                                  loglevel, mtk.config.gui)
        self.cmd = XMLCmd(mtk)
        self.mtk = mtk
        self.loglevel = loglevel
        self.daext = False
        self.chipid = None
        self.randomid = None
        self.__logger = self.__logger
        self.eh = ErrorHandler()
        self.config = self.mtk.config
        self.usbwrite = self.mtk.port.usbwrite
        self.usbread = self.mtk.port.usbread
        self.echo = self.mtk.port.echo
        self.rbyte = self.mtk.port.rbyte
        self.rdword = self.mtk.port.rdword
        self.rword = self.mtk.port.rword
        self.daconfig = daconfig
        self.partition = Partition(self.mtk, self.readflash, self.read_partition_table, loglevel)
        self.pathconfig = PathConfig()
        self.generatekeys = self.mtk.config.generatekeys
        if self.generatekeys:
            self.mtk.daloader.patch = True
        self.carbonara = Carbonara(self.mtk, loglevel)
        self.xmlft = XmlFlashExt(self.mtk, self, loglevel)
        # Alderbridge 私有会话状态（RPMB C922/C912/C923 等定制命令）
        self._ald_pending_lifetime_start = None
        self._ald_pending_flow = None
        self._ald_pending_download_flow = None

    def xread(self) -> Tuple[int,int]:
        is_serial = getattr(self.mtk.port.cdc, "is_serial", False)
        while True:
            if is_serial:
                hdr = self.usbread(12, maxtimeout=5000)
                if len(hdr) != 12:
                    raw = bytes(hdr)
                    # OPPO/一加 DA 在 allinone/auth 交换之后常会吐一截非帧文本尾巴
                    # ("OK"/"error,in diag mode,...")，被当成 12 字节帧头读就会
                    # Wrong length，进而让 get_dev_info 拿不到 rnd、回落 diag-mode。
                    # 这类尾巴不是合法 XML 帧：直接丢弃并继续等真正的帧，避免污染
                    # 下一次交换；同时把原始字节打进日志，便于确认尾巴内容。
                    if raw:
                        try:
                            txt = raw.rstrip(b"\x00").decode("utf-8")
                            if txt and not txt.startswith("<"):
                                self.debug("xread: skip non-frame tail %d bytes: %r" % (len(raw), txt))
                                continue
                        except UnicodeDecodeError:
                            pass
                    self.error("xread: Wrong length (got %d: %s)" % (len(raw), raw.hex()))
                    return -1, -1
            else:
                hdr = self.usbread()
                if len(hdr) not in [12,16]:
                    self.error("xread: Wrong length")
                    return -1, -1
            magic = int.from_bytes(hdr[:4],'little')
            if magic != 0xFEEEEEEF:
                self.error("xread: Wrong magic (got %s)" % bytes(hdr).hex())
                return -1, -1
            datatype = int.from_bytes(hdr[4:8],'little')
            length = int.from_bytes(hdr[8:0xC],'little')
            if datatype == DataType.DT_MESSAGE:
                if is_serial:
                    prio_hdr = self.usbread(4, maxtimeout=5000)
                    if len(prio_hdr) != 4:
                        self.error("xread: Wrong length (prio got %d: %s)" % (len(prio_hdr), bytes(prio_hdr).hex()))
                        return -1, -1
                    priority = int.from_bytes(prio_hdr, 'little')
                else:
                    priority = int.from_bytes(hdr[0xC:0x10],'little')
                length -= 4
                data = self.usbread(length, maxtimeout=5000) if is_serial else self.usbread(length)
                try:
                    msg = data.rstrip(b"\x00").decode('utf-8', errors='replace')
                    self.config.uartlog.append(msg)
                    self.debug(f"[DA] {priority} {msg}")
                except Exception:
                    pass
            elif datatype == DataType.DT_PROTOCOL_FLOW:
                return datatype, length

    def xsend(self, data, datatype=DataType.DT_PROTOCOL_FLOW, is64bit: bool = False):
        if isinstance(data, int):
            if is64bit:
                data = pack("<Q", data)
                length = 8
            else:
                data = pack("<I", data)
                length = 4
        else:
            if type(data) is str:
                length = len(data) + 1
            else:
                length = len(data)
        tmp = pack("<III", self.cmd.MAGIC, datatype, length)
        if self.usbwrite(tmp):
            if type(data) is str:
                return self.usbwrite(bytes(data, 'utf-8') + b"\x00")
            else:
                return self.usbwrite(data)
        return False

    def ack(self):
        return self.xsend("OK\0")

    def ack_value(self, length):
        return self.xsend(f"OK@{hex(length)}\0")

    def ack_text(self, text):
        return self.xsend(f"OK@{text}\0")

    def setup_env(self):
        da_log_level = int(self.daconfig.uartloglevel)
        loglevel = LogLevel().INFO
        if da_log_level == 0:
            loglevel = LogLevel().TRACE
        elif da_log_level == 1:
            loglevel = LogLevel().DEBUG
        elif da_log_level == 2:
            loglevel = LogLevel().INFO
        elif da_log_level == 3:
            loglevel = LogLevel().WARN
        elif da_log_level == 4:
            loglevel = LogLevel().ERROR
        system_os = FtSystemOSE.OS_LINUX
        logchannel = self.daconfig.logchannel
        res = self.send_command(self.cmd.cmd_set_runtime_parameter(da_log_level=loglevel, system_os=system_os,
                                                                   log_channel=logchannel,
                                                                   version="1.1", battery_exist="AUTO-DETECT",
                                                                   initialize_dram=True))
        return res

    def send_command(self, xmldata, noack: bool = False):
        if self.xsend(data=xmldata):
            result = self.get_response()
            if getattr(self, "_sla_trace", False):
                self.info("SLA trace: send_command get_response -> %r" % (result,))
            if result == "OK":
                if noack:
                    return True
                cmd, result = self.get_command_result()
                if cmd == "CMD:END":
                    if result!="OK":
                        self.error(result)
                        return False
                    self.ack()
                    if result == '2nd DA address is invalid. reset.\r\n':
                        self.error(result)
                        exit(1)
                    scmd, sresult = self.get_command_result()
                    if scmd == "CMD:START":
                        if result == "OK":
                            return True
                        else:
                            self.error(result)
                            return False
                else:
                    return result
            elif result == "ERR!UNSUPPORTED":
                scmd, sresult = self.get_command_result()
                self.ack()
                tcmd, tresult = self.get_command_result()
                if tcmd == "CMD:START":
                    return False
            elif "ERR!" in result:
                return result
        return False

    def get_response(self, raw: bool = False):
        datatype, length = self.xread()
        if datatype == DataType.DT_PROTOCOL_FLOW:
            if getattr(self.mtk.port.cdc, "is_serial", False):
                data = self.usbread(length, maxtimeout=5000)
            else:
                data = self.usbread(length)
            if raw:
                return data
            try:
                return data.rstrip(b"\x00").decode('utf-8', errors='replace')
            except Exception:
                return ""
        return ""

    def get_response_data(self) -> bytes:
        datatype, length = self.xread()
        if datatype == -1 or datatype != DataType.DT_PROTOCOL_FLOW:
            return b""
        data = bytearray()
        bytestoread = length
        while bytestoread > 0:
            if getattr(self.mtk.port.cdc, "is_serial", False):
                tmp = self.usbread(bytestoread, maxtimeout=5000, w_max_packet_size=bytestoread)
            else:
                tmp = self.usbread(bytestoread, w_max_packet_size=bytestoread)
            if not tmp:
                break
            data.extend(tmp)
            bytestoread -= len(tmp)
        if len(data) == length:
            return data
        return b""

    # ------------------------------------------------------------------
    # Alderbridge 同款私有 XML 会话原语（probe63-85 行为级真值）
    #
    # 线级格式：
    #   帧头 = MAGIC(4) + 01 00 00 00 + length(u32 LE)，length 为 payload 字节数
    #   XML 命令帧 = xml.encode() + b"\x00"（尾部 NUL 计入 length）
    #   ack: b"OK\x00"(3B) / b"OK@0\x00"(5B) / b"OK@<十进制>\x00"
    #   注意：与桌面版 ack()（str "OK\0" 再补 NUL → 4B）不同，定制命令按 oracle 3B
    # 用途：C922 读 RPMB BL 解锁窗口 131072B；C912+C923 把 flag 写回 0。
    # ------------------------------------------------------------------
    def _ald_send_raw(self, data):
        if isinstance(data, str):
            data = data.encode("utf-8") + b"\x00"
        return self.xsend(bytes(data))

    def _ald_ack(self):
        return self.xsend(b"OK\x00")

    def _ald_ack0(self):
        return self.xsend(b"OK@0\x00")

    def _ald_ack_len(self, total: int):
        return self.xsend(("OK@%d\x00" % int(total)).encode("utf-8"))

    @staticmethod
    def _ald_flow_text(payload) -> str:
        if not payload:
            return ""
        try:
            return bytes(payload).rstrip(b"\x00").decode("utf-8", errors="replace")
        except Exception:
            return ""

    def _ald_read_flow(self, timeout=5.0, stage=""):
        """读一帧 PROTOCOL_FLOW payload 原始字节；超时/非法帧返回 b''。"""
        try:
            res = self.xread()
            if not res or len(res) != 2:
                return b""
            datatype, length = res
            if datatype == -1 or not length or length <= 0:
                return b""
            if getattr(self.mtk.port.cdc, "is_serial", False):
                data = self.usbread(length, maxtimeout=int(max(timeout, 0.5) * 1000))
            else:
                data = self.usbread(length)
            return bytes(data) if data else b""
        except Exception as e:
            self.debug(f"[ald:flow] read_flow 异常 stage={stage}: {e}")
            return b""

    def _ald_lifetime_ack(self, end=False, stage="", timeout=6.0):
        """CMD:START(end=False) / CMD:END(end=True) 生命周期握手。

        probe85：_drain_to_cmd_start(hold_start=True) 存下的 START 帧会在下一次
        _lifetime_ack(False) 直接消费（不再读 RX，回 OK\\0）。纯 OK 帧跳过（容错）。
        """
        if not end:
            pending = getattr(self, "_ald_pending_lifetime_start", None)
            if pending:
                self._ald_pending_lifetime_start = None
                self._ald_ack()
                return True
        marker = "<command>%s</command>" % ("CMD:END" if end else "CMD:START")
        deadline = time.time() + float(timeout)
        last = ""
        while time.time() < deadline:
            raw = self._ald_read_flow(timeout=max(0.5, deadline - time.time()), stage=stage)
            if not raw:
                continue
            text = self._ald_flow_text(raw)
            last = text
            if marker in text:
                self._ald_ack()
                return True
            if text == "OK" or text.startswith("OK@"):
                continue
        raise Exception("XML lifetime DA协议不匹配 (stage=%s, need=%s, got=%r)" % (stage, marker, last[:80]))

    def _ald_read_post_cmd_response(self, optional=False, timeout=6.0):
        """读定制命令的 post-cmd 应答。

        OK / OK\\0 / OK@... → 返回 'ack'（不回 TX，probe85）；
        XML（如 UPLOAD-FILE / DOWNLOAD-FILE）→ 存 _ald_pending_flow 并返回文本。
        """
        raw = self._ald_read_flow(timeout=timeout, stage="post-cmd")
        if not raw:
            if optional:
                return None
            raise Exception("post-cmd 无响应（%ss 超时）" % timeout)
        text = self._ald_flow_text(raw)
        if text == "OK" or text.startswith("OK@"):
            return "ack"
        if text.startswith("<"):
            self._ald_pending_flow = text
            return text
        raise Exception("post-cmd 非法响应: %r" % text[:80])

    def _ald_drain_to_cmd_start(self, stage="after custom", timeout=8.0, hold_start=True):
        """读到 CMD:START 为止；END 回 OK\\0 继续，OK 帧跳过。

        hold_start=True：不回 TX，把 START 文本存入 _ald_pending_lifetime_start，
        由下一次 _lifetime_ack(False) 消费（probe85）；
        hold_start=False：立即回 OK\\0（等价于普通命令 START 握手，会话回到静默态）。
        """
        deadline = time.time() + float(timeout)
        last = ""
        while time.time() < deadline:
            raw = self._ald_read_flow(timeout=max(0.5, deadline - time.time()), stage=stage)
            if not raw:
                continue
            text = self._ald_flow_text(raw)
            last = text
            if "<command>CMD:START</command>" in text:
                if hold_start:
                    self._ald_pending_lifetime_start = text
                else:
                    self._ald_ack()
                return True
            if "<command>CMD:END</command>" in text:
                self._ald_ack()
                continue
            # OK / OK@ / 其它帧：跳过继续等 START
        raise Exception("drain_to_cmd_start 超时 (stage=%s, got=%r)" % (stage, last[:80]))

    def _ald_collect_upload_after_cmd(self, stage="", max_deliver=131072, first_flow=None):
        """收集定制命令的 UPLOAD-FILE 数据（probe79/81 逐事件真值）。

        序列：可选前导 OK（吞掉不回）→ XML UPLOAD-FILE（回 OK\\0）→ OK@0x<hex 总长>
        （回 OK\\0）→ 每块 [RX OK → TX OK\\0 → RX data(packet_length) → TX OK\\0]。
        末尾残留的 OK 帧不消费（由后续 _ald_lifetime_ack 跳过）。
        """
        text = first_flow or ""
        if not text:
            raw = self._ald_read_flow(timeout=10.0, stage=stage)
            if not raw:
                raise Exception("UPLOAD 无响应 (stage=%s)" % stage)
            text = self._ald_flow_text(raw)
            if text == "OK" or text.startswith("OK@"):
                # 前导 post-cmd ack：吞掉不回 TX（probe81 A/B 行为一致）
                raw = self._ald_read_flow(timeout=10.0, stage=stage)
                text = self._ald_flow_text(raw)
        if "<command>CMD:UPLOAD-FILE</command>" not in text:
            raise Exception("UPLOAD 应答非法 (stage=%s): %r" % (stage, text[:80]))
        m = re.search(r"<packet_length>\s*(0x[0-9A-Fa-f]+|\d+)\s*</packet_length>", text)
        pkt = int(m.group(1), 0) if m else 0x1000
        self._ald_ack()
        # OK@<hex 总长>（probe78：必须带 0x 前缀的 hex）
        raw = self._ald_read_flow(timeout=10.0, stage=stage)
        text = self._ald_flow_text(raw)
        if not (text.startswith("OK@0x") or text.startswith("OK@0X")):
            raise Exception("UPLOAD 总长帧非法 (stage=%s): %r" % (stage, text[:80]))
        total = int(text[3:], 16)   # 去掉 "OK@"，余 "0x20000"
        if total > max_deliver:
            total = max_deliver
        self._ald_ack()
        data = bytearray()
        while len(data) < total:
            raw = self._ald_read_flow(timeout=10.0, stage=stage)
            if self._ald_flow_text(raw) != "OK":
                raise Exception("UPLOAD 数据前 ack 非法 (stage=%s): %r" % (stage, self._ald_flow_text(raw)[:40]))
            self._ald_ack()
            raw = self._ald_read_flow(timeout=15.0, stage=stage)
            if not raw:
                raise Exception("UPLOAD 数据块超时 (stage=%s, got=%d/%d)" % (stage, len(data), total))
            need = min(pkt, total - len(data))
            data.extend(raw[:need])
            self._ald_ack()
        return bytes(data)

    def _ald_download_file(self, data: bytes, first_resp=None):
        """向 DA 下发数据（probe80 逐事件真值：DOWNLOAD-FILE 流程）。

        序列：TX OK\\0(3B) → TX OK@<总字节十进制>\\0 → 每块
        [RX OK → TX OK@0\\0(5B) → RX OK → TX chunk(packet_length)] → 末 RX OK。
        """
        if isinstance(first_resp, (bytes, bytearray)):
            first_resp = self._ald_flow_text(first_resp)
        text = first_resp or ""
        if "<command>CMD:DOWNLOAD-FILE</command>" not in text:
            raise Exception("DOWNLOAD异常: first_resp 不含 CMD:DOWNLOAD-FILE")
        m = re.search(r"<packet_length>\s*(0x[0-9A-Fa-f]+|\d+)\s*</packet_length>", text)
        if not m:
            raise Exception("DOWNLOAD异常: 缺少 packet_length")
        pkt = int(m.group(1), 0)
        if pkt <= 0:
            raise Exception("DOWNLOAD异常: packet_length=%r 非法" % m.group(1))
        data = bytes(data)
        self._ald_ack()
        self._ald_ack_len(len(data))
        pos = 0
        while pos < len(data):
            raw = self._ald_read_flow(timeout=8.0, stage="download")
            if self._ald_flow_text(raw) != "OK":
                raise Exception("DOWNLOAD 应答非法: %r" % self._ald_flow_text(raw)[:40])
            self._ald_ack0()
            raw = self._ald_read_flow(timeout=8.0, stage="download")
            if self._ald_flow_text(raw) != "OK":
                raise Exception("DOWNLOAD 块前 ack 非法: %r" % self._ald_flow_text(raw)[:40])
            chunk = data[pos:pos + pkt]
            self._ald_send_raw(chunk)
            pos += len(chunk)
        raw = self._ald_read_flow(timeout=8.0, stage="download")
        if self._ald_flow_text(raw) != "OK":
            raise Exception("DOWNLOAD 结束 ack 非法: %r" % self._ald_flow_text(raw)[:40])
        return None

    def patch_da(self, da1, da2):
        da1sig_len = self.daconfig.da_loader.region[1].m_sig_len
        # ------------------------------------------------
        da2sig_len = self.daconfig.da_loader.region[2].m_sig_len
        hashaddr, hashmode, hashlen = self.mtk.daloader.compute_hash_pos(da1, da2, da1sig_len, da2sig_len,
                                                                         self.daconfig.da_loader.v6)
        if hashaddr is not None:
            da1 = self.xmlft.patch_da1(da1)
            pda2 = self.xmlft.patch_da2(da2)
            if len(pda2) != len(da2):
                print("Error: da2 patched length mismatches. Using unpatched version.")
            else:
                da2 = pda2
            da1 = self.mtk.daloader.fix_hash(da1, da2, hashaddr, hashmode, hashlen)
            self.mtk.daloader.patch = True
            self.daconfig.da2 = da2[:hashlen]
            # open("/tmp/_da1","wb").write(da1)
            # open("/tmp/_da2", "wb").write(self.daconfig.da2)
        else:
            self.mtk.daloader.patch = False
            self.daconfig.da2 = da2[:-da2sig_len]
        return da1, da2

    def upload_da1(self):
        if self.daconfig.da_loader is None:
            self.error("No valid da loader found... aborting.")
            return False
        loader = self.daconfig.loader
        self.info(f"Uploading xflash stage 1 from {os.path.basename(loader)}")
        if not os.path.exists(loader):
            self.info(f"Couldn't find {loader}, aborting.")
            return False
        with open(loader, 'rb') as bootldr:
            # stage 1
            da1offset = self.daconfig.da_loader.region[1].m_buf
            bootldr.seek(da1offset)
            # ------------------------------------------------
            da2offset = self.daconfig.da_loader.region[2].m_buf
            bootldr.seek(da2offset)
            da1offset = self.daconfig.da_loader.region[1].m_buf
            da1size = self.daconfig.da_loader.region[1].m_len
            da1address = self.daconfig.da_loader.region[1].m_start_addr
            da1sig_len = self.daconfig.da_loader.region[1].m_sig_len
            bootldr.seek(da1offset)
            da1 = bootldr.read(da1size)
            # ------------------------------------------------
            da2offset = self.daconfig.da_loader.region[2].m_buf
            da2sig_len = self.daconfig.da_loader.region[2].m_sig_len
            bootldr.seek(da2offset)
            da2 = bootldr.read(self.daconfig.da_loader.region[2].m_len)
            if self.mtk.daloader.patch or not self.config.target_config["sbc"] and not self.config.stock:
                da1, da2 = self.patch_da(da1, da2)
                self.mtk.daloader.patch = True
                self.daconfig.da2 = da2
            else:
                self.mtk.daloader.patch = False
            self.daconfig.da2 = da2[:-da2sig_len]
            self.daconfig.da1 = da1
            if self.mtk.preloader.send_da(da1address, da1size, da1sig_len, da1):
                self.info("Successfully uploaded stage 1, jumping ..")
                if self.mtk.preloader.jump_da(da1address):
                    cmd, result = self.get_command_result()
                    if cmd == "CMD:START":
                        self.setup_env()
                        self.setup_hw_init()
                        self.setup_host_info()
                        return True
                    else:
                        return False
                else:
                    self.error("Error on jumping to DA.")
            else:
                self.error("Error on sending DA.")
        return False

    def setup_hw_init(self):
        self.send_command(self.cmd.cmd_host_supported_commands(
            host_capability="CMD:DOWNLOAD-FILE^1@CMD:FILE-SYS-OPERATION^1@CMD:PROGRESS-REPORT^1@CMD:UPLOAD-FILE^1@"))
        self.send_command(self.cmd.cmd_notify_init_hw())
        return True

    def setup_host_info(self, hostinfo: str = ""):
        res = self.send_command(self.cmd.cmd_set_host_info(hostinfo))
        return res

    def write_register(self, addr, data):
        result = self.send_command(self.cmd.cmd_write_reg(bit_width=32, base_address=addr))
        if type(result) is DwnFile:
            if self.upload(result, data):
                self.info("Successfully wrote data.")
                return True
        return False

    def read_efuse(self):
        tmp = self.cmd.cmd_read_efuse()
        self.send_command(tmp)
        cmd, result = self.get_command_result()
        # CMD:END
        scmd, sresult = self.get_command_result()
        self.ack()
        if sresult == "OK":
            tcmd, tresult = self.get_command_result()
            if tresult == "START":
                return result
        return None

    def read_register(self, addr):
        tmp = self.cmd.cmd_read_reg(base_address=addr)
        if self.send_command(tmp):
            cmd, data = self.get_command_result()
            if cmd != '':
                return False
            # CMD:END
            scmd, sresult = self.get_command_result()
            self.ack()
            if sresult == "OK":
                tcmd, tresult = self.get_command_result()
                if tresult == "START":
                    return data
            return None

    def get_command_result(self):
        data = self.get_response()
        cmd = get_field(data, "command")
        result = ""
        if cmd == '' and "OK@" in data:
            tmp = data.split("@")[1]
            length = int(tmp[2:], 16)
            self.ack()
            sresp = self.get_response()
            if "OK" in sresp:
                self.ack()
                data = bytearray()
                bytesread = 0
                bytestoread = length
                while bytestoread > 0:
                    tmp = self.get_response_data()
                    bytestoread -= len(tmp)
                    bytesread += len(tmp)
                    data.extend(tmp)
                self.ack()
                return cmd, data
        if cmd == "CMD:PROGRESS-REPORT":
            """
            <?xml version="1.0" encoding="utf-8"?><host><version>1.0</version>
            <command>CMD:PROGRESS-REPORT</command>
            <arg>
                <message>init-hw</message>
            </arg></host>
            """
            self.ack()
            data = ""
            while data != "OK!EOT":
                data = self.get_response()
                self.ack()
            data = self.get_response()
            cmd = get_field(data, "command")
        if cmd == "CMD:START":
            self.ack()
            return cmd, "START"
        if cmd == "CMD:DOWNLOAD-FILE":
            """
            <?xml version="1.0" encoding="utf-8"?><host><version>1.0</version>
            <command>CMD:DOWNLOAD-FILE</command>
            <arg>
                <checksum>CHK_NO</checksum>
                <info>2nd-DA</info>
                <source_file>MEM://0x7fe83c09a04c:0x50c78</source_file>
                <packet_length>0x1000</packet_length>
            </arg></host>
            """
            checksum = get_field(data, "checksum")
            info = get_field(data, "info")
            source_file = get_field(data, "source_file")
            packet_length = int(get_field(data, "packet_length"), 16)
            self.ack()
            return cmd, DwnFile(checksum, info, source_file, packet_length)
        elif cmd == "CMD:UPLOAD-FILE":
            checksum = get_field(data, "checksum")
            info = get_field(data, "info")
            target_file = get_field(data, "target_file")
            packet_length = get_field(data, "packet_length")
            self.ack()
            return cmd, UpFile(checksum, info, target_file, packet_length)
        elif cmd == "CMD:FILE-SYS-OPERATION":
            """
            '<?xml version="1.0" encoding="utf-8"?>
            <host><version>1.0</version>
            <command>CMD:FILE-SYS-OPERATION</command>
            <arg><key>FILE-SIZE</key><file_path>MEM://0x8000000:0x4000000</file_path></arg>
            </host>'
            """
            key = get_field(data, "key")
            file_path = get_field(data, "file_path")
            self.ack()
            return cmd, FileSysOp(key, file_path)
        if cmd == "CMD:END":
            result = get_field(data, "result")
            if "message" in data and result != "OK":
                message = get_field(data, "message")
                return cmd, message
        return cmd, result

    def upload(self, result: DwnFile, data, display=True, raw=False):
        if type(result) is DwnFile:
            # checksum = result.checksum
            # info = result.info
            source_file = result.source_file
            packet_length = result.packet_length
            if ":" in source_file:
                tmp = source_file.split(":")[2]
                length = int(tmp[2:], 16)
            else:
                length = len(data)
            pg = progress(total=length, prefix="Upload:", guiprogress=self.mtk.config.guiprogress)
            self.ack_value(length)
            resp = self.get_response()
            pos = 0
            bytestowrite = length
            if resp == "OK":
                while bytestowrite > 0:
                    self.ack_value(0)
                    resp = self.get_response()
                    if "OK" not in resp:
                        rmsg = get_field(resp, "message")
                        self.error(f"Error on writing stage2 ACK0 at pos {hex(pos)}")
                        self.error(rmsg)
                        return False
                    tmp = data[pos:pos + packet_length]
                    tmplen = len(tmp)
                    self.xsend(data=tmp)
                    resp = self.get_response()
                    if "OK" not in resp:
                        self.error(f"Error on writing stage2 at pos {hex(pos)}")
                        return False
                    pos += tmplen
                    if display:
                        pg.update(tmplen)
                    bytestowrite -= packet_length
                if raw:
                    self.ack()
                cmd, result = self.get_command_result()
                self.ack()
                if display:
                    pg.done()
                if cmd == "CMD:END" and result == "OK":
                    cmd, result = self.get_command_result()
                    if cmd == "CMD:START":
                        return True
                else:
                    self.error(result)
                    sys.stdout.flush()
                    # Do not remove !
                    cmd, result = self.get_command_result()
                    return False
            return False
        else:
            self.error("No upload data received. Aborting.")
            return False

    def download_raw(self, result, filename: str = "", display: bool = False):
        rq = Queue()
        if type(result) is UpFile:
            # checksum = result.checksum
            # info = result.info
            # target_file = result.target_file
            # packet_length = int(result.packet_length, 16)
            resp = self.get_response()
            if "OK@" in resp:
                tmp = resp.split("@")[1]
                length = int(tmp[2:], 16)
                pg = progress(total=length, prefix="Read:", guiprogress=self.mtk.config.guiprogress)
                self.ack()
                sresp = self.get_response()
                if "OK" in sresp:
                    self.ack()
                    data = bytearray()
                    bytesread = 0
                    bytestoread = length
                    worker = None
                    if filename != "":
                        worker = Thread(target=writedata, args=(filename, rq), daemon=True)
                        worker.start()
                    while bytestoread > 0:
                        tmp = self.get_response_data()
                        lt = len(tmp)
                        bytestoread -= lt
                        bytesread += lt
                        if filename != "":
                            rq.put(tmp)
                        else:
                            data.extend(tmp)
                        if display:
                            pg.update(lt)
                        self.ack()
                        sresp = self.get_response()
                        if "OK" not in sresp:
                            break
                        else:
                            self.ack()
                    if display:
                        pg.done()
                    if filename != "":
                        rq.put(None)
                        worker.join(60)
                        return True
                    return data
            self.error("Error on downloading data:" + resp)
            return False
        else:
            self.error("No download data received. Aborting.")
            return False

    def download(self, result):
        if type(result) is UpFile:
            # checksum = result.checksum
            # info = result.info
            # target_file = result.target_file
            # packet_length = int(result.packet_length, 16)
            resp = self.get_response()
            if "OK@" in resp:
                tmp = resp.split("@")[1]
                length = int(tmp[2:], 16)
                self.ack()
                sresp = self.get_response()
                if "OK" in sresp:
                    self.ack()
                    data = bytearray()
                    bytesread = 0
                    bytestoread = length
                    while bytestoread > 0:
                        tmp = self.get_response_data()
                        bytestoread -= len(tmp)
                        bytesread += len(tmp)
                        data.extend(tmp)
                    self.ack()
                    return data
            self.error("Error on downloading data:" + resp)
            return False
        else:
            self.error("No download data received. Aborting.")
            return False

    def boot_to(self, addr, data, display=True, timeout=0.5, host_offset=0x7fe83c09a04c):
        # host_offset 可覆盖：Alderbridge 私有 loader 用 MEM://0x0:0xa9f4
        result = self.send_command(self.cmd.cmd_boot_to(at_addr=addr, jmp_addr=addr,
                                                        host_offset=host_offset, length=len(data)))
        if type(result) is DwnFile:
            self.info("Uploading stage 2...")
            if self.upload(result, data):
                return True
        else:
            self.error("Wrong boot_to response :(")
        return False

    def handle_sla(self, data=b"\x00" * 0x100, display=True, timeout=0.5):
        result = self.send_command(self.cmd.cmd_security_set_flash_policy(host_offset=0x8000000, length=len(data)))
        if type(result) is DwnFile:
            self.info("Running sla auth...")
            if self.upload(result, data):
                self.info("Successfully uploaded sla auth.")
                return True
        return False

    def handle_allinone_signature(self, data=b"\x00" * 0x100, filename:str=None, display=True, timeout=0.5):
        if filename is None:
            result = self.send_command(self.cmd.cmd_security_set_allinone_signature(host_offset=0x8000000,
                                                                                    length=len(data),
                                                                                    filename=filename))
        else:
            result = self.send_command(self.cmd.cmd_security_set_allinone_signature(filename=filename))
        if type(result) is DwnFile:
            self.info("Uploading allinone signature...")
            if self.upload(result=result, data=data, display=False):
                self.info("Successfully uploaded allinone signature.")
                return True
        return False

    def upload_da(self):
        self.daext = False
        if self.upload_da1():
            self.info("DA Stage 1 successfully loaded.")
            da2 = self.daconfig.da2
            da2offset = self.daconfig.da_loader.region[2].m_start_addr
            self.heapbait = Heapbait(self.mtk, self.loglevel)

            if not self.mtk.daloader.patch and not self.mtk.config.stock:
                if self.mtk.config.target_config["sbc"] and not self.carbonara.check_for_carbonara_patched(
                        self.daconfig.da1):
                    loaded = self.carbonara.patchda1_and_upload_da2()
                    if loaded:
                        self.mtk.daloader.patch = True
                elif self.mtk.config.target_config["sbc"] and self.heapbait.is_da1_vulnerable():
                    if self.heapbait.run_da1_exploit():
                        da2 = self.xmlft.patch_da2(da2)
                        self.heapbait.patch_da_hash(da2)
                    loaded = self.boot_to(da2offset, da2)
                    if loaded:
                        self.mtk.daloader.patch = True
                elif self.mtk.config.target_config["sbc"] and self.heapbait.is_vulnerable():
                    loaded = self.boot_to(da2offset, da2)
                    if self.heapbait.run_exploit():
                        self.mtk.daloader.patch = True
                else:
                    # We cannot patch, run with stock da2 :(
                    loaded = self.boot_to(da2offset, da2)
                    if not loaded:
                        self.daext = False
                        self.mtk.daloader.patch = False
                    elif self.mtk.config.target_config["sbc"]:
                        self.mtk.daloader.patch = True
            else:
                # Unprotected and patched OR stock option
                loaded = self.boot_to(da2offset, da2)
            if loaded:
                self.info("Successfully booted to stage 2")
                self.setup_hw_init()
                self.change_usb_speed()

                # ---- Alderbridge 私有授权（OPPO exynos loader）----
                # 真机抓帧证明：Alderbridge 发原厂 DA，随后用 allinone(exynos)
                # + ext loader + C911/C912 完成私有授权，之后直接可读写分区。
                # 该路径完全绕开标准 SLA 的 diag-mode fallback（那会把设备带进
                # diag-mode，导致 printgpt 报 0xc0010001）。成功则跳过标准 SLA。
                try:
                    if self.oplus_bypass_via_ext_loader():
                        self.info("[ald] 私有授权成功，跳过标准 SLA / diag-mode / xmlft.patch")
                        try:
                            self.check_lifecycle()
                        except Exception:
                            pass
                        return True
                except Exception as _e:
                    import traceback as _tb
                    self.error("[ald] 私有授权异常，回落标准 SLA:\n" + _tb.format_exc())

                self._sla_diag_hooks()
                res = self.check_sla()
                if isinstance(res, bool):
                    if not res:
                        self.info("DA XML SLA is disabled")
                    else:
                        self.info("DA XML SLA is enabled")
                        rsakey = None
                        from mtkclient.Library.Auth.sla_keys import da_sla_keys, SlaKey
                        for key in da_sla_keys:
                            if isinstance(key, SlaKey):
                                if da2.find(long_to_bytes(key.n)) != -1:
                                    rsakey = key
                        if rsakey is None:
                            try:
                                self._sla_overflow_try()
                            except Exception as _e:
                                self.error(f"SLA overflow failed: {_e}")
                            print("No valid sla key found, using dummy auth ....")
                            if b"Transsion" in da2:
                                # Infinix
                                sla_signature = bytes.fromhex(
                                    "46177D7539E98DF6D6FF46C2E5BB459A059F91E5100EA9AE5908804F009E339372BD94D937C366B0320CD58ED905997D2D529E6285E3358EDE178C33BDD067295F4B18E701C39B96A7B6F4C8B8CE3DAC115BAF30254561CC5A64FB9FDCD45A28F7058EBC0A707EC5146C296FF72E7C33C0CC254A2F2A78F6C7BD9D2692B2145C2334A10BEE6D8B9303D8F368E630B49AA2C783A170A5449F7E9DCFF8C8EA8690F05B6F3ED4D3DED5B1FAB30A82E93FBFC91D3B4F03728597AB27E3A4F06600D76FA0D50DE3D8BAD6E0CF45654DBA23121F601130C2AB61B3F4C867E5BC0FD6B25C3F9FEBCD1B3393EF6406AF8C440CE3454C3689AE88405F8A2B875EC0C32A9B")
                                if self.handle_sla(data=sla_signature):
                                    print("SLA Signature was accepted.")
                                    self.get_hw_info()
                                else:
                                    print("SLA Key wasn't accepted.")
                                    return False
                            else:
                                sla_signature = b"\x00" * 0x100
                                self.handle_allinone_signature(display=False)
                                self.dev_info = self.get_dev_info()
                                if self.handle_sla(data=sla_signature):
                                    print("SLA Signature was accepted.")
                                    self.get_hw_info()
                                    # return True
                                else:
                                    self.error("No valid SLA key found and dummy SLA was rejected.")
                                    return False
                        else:
                            self._sla_drain()
                            self.info("SLA: 先补传 allinone（本 DA 的 GET-DEV-FW-INFO 依赖该状态）")
                            try:
                                self.handle_allinone_signature(display=False)
                            except Exception:
                                import traceback as _tb
                                self.error("SLA: allinone 预传失败:\n" + _tb.format_exc())
                            else:
                                self._sla_drain()
                            self.dev_info = self.get_dev_info()
                            _rnd = None
                            if isinstance(self.dev_info, dict):
                                _rnd = self.dev_info.get("rnd")
                            if _rnd:
                                self.info("SLA: 取到 rnd（%d 字节），生成 OAEP 应答" % len(_rnd))
                                sla_signature = generate_da_sla_signature(data=_rnd, key=rsakey.key)
                            else:
                                self.error("SLA: get_dev_info 未给出 rnd（返回 %r），回落 diag-mode 块"
                                           % (self.dev_info,))
                                _b = bytearray(0x702)
                                _b[0x700] = 0x19
                                _b[0x701] = 0x1D
                                sla_signature = bytes(_b)
                            if not self.handle_sla(data=sla_signature):
                                print("SLA Key wasn't accepted.")
                                return False
                            else:
                                print("SLA Signature was accepted.")
            self.reinit(True)
            self.check_lifecycle()
            if self.mtk.daloader.patch:
                try:
                    xdata = self.xmlft.patch()
                except Exception as e:
                    # vendor DA2 the extension patcher can't pattern-match; fall back to stock DA2 commands
                    self.info(f"DA XML extension patch failed ({type(e).__name__}: {e}); continuing with stock DA2")
                    xdata = None
                """
                i=0
                val=self.read_register(0x4006E4C0)
                for addr in range(0x4006E4C0,0x4006E4C0+len(xdata),4):
                    self.write_register(addr=addr, data=xdata[i:i+4])
                    i+=4
                """
                xmlcmd = self.cmd.create_cmd("CUSTOM")
                if xdata is not None and self.xsend(xmlcmd):
                    # result =
                    data = self.get_response()
                    if data == 'OK':
                        print("CUSTOM command detected.")
                        sys.stdout.flush()
                        # OUTPUT
                        self.xsend(int.to_bytes(len(xdata), 4, 'little'))
                        self.xsend(xdata)
                        # CMD:END
                        # result =
                        self.get_response()
                        self.ack()
                        # CMD:START
                        # result =
                        self.get_response()
                        self.ack()

                        if self.xmlft.ack():
                            self.info("DA XML Extensions successfully loaded.")
                            self.daext = True
                            self.xmlft.custom_set_storage(ufs=self.daconfig.storage.flashtype == "ufs")
                        else:
                            self.error("DA XML Extensions failed.")
                            self.daext = False
                    else:
                        self.error("DA XML Extensions failed.")
                        self.daext = False
                        # CMD:END
                        self.get_response()
                        self.ack()
                        # CMD:START
                        self.get_response()
                        self.ack()
                # parttbl = self.read_partition_table()
                self.config.hwparam.writesetting("hwcode", hex(self.config.hwcode))
                return True
            else:
                return True
        return False

    def get_dev_info(self):
        content = {}
        self._sla_trace = True
        try:
            sent = self.send_command(self.cmd.cmd_get_dev_info(), noack=True)
        finally:
            self._sla_trace = False
        self.info("SLA: get_dev_info send_command -> %r" % (sent,))
        if sent is not True:
            self.error("SLA: get_dev_info 命令未被接受，DA 可能不支持 SECURITY-GET-DEV-FW-INFO")
            return content
        cmd, result = self.get_command_result()
        self.info("SLA: get_dev_info cmd=%r result_type=%s" % (cmd, type(result).__name__))
        if not isinstance(result, UpFile):
            return False
        data = self.download(result)
        self.info("SLA: get_dev_info download len=%s head=%r" % (
            len(data) if isinstance(data, (bytes, bytearray)) else -1,
            bytes(data[:160]) if isinstance(data, (bytes, bytearray)) else data))
        # CMD:END
        scmd, sresult = self.get_command_result()
        self.ack()
        if sresult == "OK":
            if isinstance(data, (bytes, bytearray)) and b"rnd" in data:
                content["rnd"] = bytes.fromhex(get_field(data, "rnd"))
            if isinstance(data, (bytes, bytearray)) and b"hrid" in data:
                content["hrid"] = bytes.fromhex(get_field(data, "hrid"))
            if isinstance(data, (bytes, bytearray)) and b"socid" in data:
                content["socid"] = bytes.fromhex(get_field(data, "socid"))
                tcmd, tresult = self.get_command_result()
                if tresult == "START":
                    return content
        return content

    def get_hw_info(self, host_mem_offset=0x7fe83c138700):
        self.send_command(self.cmd.cmd_get_hw_info(host_mem_offset=host_mem_offset), noack=True)
        cmd, result = self.get_command_result()
        if not isinstance(result, UpFile):
            return False
        data = self.download(result)
        """
        <?xml version="1.0" encoding="utf-8"?>
        <da_hw_info>
        <version>1.2</version>
        <ram_size>0x100000000</ram_size>
        <battery_voltage>3810</battery_voltage>
        <random_id>4340bfebf6ace4e325f71f7d37ab15aa</random_id>
        <storage>UFS</storage>
        <ufs>
            <block_size>0x1000</block_size>
            <lua0_size>0x400000</lua0_size>
            <lua1_size>0x400000</lua1_size>
            <lua2_size>0xee5800000</lua2_size>
            <lua3_size>0</lua3_size>
            <id>4D54303634474153414F32553231202000000000</id>
        </ufs>
        <product_id></product_id>
        </da_hw_info>
        """
        scmd, sresult = self.get_command_result()
        self.ack()
        if sresult == "OK":
            tcmd, tresult = self.get_command_result()
            if tresult == "START":
                storagetype = get_field(data, "storage")
                self.daconfig.storage.storagetype = storagetype
                if storagetype == "UFS":
                    self.daconfig.storage.flashtype = "ufs"
                    self.daconfig.storage.ufs.block_size = int(get_field(data, "block_size"), 16)
                    self.config.pagesize = self.daconfig.storage.ufs.block_size
                    self.daconfig.pagesize = self.daconfig.storage.ufs.block_size
                    self.daconfig.storage.ufs.lu0_size = int(get_field(data, "lua0_size"), 16)
                    self.daconfig.storage.ufs.lu1_size = int(get_field(data, "lua1_size"), 16)
                    self.daconfig.storage.ufs.lu2_size = int(get_field(data, "lua2_size"), 16)
                    self.daconfig.storage.ufs.lu3_size = int(get_field(data, "lua3_size"), 16)
                    self.daconfig.storage.ufs.cid = get_field(data, "id")  # this doesn't exists in Xiaomi DA
                    if not self.daconfig.storage.ufs.cid:
                        self.daconfig.storage.ufs.cid = get_field(data, "ufs_cid")
                    self.daconfig.storage.set_flash_size()
                elif storagetype == "EMMC":
                    self.daconfig.storage.flashtype = "emmc"
                    self.daconfig.storage.emmc.block_size = int(get_field(data, "block_size"), 16)
                    self.daconfig.storage.emmc.boot1_size = int(get_field(data, "boot1_size"), 16)
                    self.daconfig.storage.emmc.boot2_size = int(get_field(data, "boot2_size"), 16)
                    self.daconfig.storage.emmc.rpmb_size = int(get_field(data, "rpmb_size"), 16)
                    self.daconfig.storage.emmc.user_size = int(get_field(data, "user_size"), 16)
                    self.daconfig.storage.emmc.gp1_size = int(get_field(data, "gp1_size"), 16)
                    self.daconfig.storage.emmc.gp2_size = int(get_field(data, "gp2_size"), 16)
                    self.daconfig.storage.emmc.gp3_size = int(get_field(data, "gp3_size"), 16)
                    self.daconfig.storage.emmc.gp4_size = int(get_field(data, "gp4_size"), 16)
                    self.cid = get_field(data, "id")  # this doesn't exists in Xiaomi DA
                    self.daconfig.storage.set_flash_size()
                    if not self.cid:
                        self.cid = get_field(data, "emmc_cid")
                elif storagetype == "NAND":
                    self.daconfig.storage.flashtype = "nand"
                    self.daconfig.storage.nand.block_size = int(get_field(data, "block_size"), 16)
                    self.daconfig.storage.nand.page_size = int(get_field(data, "page_size"), 16)
                    self.daconfig.storage.nand.spare_size = int(get_field(data, "spare_size"), 16)
                    self.daconfig.storage.nand.total_size = int(get_field(data, "total_size"), 16)
                    self.daconfig.storage.nand.cid = get_field(data, "id")
                    self.daconfig.storage.nand.page_parity_size = int(get_field(data, "page_parity_size"), 16)
                    self.daconfig.storage.nand.sub_type = get_field(data, "sub_type")
                    self.daconfig.storage.set_flash_size()
                else:
                    self.error(f"Unknown storage type: {storagetype}")
                    return False
        return True

    def _sla_diag_hooks(self) -> None:
        """给关键几处挂 traceback 记录，异常时把完整栈写进日志。

        起因：服务端只把异常 message（例如
        "'<' not supported between instances of 'str' and 'int'"）上报成一句，
        文件和行号全丢，只能靠猜。包一层之后下次就能直接定位。
        幂等；只在 upload_da 开头调用一次。
        """
        import sys as _sys
        import traceback as _tb

        if getattr(self, "_sla_hooks_done", False):
            return
        self._sla_hooks_done = True

        def _guard(owner, name):
            orig = getattr(owner, name, None)
            if not callable(orig):
                return False

            def guarded(*args, **kwargs):
                try:
                    return orig(*args, **kwargs)
                except Exception:
                    try:
                        self.error(
                            "SLA diag: %s 抛异常:\n%s" % (name, _tb.format_exc())
                        )
                    except Exception:
                        pass
                    raise

            setattr(owner, name, guarded)
            return True

        hooked = []
        for name in ("check_sla", "get_dev_info", "handle_sla",
                     "handle_allinone_signature"):
            if _guard(self, name):
                hooked.append(name)
        # 模块级函数（upload_da 里按名字直接调用）
        module_globals = _sys.modules[__name__].__dict__
        for name in ("generate_da_sla_signature",):
            fn = module_globals.get(name)
            if callable(fn):
                def make(inner):
                    def guarded(*args, **kwargs):
                        try:
                            return inner(*args, **kwargs)
                        except Exception:
                            try:
                                self.error(
                                    "SLA diag: %s 抛异常:\n%s"
                                    % (name, _tb.format_exc())
                                )
                            except Exception:
                                pass
                            raise
                    return guarded
                module_globals[name] = make(fn)
                hooked.append(name)
        self.info("SLA diag: traceback 钩子已挂 -> %s" % (", ".join(hooked) or "无"))

    def _sla_drain(self, seconds: float = 0.3, limit: int = 64) -> int:
        """把输入缓冲里残留的帧读空，让下一次 XML 交换从干净状态开始。

        现象：allinone / auth 之后常跟一句 `xread: Wrong length`，紧接着
        get_dev_info 的交换拿不到 OK（返回空 dict）。这是上一轮应答的尾巴
        留在缓冲里被当成新帧头读了。这里读到静默或报错就停，不抛异常。
        """
        import time as _t

        count = 0
        deadline = _t.monotonic() + seconds
        is_serial = getattr(self.mtk.port.cdc, "is_serial", False)
        while _t.monotonic() < deadline and count < limit:
            try:
                if is_serial:
                    # 不能直接走 get_response()/xread()：那俩遇到非帧尾巴会返回
                    # (-1,-1)/"" 并让调用方 break，尾巴仍留在串口缓冲里。
                    # 这里按原始字节排空，直到静默或到达 deadline。
                    chunk = self.usbread(None, maxtimeout=50)
                else:
                    chunk = self.usbread()
                if not chunk:
                    _t.sleep(0.02)
                    continue
                count += 1
                self.debug("SLA: drain raw %d bytes: %s" % (len(chunk), bytes(chunk).hex()))
            except Exception:
                break
        if count:
            self.info("SLA: 前置排空 %d 帧" % count)
        return count

    def _sla_overflow_try(self) -> bool:
        """把 dummy auth 的载荷换成 OPLUS DA 的 diag-mode 认证块（不改控制流）。

        依据（DA2, load=0x40000000，Ghidra 反编译）
        ------------------------------------------
        0x40008C80  CMD:SECURITY-SET-FLASH-POLICY 处理器，入口先查状态位：

            iVar2 = _DAT_40090cd4;
            if (iVar2 == 1) { ...正常处理... }
            else { iVar2 = -0x3ffeffff; }        // 线上即 0xc0010001

        所以这条命令**必须排在 SET-ALLINONE-SIGNATURE 与 GET-DEV-FW-INFO 之后**。
        提前调用会拿到 0xc0010001（已实测）。

        0x400149CC → 0x4001642C  oplus_security_verify_sec_policy：

            memcpy(&DAT_40090e00, buf + 0x700, 5);
            if (DAT_40090e01 == 0x1c) { ...read back mode... }
            else if (DAT_40090e01 == 0x1d) {
                log("[OPLUS] this is diag mode , %d");
                return 0;                        // diag 模式：跳过验签，直接通过
            }
            ... 之后才 Set public key(0x40056A6B) + 验签

        即上传块 buf[0x701] == 0x1D 时 DA 直接放行。
        mtkclient 原来送 b"\x00"*0x100，缓冲其余清零，buf[0x701]==0 → 掉进验签 → 0xE0000010。

        做法：**返回 False，不改原流程**，只把 self.handle_sla 包一层：
        原流程在 allinone + get_dev_info 之后用 b"\x00"*0x100 调它时，
        替换成 0x702 字节、buf[0x700]=0x19、buf[0x701]=0x1D 的块。
        顺序保持原样，DA 的状态门自然满足。
        """
        blob = bytearray(0x702)
        blob[0x700] = 0x19          # Dev Mode 标记
        blob[0x701] = 0x1D          # diag mode → 跳过验签
        blob = bytes(blob)

        original = self.handle_sla
        fired = {"done": False}

        def patched(data=None, **kwargs):
            if fired["done"]:
                return original(data=data, **kwargs)
            fired["done"] = True
            self.info(
                "SLA: 用 diag-mode 认证块替换 dummy（0x%X 字节，buf[0x700]=0x19 "
                "buf[0x701]=0x1D）" % len(blob)
            )
            ok = original(data=blob, **kwargs)
            self.info("SLA: handle_sla -> %s" % ok)
            return ok

        self.handle_sla = patched
        self.info(
            "SLA: 已挂上 diag-mode 载荷替换；等 allinone + dev_info 之后的 handle_sla 生效"
        )
        return False

    # ------------------------------------------------------------------
    # Alderbridge 私有授权流程（OPPO MT6989 / exynos loader）
    # 依据：brom_capture/tx.bin + rx.bin 真机抓帧，stage2 起来后的真实帧序
    # ------------------------------------------------------------------
    def _ald_payload_path(self, filename):
        """在源码树 / PyInstaller _internal 下定位私有 payload。"""
        roots = []
        try:
            roots.append(self.pathconfig.get_payloads_path())
        except Exception:
            pass
        if getattr(sys, "frozen", False):
            roots.append(os.path.join(getattr(sys, "_MEIPASS", ""), "mtkclient", "payloads"))
        roots.append(os.path.abspath(os.path.join(
            os.path.dirname(os.path.abspath(__file__)), "..", "..", "payloads")))
        for root in roots:
            p = os.path.abspath(os.path.join(root, filename))
            if os.path.isfile(p):
                return p
        return None

    def _ald_allinone_upload(self, data, display=True):
        """严格按 Alderbridge 抓帧上传 allinone(exynos) 签名。

        抓帧 TX（0x149b4e 起）真实时序：
          CMD:SECURITY-SET-ALLINONE-SIGNATURE source_file=exynos
          <- OK
          OK@4294967293        （十进制 = -3，exynos 内部分区特殊长度标记）
          OK@0
          <17092 字节 blob，单帧一次发完>
          ERR, OK, OK          （对设备 CMD:END(ERR) 回 ERR，再两个 OK 收尾）

        抓帧 RX：设备对 allinone 回 CMD:END result=ERR code=0xc0010001
        （"Read host file failed"），即 allinone 校验本就失败；Alderbridge
        用 ERR 确认后继续 GET-HW-INFO 依然成功。标准 upload() 发 OK@0x42c4
        并期待 CMD:END=OK，读到 ERR 时状态错位 → 后续 GET-HW-INFO 0 字节超时。
        """
        result = self.send_command(self.cmd.cmd_security_set_allinone_signature(filename="exynos"))
        if not isinstance(result, DwnFile):
            self.error(f"[ald] allinone cmd 未返回 DwnFile: {result!r}")
            return False
        # 严格十进制 ACK（抓帧是 OK@4294967293 / OK@0，不是 hex）
        self.ack_text("4294967293")
        r1 = self.get_response()
        self.info(f"[ald] allinone len-ack -> {r1!r}")
        self.ack_text("0")
        r2 = self.get_response()
        self.info(f"[ald] allinone ack0 -> {r2!r}")
        # 抓帧闭环验证：设备的 3 个 OK 分别回应 host 的 3 个 ACK
        # (send_command的OK / OK@4294967293 / OK@0)。r1/r2 消费了后两个，
        # send_command 只消费了 DOWNLOAD-FILE 本身没消费第1个OK。
        # 所以这里要把残留的第1个OK读掉（不回，它只是对 OK@0 的应答），
        # 否则残留 OK 被 blob 后的第一次读当成设备应答 → 后续 ERR 读不到 → got 0。
        _tail = self.get_response()
        self.info(f"[ald] allinone 残留OK: {_tail!r}")
        # 单帧一次发完（抓帧 0x149c3c 是单个 17092 字节帧）
        self.xsend(data)
        # 关键（抓帧 TX 0x14df0c）：blob 后 host【主动】发 ERR，不是等设备 ERR。
        # ALDERBRIDGE 抓帧 blob 后 host 序列是 ERR->OK->OK，设备才回
        # CMD:END(ERR)->CMD:START。之前误以为要等设备发 ERR 再回，双方死锁 got 0。
        self.xsend("ERR")
        # 消费应答直到 CMD:START：设备会发 type2 日志(xread 自动跳过)、
        # 可能的裸 ERR/OK、CMD:END、CMD:START。对 CMD:END 和 CMD:START 各回一个 OK。
        empties = 0
        for i in range(24):
            raw = self.get_response()
            self.info(f"[ald:allinone] resp{i}: {raw!r}")
            if raw == "":
                empties += 1
                if empties >= 2:
                    break
                continue
            empties = 0
            if raw in ("ERR", "OK"):
                continue            # 裸确认帧，host 已在 blob 后主动回过 ERR
            if "CMD:END" in raw:
                self.ack()          # 抓帧对 CMD:END(ERR) 回 OK
                continue
            if "CMD:START" in raw:
                self.ack()
                return True
        self.warning("[ald:allinone] 未等到 CMD:START")
        return False

    def _ald_handshake(self, label, maxframes=24):
        """消费 C911/C912 的 END/START 握手，容忍中间夹的裸数据帧。

        Alderbridge 抓帧里 C911 的应答序列是
          OK -> a4a3a2a1(4 字节裸帧) -> CMD:END -> CMD:START
        标准 send_command() 的线性流程读不懂中间的裸帧，这里按 END/START
        收敛；裸帧不单独回 ack（抓帧里 host 只回 2 个 OK，对应 END+START）。
        """
        for i in range(maxframes):
            try:
                cmd, result = self.get_command_result()
            except Exception as e:
                self.error(f"[ald:{label}] get_command_result 异常: {e}")
                return False
            shown = result[:120] if isinstance(result, str) else f"<{type(result).__name__}>"
            self.info(f"[ald:{label}] frame{i}: cmd={cmd!r} result={shown!r}")
            if cmd == "CMD:END":
                self.ack()
                continue
            if cmd == "CMD:START":
                # get_command_result() 内部已对 CMD:START 发过一次 ack，
                # 这里绝不能再 ack。抓帧里每条私有命令后 host 只回 2 个 OK
                # （一个对 END、一个对 START），多发会错位后续 C912/READ-FLASH 帧。
                return True
            # OK / 裸数据帧：抓帧显示 host 不单独回 ack，继续读
        self.warning(f"[ald:{label}] 未在 {maxframes} 帧内等到 CMD:START")
        return False

    def oplus_bypass_via_ext_loader(self, display=True) -> bool:
        """复刻 Alderbridge 私有授权流程，完全绕开标准 SLA / diag-mode。

        真机抓帧 brom_capture/tx.bin 在 stage2 起来后的帧序：
          CMD:NOTIFY-INIT-HW                                  (setup_hw_init 已发)
          CMD:SECURITY-SET-ALLINONE-SIGNATURE source_file=exynos
            -> 上传 oplus_allinone_42c4.bin   (0x42c4)
          CMD:GET-HW-INFO target_file=MEM://0x0:0x200000
          CMD:BOOT-TO at=0x68000000 jmp=0x68000000 MEM://0x0:0xa9f4
            -> 上传 oplus_ext_loader_a9f4.bin
          CMD:C911
          CMD:C912 + 裸帧 01 00 00 00
        之后 READ-FLASH / READ-PARTITION-TABLE 直接可用。

        返回 True 表示设备已进入可读写分区状态，调用方应跳过标准 SLA。
        """
        allinone = self._ald_payload_path("oplus_allinone_42c4.bin")
        loader = self._ald_payload_path("oplus_ext_loader_a9f4.bin")
        if not allinone or not loader:
            self.info("[ald] 私有 payload 缺失，跳过（走标准 SLA）")
            return False
        try:
            with open(allinone, "rb") as f:
                allinone_data = f.read()
            with open(loader, "rb") as f:
                loader_data = f.read()
        except Exception as e:
            self.error(f"[ald] 读取私有 payload 失败: {e}")
            return False
        self.info(f"[ald] 私有授权开始: allinone={len(allinone_data)}, loader={len(loader_data)}")

        # 1) SECURITY-SET-ALLINONE-SIGNATURE source_file=exynos
        # 严格按抓帧上传（十进制 OK@-3、单帧 blob、对 ERR 回 ERR）
        if not self._ald_allinone_upload(allinone_data, display=display):
            self.error("[ald] allinone(exynos) 上传失败")
            return False
        self.info("[ald] allinone(exynos) 上传完成")

        # 2) GET-HW-INFO target_file=MEM://0x0:0x200000
        # 不额外 drain：抓帧里 allinone 的 ERR/OK/OK 收尾后直接发 GET-HW-INFO
        if not self.get_hw_info(host_mem_offset=0x0):
            self.error("[ald] GET-HW-INFO 失败")
            return False
        self.info("[ald] GET-HW-INFO 完成")
        self._sla_drain(0.1)

        # 3) BOOT-TO 0x68000000 + ext loader
        result = self.send_command(self.cmd.cmd_boot_to(
            at_addr=0x68000000, jmp_addr=0x68000000,
            host_offset=0x0, length=len(loader_data)))
        if not isinstance(result, DwnFile):
            self.error(f"[ald] BOOT-TO loader 未返回 DwnFile: {result!r}")
            return False
        self.info("[ald] 上传 ext loader ...")
        if not self.upload(result=result, data=loader_data, display=display):
            self.error("[ald] ext loader 上传失败")
            return False
        self.info("[ald] ext loader 上传完成")
        self._sla_drain(0.1)

        # 4) C911
        self.xsend(self.cmd.create_cmd("C911"))
        if not self._ald_handshake("C911"):
            self.warning("[ald] C911 握手未收敛，继续尝试 C912")

        # 5) C912 + 裸帧 01000000（抓帧 TX[0274]）
        self.xsend(self.cmd.create_cmd("C912"))
        self.xsend(b"\x01\x00\x00\x00")
        if not self._ald_handshake("C912"):
            self.error("[ald] C912 握手未收敛")
            return False

        self.info("[ald] 私有授权完成，设备应已允许读取分区")
        return True

    def check_sla(self):
        """
        int RSA_private_encrypt(int flen, unsigned char *from, unsigned char *to, RSA *rsa, int padding);
                                    0x10,                                                 , 1
        """
        data = self.get_sys_property(key="DA.SLA", length=0x200000)
        if data is None or data is False:
            return False
        data = data.decode('utf-8')
        if "item key=" in data:
            tmp = data[data.find("item key=") + 8:]
            res = tmp[tmp.find(">") + 1:tmp.find("<")]
            return res != "DISABLED"
        else:
            self.error("Couldn't find item key")
        return data

    def get_sys_property(self, key: str = "DA.SLA", length: int = 0x200000):
        if self.send_command(self.cmd.cmd_get_sys_property(key=key, length=length), noack=True) is not True:
            # DA answered ERR!UNSUPPORTED (send_command already drained END/START)
            return None
        cmd, result = self.get_command_result()
        if type(result) is not UpFile:
            return False
        data = self.download(result)
        # CMD:END
        scmd, sresult = self.get_command_result()
        self.ack()
        if sresult == "OK":
            tcmd, tresult = self.get_command_result()
            if tresult == "START":
                return data
        return None

    def change_usb_speed(self):
        result = self.send_command(self.cmd.cmd_can_higher_usb_speed())
        if not hasattr(result, "target_file"):
            return None
        data = self.download(result)
        scmd, sresult = self.get_command_result()
        self.ack()
        if sresult != "OK":
            return None
        tcmd, tresult = self.get_command_result()
        if tresult != "START":
            return None
        return data

    def read_partition_table(self) -> tuple:
        self.send_command(self.cmd.cmd_read_partition_table(), noack=True)
        cmd, result = self.get_command_result()
        if type(result) is not UpFile:
            return b"", None
        data = self.download(result)
        # CMD:END
        scmd, sresult = self.get_command_result()
        self.ack()
        if sresult == "OK":
            tcmd, tresult = self.get_command_result()

            class PartitionTable:
                def __init__(self, name, start, size):
                    self.name = name
                    self.start = start
                    self.size = size

            if tresult == "START":
                parttbl = []
                data = data.decode('utf-8')
                for item in data.split("<pt>"):
                    name = get_field(item, "name")
                    if name != '':
                        start = get_field(item, "start")
                        rsize = get_field(item, "size")
                        if size == "":
                            continue
                        rsize = int(rsize, 16)
                        start = int(start, 16)
                        parttbl.append(
                            PartitionTable(name, start // self.config.pagesize, rsize // self.config.pagesize))
                return data, parttbl
        return b"", None

    def readflash(self, addr, length, filename, parttype=None, display=True) -> (bytes, bool):
        partinfo = self.daconfig.storage.get_storage(parttype, length)
        if not partinfo:
            return b""
        storage, parttype, length = partinfo

        if self.send_command(self.cmd.cmd_read_flash(parttype, addr, length), noack=True):
            cmd, result = self.get_command_result()
            if type(result) is not UpFile:
                self.error(result)
                return b""
            data = self.download_raw(result=result, filename=filename, display=display)
            scmd, sresult = self.get_command_result()
            if sresult == "START":
                if not filename:
                    return data
                else:
                    return True
            if not filename:
                return b""
            return False
        else:
            self.error("Read flash isn't supported")
            sys.exit(1)

    def writeflash(self, addr, length, filename, offset=0, parttype=None, wdata=None, display=True):
        fh = None
        if filename != "":
            if os.path.exists(filename):
                fsize = os.stat(filename).st_size
                length = min(fsize, length)
                if length % 512 != 0:
                    fill = 512 - (length % 512)
                    length += fill
                fh = open(filename, "rb")
                fh.seek(offset)
            else:
                self.error(f"Filename doesn't exists: {filename}, aborting flash write.")
                return False
        partinfo = self.daconfig.storage.get_storage(parttype, length)
        if not partinfo:
            return False
        storage, parttype, rlength = partinfo

        self.send_command(self.cmd.cmd_write_flash(partition=parttype, offset=addr, mem_length=length), noack=True)
        cmd, fileopresult = self.get_command_result()
        if type(fileopresult) is FileSysOp:
            if fileopresult.key != "FILE-SIZE":
                return False
            self.ack_value(length)
            cmd, result = self.get_command_result()
            if type(result) is DwnFile:
                if fh:
                    data = fh.read(length)
                else:
                    data = wdata
                if len(data) % 512 != 0:
                    fill = 512 - (len(data) % 512)
                    data += fill*b"\x00"
                if not self.upload(result, data):
                    self.error("Error on writing flash at 0x%08X" % addr)
                    return False
                if fh:
                    fh.close()
                return True
        if fh:
            fh.close()
        return False

    def check_lifecycle(self):
        self.send_command(self.cmd.cmd_emmc_control(function="LIFE-CYCLE-STATUS"), noack=True)
        cmd, result = self.get_command_result()
        if not isinstance(result, UpFile):
            if cmd == 'CMD:END':
                self.ack()
                scmd, sresult = self.get_command_result()
            return False
        data = self.download(result)
        scmd, sresult = self.get_command_result()
        self.ack()
        if sresult == "OK":
            tcmd, tresult = self.get_command_result()
            if tresult == "START":
                return data == b"OK\x00"
        return False

    def reinit(self, display=False):
        """
        self.config.sram, self.config.dram = self.get_ram_info()
        self.emmc = self.get_emmc_info(display)
        self.nand = self.get_nand_info(display)
        self.nor = self.get_nor_info(display)
        self.ufs = self.get_ufs_info(display)
        """
        if not self.get_hw_info():
            self.error("Error: Cannot Reinit daconfig")
            return

    def formatflash(self, addr, length, storage=None,
                    parttype=None, display=False):
        part_info = self.daconfig.storage.get_storage(parttype, length)
        if not part_info:
            return False
        storage, parttype, length = part_info
        pg = progress(total=length, prefix="Erasing:", guiprogress=self.mtk.config.guiprogress)
        if display:
            self.info(f"Formatting addr {hex(addr)} with length {hex(length)}, please standby....")
            pg.update(length)
        self.send_command(self.cmd.cmd_erase_flash(partition=parttype, offset=addr, length=length))
        result = self.get_response()
        if display:
            pg.done()
        if result == "OK":
            if display:
                self.info(f"Successsfully formatted addr {hex(addr)} with length {length}.")
            return True
        if display:
            self.error("Error on format.")
        return False

    def shutdown(self, async_mode: int = 0, dl_bit: int = 0, bootmode: ShutDownModes = ShutDownModes.NORMAL):
        if bootmode == ShutDownModes.FASTBOOT:
            self.send_command(self.cmd.cmd_set_boot_mode(mode=BootModes.fastboot))
        elif bootmode == ShutDownModes.TEST:
            self.send_command(self.cmd.cmd_set_boot_mode(mode=BootModes.testmode))
        elif bootmode == ShutDownModes.META:
            self.send_command(self.cmd.cmd_set_boot_mode(mode=BootModes.meta))
        if self.send_command(self.cmd.cmd_reboot(disconnect=False)):
            self.mtk.port.close(reset=True)
            return True
        else:
            self.error("Error on sending reboot")
        self.mtk.port.close(reset=True)
        return False


if __name__ == "__main__":
    d_da = ("607C8892D0DE8CE0CA116914C8BD277B821E784D298D00D3473EDE236399435F8541009525C2786CB3ED3D7530D47C9163692" +
            "B0D588209E7E0E8D06F4A69725498B979599DC576303B5D8D96F874687A310D32E8C86E965B844BC2ACE51DC5E06859EA087B" +
            "D536C39DCB8E1262FDEAF6DA20035F14D3592AB2C1B58734C5C62AC86FE44F98C602BABAB60A6C8D09A199D2170E373D9B9A5" +
            "D9B6DE852E859DEB1BDF33034DCD91EC4EEBFDDBECA88E29724391BB928F40EFD945299DFFC4595BB8D45F426AC15EC8B1C68" +
            "A19EB51BEB2CC6611072AE5637DF0ABA89ED1E9CB8C9AC1EB05B1F01734DB303C23BE1869C9013561B9F6EA65BD2516DE950F" +
            "08B2E81")
    n_da = ("B243F6694336D527C5B3ED569DDD0386D309C6592841E4C033DCB461EEA7B6F8535FC4939E403060646A970DD81DE367CF" +
            "003848146F19D259F50A385015AF6309EAA71BFED6B098C7A24D4871B4B82AAD7DC6E2856C301BE7CDB46DC10795C0D30A" +
            "68DD8432B5EE5DA42BA22124796512FCA21D811D50B34C2F672E25BCC2594D9C012B34D473EE222D1E56B90E7D697CEA97" +
            "E8DD4CCC6BED5FDAECE1A43F96495335F322CCE32612DAB462B024281841F553FF7FF33E0103A7904037F8FE5D9BE293AC" +
            "D7485CDB50957DB11CA6DB28AF6393C3E78D9FBCD4567DEBCA2601622F0F2EB19DA9192372F9EA3B28B1079409C0A09E3D" +
            "51D64A4C4CE026FAD24CD7")
    e_da = "010001"
    msg = b"\x00" * 16
    d_da = bytes_to_long(bytes.fromhex(d_da))
    n_da = bytes_to_long(bytes.fromhex(n_da))
    e_da = bytes_to_long(bytes.fromhex(e_da))
    pprivate_key = RSA.construct((n_da, d_da, e_da))
    cipher = PKCS1_OAEP.new(pprivate_key, SHA256, mgfunc=lambda x, y: PKCS1_OAEP.MGF1(x, y, SHA256))
    dat = cipher.encrypt(msg)

    pprivate_key = RSA.construct((n_da, d_da, e_da))
    cipher = PKCS1_OAEP.new(pprivate_key, SHA256, mgfunc=lambda x, y: PKCS1_OAEP.MGF1(x, y, SHA256))
    value = cipher.decrypt(dat)
    print(value)
