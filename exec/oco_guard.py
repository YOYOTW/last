# oco_guard.py  (FULL OVERRIDE v3: selectable side source + robust fallback)
import time, logging, threading, os
log = logging.getLogger("exec.oco")

LIMIT, MARKET, STOP = 1, 2, 4
BID, ASK = 0, 1  # BUY / SELL

def _ms(): return int(time.time()*1000)
def _round(px, ts): return round(round(px/ts)*ts, 8)
def _as_float(x):
    try: return float(x)
    except: return None

class NetOCOManager:
    """
    Net OCO 同步器（僅一組；口數=|net|；USE_TP=0 時只掛 SL）
    方向來源可切換（.env: OCO_SIDE_SOURCE）：
      - position : 從 Position 多空欄位掃描判讀
      - lastTrade: 用今日「最新一筆成交」判讀
      - arbiter  : LONG/SHORT 兩組候選 → 距離/盤口守則 → 代價最小者
      - netpos   : 直接用 net 正負號（.env: OCO_NETPOS_MEANS=long|short）
    LONG  → SELL LIMIT (>ref), SELL STOP (<ref)
    SHORT → BUY  LIMIT (<ref), BUY  STOP (>ref)
    先撤→等撤乾→補缺口；拒單 1tick 內縮重試；Overlimit/Panic 期間只撤不建
    """

    def __init__(self, broker, account_id, contract_id, tick_size,
                 *, use_tp=False, tp_ticks=120, sl_ticks=40, min_ticks=6,
                 trail_enable=True, trail_step_ticks=6,
                 rebuild_sec=30, book_pad_ticks=2, retry_on_reject=True,
                 cancel_wait_ms=1500, cancel_poll_ms=120,
                 net_pos_means=None,  # 兼容舊參數（忽略）
                 ):
        self.brk = broker
        self.acct = str(account_id)
        self.cid  = contract_id
        self.ts = float(tick_size)

        self.use_tp = bool(int(use_tp))
        self.tp_ticks = int(tp_ticks)
        self.sl_ticks = int(sl_ticks)
        self.min_ticks = int(min_ticks)
        self.trail_enable = bool(int(trail_enable))
        self.trail_step_ticks = int(trail_step_ticks)
        self.rebuild_sec = int(rebuild_sec)
        self.book_pad = int(book_pad_ticks)
        self.retry_on_reject = bool(retry_on_reject)
        self.cancel_wait_ms = int(cancel_wait_ms)
        self.cancel_poll_ms = int(cancel_poll_ms)

        self.best_bid = None
        self.best_ask = None

        self._last_sl_price  = None
        self._lock = threading.Lock()
        self._forbid_build = False
        self._last_side_tag = None  # "LONG"/"SHORT"

        # 新：來源與 netpos 語意
        self.side_source = (os.getenv("OCO_SIDE_SOURCE", "position") or "position").strip().lower()
        self.netpos_means = (os.getenv("OCO_NETPOS_MEANS", "short") or "short").strip().lower()  # short: 正數=空

    # ----- External switches -----
    def set_build_enabled(self, enabled: bool):
        self._forbid_build = (not enabled)

    def set_book(self, bid, ask):
        self.best_bid = _as_float(bid)
        self.best_ask = _as_float(ask)

    # ----- REST helpers -----
    def _scan_position_side_fields(self, p: dict):
        if not isinstance(p, dict): return None
        # text-like
        for key in ("type","positionType","positionSide","side","direction","posType"):
            v = p.get(key)
            if v is None: continue
            s = str(v).strip().upper()
            if "LONG" in s:  return "LONG"
            if "SHORT" in s: return "SHORT"
            if s in ("BUY","BID"):   return "LONG"
            if s in ("SELL","ASK"):  return "SHORT"
        # boolean-like
        for key in ("isShort","short","shortFlag","is_long","isLong"):
            v = p.get(key);  vs = None if v is None else str(v).strip().lower()
            if vs in ("1","true","yes"):  return "SHORT" if "short" in key.lower() else "LONG"
            if vs in ("0","false","no"):  return "LONG"  if "short" in key.lower() else "SHORT"
        # numeric
        for key in ("sideId","directionId","posSideId"):
            try:
                iv = int(p.get(key))
                if iv == 0: return "LONG"   # 常見：0=BUY/LONG, 1=SELL/SHORT
                if iv == 1: return "SHORT"
            except: pass
        return None

    def _get_rest_net_avg_and_side_from_position(self):
        try:
            for p in self.brk.position_search_open(self.acct):
                if str(p.get("contractId")) != str(self.cid): continue
                net = int(p.get("size") or p.get("netQuantity") or 0)
                ap  = p.get("averagePrice") or p.get("avgPrice")
                avg = _as_float(ap)
                side = self._scan_position_side_fields(p)
                return net, avg, side, p
        except Exception as e:
            log.warning("[OCO] REST position failed | %s", e)
        return 0, None, None, None

    def _last_trade_side_today(self):
        try:
            last_rec = None
            for t in self.brk.trade_search_today(self.acct):
                if str(t.get("contractId")) != str(self.cid): continue
                last_rec = t
            if last_rec is None: return None, None
            sd = int(last_rec.get("side") or 0)
            side = "LONG" if sd == 0 else "SHORT"
            return side, last_rec
        except Exception as e:
            log.warning("[OCO] last trade detect failed | %s", e)
        return None, None

    # ----- Price models & guards -----
    def _prices_from_avg(self, side_tag:str, avg:float):
        if avg is None: return None, None
        avg = float(avg)
        if side_tag == "LONG":
            tp = avg + self.tp_ticks*self.ts
            sl = avg - self.sl_ticks*self.ts
        else:
            tp = avg - self.tp_ticks*self.ts
            sl = avg + self.sl_ticks*self.ts
        return _round(tp, self.ts), _round(sl, self.ts)

    def _distance_guard(self, side_tag:str, last, tp, sl):
        if last is None: return tp, sl
        d = self.min_ticks*self.ts; last = float(last)
        if side_tag == "LONG":
            if tp is not None: tp = max(tp, _round(last + d, self.ts))
            if sl is not None: sl = min(sl, _round(last - d, self.ts))
        else:
            if tp is not None: tp = min(tp, _round(last - d, self.ts))
            if sl is not None: sl = max(sl, _round(last + d, self.ts))
        return tp, sl

    def _book_guard(self, side:int, typ:int, px:float):
        if px is None: return None
        pad = self.book_pad*self.ts
        bid, ask = self.best_bid, self.best_ask
        if bid is None and ask is None: return _round(px, self.ts)
        if typ == STOP:
            if side == ASK:  # SELL STOP ≤ ask - pad
                ref = ask if ask is not None else px
                px = min(px, ref - pad)
            else:            # BUY  STOP ≥ bid + pad
                ref = bid if bid is not None else px
                px = max(px, ref + pad)
        elif typ == LIMIT:
            if side == ASK:  # SELL LIMIT ≥ ask + pad
                ref = ask if ask is not None else px
                px = max(px, ref + pad)
            else:            # BUY  LIMIT ≤ bid - pad
                ref = bid if bid is not None else px
                px = min(px, ref - pad)
        return _round(px, self.ts)

    # ----- Open orders -----
    def _list_my(self):
        opens, tp, sl = [], 0, 0
        try:
            for od in self.brk.order_search_open(self.acct):
                if str(od.get("contractId")) != str(self.cid): continue
                tag = (od.get("customTag") or "")
                if ("OCO" not in tag and not tag.endswith("-TP") and not tag.endswith("-SL")
                    and not tag.endswith("-TPr") and not tag.endswith("-SLr")):
                    continue
                oid  = od.get("orderId")
                size = int(od.get("size") or 0)
                typ  = int(od.get("type"))
                side = int(od.get("side"))
                opens.append({"orderId": oid, "size": size, "type": typ, "side": side, "tag": tag})
                if   typ == STOP:  sl += size
                elif typ == LIMIT: tp += size
        except Exception as e:
            log.warning("[OCO] list open failed | %s", e)
        return opens, tp, sl

    def _cancel_all(self):
        opens, _, _ = self._list_my()
        for od in opens:
            oid = od.get("orderId")
            if not oid:  # 避免 400
                continue
            try:
                self.brk.order_cancel(self.acct, oid); time.sleep(0.02)
            except Exception as e:
                log.warning("[OCO] cancel %s failed | %s", oid, e)

    def _await_drained(self, timeout_ms:int) -> bool:
        t0 = _ms()
        while _ms() - t0 < timeout_ms:
            opens, _, _ = self._list_my()
            if not opens: return True
            time.sleep(self.cancel_poll_ms/1000.0)
        return False

    # ----- Place helpers -----
    def _place_limit(self, side:int, size:int, price:float, tag:str):
        return self.brk.order_place(
            account_id=self.acct, contract_id=self.cid, type=LIMIT,
            side=side, size=int(size), limitPrice=float(price), customTag=tag
        )
    def _place_stop(self, side:int, size:int, price:float, tag:str):
        return self.brk.order_place(
            account_id=self.acct, contract_id=self.cid, type=STOP,
            side=side, size=int(size), stopPrice=float(price), customTag=tag
        )

    # ----- Side decision -----
    def _side_from_net(self, net:int):
        # netpos 模式：short=正數為空，long=正數為多
        if self.netpos_means == "long":
            return "LONG" if net > 0 else "SHORT"
        else:
            return "SHORT" if net > 0 else "LONG"

    def _arbiter_pick(self, avg, last):
        cand = ("LONG","SHORT")
        best, best_cost = None, None
        for c in cand:
            tp, sl = self._prices_from_avg(c, avg)
            tp2, sl2 = self._distance_guard(c, last, tp, sl)
            cost = 0.0
            if tp is not None and tp2 is not None: cost += abs(tp2-tp)/self.ts
            if sl is not None and sl2 is not None: cost += abs(sl2-sl)/self.ts
            stp, ssl = ((ASK,ASK) if c=="LONG" else (BID,BID))
            tp3 = self._book_guard(stp, LIMIT, tp2) if self.use_tp else tp2
            sl3 = self._book_guard(ssl, STOP,  sl2)
            if tp2 is not None and tp3 is not None: cost += abs(tp3-tp2)/self.ts
            if sl2 is not None and sl3 is not None: cost += abs(sl3-sl2)/self.ts
            if best is None or cost < best_cost: best, best_cost = c, cost
        return best

    # ================ PUBLIC =================
    def sync(self, net_hint, avg_hint, last, bid=None, ask=None):
        with self._lock:
            rest_net, rest_avg, pos_side, pos_raw = self._get_rest_net_avg_and_side_from_position()
            net = rest_net if rest_net is not None else int(net_hint or 0)
            avg = rest_avg if rest_avg is not None else avg_hint
            self.set_book(bid, ask)

            if net == 0:
                self._cancel_all()
                drained = self._await_drained(self.cancel_wait_ms)
                log.info("[OCO] clear all (net=0) | drained=%s", drained)
                self._last_sl_price = None
                return

            if self._forbid_build:
                self._cancel_all()
                self._await_drained(self.cancel_wait_ms)
                log.info("[OCO] forbid build (overlimit/panic) | net=%d -> cleared-only", net)
                return

            # 選擇來源
            if self.side_source == "netpos":
                side_tag = self._side_from_net(net)
                src_used = f"netpos({self.netpos_means})"
            elif self.side_source == "position":
                if pos_side in ("LONG","SHORT"):
                    side_tag, src_used = pos_side, "position"
                else:
                    # position 沒給明確資訊 → 次選 arbiter
                    side_tag, src_used = self._arbiter_pick(avg, last), "arbiter"
            elif self.side_source == "lasttrade":
                lt_side, _ = self._last_trade_side_today()
                if lt_side in ("LONG","SHORT"):
                    side_tag, src_used = lt_side, "lastTrade"
                else:
                    side_tag, src_used = self._arbiter_pick(avg, last), "arbiter"
            else:  # arbiter
                side_tag, src_used = self._arbiter_pick(avg, last), "arbiter"

            self._last_side_tag = side_tag
            log.info("[OCO] detect_side | source=%s interpreted=%s | net=%s avg=%s last=%s",
                     src_used, side_tag, str(net),
                     (f"{avg:.2f}" if avg is not None else "NA"),
                     (f"{last:.2f}" if last is not None else "NA"))

            # 產生價位 + 守則
            tp, sl = self._prices_from_avg(side_tag, avg)
            tp, sl = self._distance_guard(side_tag, last, tp, sl)

            # 方向對映
            side_tp, side_sl = ((ASK,ASK) if side_tag=="LONG" else (BID,BID))

            # 盤口保護
            tp = self._book_guard(side_tp, LIMIT, tp) if self.use_tp else None
            sl = self._book_guard(side_sl, STOP,  sl)

            desired = abs(int(net))

            # 先撤 → 等撤乾
            self._cancel_all()
            drained = self._await_drained(self.cancel_wait_ms)

            # 補缺口
            _, open_tp, open_sl = self._list_my()
            need_tp = max(0, desired - open_tp) if self.use_tp else 0
            need_sl = max(0, desired - open_sl)

            tag = f"OCO-{_ms()}"
            placed_sl = placed_tp = 0

            # SL
            if need_sl > 0 and sl is not None:
                r = self._place_stop(side_sl, need_sl, sl, f"{tag}-SL")
                ok = (r and r.get("success"))
                log.info("[OCO] SL place | need=%d px=%.2f ok=%s (drained=%s open_sl=%d) | net=%d interpreted=%s side=%s",
                         need_sl, sl, ok, drained, open_sl, net, side_tag, "BUY" if side_sl==BID else "SELL")
                if not ok and self.retry_on_reject:
                    sl2 = _round(sl - self.ts if side_sl==ASK else sl + self.ts, self.ts)
                    r2 = self._place_stop(side_sl, need_sl, sl2, f"{tag}-SLr")
                    log.info("[OCO] SL retry | px=%.2f ok=%s", sl2, (r2 and r2.get("success")))
                    ok = (r2 and r2.get("success"))
                placed_sl = need_sl if ok else 0

            # TP（可選）
            if self.use_tp and need_tp > 0 and tp is not None:
                r = self._place_limit(side_tp, need_tp, tp, f"{tag}-TP")
                ok = (r and r.get("success"))
                log.info("[OCO] TP place | need=%d px=%.2f ok=%s (drained=%s open_tp=%d) | net=%d interpreted=%s side=%s",
                         need_tp, tp, ok, drained, open_tp, net, side_tag, "BUY" if side_tp==BID else "SELL")
                if not ok and self.retry_on_reject:
                    tp2 = _round(tp + self.ts if side_tp==ASK else tp - self.ts, self.ts)
                    r2 = self._place_limit(side_tp, need_tp, tp2, f"{tag}-TPr")
                    log.info("[OCO] TP retry | px=%.2f ok=%s", tp2, (r2 and r2.get("success")))
                    ok = (r2 and r2.get("success"))
                placed_tp = need_tp if ok else 0

            # 尾聲
            self._last_sl_price = sl
            _, chk_tp, chk_sl = self._list_my()
            log.info("[OCO] reconcile | desired=%d tp=%s sl=%s | open_tp=%d open_sl=%d (placed_tp=%d placed_sl=%d) | interpreted=%s",
                     desired, ("%.2f"%tp if tp is not None else "NA"), ("%.2f"%sl if sl is not None else "NA"),
                     chk_tp, chk_sl, placed_tp, placed_sl, side_tag)
