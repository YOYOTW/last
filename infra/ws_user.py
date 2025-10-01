# ws_user.py  (FULL OVERRIDE: User Hub as the single source of truth)
import os, time, json, threading, logging, urllib.parse
from datetime import datetime, timezone

log = logging.getLogger("infra.ws_user")

# 可替換為 signalrcore，如果你已安裝：
try:
    from signalrcore.hub_connection_builder import HubConnectionBuilder
except Exception:
    HubConnectionBuilder = None

def _now_ms(): return int(time.time() * 1000)

class UserWS:
    """
    User Hub 連線管理（唯一真相）
    - 僅維護「持倉/均價」快取（每個 contractId 一筆）
    - 連線成功後必須收到第一筆 Position 才視為 active
    - 掉線自動重連（會換新 token），重連後重新訂閱並再次等待 Position
    """
    def __init__(self, token_provider, account_id: str, user_ws_url: str):
        self.tp = token_provider
        self.acct = str(account_id)
        self.url = user_ws_url  # e.g. https://api.topstepx.com/hubs/user

        self._hub = None
        self._lock = threading.Lock()
        self._pos = {}   # contractId -> {"net":int, "avg":float|None, "ts":int}
        self._got_pos_once = False
        self._active = False
        self._stop = False

        # 配置
        self.retry_ms = int(os.getenv("USER_WS_RETRY_MS", "3000"))
        self.connect_timeout_ms = int(os.getenv("USER_WS_CONNECT_TIMEOUT_MS", "8000"))

    # ----- public getters -----
    def is_active(self) -> bool:
        return self._active and self._got_pos_once

    def get_pos(self, contract_id):
        with self._lock:
            d = self._pos.get(str(contract_id))
            if not d: return None, None
            return int(d["net"]), (float(d["avg"]) if d["avg"] is not None else None)

    def last_pos_ts(self, contract_id=None) -> int:
        with self._lock:
            if contract_id is None:
                # 全部最新一筆
                return max([v["ts"] for v in self._pos.values()], default=0)
            d = self._pos.get(str(contract_id))
            return 0 if not d else int(d["ts"])

    # ----- event handlers -----
    def _on_open(self):
        log.info("[WS][USR] connected")
        try:
            self._subscribe_all()
        except Exception as e:
            log.warning("[WS][USR] subscribe failed: %s", e)

    def _on_close(self):
        log.warning("[WS][USR] disconnected")
        with self._lock:
            self._active = False
            self._got_pos_once = False

    def _on_error(self, data):
        log.warning("[WS][USR] error: %s", data)

    def _on_position_evt(self, payload):
        """
        期望 payload 至少包含：
        - accountId
        - contractId
        - size / netQuantity
        - averagePrice / avgPrice (optional)
        """
        try:
            cid = str(payload.get("contractId"))
            if str(payload.get("accountId")) != self.acct:
                return
            size = int(payload.get("size") or payload.get("netQuantity") or 0)
            ap = payload.get("averagePrice") or payload.get("avgPrice")
            avg = float(ap) if ap is not None else None
            with self._lock:
                self._pos[cid] = {"net": size, "avg": avg, "ts": _now_ms()}
                self._got_pos_once = True
                self._active = True
        except Exception as e:
            log.warning("[WS][USR] position evt parse failed: %s | raw=%s", e, payload)

    def _on_trade_evt(self, payload):
        # 可選：需要的話可用於 PnL 或日內統計（目前 OCO/runner 不使用 trades 來判斷方向）
        pass

    def _on_order_evt(self, payload):
        pass

    # ----- subscribe -----
    def _subscribe_all(self):
        acct = self.acct
        self._hub.send("SubscribeAccounts", [acct])
        self._hub.send("SubscribePositions", [acct])
        self._hub.send("SubscribeTrades", [acct])
        self._hub.send("SubscribeOrders", [acct])
        log.info("[WS][USR] subscribe calls sent (awaiting events) for %s", acct)

    # ----- start/stop/reconnect -----
    def start(self):
        if HubConnectionBuilder is None:
            raise RuntimeError("signalrcore not installed. Please `pip install signalrcore`")
        self._stop = False

        def loop():
            while not self._stop:
                token = self.tp.get_token()
                try:
                    # 兩種方式都帶上，增加相容性
                    url = self.url
                    qs = ("access_token=" + urllib.parse.quote(token))
                    if "?" in url: full = url + "&" + qs
                    else: full = url + "?" + qs

                    self._hub = (HubConnectionBuilder()
                                 .with_url(full,
                                           options={
                                               "headers": {"Authorization": "Bearer " + token},
                                               "verify_ssl": True
                                           })
                                 .build())

                    self._hub.on_open(self._on_open)
                    self._hub.on_close(self._on_close)
                    self._hub.on_error(self._on_error)

                    # 事件管道名稱依供應商定義（以下為常見命名）
                    self._hub.on("GatewayUserPosition", self._on_position_evt)
                    self._hub.on("GatewayUserTrade", self._on_trade_evt)
                    self._hub.on("GatewayUserOrder", self._on_order_evt)

                    self._hub.start()
                    # 等待第一筆 Position
                    t0 = _now_ms()
                    while not self._got_pos_once and not self._stop:
                        if _now_ms() - t0 > self.connect_timeout_ms:
                            raise TimeoutError("wait first position timeout")
                        time.sleep(0.05)

                    # 主循環：維持連線直到 stop 或 hub 停止
                    while not self._stop and self._hub and self._hub.transport and self._hub.transport.running:
                        time.sleep(0.2)

                except Exception as e:
                    log.warning("[WS][USR] connect/reconnect failed: %s", e)
                finally:
                    try:
                        if self._hub:
                            self._hub.stop()
                    except Exception:
                        pass
                    with self._lock:
                        self._active = False
                        self._got_pos_once = False
                    # refresh token & retry
                    try:
                        self.tp.refresh_if_needed(force=True)
                    except Exception:
                        pass
                    if not self._stop:
                        time.sleep(self.retry_ms / 1000.0)

        threading.Thread(target=loop, daemon=True).start()

    def stop(self):
        self._stop = True
        try:
            if self._hub:
                self._hub.stop()
        except Exception:
            pass
