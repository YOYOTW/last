from abc import ABC, abstractmethod
from core.models import StrategyDecision

class Strategy(ABC):
    @abstractmethod
    def on_price(self, px: float) -> StrategyDecision:
        """每次收到最新成交價，回傳目標淨口數的決策"""
        raise NotImplementedError
