# run_live.py  (FULL OVERRIDE)
import os, time, logging, importlib, signal, threading
from dotenv import load_dotenv
load_dotenv()

logging.basicConfig(level=logging.INFO, format="%(asctime)s | %(levelname)s | %(name)s | %(message)s")
log = logging.getLogger("engine.runner")

def _import_attr(paths):
    for mod, attr in paths:
        try:
            m = importlib.import_module(mod); return getattr(m, attr)
        except Exception:
            pass
    raise ImportError(str(paths))

TokenProvider = _import_attr([("infra.auth","TokenProvider"), ("auth","TokenProvider")])
Broker        = _import_attr([("infra.broker_topstepx","Broker"), ("broker_topstepx","Broker")])
MarketWS      = _import_attr([("infra.ws_market","MarketWS"), ("ws_market","MarketWS")])
UserWS        = _import_attr([("infra.ws_user","UserWS"), ("ws_user","UserWS")])
EmaTrend      = _import_attr([("engine.strategy.ema_trend","EmaTrendStrategy"), ("ema_trend","EmaTrendStrategy")])
Trader        = _import_attr([("exec.trader","Trader"), ("trader","Trader")])
NetOCOManager = _import_attr([("exec.oco_guard","NetOCOManager"), ("oco_guard","NetOCOManager")])
RiskGuard     = _import_attr([("engine.risk","RiskGuard"), ("risk","RiskGuard")])

def _env_int(k, d):
    try: return int(os.getenv(k, str(d)))
    except: return d
def _env_float(k, d):
    try: return float(os.getenv(k, str(d)))
    except: return d

class State:
    NORMAL="NORMAL"; OVERLIMIT="OVERLIMIT"; PANIC="PANIC"; SHUTTING_DOWN="SHUTTING_DOWN"

def main():
    log.info("=== Live: Health+Fallback | MAX_POS Guardian | PnLGuard (2-stage) | Net-OCO | Graceful SIGINT ===")

    # ===== ENV / Bootstrap =====
    BASE_URL = os.getenv("BASE_URL", "https://api.topstepx.com")
    RTC_MARKET_URL = os.getenv("RTC_MARKET_URL", "https://rtc.topstepx.com/hubs/market")
    RTC_USER_URL   = os.getenv("RTC_USER_URL",   "https://rtc.topstepx.com/hubs/user")
    USERNAME = os.getenv("TOPSTEPX_USERNAME", ""); API_KEY = os.getenv("TOPSTEPX_API_KEY","")
    ACCOUNT_ID  = os.getenv("ACCOUNT_ID",""); CONTRACT_ID = os.getenv("CONTRACT_ID","CON.F.US.MNQ.Z25")
    if not (USERNAME and API_KEY): raise SystemExit("請在 .env 設 TOPSTEPX_USERNAME / TOPSTEPX_API_KEY")

    net_pos_means = os.getenv("NET_POS_MEANS", "short").strip().lower()
    sign_for_pnl = 1 if net_pos_means == "long" else -1

    tp = TokenProvider(BASE_URL, USERNAME, API_KEY); tp.start()
    brk = Broker(BASE_URL, tp)

    contract = brk.contract_search_by_id(CONTRACT_ID)
    tick_size  = float(contract.get("tickSize") or 0.25)
    tick_value = float(os.getenv("TICK_VALUE", contract.get("tickValue") or 0.5))
    log.info("[CONTRACT] id=%s tick_size=%.8f tick_value=%.4f", CONTRACT_ID, tick_size, tick_value)

    mkt = MarketWS(RTC_MARKET_URL, tp, CONTRACT_ID); mkt.start()
    usr = UserWS(RTC_USER_URL, tp, ACCOUNT_ID); usr.start()

    # ===== env knobs =====
    max_pos        = _env_int("MAX_POS", 10)
    cooldown_ms    = _env_int("COOLDOWN_MS", 3000)
    order_max_size = _env_int("ORDER_MAX_SIZE", 1)

    use_tp         = _env_int("USE_TP", 0)
    tp_ticks       = _env_int("TP_TICKS", 120)
    sl_ticks       = _env_int("SL_TICKS", 40)
    oco_min_ticks  = _env_int("OCO_MIN_TICKS", 6)
    trail_enable   = _env_int("TRAIL_ENABLE", 1)
    trail_step     = _env_int("TRAIL_STEP_TICKS", 6)
    oco_rebuild    = _env_int("OCO_REBUILD_SEC", 30)
    book_pad       = _env_int("BOOK_PAD_TICKS", 2)
    cancel_wait_ms = _env_int("OCO_CANCEL_WAIT_MS", 1500)
    cancel_poll_ms = _env_int("OCO_CANCEL_POLL_MS", 120)

    # PnL Guard（兩段）
    pnl_tp1 = _env_float("TP1_USD", 100.0)   # 達到則砍半
    pnl_tp2 = _env_float("TP2_USD", 200.0)   # 達到則全平
    pnl_sl1 = _env_float("SL1_USD", 50.0)    # 達到則砍半（虧損）
    pnl_sl2 = _env_float("SL2_USD", 100.0)   # 達到則全平（虧損）
    pnl_cooldown_ms = _env_int("PNL_COOLDOWN_MS", 5000)

    # 日損限制
    daily_limit_usd = float(os.getenv("MAX_DAILY_LOSS_USD", "-4500"))

    # 節流
    px_log_every = _env_int("PX_LOG_EVERY_SEC", 2)
    loop_sleep   = _env_float("LOOP_SLEEP_SEC", 2.0)

    # Panic/Watchdog
    panic_max_api_errors = _env_int("PANIC_MAX_API_ERRORS", 5)
    panic_timeout_sec    = _env_int("PANIC_TIMEOUT_SEC", 20)
    panic_cooldown_sec   = _env_int("PANIC_COOLDOWN_SEC", 15)

    # Watchdog 視窗（放寬健康判定）
    wd_main = _env_int("WD_MAIN_SEC", 3)
    wd_px   = _env_int("WD_PX_SEC", 3)  # 僅憑 last/bid/ask 任一更新視為健康
    wd_px_rest_fallback_ms = _env_int("WD_PX_REST_FALLBACK_MS", 1500)  # WS 失效期間，用 REST partial 快照回補

    exit_flatten_all = bool(int(os.getenv("EXIT_FLATTEN_ALL", "1")))

    # 風控：統一使用 RiskGuard（禁止加碼/新倉，但允許縮倉/全平）
    risk = RiskGuard(brk, ACCOUNT_ID, daily_limit_usd, refresh_sec=5)

    strat = EmaTrend(tick_size=tick_size,
                     fast=_env_int("EMA_FAST", 12), slow=_env_int("EMA_SLOW", 48),
                     min_diff_ticks=_env_int("EMA_MIN_DIFF_TICKS", 6),
                     gain_ticks=_env_int("EMA_GAIN_TICKS", 24),
                     step=_env_int("EMA_STEP", 1), max_pos=max_pos)

    trader = Trader(broker=brk, account_id=ACCOUNT_ID, contract_id=CONTRACT_ID, tick_size=tick_size,
                    max_pos=max_pos, cooldown_ms=cooldown_ms, order_max_size=order_max_size, ws_user=usr)

    oco = NetOCOManager(broker=brk, account_id=ACCOUNT_ID, contract_id=CONTRACT_ID, tick_size=tick_size,
                        use_tp=use_tp, tp_ticks=tp_ticks, sl_ticks=sl_ticks, min_ticks=oco_min_ticks,
                        trail_enable=trail_enable, trail_step_ticks=trail_step, rebuild_sec=oco_rebuild,
                        book_pad_ticks=book_pad, retry_on_reject=True,
                        cancel_wait_ms=cancel_wait_ms, cancel_poll_ms=cancel_poll_ms,
                        net_pos_means=net_pos_means)

    # ===== State & Watchdog vars =====
    state = State.NORMAL
    last_main = time.time()
    last_px_any = time.time()      # 任一 last/bid/ask 更新時間
    last_px_log_t = 0.0
    last_pnl_fire_ms = 0
    api_errs = 0
    shutting_down = {"flag": False}

    # ===== helpers =====
    def _rest_net_avg():
        n, a = 0, None
        try:
            for p in brk.position_search_open(ACCOUNT_ID):
                if str(p.get("contractId")) == str(CONTRACT_ID):
                    n = int(p.get("size") or p.get("netQuantity") or 0)
                    ap = p.get("averagePrice") or p.get("avgPrice")
                    a = float(ap) if ap is not None else None
                    break
        except Exception:
            pass
        return n, a

    def _upnl(net, avg, last):
        if net == 0 or avg is None or last is None: return None
        ticks = (last - avg) / tick_size
        return ticks * tick_value * (sign_for_pnl * net)

    def _flatten_half_then_check():
        # 砍半：以 ORDER_MAX_SIZE 為步階削減
        tries = 0
        while tries < 20:
            n2, _ = _rest_net_avg()
            if n2 == 0: return True
            target_after = int(n2/2)
            if target_after == 0 and abs(n2)>1:
                target_after = 1 if n2>0 else -1
            delta = abs(n2 - target_after)
            if delta <= 0: return True
            to_cut = min(delta, order_max_size)
            side = "sell" if n2>0 else "buy"  # 正數（依 NET_POS_MEANS）代表方向，但 reduce 就朝反向
            trader._place_market(side=("sell" if n2>0 else "buy"), size=to_cut, tag=f"HALF-{int(time.time()*1000)}")
            time.sleep(0.25); tries += 1
        return False

    def _flatten_all_loop():
        tries = 0
        while tries < 20:
            n2, _ = _rest_net_avg()
            if n2 == 0: return True
            trader.flatten_to_zero(n2)
            time.sleep(0.25); tries += 1
        return False

    # ===== PANIC =====
    def panic(reason: str):
        nonlocal state, api_errs
        log.error("[PANIC] reason=%s -> cancel_all + flatten_all + cooldown", reason)
        state = State.PANIC
        try:
            oco.set_build_enabled(False)
            try:
                for od in brk.order_search_open(ACCOUNT_ID):
                    if str(od.get("contractId")) != str(CONTRACT_ID): continue
                    oid = od.get("orderId")
                    if oid: brk.order_cancel(ACCOUNT_ID, oid)
            except Exception as e:
                log.warning("[PANIC] cancel_all failed: %s", e)

            _flatten_all_loop()
            net,_ = _rest_net_avg()
            log.error("[PANIC] result: net=%d", net)
        finally:
            time.sleep(max(1, panic_cooldown_sec))
            api_errs = 0
            state = State.NORMAL
            oco.set_build_enabled(True)
            log.info("[PANIC] recovered -> NORMAL")

    # ===== SIGINT（Ctrl+C）=====
    def _sigint_handler(signum, frame):
        nonlocal state
        log.warning("[SIGINT] received -> graceful shutdown")
        state = State.SHUTTING_DOWN
        shutting_down["flag"] = True
        try:
            # 停止建 OCO → 撤單
            oco.set_build_enabled(False)
            for od in brk.order_search_open(ACCOUNT_ID):
                if str(od.get("contractId")) != str(CONTRACT_ID): continue
                oid = od.get("orderId")
                if oid: brk.order_cancel(ACCOUNT_ID, oid)
        except Exception as e:
            log.warning("[SIGINT] cancel_all failed: %s", e)
        if exit_flatten_all:
            try:
                _flatten_all_loop()
            except Exception as e:
                log.warning("[SIGINT] flatten failed: %s", e)
        # 關閉 WS
        try:
            usr.stop()
        except Exception: pass
        try:
            mkt.stop()
        except Exception: pass
        log.warning("[SIGINT] bye")
        raise SystemExit(0)

    signal.signal(signal.SIGINT, _sigint_handler)

    # ===== 主迴圈 =====
    last_rest_snap_ms = 0
    while True:
        if shutting_down["flag"]:
            time.sleep(0.2); continue

        # 市場快照（WS）
        q = getattr(mkt, "last_quote", None) or {}
        lp  = q.get("lastPrice") or q.get("last")
        bid = q.get("bestBid")  or q.get("bid")
        ask = q.get("bestAsk")  or q.get("ask")

        # 健康判定：任一 last/bid/ask 更新即可
        now = time.time()
        if lp is not None:
            lp = float(lp)
        if any(v is not None for v in (lp, bid, ask)):
            last_px_any = now

        # 日誌節流
        if lp is not None:
            px_now = time.time()
            if px_now - last_px_log_t >= px_log_every:
                logging.getLogger("infra.ws_market").info("[PX] last=%.2f bid=%s ask=%s", lp, bid, ask)
                last_px_log_t = px_now

        # Watchdog：先用 REST partial 回補，再決定是否 PANIC
        tnow = time.time()
        if (tnow - last_main) > wd_main:
            log.error("[PANIC-CANDIDATE] watchdog_main")
            panic("watchdog_main")

        if (tnow - last_px_any) > wd_px:
            # WS 價格逾時 → 用 REST 取 1s partial bar 當 snap
            if int(time.time()*1000) - last_rest_snap_ms >= wd_px_rest_fallback_ms:
                try:
                    bars = brk.history_retrieve_bars(CONTRACT_ID, unit=1, unitNumber=1, limit=1,
                                                     includePartialBar=True, live=True)
                    if bars and isinstance(bars, list):
                        c = bars[-1].get("c")
                        if c is not None:
                            lp = float(c)
                            last_px_any = time.time()
                            log.warning("[FALLBACK] REST partial snap used | last=%.2f", lp)
                    last_rest_snap_ms = int(time.time()*1000)
                except Exception as e:
                    log.warning("[FALLBACK] REST partial failed: %s", e)

            if (time.time() - last_px_any) > max(wd_px*2, 6):
                panic("watchdog_px")

        # 取得持倉（先 WS，再 REST 回補）
        net, avg = (0, None)
        try:
            net, avg = usr.get_pos(CONTRACT_ID)
        except Exception:
            pass
        if (net == 0 and avg is None):
            net, avg = _rest_net_avg()

        # 超標 → 退回邊界（MAX_POS 硬限制）
        if state == State.NORMAL and abs(net) > max_pos:
            log.warning("[OVERLIMIT] net=%d > %d → cutting back...", net, max_pos)
            trader.enforce_max_position(net)

        # 風控：禁止增加曝險（但允許縮倉/全平）
        allow_new = risk.can_increase_risk()

        # PnLGuard（兩段）— 不受 allow_new 限制
        if state == State.NORMAL and lp is not None and avg is not None:
            upnl = _upnl(net, avg, lp)
            now_ms = int(time.time()*1000)
            if upnl is not None and (now_ms - last_pnl_fire_ms) >= pnl_cooldown_ms:
                fired = False
                # 正向獲利
                if upnl >= pnl_tp2 and abs(net)>0:
                    log.info("[TP2] UPnL=%.2f ≥ %.2f → FLAT", upnl, pnl_tp2)
                    _flatten_all_loop(); fired = True
                elif upnl >= pnl_tp1 and abs(net)>1:
                    log.info("[TP1] UPnL=%.2f ≥ %.2f → HALF", upnl, pnl_tp1)
                    _flatten_half_then_check(); fired = True

                # 反向虧損
                elif upnl <= -abs(pnl_sl2) and abs(net)>0:
                    log.info("[SL2] UPnL=%.2f ≤ -%.2f → FLAT", upnl, abs(pnl_sl2))
                    _flatten_all_loop(); fired = True
                elif upnl <= -abs(pnl_sl1) and abs(net)>1:
                    log.info("[SL1] UPnL=%.2f ≤ -%.2f → HALF", upnl, abs(pnl_sl1))
                    _flatten_half_then_check(); fired = True

                if fired:
                    last_pnl_fire_ms = now_ms
                    try: oco.sync(0, None, lp, bid, ask)  # 扁平/砍半後即時對齊 OCO
                    except Exception: pass

        # 策略 → 下單（只在 NORMAL 且允許增加曝險）
        if state == State.NORMAL and lp is not None and allow_new:
            target = strat.on_price(lp)  # 回傳的是目標淨口數（int）
            trader.maybe_trade_to(target, net, lp)

        # OCO 同步
        try:
            oco.set_build_enabled(state == State.NORMAL)
            if lp is not None:
                oco.sync(net, avg, lp, bid, ask)
        except Exception as e:
            api_errs += 1
            log.warning("[OCO] sync error: %s (api_errs=%d)", e, api_errs)
            if api_errs >= panic_max_api_errors:
                panic("too_many_api_errors")

        # P&L 心跳摘要
        if lp is not None:
            try:
                up = _upnl(net, avg, lp)
                rp = 0.0
                for t in brk.trade_search_today(ACCOUNT_ID):
                    rp += float(t.get("profitAndLoss") or 0.0) - float(t.get("fees") or 0.0)
                logging.getLogger("engine.runner").info("[P&L] UPnL=%s RPnL=%+.2f Net=%+.2f | net=%d avg=%s last=%.2f | state=%s",
                    ("NA" if up is None else f"{up:+.2f}"), rp, (0 if up is None else up+rp),
                    int(net), (f"{avg:.2f}" if avg is not None else "NA"), lp, state)
            except Exception:
                pass

        last_main = time.time()
        time.sleep(max(0.2, loop_sleep))

if __name__ == "__main__":
    main()
