from dataclasses import dataclass
from typing import Optional

@dataclass
class StrategyDecision:
    """
    策略只輸出「目標淨口數」與信心，路由負責把現況推向目標。
    side:  1=LONG bias, -1=SHORT bias, 0=neutral（僅供參考）
    target_size: 目標淨口數（-MAX_POS..+MAX_POS）
    confidence: 0.0~1.0（參考值）
    """
    side: int
    target_size: int
    confidence: float
    reason: Optional[str] = None
