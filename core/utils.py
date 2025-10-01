from decimal import Decimal, ROUND_HALF_UP, getcontext
from datetime import datetime, timezone

getcontext().prec = 16  # 抑制浮點誤差

def d(x):
    if isinstance(x, Decimal):
        return x
    return Decimal(str(x))

def quantize_tick(px, tick_size):
    """四捨五入到最近 tick；返回 Decimal。"""
    ts = d(tick_size)
    return (d(px) / ts).to_integral_value(rounding=ROUND_HALF_UP) * ts

def align_price(px, tick_size):
    """回傳 float，已對齊到最近 tick。"""
    return float(quantize_tick(px, tick_size))

def n_ticks(a, b, tick_size):
    """返回 a 到 b 相差多少 ticks（可負）。"""
    ts = d(tick_size)
    return int((d(b) - d(a)) / ts)

def add_ticks(px, ticks, tick_size):
    """在 px 基礎上加 ticks*tick_size，返回 float（已對齊）。"""
    ts = d(tick_size)
    out = d(px) + d(ticks) * ts
    return float(quantize_tick(out, tick_size))

def clamp(v, lo, hi):
    return max(lo, min(hi, v))

def side_is_buy(side):
    return str(side).lower() in ("buy", "bid", "0", "long")

def side_is_sell(side):
    return str(side).lower() in ("sell", "ask", "1", "short")

def iso_z(dt: datetime | None = None) -> str:
    """輸出嚴格 UTC Z 的 ISO 字串（秒精度，無毫秒）。"""
    if dt is None:
        dt = datetime.now(timezone.utc)
    else:
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        else:
            dt = dt.astimezone(timezone.utc)
    return dt.replace(microsecond=0).isoformat().replace("+00:00", "") + "Z"
