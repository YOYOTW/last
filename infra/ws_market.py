import logging, time, urllib.parse
from signalrcore.hub_connection_builder import HubConnectionBuilder

log = logging.getLogger("infra.ws_market")

def _to_ws_scheme(url: str) -> str:
    if url.startswith("wss://") or url.startswith("ws://"):
        return url
    if url.startswith("https://"):
        return "wss://" + url[len("https://"):]
    if url.startswith("http://"):
        return "ws://" + url[len("http://"):]
    return "wss://" + url

class MarketWS:
    def __init__(self, rtc_market_url: str, token_provider, contract_id: str):
        self.base_url = rtc_market_url.strip()
        self.tp = token_provider
        self.contract_id = contract_id
        self.hub = None
        self.last_quote = None
        self.last_trade = None
        self._connected_once = False
        self._last_px_log = 0.0
        try:
            self._px_log_every = float(os.getenv("PX_LOG_EVERY_SEC", "1"))
        except Exception:
            self._px_log_every = 1.0

    def _access_url(self) -> str:
        ws_url = _to_ws_scheme(self.base_url.rstrip("/"))
        sep = "&" if "?" in ws_url else "?"
        return f"{ws_url}{sep}access_token={urllib.parse.quote(self.tp.token)}"

    def _build(self):
        url = self._access_url()
        self.hub = (
            HubConnectionBuilder()
            .with_url(url, options={"verify_ssl": True, "skip_negotiation": True, "headers": {}})
            .configure_logging(logging.WARNING)
            .build()
        )
        self.hub.on_open(self._on_open)
        self.hub.on_close(lambda: log.warning("[WS][MKT] closed"))
        self.hub.on_error(lambda data: log.error("[WS][MKT] error: %s", data))
        self.hub.on("GatewayQuote", self._on_quote)
        self.hub.on("GatewayTrade", self._on_trade)
        self.hub.on("GatewayDepth", lambda *_: None)

    def _on_open(self):
        log.info("[WS][MKT] connected")
        self._connected_once = True
        self.subscribe_all()

    def start(self):
        self._build()
        self.hub.start()

    def stop(self):
        try:
            if self.hub:
                self.hub.stop()
        except Exception:
            pass

    def subscribe_all(self):
        try:
            self.hub.send("SubscribeContractQuotes", [self.contract_id])
            time.sleep(0.05)
            self.hub.send("SubscribeContractTrades", [self.contract_id])
            log.info("[WS][MKT] subscribed quotes/trades for %s", self.contract_id)
        except Exception as e:
            log.warning("[WS][MKT] subscribe failed: %s", e)

    def _maybe_log_px(self, payload):
        now = time.time()
        if now - self._last_px_log >= self._px_log_every:
            self._last_px_log = now
            try:
                lp = payload.get("lastPrice")
                bb = payload.get("bestBid")
                ba = payload.get("bestAsk")
                if lp is not None:
                    log.info("[PX] last=%.2f bid=%s ask=%s", float(lp), bb, ba)
            except Exception:
                pass

    def _on_quote(self, *args):
        payload_container = args[0] if (len(args) == 1) else args
        if isinstance(payload_container, (list, tuple)) and len(payload_container) >= 2:
            _, payload = payload_container[0], payload_container[1]
        else:
            payload = payload_container if isinstance(payload_container, dict) else {}
        self.last_quote = payload
        self._maybe_log_px(payload)

    def _on_trade(self, *args):
        payload_container = args[0] if (len(args) == 1) else args
        if isinstance(payload_container, (list, tuple)) and len(payload_container) >= 2:
            _, payload = payload_container[0], payload_container[1]
        else:
            payload = payload_container if isinstance(payload_container, dict) else {}
        self.last_trade = payload
