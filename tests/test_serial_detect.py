# -*- coding: utf-8 -*-
"""SerialClass.detectdevices 的离线单测（mock comports，不碰真实硬件）。"""
from types import SimpleNamespace

import serial.tools.list_ports

from mtkclient.Library.Connection.seriallib import SerialClass
from mtkclient.config.usb_ids import default_ids


def _port(device, vid=None, pid=None, description=""):
    return SimpleNamespace(device=device, vid=vid, pid=pid, description=description)


def test_detectdevices_matches_oppo_and_mtk_ports(monkeypatch):
    ports = [
        _port("COM1", vid=None, pid=None, description="Communications Port"),
        _port("COM7", vid=0x22D9, pid=0x0006, description="OPPO PreLoader USB VCOM"),
        _port("COM9", vid=0x0E8D, pid=0x20FF, description="MediaTek PreLoader USB VCOM"),
        _port("COM12", vid=0x22D9, pid=0x9999, description="OPPO MTK Fallback"),
        _port("COM15", vid=0x1234, pid=0x5678, description="MediaTek USB VCOM Port"),
    ]
    monkeypatch.setattr(serial.tools.list_ports, "comports", lambda: ports)
    sc = SerialClass(portconfig=default_ids)
    assert sc.detectdevices() == ["COM12", "COM15", "COM7", "COM9"]
