# -*- coding: utf-8 -*-
"""V6 XML xread/get_response 在 COM 串口字节流上的离线单测。"""
from struct import pack
from types import SimpleNamespace

from mtkclient.Library.Connection.seriallib import SerialClass
from mtkclient.Library.DA.xmlflash.xml_lib import DAXML
from mtkclient.Library.DA.xmlflash.xml_param import DataType


class _FakeSerialDevice:
    """模拟延时分块到达的串口字节流（初始 in_waiting=0）。"""

    def __init__(self, chunks):
        self._chunks = list(chunks)
        self._buf = bytearray()
        self.timeout = 0

    @property
    def in_waiting(self):
        return len(self._buf)

    def read(self, size):
        if not self._buf and self._chunks:
            nxt = self._chunks.pop(0)
            if nxt:
                self._buf.extend(nxt)
        if not self._buf:
            return b""
        take = bytes(self._buf[:size])
        del self._buf[:size]
        return take


def _frame(datatype, payload, priority=None):
    if datatype == DataType.DT_MESSAGE:
        return pack("<IIII", 0xFEEEEEEF, datatype, len(payload) + 4, priority or 0) + payload
    return pack("<III", 0xFEEEEEEF, datatype, len(payload)) + payload


def test_xml_xread_over_serial_stream_waits_and_frames():
    msg_pkt = _frame(DataType.DT_MESSAGE, b"DA1 init ok\x00", priority=2)
    xml_body = b"<da><version>1.0</version><command>CMD:START</command></da>\x00"
    flow_pkt = _frame(DataType.DT_PROTOCOL_FLOW, xml_body)
    # 先空读两次（模拟 DA1 刚跳转尚未输出），随后两个包黏连且拆片到达
    stream = msg_pkt + flow_pkt
    fake_dev = _FakeSerialDevice([b"", b"", stream[:7], stream[7:25], stream[25:]])

    sc = SerialClass()
    sc.device = fake_dev
    sc.connected = True

    daxml = object.__new__(DAXML)
    daxml.config = SimpleNamespace(uartlog=[])
    daxml.mtk = SimpleNamespace(port=SimpleNamespace(cdc=sc))
    daxml.usbread = sc.usbread
    daxml.error = lambda msg: (_ for _ in ()).throw(AssertionError(msg))
    daxml.debug = lambda msg: None

    resp = daxml.get_response()
    assert "CMD:START" in resp
    assert daxml.config.uartlog == ["DA1 init ok"]
