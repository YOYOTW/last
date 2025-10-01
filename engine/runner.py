# runner.py  (FULL OVERRIDE: WS-only position truth; watchdog; graceful SIGINT)
import os, time, signal, logging, threading
from datetime import datetime

from ws_market import MarketWS
from ws_user import UserWS
from broker_topstepx import Broker
from ema_trend import EmaTrendStrategy
from oco_guard import NetOCOManager
from risk import SimpleDailyRisk
from trader import Trader

logging.basicConfig(level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s")
log = logging.getLogger("engine.runner")

# ---- env ----
ACCOUNT_ID   = os.getenv("ACCOUNT_ID")
CONTRACT_ID  = int(os.getenv("CONTRACT_ID", "0"))
BASE_URL     = os.getenv("BASE_URL", "https://api.topstepx.com")
USER_WS_URL  = os.getenv("USER_WS_URL", f"{BASE_URL}/hubs/user")
MKT_WS_URL   = os.getenv("MKT_WS_URL",  f"{BASE_URL}/hubs/market")

MAX_POS      = int(os.getenv("MAX_POS", "10"))
ORDER_MAX    = int(os.getenv("ORDER_MAX_SIZE", "1"))

TAKE_PROFIT  = float(os.getenv("TAKE_PROFIT_USD", "200"))
STOP_LOSS    = float(os.getenv("STOP_LOSS_USD", "200"))

COOLDOWN_MS  = int(os.getenv("COOLDOWN_MS", "800"))
LOOP_SLEEP   = float(os.getenv("LOOP_SLEEP_SEC", "0.5"))

WATCHDOG_POS_SEC = int(os.getenv("WATCHDOG_POS_SEC", "10"))  # 只看 User Hub 的 position 更新
EXIT_FLATTEN_ALL = bool(int(os.getenv("EXIT_FLATTEN_ALL", "1")))

OCO_USE_TP   = bool(int(os.getenv("USE_TP","1")))
TP_TICKS     = int(os.getenv("TP_TICKS","99999"))
SL_TICKS     = int(os.getenv("SL_TICKS","40"))
OCO_MIN_TK   = int(os.getenv("OCO_MIN_TICKS","6"))
BOOK_PAD_TK  = int(os.getenv("BOOK_PAD_TICKS","2"))
OCO_CANCEL_WAIT = int(os.getenv("OCO_CANCEL_WAIT_MS","1500"))
OCO_CANCEL_POLL = int(os.getenv("OCO_CANCEL_POLL_MS","120"))

# ---- global state ----
_stop_event = threading.Event()

def _graceful_exit(signum, frame):
    log.info("[SIGINT] received, will shutdown gracefully...")
    _stop_event.set()

signal.signal(signal.SIGINT, _graceful_exit)

def main():
    log.info("=== Live: Health+WS-Only | MAX_POS Guardian | PnLGuard (2-stage) | Net-OCO | Graceful SIGINT ===")

    brk = Broker(BASE_URL)
    tp  = brk.get_token_provider()  # 你的 Broker 內應該已有 TokenProvider
    tp.start()  # loginKey / refresh 機制

    # 取合約資訊（tick size / value）
    cinfo = brk.contract_get(CONTRACT_ID)
    tick_size = float(cinfo["tickSize"])
    tick_value = float(cinfo["tickValue"])
    log.info("[CONTRACT] id=%s tick_size=%f tick_value=%f", cinfo["id"], tick_size, tick_value)

    # WS
    mkt = MarketWS(MKT_WS_URL, CONTRACT_ID)    # 假定你有這個類別（unchanged）
    usr = UserWS(tp, ACCOUNT_ID, USER_WS_URL)  # 改成連 User Hub 當真相
    mkt.start(); usr.start()

    # 等待 User Hub ready（第一筆 Position）
    t0 = time.time()
    while not usr.is_active():
        if _stop_event.is_set(): return
        if time.time() - t0 > 15:
            log.error("[BOOT] User Hub not ready >15s, still waiting...")
            t0 = time.time()
        time.sleep(0.2)

    # 風控：baseline
    risk = SimpleDailyRisk(brk, ACCOUNT_ID, loss_limit_usd=float(os.getenv("MAX_DAILY_LOSS_USD", "-4500")))

    # 策略
    strat = EmaTrendStrategy(tick_size=tick_size)

    # 交易與 OCO
    trader = Trader(broker=brk, account_id=ACCOUNT_ID, contract_id=CONTRACT_ID,
                    max_pos=MAX_POS, order_max_size=ORDER_MAX, cooldown_ms=COOLDOWN_MS)

    oco = NetOCOManager(broker=brk, account_id=ACCOUNT_ID, contract_id=CONTRACT_ID, tick_size=tick_size,
                        use_tp=OCO_USE_TP, tp_ticks=TP_TICKS, sl_ticks=SL_TICKS, min_ticks=OCO_MIN_TK,
                        trail_enable=bool(int(os.getenv("TRAIL_ENABLE","0"))),
                        trail_step_ticks=int(os.getenv("TRAIL_STEP_TICKS","6")),
                        rebuild_sec=int(os.getenv("OCO_REBUILD_SEC","30")),
                        book_pad_ticks=BOOK_PAD_TK, retry_on_reject=True,
                        cancel_wait_ms=OCO_CANCEL_WAIT, cancel_poll_ms=OCO_CANCEL_POLL)

    last_trade_ms = 0

    try:
        while not _stop_event.is_set():
            # 取行情（last/bid/ask）
            last, bid, ask = mkt.get_px()
            if bid is not None or ask is not None:
                oco.set_book(bid, ask)

            # 只吃 User Hub 的持倉
            net, avg = usr.get_pos(CONTRACT_ID)

            # 看門狗：User Hub 的 position 更新太久沒動
            last_pos_ms = usr.last_pos_ts(CONTRACT_ID)
            if last_pos_ms == 0 or (time.time()*1000 - last_pos_ms) > WATCHDOG_POS_SEC*1000:
                # 只撤不建；必要時平倉（可選）
                log.error("[PANIC] reason=watchdog_userpos -> cancel_all + cooldown")
                try:
                    brk.order_cancel_all(ACCOUNT_ID, CONTRACT_ID)
                except Exception as e:
                    log.warning("[PANIC] cancel_all failed: %s", e)
                oco.set_build_enabled(False)
                time.sleep(2.0)
                oco.set_build_enabled(True)
                time.sleep(LOOP_SLEEP)
                continue

            # 若尚未有持倉值（極少數情況），暫停一輪
            if net is None:
                time.sleep(LOOP_SLEEP)
                continue

            # 先跑 2 段式 PnL 守門：到線就全平（非 OCO）
            if avg is not None and last is not None and net != 0:
                upnl_ticks = (last - avg) / tick_size * (1 if net < 0 else -1)  # 多倉漲賺；空倉跌賺
                upnl_usd = upnl_ticks * tick_value * abs(net)
                # 先用未實現判斷離場
                if upnl_usd >= TAKE_PROFIT or upnl_usd <= -STOP_LOSS:
                    trader.flatten_all(step=ORDER_MAX, reason="PnLGuard")
                    time.sleep(LOOP_SLEEP)
                    continue

            # 日風控：只控制「新增部位」，不妨礙減倉
            allow_new = risk.allow_new_entry()

            # 策略訊號（簡版：EMA；可依你當前 ema_trend.py）
            if last is not None:
                target = strat.on_price(last, tick_size, MAX_POS)
            else:
                target = 0

            # 硬閘：最大口數
            if target > MAX_POS: target = MAX_POS
            if target < -MAX_POS: target = -MAX_POS

            # 若 User Hub 尚無持倉 or 0，策略可能是 0；這裡記錄觀測
            log.info("[P&L] UPnL=%s RPnL=%s Net=%+0.2f | net=%s avg=%s last=%s | state=NORMAL",
                     "NA" if (avg is None or last is None or net==0) else f"{upnl_usd:+.2f}",
                     "NA", 0.0, str(net), (f"{avg:.2f}" if avg is not None else "NA"),
                     (f"{last:.2f}" if last is not None else "NA"))

            # 交易：只用 User Hub 的 net 來靠近 target；不允許超過 MAX_POS
            if target != net:
                trader.maybe_trade_to(target=target, net=net, last=last, allow_new=allow_new)

            # OCO：永遠對齊「User Hub 的 net/avg」
            oco.sync(net_hint=net, avg_hint=avg, last=last, bid=bid, ask=ask)

            time.sleep(LOOP_SLEEP)

    finally:
        # 優雅退出：視設定決定是否全平
        if EXIT_FLATTEN_ALL:
            try:
                trader.flatten_all(step=ORDER_MAX, reason="EXIT")
                brk.order_cancel_all(ACCOUNT_ID, CONTRACT_ID)
            except Exception as e:
                log.warning("[EXIT] flatten/cancel failed: %s", e)
        log.info("[EXIT] bye")
