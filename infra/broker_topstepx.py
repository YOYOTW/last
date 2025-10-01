import logging, requests
from datetime import datetime
from typing import List, Dict, Any, Optional

log = logging.getLogger("infra.broker")

class Broker:
    def __init__(self, base_url: str, token_provider):
        self.base_url = base_url.rstrip("/")
        self.tp = token_provider

    # ---------- common ----------
    def _h(self):
        return {"Authorization": f"Bearer {self.tp.token}"}

    # ---------- Accounts ----------
    def accounts(self, only_active=True) -> List[Dict[str, Any]]:
        url = f"{self.base_url}/api/Account/search"
        payload = {"onlyActiveAccounts": bool(only_active)}
        r = requests.post(url, headers=self._h(), json=payload, timeout=15)
        r.raise_for_status()
        data = r.json()
        return data.get("accounts", data) if isinstance(data, dict) else data

    # ---------- Contracts ----------
    def contract_search_by_id(self, contract_id: str) -> Dict[str, Any]:
        url = f"{self.base_url}/api/Contract/searchById"
        r = requests.post(url, headers=self._h(), json={"contractId": contract_id}, timeout=15)
        r.raise_for_status()
        return r.json()

    # ---------- Positions ----------
    def position_search_open(self, account_id: str) -> List[Dict[str, Any]]:
        url = f"{self.base_url}/api/Position/searchOpen"
        payload = {"accountId": account_id}
        r = requests.post(url, headers=self._h(), json=payload, timeout=15)
        r.raise_for_status()
        data = r.json()
        return data if isinstance(data, list) else data.get("positions", [])

    # ---------- Trades ----------
    def trade_search_today(self, account_id: str) -> List[Dict[str, Any]]:
        # UTC 00:00Z 到現在
        today = datetime.utcnow().strftime("%Y-%m-%dT00:00:00Z")
        url = f"{self.base_url}/api/Trade/search"
        payload = {"accountId": account_id, "startTimestamp": today, "endTimestamp": None}
        r = requests.post(url, headers=self._h(), json=payload, timeout=20)
        r.raise_for_status()
        data = r.json()
        return data if isinstance(data, list) else data.get("trades", [])

    # ---------- Orders ----------
    def order_place(self,
                    account_id: str,
                    contract_id: str,
                    type: int = None,            # 允許 camelCase/snake_case 雙軌
                    side: int = None,
                    size: int = None,
                    limitPrice: Optional[float] = None,
                    stopPrice: Optional[float] = None,
                    linkedOrderId: Optional[str] = None,
                    customTag: Optional[str] = None,
                    **kwargs) -> Dict[str, Any]:
        """
        兼容呼叫：
        - 你的 exec/trader 會用 (type, side, size, customTag) 以及 stopLossBracket
        - 也支援 snake_case: limit_price/stop_price/take_profit_bracket/stop_loss_bracket
        """
        # snake_case 兼容
        if kwargs.get("type_") is not None and type is None:
            type = kwargs["type_"]
        if kwargs.get("limit_price") is not None and limitPrice is None:
            limitPrice = kwargs["limit_price"]
        if kwargs.get("stop_price") is not None and stopPrice is None:
            stopPrice = kwargs["stop_price"]

        takeProfitBracket = kwargs.get("takeProfitBracket") or kwargs.get("take_profit_bracket")
        stopLossBracket   = kwargs.get("stopLossBracket")   or kwargs.get("stop_loss_bracket")

        url = f"{self.base_url}/api/Order/place"
        payload: Dict[str, Any] = {
            "accountId": account_id,
            "contractId": contract_id,
            "type": type,
            "side": side,
            "size": size,
        }
        if limitPrice is not None:
            payload["limitPrice"] = float(limitPrice)
        if stopPrice is not None:
            payload["stopPrice"] = float(stopPrice)
        if linkedOrderId:
            payload["linkedOrderId"] = linkedOrderId
        if customTag:
            payload["customTag"] = customTag

        # ← 關鍵：原樣帶入 bracket（若呼叫端有提供）
        if isinstance(takeProfitBracket, dict):
            payload["takeProfitBracket"] = takeProfitBracket
        if isinstance(stopLossBracket, dict):
            payload["stopLossBracket"] = stopLossBracket

        r = requests.post(url, headers=self._h(), json=payload, timeout=15)
        r.raise_for_status()
        data = r.json()
        log.info("[ORDER] place resp: %s", data)
        return data

    def order_search_open(self, account_id: str) -> List[Dict[str, Any]]:
        url = f"{self.base_url}/api/Order/searchOpen"
        payload = {"accountId": account_id}
        r = requests.post(url, headers=self._h(), json=payload, timeout=15)
        r.raise_for_status()
        data = r.json()
        return data if isinstance(data, list) else data.get("orders", [])

    def order_cancel(self, account_id: str, order_id: str) -> Dict[str, Any]:
        url = f"{self.base_url}/api/Order/cancel"
        payload = {"accountId": account_id, "orderId": order_id}
        r = requests.post(url, headers=self._h(), json=payload, timeout=15)
        r.raise_for_status()
        data = r.json()
        log.info("[ORDER] cancel resp: %s", data)
        return data

    # ---------- History ----------
    def retrieve_bars(self, contract_id: str, unit: int, unit_number: int,
                      start_time_iso: str, end_time_iso: str,
                      limit: int = 20000, include_partial: bool = True, live: bool = True) -> List[Dict[str, Any]]:
        url = f"{self.base_url}/api/History/retrieveBars"
        payload = {
            "contractId": contract_id,
            "unit": unit,
            "unitNumber": unit_number,
            "startTime": start_time_iso,
            "endTime": end_time_iso,
            "limit": limit,
            "includePartialBar": include_partial,
            "live": live
        }
        r = requests.post(url, headers=self._h(), json=payload, timeout=20)
        r.raise_for_status()
        data = r.json()
        bars = data.get("bars", data)
        n = len(bars) if isinstance(bars, list) else 0
        log.info("[HIST] unit=%s/%s live=%s n=%s", unit, unit_number, live, n)
        return bars if isinstance(bars, list) else []
