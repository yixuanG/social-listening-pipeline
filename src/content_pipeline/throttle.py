"""请求间隔：两次请求之间随机停几秒。"""

from __future__ import annotations

import random
import time
from collections.abc import Callable

from . import runner


class Throttle:
    def __init__(
        self,
        min_seconds: float,
        max_seconds: float,
        sleep: Callable[[float], None] = runner.sleep,  # 等待时能被停止请求打断
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if min_seconds < 0 or max_seconds < min_seconds:
            raise ValueError("间隔设置不对：需要0 <= 最小值 <= 最大值")
        self.min_seconds = min_seconds
        self.max_seconds = max_seconds
        self._sleep = sleep
        self._clock = clock
        self._last: float | None = None

    def wait(self) -> float:
        """在下一次请求前调用。第一次不等；之后保证距上次至少隔了随机的一段时间。"""
        waited = 0.0
        if self._last is not None:
            target = random.uniform(self.min_seconds, self.max_seconds)
            remaining = target - (self._clock() - self._last)
            if remaining > 0:
                self._sleep(remaining)
                waited = remaining
        self._last = self._clock()
        return waited

    def mark(self) -> None:
        """一次请求（或一串请求）刚结束时调用，间隔从这一刻算起。"""
        self._last = self._clock()

    def pick(self) -> float:
        """在设定范围里随机取一个间隔值。"""
        return random.uniform(self.min_seconds, self.max_seconds)
