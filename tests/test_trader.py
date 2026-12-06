"""
End-to-end tests of the trading flow with a fake MetaTrader5 module (no Wine / MT5 needed).
Run:  python -m pytest -q    (or: python tests/test_trader.py)
"""

import math
import os
import queue
import random
import sys
from types import SimpleNamespace as NS

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from bot import indicator as ind  # noqa: E402
from bot.broker import MT5Broker  # noqa: E402
from bot.config import Config, PairSpec, load_config, parse_pairs  # noqa: E402
from bot.sessions import SessionFilter  # noqa: E402
from bot.trader import Trader  # noqa: E402


class FakeNotifier:
    def __init__(self):
        self.msgs = []
        self.commands = queue.Queue()

    def send(self, text, group=False):
        self.msgs.append((text, group))

    def error(self, key, text, cooldown=600.0):
        self.msgs.append(("ERR " + text, False))

    def flush(self, timeout=0):
        pass


class FakeMT5:
    TIMEFRAME_M15 = 15
    TIMEFRAME_H1 = 60
    ORDER_TYPE_BUY = 0
    ORDER_TYPE_SELL = 1
    POSITION_TYPE_BUY = 0
    POSITION_TYPE_SELL = 1
    TRADE_ACTION_DEAL = 1
    TRADE_ACTION_SLTP = 6
    ORDER_TIME_GTC = 0
    ORDER_FILLING_FOK = 0
    ORDER_FILLING_IOC = 1
    ORDER_FILLING_RETURN = 2
    DEAL_ENTRY_IN = 0
    DEAL_ENTRY_OUT = 1
    DEAL_ENTRY_INOUT = 2
    DEAL_ENTRY_OUT_BY = 3
    DEAL_REASON_CLIENT = 0
    DEAL_REASON_EXPERT = 3
    DEAL_REASON_SL = 4
    DEAL_REASON_TP = 5
    SYMBOL_TRADE_MODE_FULL = 4

    def __init__(self, symbols):
        self.series = {}      # symbol -> dict(times, high, low, close) of CLOSED bars
        self.forming = {}     # symbol -> open time of the forming bar
        self.ticks = {}       # symbol -> (bid, ask)
        self._positions = []
        self._deals = {}
        self._ticket = 1000
        self.sent = []
        self.fail_next = []   # retcodes to return before succeeding
        self.symbols = symbols
        self.server_time = 1_700_000_000

    # bars
    def set_series(self, symbol, times, highs, lows, closes, forming_time):
        self.series[symbol] = dict(time=times, high=highs, low=lows, close=closes)
        self.forming[symbol] = forming_time

    def copy_rates_from_pos(self, symbol, tf, pos, count):
        s = self.series[symbol]
        if pos == 0:
            return {"time": [self.forming[symbol]]}
        n = len(s["time"])
        lo = max(0, n - count)
        return {k: v[lo:] for k, v in s.items()}

    # symbols
    def symbol_info(self, symbol):
        return NS(name=symbol, visible=True, point=0.00001, digits=5, volume_min=0.01, volume_max=100.0,
                  volume_step=0.01, filling_mode=3, trade_stops_level=10, trade_mode=4)

    def symbol_select(self, symbol, v):
        return True

    def symbol_info_tick(self, symbol):
        bid, ask = self.ticks[symbol]
        return NS(bid=bid, ask=ask, time=self.server_time)

    # account
    def terminal_info(self):
        return NS(connected=True, trade_allowed=True)

    def account_info(self):
        return NS(login=1, server="Headway-Demo", balance=10000.0, equity=10000.0, currency="USD",
                  trade_allowed=True, trade_expert=True)

    def initialize(self, **kw):
        return True

    def shutdown(self):
        pass

    def last_error(self):
        return (0, "ok")

    # trading
    def positions_get(self, symbol=None):
        res = [p for p in self._positions if symbol is None or p.symbol == symbol]
        return tuple(res)

    def history_deals_get(self, position=None):
        return self._deals.get(position, ())

    def order_send(self, req):
        self.sent.append(dict(req))
        if self.fail_next:
            rc = self.fail_next.pop(0)
            return NS(retcode=rc, comment="forced failure")
        if req["action"] == self.TRADE_ACTION_DEAL and "position" not in req:
            self._ticket += 1
            bid, ask = self.ticks[req["symbol"]]
            price = round(ask if req["type"] == self.ORDER_TYPE_BUY else bid, 5)
            pos = NS(ticket=self._ticket, symbol=req["symbol"], type=req["type"], volume=req["volume"],
                     price_open=price, sl=req.get("sl", 0.0), tp=req.get("tp", 0.0), magic=req["magic"],
                     comment=req["comment"], time=self.server_time)
            self._positions.append(pos)
            return NS(retcode=10009, comment="done", order=self._ticket, price=price)
        if req["action"] == self.TRADE_ACTION_DEAL:
            pos = [p for p in self._positions if p.ticket == req["position"]][0]
            self._positions.remove(pos)
            self._deals[pos.ticket] = (
                NS(ticket=1, entry=0, time=1, profit=0, commission=0, swap=0, price=pos.price_open, reason=3),
                NS(ticket=2, entry=1, time=2, profit=-1.5, commission=-0.1, swap=0, price=req["price"], reason=3))
            return NS(retcode=10009, comment="done", order=self._ticket + 50, price=req["price"])
        if req["action"] == self.TRADE_ACTION_SLTP:
            pos = [p for p in self._positions if p.ticket == req["position"]][0]
            new = NS(**{**pos.__dict__, "sl": req["sl"], "tp": req["tp"]})
            self._positions[self._positions.index(pos)] = new
            return NS(retcode=10009, comment="done")
        raise AssertionError(req)

    def server_closes(self, ticket, price, reason, profit):
        pos = [p for p in self._positions if p.ticket == ticket][0]
        self._positions.remove(pos)
        self._deals[ticket] = (
            NS(ticket=1, entry=0, time=1, profit=0, commission=0, swap=0, price=pos.price_open, reason=0),
            NS(ticket=2, entry=1, time=2, profit=profit, commission=0, swap=0, price=price, reason=reason))


def make_cfg(**over):
    base = dict(
        mt5_login=1, mt5_password="x", mt5_server="Headway-Demo", mt5_server_address="", mt5_server_port=443,
        mt5_path=__file__, terminal_start_wait=0, init_timeout_ms=1000, tg_token="t", tg_chat_id="1", tg_group_id="-100",
        pairs=[PairSpec("EURUSD", "M15", 0.01)], max_open_trades=5, max_trades_per_pair=1, magic=740011,
        deviation=30, history_bars=3000, poll_seconds=5, heartbeat_hours=0, log_level="INFO",
        preset_name="Default", risk_preset_name="Balanced", params=ind.IndicatorParams(min_tick=0.00001),
        break_even=True, trail_stop=False, session_filter=False, session_name="lny", session_custom_window="0900-1700",
        session_custom_tz="Exchange", skip_weekends=False, server_utc_offset_hours=None)
    base.update(over)
    return Config(**base)


def trending_series(n_before_flip=600, seed=3):
    """Random walk that ends right at a flip bar. Returns arrays and the index of the flip bar."""
    p = ind.IndicatorParams(min_tick=0.00001)
    rnd = random.Random(seed)
    c = 1.1
    highs, lows, closes = [], [], []
    for i in range(6000):
        o = c
        c = o + rnd.gauss(0, 0.0006)
        highs.append(max(o, c) + abs(rnd.gauss(0, 0.0003)))
        lows.append(min(o, c) - abs(rnd.gauss(0, 0.0003)))
        closes.append(c)
        if i > n_before_flip:
            st = ind.compute(highs, lows, closes, p)[-1]
            if (st.bull_flip or st.bear_flip) and st.warmed_up:
                allowed = not (st.market_regime == -1 or st.vol_regime == 1)
                if allowed:
                    return highs, lows, closes, st
    raise AssertionError("no allowed flip found")


def build(cfg=None, symbols=("EURUSD",)):
    cfg = cfg or make_cfg()
    mt5 = FakeMT5(symbols)
    tg = FakeNotifier()
    broker = MT5Broker(cfg, mt5)
    trader = Trader(cfg, broker, tg, sleep=lambda s: None)
    return cfg, mt5, tg, broker, trader


def feed(mt5, symbol, highs, lows, closes, forming_extra=900):
    times = [1_700_000_000 + 900 * i for i in range(len(closes))]
    mt5.set_series(symbol, times, highs, lows, closes, times[-1] + 900)
    mt5.ticks[symbol] = (closes[-1], closes[-1] + 0.00012)
    return times


def test_entry_then_break_even_then_tp_close_alerts():
    highs, lows, closes, flip = trending_series()
    cfg, mt5, tg, broker, trader = build()
    # start with history that ENDS ONE BAR BEFORE the flip: no trade on startup
    feed(mt5, "EURUSD", highs[:-1], lows[:-1], closes[:-1])
    trader.startup()
    trader.step()                     # baseline
    assert mt5._positions == []
    # now the flip bar closes -> a new bar forms
    times = feed(mt5, "EURUSD", highs, lows, closes)
    trader.step()
    assert len(mt5._positions) == 1, [m[0] for m in tg.msgs]
    pos = mt5._positions[0]
    plan = ind.plan_entry(cfg.params, flip, flip.bull_flip and 1 or -1)
    assert (pos.type == 0) == bool(flip.bull_flip)
    assert abs(pos.sl - round(plan.sl, 5)) < 1e-9 and abs(pos.tp - round(plan.tp3, 5)) < 1e-9
    assert pos.comment.startswith("KSTS t1=")
    opened = [m for m in tg.msgs if "OPENED" in m[0]]
    assert len(opened) == 1 and opened[0][1] is True   # order alert goes to the group too

    # price reaches TP1 -> SL moves to entry
    d = 1 if pos.type == 0 else -1
    tp1 = float(pos.comment.split("=")[1])
    mt5.ticks["EURUSD"] = (tp1 + 0.0003 * d, tp1 + 0.0003 * d + 0.00012)
    trader.step()
    pos = mt5._positions[0]
    assert abs(pos.sl - pos.price_open) < 1e-9
    assert any("BREAK-EVEN" in m[0] and m[1] for m in tg.msgs)

    # server closes it on TP
    mt5.server_closes(pos.ticket, pos.tp, 5, 12.34)
    trader.step()
    closed = [m for m in tg.msgs if "CLOSED" in m[0]]
    assert len(closed) == 1 and "TP3 hit" in closed[0][0] and "+12.34" in closed[0][0] and closed[0][1]
    assert trader.positions == {}


def test_no_trade_on_startup_and_no_duplicate_on_same_bar():
    highs, lows, closes, flip = trending_series()
    cfg, mt5, tg, broker, trader = build()
    feed(mt5, "EURUSD", highs, lows, closes)    # flip is already the last closed bar
    trader.startup()
    trader.step()
    trader.step()
    assert mt5._positions == []                 # history is never traded
    assert not any(m[1] for m in tg.msgs)       # nothing sent to the group


def test_reversal_closes_old_and_opens_new():
    highs, lows, closes, flip = trending_series()
    cfg, mt5, tg, broker, trader = build()
    feed(mt5, "EURUSD", highs[:-1], lows[:-1], closes[:-1])
    trader.startup()
    trader.step()
    feed(mt5, "EURUSD", highs, lows, closes)
    trader.step()
    assert len(mt5._positions) == 1
    first_dir = mt5._positions[0].type
    # continue the series until the opposite flip happens, feeding bar by bar
    p = cfg.params
    rnd = random.Random(99)
    H, L, C = list(highs), list(lows), list(closes)
    for _ in range(3000):
        o = C[-1]
        c = o + rnd.gauss(0, 0.0007) * 1.0 + (-0.0003 if first_dir == 0 else 0.0003)
        H.append(max(o, c) + 0.0002); L.append(min(o, c) - 0.0002); C.append(c)
        st = ind.compute(H, L, C, p)[-1]
        if (st.bull_flip and first_dir == 1) or (st.bear_flip and first_dir == 0):
            break
    else:
        raise AssertionError("no reversal produced")
    mt5.sent.clear()
    feed(mt5, "EURUSD", H, L, C)
    trader.step()
    assert len(mt5._positions) == 1
    assert mt5._positions[0].type != first_dir
    texts = [m[0] for m in tg.msgs]
    assert any("CLOSED" in t and "Reversal" in t for t in texts)
    # closed alert must come before the new OPENED alert
    ci = max(i for i, t in enumerate(texts) if "Reversal" in t)
    oi = max(i for i, t in enumerate(texts) if "OPENED" in t)
    assert ci < oi


def test_limits_block_new_trade():
    highs, lows, closes, flip = trending_series()
    cfg = make_cfg(max_open_trades=1)
    cfg2, mt5, tg, broker, trader = build(cfg)
    # another position of this bot already open on a different symbol
    mt5._positions.append(NS(ticket=5, symbol="GBPUSD", type=0, volume=0.01, price_open=1.3, sl=1.29, tp=1.33,
                              magic=740011, comment="", time=1))
    feed(mt5, "EURUSD", highs[:-1], lows[:-1], closes[:-1])
    trader.startup()
    trader.step()
    feed(mt5, "EURUSD", highs, lows, closes)
    trader.step()
    assert len(mt5._positions) == 1 and mt5._positions[0].symbol == "GBPUSD"
    assert any("max open trades" in m[0] for m in tg.msgs)


def test_other_magic_positions_are_ignored():
    highs, lows, closes, flip = trending_series()
    cfg, mt5, tg, broker, trader = build()
    mt5._positions.append(NS(ticket=7, symbol="EURUSD", type=1, volume=0.5, price_open=1.1, sl=0, tp=0,
                              magic=1, comment="manual", time=1))
    feed(mt5, "EURUSD", highs[:-1], lows[:-1], closes[:-1])
    trader.startup()
    trader.step()
    feed(mt5, "EURUSD", highs, lows, closes)
    trader.step()
    mine = [p for p in mt5._positions if p.magic == 740011]
    assert len(mine) == 1 and any(p.ticket == 7 for p in mt5._positions)


def test_order_failure_is_reported_and_not_retried_forever():
    highs, lows, closes, flip = trending_series()
    cfg, mt5, tg, broker, trader = build()
    feed(mt5, "EURUSD", highs[:-1], lows[:-1], closes[:-1])
    trader.startup()
    trader.step()
    mt5.fail_next = [10027]
    feed(mt5, "EURUSD", highs, lows, closes)
    trader.step()
    assert mt5._positions == []
    assert any("FAILED" in m[0] and "algo trading" in m[0] for m in tg.msgs)
    trader.step()
    assert len(mt5.sent) == 1   # the same bar is not re-traded


def test_invalid_fill_mode_falls_back():
    highs, lows, closes, flip = trending_series()
    cfg, mt5, tg, broker, trader = build()
    feed(mt5, "EURUSD", highs[:-1], lows[:-1], closes[:-1])
    trader.startup()
    trader.step()
    mt5.fail_next = [10030]
    feed(mt5, "EURUSD", highs, lows, closes)
    trader.step()
    assert len(mt5._positions) == 1
    assert len(mt5.sent) == 2 and mt5.sent[0]["type_filling"] != mt5.sent[1]["type_filling"]


def test_blocked_flip_is_reported_privately():
    # force the chop filter to always block by an impossible min score
    highs, lows, closes, flip = trending_series()
    params = ind.IndicatorParams(min_tick=0.00001, min_score=101)
    cfg = make_cfg(params=params)
    _, mt5, tg, broker, trader = build(cfg)
    feed(mt5, "EURUSD", highs[:-1], lows[:-1], closes[:-1])
    trader.startup()
    trader.step()
    feed(mt5, "EURUSD", highs, lows, closes)
    trader.step()
    assert mt5._positions == []
    blocked = [m for m in tg.msgs if "entry blocked" in m[0]]
    assert blocked and blocked[0][1] is False   # private chat only


def test_trailing_stop_only_tightens():
    highs, lows, closes, flip = trending_series()
    cfg = make_cfg(trail_stop=True)
    _, mt5, tg, broker, trader = build(cfg)
    feed(mt5, "EURUSD", highs[:-1], lows[:-1], closes[:-1])
    trader.startup()
    trader.step()
    feed(mt5, "EURUSD", highs, lows, closes)
    trader.step()
    pos = mt5._positions[0]
    sl0 = pos.sl
    d = 1 if pos.type == 0 else -1
    # next bar: price moves in favour, the trail should tighten the stop
    H, L, C = list(highs), list(lows), list(closes)
    for _ in range(6):
        o = C[-1]
        c = o + d * 0.0012
        H.append(max(o, c) + 0.0001); L.append(min(o, c) - 0.0001); C.append(c)
        feed(mt5, "EURUSD", H, L, C)
        trader.step()
    pos = mt5._positions[0]
    assert (pos.sl - sl0) * d > 0


# ── pure logic tests ────────────────────────────────────────────────────────────────────

def test_parse_pairs():
    ps = parse_pairs("EURUSD, GBPUSD:H1 ,XAUUSDm:M30:0.02", "M15", 0.01)
    assert [(p.symbol, p.timeframe, p.lot) for p in ps] == [
        ("EURUSD", "M15", 0.01), ("GBPUSD", "H1", 0.01), ("XAUUSDm", "M30", 0.02)]
    for bad in ("", "EURUSD:M7", "EURUSD,EURUSD", "EURUSD:H1:abc"):
        try:
            parse_pairs(bad, "M15", 0.01)
        except Exception:
            continue
        raise AssertionError(bad)


def test_session_filter_dst_and_overnight():
    sf = SessionFilter(True, "london", "0900-1700", "Exchange", False)
    import datetime as dt
    utc = lambda y, m, d, h: dt.datetime(y, m, d, h, 0, tzinfo=dt.timezone.utc).timestamp()
    assert sf.ok(utc(2026, 1, 12, 8), 0)        # winter: London = UTC, 08:00 is open
    assert not sf.ok(utc(2026, 1, 12, 7), 0)
    assert sf.ok(utc(2026, 7, 13, 7), 0)        # summer: London = UTC+1, 07:00 UTC = 08:00 local
    assert not sf.ok(utc(2026, 7, 13, 6), 0)
    assert not sf.ok(utc(2026, 7, 13, 16), 0)   # 17:00 local is the (exclusive) end
    night = SessionFilter(True, "custom", "2200-0600", "UTC", False)
    assert night.ok(utc(2026, 1, 12, 23), 0) and night.ok(utc(2026, 1, 13, 5), 0)
    assert not night.ok(utc(2026, 1, 13, 12), 0)
    wk = SessionFilter(False, "lny", "0900-1700", "UTC", True)
    assert not wk.ok(utc(2026, 1, 10, 12), 0)   # Saturday
    assert wk.ok(utc(2026, 1, 12, 12), 0)       # Monday


def test_indicator_is_deterministic_and_handles_fat_tails():
    rnd = random.Random(1)
    c = 100.0
    H, L, C = [], [], []
    for i in range(4000):
        o = c
        c = o + rnd.gauss(0, 0.1) * (15 if rnd.random() < 0.01 else 1)
        H.append(max(o, c) + 0.02); L.append(min(o, c) - 0.02); C.append(c)
    p = ind.IndicatorParams(min_tick=0.01)
    a = ind.compute(H, L, C, p)
    b = ind.compute(H, L, C, p)
    assert [x.trend_dir for x in a] == [x.trend_dir for x in b]
    assert all(math.isfinite(x.signal_score) for x in a)
    # a long history gives the same answer as a shorter one once the filter has settled
    short = ind.compute(H[-1500:], L[-1500:], C[-1500:], p)
    agree = sum(1 for x, y in zip(a[-300:], short[-300:]) if x.trend_dir == y.trend_dir)
    assert agree >= 285, agree


def _open_one_trade():
    highs, lows, closes, flip = trending_series()
    cfg, mt5, tg, broker, trader = build()
    feed(mt5, "EURUSD", highs[:-1], lows[:-1], closes[:-1])
    trader.startup()
    trader.step()
    feed(mt5, "EURUSD", highs, lows, closes)
    trader.step()
    assert len(mt5._positions) == 1
    return cfg, mt5, tg, broker, trader


def _last(tg):
    return tg.msgs[-1][0]


def test_command_status_positions_help():
    cfg, mt5, tg, broker, trader = _open_one_trade()
    tg.commands.put("/help"); trader.step()
    assert "/close SYMBOL" in _last(tg)
    tg.commands.put("/status"); trader.step()
    assert "active" in _last(tg) and "EURUSD M15" in _last(tg) and "Open trades: 1" in _last(tg)
    tg.commands.put("/positions"); trader.step()
    assert "EURUSD" in _last(tg) and "#" in _last(tg)
    tg.commands.put("/nonsense"); trader.step()
    assert "Unknown command" in _last(tg)
    # command replies are private (never sent to the group)
    assert not any(g for t, g in tg.msgs if t.startswith(("🤖", "📊", "Unknown")))


def test_pause_blocks_new_trades_and_resume_allows():
    highs, lows, closes, flip = trending_series()
    cfg, mt5, tg, broker, trader = build()
    feed(mt5, "EURUSD", highs[:-1], lows[:-1], closes[:-1])
    trader.startup()
    trader.step()
    tg.commands.put("/pause")
    feed(mt5, "EURUSD", highs, lows, closes)    # the flip bar closes while paused
    trader.step()
    assert mt5._positions == [] and trader.paused
    assert any("ignored: the bot is paused" in t for t, g in tg.msgs)
    tg.commands.put("/resume"); trader.step()
    assert not trader.paused


def test_close_command_symbol_and_all_with_confirmation():
    cfg, mt5, tg, broker, trader = _open_one_trade()
    tg.commands.put("/close"); trader.step()
    assert "Usage" in _last(tg) and len(mt5._positions) == 1
    tg.commands.put("/close GBPUSD"); trader.step()
    assert "No open trade" in _last(tg) and len(mt5._positions) == 1
    tg.commands.put("/close all"); trader.step()
    assert "/close all confirm" in _last(tg) and len(mt5._positions) == 1   # nothing closed yet
    tg.commands.put("/close all confirm"); trader.step()
    assert mt5._positions == []
    texts = [t for t, g in tg.msgs]
    assert any("CLOSED" in t and "Closed by Telegram command" in t for t in texts)
    assert any("1 of 1 trade(s) closed" in t for t in texts)

    cfg, mt5, tg, broker, trader = _open_one_trade()
    tg.commands.put("/close eurusd"); trader.step()      # symbol is case-insensitive
    assert mt5._positions == []


if __name__ == "__main__":
    import traceback
    fails = 0
    for name, fn in list(globals().items()):
        if name.startswith("test_") and callable(fn):
            try:
                fn()
                print("PASS", name)
            except Exception:
                fails += 1
                print("FAIL", name)
                traceback.print_exc()
    sys.exit(1 if fails else 0)
