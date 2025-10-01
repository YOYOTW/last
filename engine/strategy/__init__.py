# 將新舊名稱對齊輸出，保留相容性
from .ema_trend import (
    EmaTrendStrategy,
    EmaTrend,      # 舊名稱別名
    EmaConfig,     # 簡單的 dataclass 給需要結構化參數的地方使用
)

__all__ = [
    "EmaTrendStrategy",
    "EmaTrend",
    "EmaConfig",
]
