# -*- coding: utf-8 -*-
"""应用状态机（简化版：只有 空闲 / 操作中）。

为什么不再有"已连接"状态：
    preloader 握手窗口极短（约 0.3s），握手能否成功、成功后连接如何复用，
    全是 mtkclient 内部的职责——它自己会在窗口内完成握手并按需复用连接，
    GUI 层既无法可靠观测，也不需要关心。任何在界面层维护的"已连接"持久
    状态都无法反映真实设备在线情况（设备重启/重新插拔后仍显示"已连接"，
    纯属误导），且这类检测注定修不好。
    因此这里只保留两个状态：
        IDLE    空闲（可以发起操作）
        WORKING 操作中（子进程在跑，需禁用操作按钮 + 允许中止）
    GUI 只负责"发起一条命令 / 显示其输出"，握手与连接复用交给 mtkclient。
"""
from enum import Enum


class AppState(Enum):
    IDLE = "idle"
    WORKING = "working"

    @property
    def label(self):
        return {
            AppState.IDLE: "空闲",
            AppState.WORKING: "操作中",
        }[self]


# 每个状态下允许点击的按钮 key
STATE_RULES = {
    AppState.IDLE: {"connect", "refresh", "gpt", "read", "write",
                    "erase", "reset", "settings"},
    AppState.WORKING: {"abort"},
}


class StateMachine(object):
    """极简观察者：状态变化时通知界面刷新。"""

    def __init__(self):
        self._state = AppState.IDLE
        self._listeners = []

    @property
    def state(self):
        return self._state

    @state.setter
    def state(self, value):
        if value is self._state:
            return
        self._state = value
        self._notify()

    def subscribe(self, fn):
        self._listeners.append(fn)
        fn(self._state)

    def _notify(self):
        for fn in list(self._listeners):
            try:
                fn(self._state)
            except Exception:
                pass

    def allowed(self, keys):
        """返回在当前状态下可用的 key 子集。"""
        rule = STATE_RULES.get(self._state)
        if rule is None:
            return set(keys)
        return {k for k in keys if k in rule}
