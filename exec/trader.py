import time
import logging
import threading

log = logging.getLogger("exec.trader")

def clamp(x, lo, hi):
    return max(lo, min(hi, x))

class Trader:
    """
    單一路徑（序列化）下單執行器：
    - 送單前 REST 刷新持倉
    - 有效曝險 = |net| + working_increasing_side
    - 同向加倉僅允許在 capacity 內，且 size<=ORDER_MAX_SIZE
    - 送單、削倉、全平都經由同一把互斥鎖（避免跨呼叫並發）
    """

    def __init__(self, broker, account_id, contract_id, tick_size,
                 max_pos=10, cooldown_ms=3000, order_max_size=1, ws_user=None):
        self.brk = broker
        self.acct = str(account_id)
        self.cid = contract_id
        self.ts = float(tick_size)
        self.max_pos = int(max_pos)
        self.cooldown_ms = int(cooldown_ms)
        self.order_max_size = int(max(1, order_max_size))
        self.ws_user = ws_user

        self._last_trade_ms = 0
        self._mux = threading.Lock()

    @property
    def last_trade_ms(self): return self._last_trade_ms

    # -------- REST helpers --------
    def _rest_fresh_position(self):
        try:
            for p in self.brk.position_search_open(self.acct):
                if str(p.get("contractId")) == str(self.cid):
                    net = int(p.get("size") or p.get("netQuantity") or 0)
                    ap = p.get("averagePrice") or p.get("avgPrice")
                    avg = float(ap) if ap is not None else None
                    return net, avg
        except Exception:
            pass
        return 0, None

    def _working_increasing_side(self, side_sign):
        """
        side_sign: +1 代表 buy 會增加曝險、-1 代表 sell 會增加曝險。
        回傳會增加曝險那一側的未成交總口數。
        """
        inc = 0
        try:
            for od in self.brk.order_search_open(self.acct):
                if str(od.get("contractId")) != str(self.cid): continue
                typ = int(od.get("type"))
                sd  = int(od.get("side"))   # 0=buy 1=sell
                sz  = int(od.get("size") or 0)
                if typ not in (1,2,4): continue  # limit / market / stop
                if side_sign > 0 and sd == 0: inc += sz  # buy 增曝
                if side_sign < 0 and sd == 1: inc += sz  # sell 增曝
        except Exception:
            pass
        return inc

    def _place_market(self, side, size, tag):
        payload = dict(
            account_id=self.acct, contract_id=self.cid,
            type=2, side=(0 if side=="buy" else 1),
            size=int(size), customTag=tag
        )
        return self.brk.order_place(**payload)

    def clip_target(self, target):
        return clamp(int(target), -self.max_pos, +self.max_pos)

    # -------- public --------
    def flatten_to_zero(self, curr_net):
        with self._mux:
            net, _ = self._rest_fresh_position()
            if net == 0: return None
            side = "sell" if net > 0 else "buy"
            size = min(abs(net), self.order_max_size)
            resp = self._place_market(side, size, f"FLAT-{int(time.time()*1000)}")
            if resp and resp.get("success"):
                self._last_trade_ms = int(time.time()*1000)
                log.info("[TRADER] flatten executed | side=%s size=%s id=%s", side, size, resp.get("orderId"))
            else:
                log.warning("[TRADER] flatten rejected | %s", resp)
            return resp

    def enforce_max_position(self, curr_net):
        with self._mux:
            net, _ = self._rest_fresh_position()
            if abs(net) <= self.max_pos: return False
            target_edge = self.max_pos if net > 0 else -self.max_pos
            delta = target_edge - net
            if delta == 0: return False
            side = "buy" if delta > 0 else "sell"
            size = min(abs(delta), self.order_max_size)
            resp = self._place_market(side, size, f"EDGE-{int(time.time()*1000)}")
            if resp and resp.get("success"):
                self._last_trade_ms = int(time.time()*1000)
                log.info("[TRADER] edge-cut executed | side=%s size=%s target_edge=%s id=%s",
                         side, size, target_edge, resp.get("orderId"))
                return True
            log.warning("[TRADER] edge-cut rejected | %s", resp)
            return False

    def maybe_trade_to(self, target_net, curr_net, last_price):
        now = int(time.time()*1000)
        if now - self._last_trade_ms < self.cooldown_ms:
            return None

        with self._mux:
            net, _ = self._rest_fresh_position()
            target = self.clip_target(target_net)
            delta = int(target) - int(net)
            if delta == 0: return None

            # 同向加倉才需要容量限制；反向縮倉不受限
            same_dir_add = (net >= 0 and delta > 0) or (net <= 0 and delta < 0)
            if same_dir_add:
                # 將要送單的方向（buy=+1、sell=-1）
                side_sign = +1 if delta > 0 else -1
                working_inc = self._working_increasing_side(side_sign)
                effective = abs(net) + working_inc
                capacity = self.max_pos - effective
                log.info("[GATE] net=%d working_inc=%d effective=%d capacity=%d delta=%d target=%d",
                         net, working_inc, effective, capacity, delta, target)
                if capacity <= 0:
                    log.info("[TRADER] deny add (no capacity)")
                    return None
                want = min(abs(delta), self.order_max_size, capacity)
            else:
                want = min(abs(delta), self.order_max_size)

            side = "buy" if delta > 0 else "sell"
            resp = self._place_market(side, want, f"MRK-{now}")
            if resp and resp.get("success"):
                self._last_trade_ms = now
                log.info("[TRADER] market executed | side=%s size=%s target=%s id=%s",
                         side, want, target, resp.get("orderId"))
                # 送單後保險：若仍超標就削回（最多 5 次）
                for _ in range(5):
                    n2, _ = self._rest_fresh_position()
                    if abs(n2) <= self.max_pos: break
                    log.warning("[TRADER] post-trade net>%s; cutting back...", self.max_pos)
                    if not self.enforce_max_position(n2): break
            else:
                log.warning("[TRADER] market order rejected | %s", resp)
            return resp
