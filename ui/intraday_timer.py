# -*- coding: utf-8 -*-
"""盘中自动刷新的定时器壳（贪恐 V2 面板 / 概念追踪页共用）。

两处本来各写一份「QTimer 生命周期 + 连续失败降频」，而**判据**（交易日 / 时段 /
面板可见性 / 有没有任务在跑）与**取数**仍留在各自的页面里。这里只收口定时器本身
与降频公式：

* ``step``：调用方给的 tick 回调（概念页 = ``_auto_tick``，主窗口 = ``_emotion_intraday_tick``）；
* ``enabled``：总闸，返回 False 时连 ``step`` 都不调（概念页用它表达「自动刷新关 /
  没进过本页」）；
* ``apply_interval(fails)``：按「连续失败次数」决定轮询间隔；``downshift_after <= 0``
  表示不降频（主窗口 V2 面板用这个档，行为与引入前完全一致）。

刻意把 QTimer 暴露成 ``refresher.timer``：页面里 ``_auto_timer.interval()`` 这类既有
读法由页面用 property 转发，测试与旧调用点都不用改。
"""

from PyQt5.QtCore import QObject, QTimer


class IntradayRefresher(QObject):
    """常开定时器 + 降频策略；只负责「什么时候 tick」，不决定「要不要取数」。"""

    def __init__(self, parent, interval_ms, step, enabled=None,
                 downshift_after=3, downshift_factor=5):
        super().__init__(parent)
        self._base_ms = max(1, int(interval_ms))
        self._step = step
        self._enabled = enabled if enabled is not None else (lambda: True)
        self._downshift_after = int(downshift_after)
        self._downshift_factor = max(1, int(downshift_factor))
        self.timer = QTimer(self)
        self.timer.setInterval(self._base_ms)
        self.timer.timeout.connect(self.tick)

    @property
    def interval_ms(self) -> int:
        """基数间隔（降频前的值）。"""
        return self._base_ms

    def start(self):
        """启动定时器（幂等）。"""
        if not self.timer.isActive():
            self.timer.start()

    def stop(self):
        self.timer.stop()

    def is_active(self) -> bool:
        return bool(self.timer.isActive())

    def tick(self):
        """定时器到点：总闸放行才调 ``step``；返回 step 的返回值（没调时为 None）。"""
        if not self._enabled():
            return None
        return self._step()

    def trigger(self):
        """立即跑一轮（不等定时器到点）。"""
        return self.tick()

    def apply_interval(self, fails: int):
        """按连续失败次数调间隔：达到阈值 → ``基数 × 倍数``，否则回到基数。"""
        if self._downshift_after <= 0:
            return
        want = (self._base_ms * self._downshift_factor
                if int(fails) >= self._downshift_after else self._base_ms)
        if self.timer.interval() != want:
            self.timer.setInterval(want)