# risk.py  (FULL OVERRIDE: baseline-at-start + session reset + refresh_sec cache + RiskGuard alias)
import os, logging, datetime, time
try:
    import pytz
except Exception:
    pytz = None

log = logging.getLogger("engine.risk")

class SimpleDailyRisk:
    """
    每日損益風控（以今日成交實現損益為準）
    - 啟動時記 baseline（RISK_BASELINE_ON_START=1）
    - 之後用 adjPnL = realized_today - baseline 判斷是否允許新增部位
    - 交易日定義：依 RISK_SESSION_TZ 與 RISK_SESSION_RESET_HOUR（預設 17:00 America/Chicago）
    - refresh_sec：節流查詢今日成交的頻率（避免過度打 API）
    """
    def __init__(self, broker, account_id, loss_limit_usd: float, refresh_sec: int = 5):
        self.brk = broker
        self.acct = str(account_id)
        # 注意：loss_limit_usd 應是負數，例如 -4500
        self.limit = float(loss_limit_usd)
        self.baseline = 0.0
        self._armed = False

        self.use_baseline = bool(int(os.getenv("RISK_BASELINE_ON_START", "1")))
        self.tzname = os.getenv("RISK_SESSION_TZ", "America/Chicago")
        self.reset_hour = int(os.getenv("RISK_SESSION_RESET_HOUR", "17"))

        # 節流設定
        self.refresh_sec = int(refresh_sec) if refresh_sec is not None else 5
        self._last_fetch_ts = 0.0
        self._last_realized_cache = 0.0

        if pytz:
            try:
                self.tz = pytz.timezone(self.tzname)
            except Exception:
                self.tz = datetime.timezone.utc
        else:
            self.tz = datetime.timezone.utc

    # ---------- internal helpers ----------
    def _realized_today_raw(self) -> float:
        """直接打 API 加總今日已實現損益（含手續費）"""
        pnl = 0.0
        try:
            for t in self.brk.trade_search_today(self.acct):
                pnl += float(t.get("profitAndLoss") or 0.0) - float(t.get("fees") or 0.0)
        except Exception as e:
            log.warning("[RISK] trade_search_today failed: %s", e)
        return pnl

    def _realized_today(self) -> float:
        """帶節流快取的版本（refresh_sec 以內使用快取）"""
        now = time.time()
        if now - self._last_fetch_ts >= self.refresh_sec:
            self._last_realized_cache = self._realized_today_raw()
            self._last_fetch_ts = now
        return self._last_realized_cache

    def _is_new_session(self, now=None) -> bool:
        now = now or datetime.datetime.now(tz=self.tz)
        session_start = now.replace(hour=self.reset_hour, minute=0, second=0, microsecond=0)
        if now.hour < self.reset_hour:
            session_start = session_start - datetime.timedelta(days=1)
        # 未武裝或剛跨進新交易日的頭 120 秒內，視為需要重設
        return (not self._armed) or (now >= session_start and (now - session_start).total_seconds() < 120)

    def arm_or_reset(self):
        """在新交易日或啟動時記錄 baseline"""
        if not self.use_baseline:
            self._armed = True
            return
        if self._is_new_session():
            # 取得一次最新 realized 做為 baseline
            self.baseline = self._realized_today()
            self._armed = True
            log.info("[RISK] baseline armed | baseline=%.2f tz=%s reset_hour=%d",
                     self.baseline, self.tzname, self.reset_hour)

    # ---------- public ----------
    def allow_new_entry(self) -> bool:
        """
        回傳是否允許「新增部位」（減倉永遠允許）。
        判斷式：adjPnL > limit
        - adjPnL = realized_today - baseline
        - limit 例：-4500（達到 -4500 以內才允許）
        """
        if not self._armed:
            self.arm_or_reset()

        curr = self._realized_today()
        adj = curr - (self.baseline if self.use_baseline else 0.0)
        ok = adj > self.limit
        log.info("[RISK] PnL(USD)=%.2f (limit=%+.2f) -> allow=%s", adj, self.limit, ok)
        return ok


# Backward compatibility: older code imports RiskGuard
RiskGuard = SimpleDailyRisk
