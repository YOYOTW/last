from collections import deque
from dataclasses import dataclass
from core.utils import clamp

@dataclass
class EmaConfig:
    tick_size: float
    fast: int = 12
    slow: int = 48
    min_diff_ticks: int = 6
    gain_ticks: int = 24
    step: int = 1
    max_pos: int = 10

class EmaTrendStrategy:
    """
    以 (EMA_fast - EMA_slow)/tickSize 的 diff_ticks 線性映射到目標淨口數。
    參數：
      - fast/slow：EMA 期數
      - min_diff_ticks：中性帶（abs(diff)<此值 → 目標=0）
      - gain_ticks：強趨勢飽和點（abs(diff)>=此值 → 目標=±max_pos）
      - step：口數階梯（1 代表一格一口）
      - max_pos：外部傳入；仍會再次夾限
    """
    def __init__(self, tick_size,
                 fast=12, slow=48,
                 min_diff_ticks=6, gain_ticks=24, step=1, max_pos=10):
        self.ts = float(tick_size)
        self.fast = int(fast)
        self.slow = int(slow)
        self.min_diff = int(min_diff_ticks)
        self.gain = int(gain_ticks)
        self.step = int(step)
        self.max_pos = int(max_pos)
        self._ema_fast = None
        self._ema_slow = None
        self._buf = deque(maxlen=max(self.fast, self.slow))

    def _ema(self, prev, price, n):
        k = 2 / (n + 1)
        return price if prev is None else (price * k + prev * (1 - k))

    def on_price(self, price):
        """每筆新價呼叫，返回目前目標淨口數（int）。"""
        self._buf.append(price)
        self._ema_fast = self._ema(self._ema_fast, price, self.fast)
        self._ema_slow = self._ema(self._ema_slow, price, self.slow)
        if self._ema_fast is None or self._ema_slow is None:
            return 0

        diff_ticks = int((self._ema_fast - self._ema_slow) / self.ts)

        if abs(diff_ticks) < self.min_diff:
            return 0

        # 線性映射到 [-max_pos, +max_pos]
        sign = 1 if diff_ticks > 0 else -1
        strength = min(abs(diff_ticks) - self.min_diff, max(1, self.gain - self.min_diff))
        ratio = strength / max(1, (self.gain - self.min_diff))
        raw = int(round(ratio * self.max_pos))

        # 對齊 step
        stepped = ((raw + (self.step - 1)) // self.step) * self.step
        out = clamp(sign * stepped, -self.max_pos, +self.max_pos)
        return out

# ---- 兼容舊名稱 ----
EmaTrend = EmaTrendStrategy
