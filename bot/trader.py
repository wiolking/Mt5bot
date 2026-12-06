"""
Trading engine.

Per pair, on every NEW closed bar:
  1. history of closed bars is read from MT5 and the indicator is recomputed (bar by bar, like Pine)
  2. optional SuperTrend trailing stop is applied to open positions
  3. the signal logic of the indicator decides: open / reverse / nothing
Between bars (every POLL_SECONDS): break-even after TP1 is checked on live prices.

Position state always comes from the real MT5 positions (magic number of this bot), never from
a simulated trade, so a restart cannot duplicate or lose trades.
"""

from __future__ import annotations

import dataclasses
import logging
import queue
import re
import sys
import time
from datetime import datetime, timezone
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

from .broker import BrokerError, MT5Broker, RETCODE_AUTOTRADING_DISABLED
from .config import Config, DWM_TIMEFRAMES, PairSpec
from .indicator import (BarState, EntryPlan, IndicatorParams, compute, decide_signal, plan_entry)
from .notifier import Notifier
from .sessions import SessionFilter

log = logging.getLogger("trader")

TP1_RE = re.compile(r"t1=([0-9]+(?:\.[0-9]+)?)")


@dataclass
class PairState:
    spec: PairSpec
    enabled: bool = True
    last_bar_time: Optional[int] = None
    point: float = 0.00001
    digits: int = 5


def side_name(direction: int) -> str:
    return "LONG" if direction == 1 else "SHORT"


HELP_TEXT = (
    "🤖 Commands (only you can use them)\n"
    "/status - connection, account, pairs, pause state\n"
    "/positions - open trades of this bot\n"
    "/pause - stop opening or reversing trades (open trades keep their SL/TP and break-even)\n"
    "/resume - allow new trades again\n"
    "/close SYMBOL - close this bot's trades on one symbol, e.g. /close XAUUSD\n"
    "/close all - close every trade of this bot (asks you to confirm)\n"
    "/help - this list\n"
    "Pause is forgotten when the bot restarts."
)


class Trader:
    def __init__(self, cfg: Config, broker: MT5Broker, notifier: Notifier,
                 sleep=time.sleep, clock=time.time):
        self.cfg = cfg
        self.broker = broker
        self.tg = notifier
        self.sleep = sleep
        self.clock = clock
        self.pairs: Dict[str, PairState] = {p.symbol: PairState(p) for p in cfg.pairs}
        self.session = SessionFilter(cfg.session_filter, cfg.session_name, cfg.session_custom_window,
                                     cfg.session_custom_tz, cfg.skip_weekends)
        self.positions: Dict[int, Any] = {}
        self.tracked: Dict[int, Dict[str, Any]] = {}
        self.closing_reason: Dict[int, str] = {}
        self.last_heartbeat = clock()
        self.connection_failures = 0
        self.was_disconnected = False
        self.paused = False

    # ── start-up ────────────────────────────────────────────────────────────────────────
    def startup(self) -> None:
        attempts = 0
        while True:
            try:
                self.broker.connect()
                break
            except BrokerError as e:
                attempts += 1
                log.error("MT5 connection failed (%d): %s", attempts, e)
                self.tg.error("connect", f"MT5 connection failed (attempt {attempts}): {e}", cooldown=300)
                self.broker.shutdown()
                if attempts >= 6:
                    self.tg.flush()
                    raise
                self.sleep(min(30 * attempts, 120))

        acc = self.broker.account_info()
        ti = self.broker.terminal_info()
        warnings: List[str] = []
        if ti is not None and not ti.trade_allowed:
            warnings.append("Algo trading is DISABLED in the terminal, orders will be rejected (retcode 10027).")
        if acc is not None and not acc.trade_allowed:
            warnings.append("Trading is not allowed on this account.")
        if acc is not None and not acc.trade_expert:
            warnings.append("Automated trading is not allowed for this account.")

        for sym, ps in self.pairs.items():
            try:
                info = self.broker.ensure_symbol(sym)
                ps.point = info.point
                ps.digits = info.digits
                if info.trade_mode != getattr(self.broker.mt5, "SYMBOL_TRADE_MODE_FULL", 4):
                    warnings.append(f"{sym}: trading is not fully enabled for this symbol (trade_mode={info.trade_mode}).")
            except BrokerError as e:
                ps.enabled = False
                warnings.append(f"{sym}: DISABLED. {e}")

        self.sync_positions(initial=True)
        self.tg.send(self._startup_text(acc, warnings))
        for w in warnings:
            log.warning(w)

    def _startup_text(self, acc, warnings: List[str]) -> str:
        c, p = self.cfg, self.cfg.params
        lines = ["🤖 KSTS bot started"]
        if acc is not None:
            lines.append(f"Account {acc.login} @ {acc.server} | Balance {acc.balance:.2f} {acc.currency}")
        pairs = ", ".join(f"{s.symbol} {s.timeframe} {s.lot:g}lot" + ("" if self.pairs[s.symbol].enabled else " (DISABLED)")
                          for s in c.pairs)
        lines.append("Pairs: " + pairs)
        lines.append(f"Preset: {c.preset_name} ({p.smooth_len} / {p.band_factor:g}σ) | SL mode: {p.sl_mode} | "
                     f"Risk: {c.risk_preset_name} (SL {p.sl_mult:g}×ATR, TP {p.tp1_mult:g}R/{p.tp2_mult:g}R/{p.tp3_mult:g}R)")
        lines.append(f"Break-even after TP1: {'on' if c.break_even else 'off'} | Trail stop: {'on' if c.trail_stop else 'off'}")
        lines.append(f"Filters: chop {'on' if p.block_chop else 'off'}, expansion {'on' if p.block_expansion else 'off'}, "
                     f"min score {p.min_score}, session {'on' if c.session_filter else 'off'}, "
                     f"skip weekends {'on' if c.skip_weekends else 'off'}")
        lines.append(f"Limits: max {c.max_open_trades or 'unlimited'} open trades, {c.max_trades_per_pair} per pair")
        n = len(self.positions)
        if n:
            lines.append(f"Open bot positions found: {n}")
        lines.append("Send /help to see the commands.")
        for w in warnings:
            lines.append("⚠️ " + w)
        return "\n".join(lines)

    # ── main loop ───────────────────────────────────────────────────────────────────────
    def run(self) -> None:
        self.startup()
        while True:
            self.step()
            self.sleep(self.cfg.poll_seconds)

    def step(self) -> None:
        if not self._ensure_connection():
            self._handle_commands(False)
            return
        if self.sync_positions() is None:
            self._handle_commands(False)
            return
        self._handle_commands(True)
        for ps in self.pairs.values():
            if not ps.enabled:
                continue
            try:
                self._manage_break_even(ps)
                self._check_new_bar(ps)
            except Exception as e:
                log.exception("Error while handling %s", ps.spec.symbol)
                self.tg.error(f"loop-{ps.spec.symbol}", f"{ps.spec.symbol}: unexpected error: {e}")
        self._heartbeat()

    def _ensure_connection(self) -> bool:
        try:
            ok = self.broker.is_connected()
        except Exception:
            ok = False
        if ok:
            if self.was_disconnected:
                self.was_disconnected = False
                self.tg.send("✅ MT5 connection restored")
            self.connection_failures = 0
            return True
        self.connection_failures += 1
        if not self.was_disconnected:
            self.was_disconnected = True
            self.tg.error("disconnected", "MT5 connection lost, trying to reconnect...", cooldown=0)
        log.warning("MT5 not connected (failure %d)", self.connection_failures)
        try:
            self.broker.shutdown()
            self.broker.connect()
            return False  # the next loop confirms the connection
        except BrokerError as e:
            log.error("Reconnect failed: %s", e)
        if self.connection_failures >= 40:
            self.tg.send("❌ MT5 connection could not be restored, restarting the service.")
            self.tg.flush()
            sys.exit(1)
        return False

    def _heartbeat(self) -> None:
        h = self.cfg.heartbeat_hours
        if h <= 0 or self.clock() - self.last_heartbeat < h * 3600:
            return
        self.last_heartbeat = self.clock()
        acc = self.broker.account_info()
        text = f"💓 KSTS bot alive | open trades: {len(self.positions)}"
        if acc is not None:
            text += f" | balance {acc.balance:.2f} | equity {acc.equity:.2f} {acc.currency}"
        self.tg.send(text)

    # ── Telegram commands (already checked by the notifier: owner, private chat only) ──────
    def _handle_commands(self, connected: bool) -> None:
        q = getattr(self.tg, "commands", None)
        if q is None:
            return
        while True:
            try:
                raw = q.get_nowait()
            except queue.Empty:
                return
            try:
                self._run_command(raw, connected)
            except Exception as e:
                log.exception("Command '%s' failed", raw.split(" ")[0])
                self.tg.send(f"⚠️ Command {raw.split(' ')[0]} failed: {e}")

    def _run_command(self, raw: str, connected: bool) -> None:
        cmd, _, arg = raw.partition(" ")
        arg = arg.strip()
        log.info("Telegram command: %s", cmd)
        if cmd in ("/start", "/help"):
            self.tg.send(HELP_TEXT)
        elif cmd == "/pause":
            self.paused = True
            self.tg.send("⏸ Paused: no new trades or reversals will be opened. Open trades keep their SL/TP "
                         "and break-even. Send /resume to continue.")
        elif cmd == "/resume":
            self.paused = False
            self.tg.send("▶️ Resumed: the bot trades again from the next closed bar.")
        elif not connected:
            self.tg.send("⚠️ MT5 is not connected right now. Try again in a moment.")
        elif cmd == "/status":
            self.tg.send(self._status_text())
        elif cmd in ("/positions", "/trades"):
            self.tg.send(self._positions_text())
        elif cmd == "/close":
            self._cmd_close(arg)
        else:
            self.tg.send("Unknown command. Send /help to see the list.")

    @staticmethod
    def _fmt_time(ts: Optional[int]) -> str:
        if ts is None:
            return "not yet"
        return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%d %H:%M") + " (server time)"

    def _status_text(self) -> str:
        acc = self.broker.account_info()
        lines = ["🤖 KSTS bot status", "New trades: " + ("⏸ PAUSED" if self.paused else "▶️ active")]
        if acc is not None:
            lines.append(f"Account {acc.login} @ {acc.server} | Balance {acc.balance:.2f} | "
                         f"Equity {acc.equity:.2f} {acc.currency}")
        limit = self.cfg.max_open_trades or "unlimited"
        lines.append(f"Open trades: {len(self.positions)} (max {limit}, {self.cfg.max_trades_per_pair} per pair)")
        lines.append("Pairs:")
        for ps in self.pairs.values():
            s = ps.spec
            state = f"last bar {self._fmt_time(ps.last_bar_time)}" if ps.enabled else "DISABLED"
            lines.append(f"• {s.symbol} {s.timeframe} {s.lot:g} lot | {state}")
        return "\n".join(lines)

    def _positions_text(self) -> str:
        if not self.positions:
            return "📊 No open trades."
        lines = [f"📊 Open trades ({len(self.positions)})"]
        total = 0.0
        for p in self.positions.values():
            ps = self.pairs.get(p.symbol)
            dg = ps.digits if ps else 5
            d = self._dir(p)
            profit = float(getattr(p, "profit", 0.0) or 0.0)
            total += profit
            lines.append(f"{'🟢' if d == 1 else '🔴'} {p.symbol} {side_name(d)} {p.volume:g} | entry "
                         f"{p.price_open:.{dg}f} | SL {p.sl:.{dg}f} | TP {p.tp:.{dg}f} | P/L {profit:+.2f} | #{p.ticket}")
        lines.append(f"Total P/L: {total:+.2f}")
        return "\n".join(lines)

    def _cmd_close(self, arg: str) -> None:
        parts = arg.split()
        if not parts:
            self.tg.send("Usage: /close SYMBOL (for example /close XAUUSD) or /close all")
            return
        target = parts[0].upper()
        if target == "ALL":
            plist = list(self.positions.values())
            if not plist:
                self.tg.send("No open trades to close.")
                return
            if len(parts) < 2 or parts[1].lower() != "confirm":
                self.tg.send(f"This will close ALL {len(plist)} trade(s) of this bot. "
                             f"Send /close all confirm to do it.")
                return
        else:
            plist = [p for p in self.positions.values() if p.symbol.upper() == target]
            if not plist:
                self.tg.send(f"No open trade of this bot on {parts[0]}.")
                return
        closed, failed = 0, []
        for p in plist:
            self.closing_reason[p.ticket] = "Closed by Telegram command"
            try:
                self.broker.close_position(p, comment="KSTS manual close")
                closed += 1
            except BrokerError as e:
                self.closing_reason.pop(p.ticket, None)
                failed.append(f"#{p.ticket} {p.symbol}: {e}")
        self.sync_positions()
        text = f"Close command done: {closed} of {len(plist)} trade(s) closed."
        if failed:
            text += "\n⚠️ Failed:\n" + "\n".join(failed)
        self.tg.send(text)

    # ── positions ───────────────────────────────────────────────────────────────────────
    @staticmethod
    def _dir(position) -> int:
        return 1 if position.type == 0 else -1  # POSITION_TYPE_BUY == 0

    def _track(self, p) -> Dict[str, Any]:
        return {
            "symbol": p.symbol, "dir": self._dir(p), "open": p.price_open, "volume": p.volume,
            "sl": p.sl, "sl0": p.sl, "tp": p.tp, "trailed": False,
        }

    def sync_positions(self, initial: bool = False) -> Optional[List[Any]]:
        """Refresh positions; alert for positions that disappeared. None = terminal call failed."""
        cur = self.broker.positions(self.cfg.magic)
        if cur is None:
            log.warning("positions_get failed, skipping this cycle")
            return None
        cur_map = {p.ticket: p for p in cur}
        for ticket in list(self.tracked.keys()):
            if ticket not in cur_map:
                self._on_closed(ticket, self.tracked.pop(ticket))
        for ticket, p in cur_map.items():
            t = self.tracked.get(ticket)
            if t is None:
                self.tracked[ticket] = self._track(p)
                if initial:
                    log.info("Found existing position #%s %s %s", ticket, p.symbol, side_name(self._dir(p)))
            else:
                t["sl"] = p.sl
                t["tp"] = p.tp
        self.positions = cur_map
        return cur

    def _on_closed(self, ticket: int, t: Dict[str, Any]) -> None:
        info = None
        for attempt in range(4):
            info = self.broker.closing_info(ticket)
            if info:
                break
            self.sleep(1.0)
        mt5 = self.broker.mt5
        sym = t["symbol"]
        digits = self.pairs[sym].digits if sym in self.pairs else 5
        side = side_name(t["dir"])
        if not info:
            self.closing_reason.pop(ticket, None)
            self.tg.send(f"ℹ️ CLOSED | {sym} {side} | #{ticket}\n(closing details not available yet)", group=True)
            return
        reason = self._reason_text(ticket, t, info, digits)
        profit = info["profit"]
        icon = "✅" if profit > 0 else "🛑" if profit < 0 else "⚪"
        acc = self.broker.account_info()
        cur = acc.currency if acc is not None else ""
        self.tg.send(
            f"{icon} CLOSED | {sym} {side} | {reason}\n"
            f"Entry {t['open']:.{digits}f} → Exit {info['price']:.{digits}f}\n"
            f"P/L: {profit:+.2f} {cur} | #{ticket}", group=True)

    def _reason_text(self, ticket: int, t: Dict[str, Any], info: Dict[str, Any], digits: int) -> str:
        mt5 = self.broker.mt5
        own = self.closing_reason.pop(ticket, None)
        if own:
            return own
        reason = info["reason"]
        if reason == getattr(mt5, "DEAL_REASON_TP", 5):
            return "TP3 hit"
        if reason == getattr(mt5, "DEAL_REASON_SL", 4):
            sl = t.get("sl") or 0.0
            if t.get("trailed"):
                return "Trailing stop hit"
            if sl and ((t["dir"] == 1 and sl >= t["open"]) or (t["dir"] == -1 and sl <= t["open"])):
                return "Break-even stop hit"
            return "Stop loss hit"
        if reason == getattr(mt5, "DEAL_REASON_SO", 6):
            return "Stop out (margin)"
        if reason in (getattr(mt5, "DEAL_REASON_CLIENT", 0), getattr(mt5, "DEAL_REASON_MOBILE", 1),
                      getattr(mt5, "DEAL_REASON_WEB", 2)):
            return "Closed manually"
        if reason == getattr(mt5, "DEAL_REASON_EXPERT", 3):
            return "Closed by an expert/script"
        return f"Closed (reason {reason})"

    # ── break-even (live prices) ────────────────────────────────────────────────────────
    def _tp1_for(self, p) -> Optional[float]:
        m = TP1_RE.search(p.comment or "")
        if m:
            return float(m.group(1))
        # Fallback (broker changed the comment): rebuild TP1 from the original SL and TP3.
        if self.cfg.trail_stop:
            return None
        prm = self.cfg.params
        if not p.sl or not p.tp:
            return None
        if self._dir(p) == 1:
            risk = (p.tp - p.sl) / (1 + prm.tp3_mult)
            return p.sl + risk * (1 + prm.tp1_mult)
        risk = (p.sl - p.tp) / (1 + prm.tp3_mult)
        return p.sl - risk * (1 + prm.tp1_mult)

    def _manage_break_even(self, ps: PairState) -> None:
        if not self.cfg.break_even:
            return
        sym = ps.spec.symbol
        mine = [p for p in self.positions.values() if p.symbol == sym]
        if not mine:
            return
        tick = self.broker.tick(sym)
        if tick is None:
            return
        for p in mine:
            if not p.sl:
                continue
            d = self._dir(p)
            half = ps.point / 2
            if d == 1:
                already_be = p.sl >= p.price_open - half
            else:
                already_be = p.sl <= p.price_open + half
            if already_be:
                continue
            tp1 = self._tp1_for(p)
            if tp1 is None:
                continue
            touched = tick.bid >= tp1 if d == 1 else tick.ask <= tp1
            if not touched:
                continue
            try:
                self.broker.modify_sl(p, p.price_open)
            except BrokerError as e:
                log.warning("Break-even failed for #%s: %s", p.ticket, e)
                self.tg.error(f"be-{p.ticket}", f"{sym} #{p.ticket}: break-even move failed: {e}", cooldown=300)
                continue
            t = self.tracked.get(p.ticket)
            if t is not None:
                t["sl"] = p.price_open
            self.tg.send(f"🛡️ BREAK-EVEN | {sym} {side_name(d)} | TP1 {tp1:.{ps.digits}f} reached\n"
                         f"SL moved to entry {p.price_open:.{ps.digits}f} | #{p.ticket}", group=True)

    # ── new bar processing ──────────────────────────────────────────────────────────────
    def _check_new_bar(self, ps: PairState) -> None:
        sym, tf = ps.spec.symbol, ps.spec.timeframe
        cur = self.broker.current_bar_time(sym, tf)
        if cur is None:
            log.debug("No bar data yet for %s %s", sym, tf)
            return
        if ps.last_bar_time is None:
            ps.last_bar_time = cur
            log.info("%s %s: watching from bar %s (no trade is taken on history)", sym, tf, cur)
            return
        if cur == ps.last_bar_time:
            return
        previous = ps.last_bar_time
        ps.last_bar_time = cur
        if cur < previous:
            return
        try:
            done = self._process_closed_bar(ps)
        except Exception:
            ps.last_bar_time = previous  # retry on the next loop
            raise
        if not done:
            ps.last_bar_time = previous

    def _params_for(self, ps: PairState) -> IndicatorParams:
        return dataclasses.replace(self.cfg.params, min_tick=ps.point)

    def _session_ok(self, ps: PairState, bar_time: int) -> bool:
        if not (self.cfg.session_filter or self.cfg.skip_weekends):
            return True
        if self.cfg.server_utc_offset_hours is not None:
            offset = self.cfg.server_utc_offset_hours * 3600.0
        else:
            est = self.broker.estimate_server_offset(list(self.pairs.keys()))
            if est is None:
                self.tg.error("offset", "Could not detect the broker server time offset; assuming UTC for the "
                                        "session filter. Set SERVER_UTC_OFFSET_HOURS to fix this.")
                est = 0.0
            offset = est
        return self.session.ok(bar_time - offset, offset, ps.spec.timeframe in DWM_TIMEFRAMES)

    def _process_closed_bar(self, ps: PairState) -> bool:
        """Returns False if the data was not usable (the same bar is retried on the next loop)."""
        sym, tf = ps.spec.symbol, ps.spec.timeframe
        params = self._params_for(ps)
        data = self.broker.closed_bars(sym, tf, self.cfg.history_bars)
        if data is None:
            log.warning("%s %s: could not read bars, will retry", sym, tf)
            return False
        times, highs, lows, closes = data
        states = compute(highs, lows, closes, params)
        st = states[-1]
        bar_time = times[-1]
        log.info("%s %s bar %s close=%.*f trend=%+d regime=%+d vol=%+d score=%d warm=%s%s",
                 sym, tf, bar_time, ps.digits, st.close, st.trend_dir, st.market_regime, st.vol_regime,
                 st.signal_score, st.warmed_up, " FLIP" if (st.bull_flip or st.bear_flip) else "")
        if not st.warmed_up:
            log.warning("%s %s: only %d bars available, indicator still warming up", sym, tf, len(closes))
            return True

        if self.sync_positions() is None:
            return False
        mine = [p for p in self.positions.values() if p.symbol == sym]

        if self.cfg.trail_stop:
            self._apply_trail(ps, st, mine)

        dirs = {self._dir(p) for p in mine}
        if len(dirs) > 1:
            self.tg.error(f"mixed-{sym}", f"{sym}: positions in both directions found; skipping signals for this symbol.")
            return True
        active_dir = dirs.pop() if dirs else 0

        session_ok = self._session_ok(ps, bar_time)
        dec = decide_signal(params, st, active_dir, session_ok)

        if dec.flip != 0 and dec.direction == 0:
            word = "BULL" if dec.flip == 1 else "BEAR"
            self.tg.send(f"ℹ️ {word} FLIP | {sym} {tf} | entry blocked: {', '.join(dec.blocked_reasons)}")
            return True
        if dec.direction == 0:
            return True
        if self.paused:
            self.tg.send(f"⏸ {side_name(dec.direction)} signal on {sym} {tf} ignored: the bot is paused.")
            return True

        self._execute_signal(ps, params, st, dec, mine)
        return True

    # ── trailing stop ───────────────────────────────────────────────────────────────────
    def _apply_trail(self, ps: PairState, st: BarState, mine: List[Any]) -> None:
        if st.st_trail is None:
            return
        info = self.broker.symbol_info(ps.spec.symbol)
        tick = self.broker.tick(ps.spec.symbol)
        if info is None or tick is None:
            return
        stops = info.trade_stops_level * info.point
        for p in mine:
            d = self._dir(p)
            if d != st.trend_dir:
                continue
            half = ps.point / 2
            if d == 1:
                new_sl = max(p.sl, st.st_trail) if p.sl else st.st_trail
                better = (not p.sl) or new_sl > p.sl + half
                valid = new_sl < tick.bid - stops
            else:
                new_sl = min(p.sl, st.st_trail) if p.sl else st.st_trail
                better = (not p.sl) or new_sl < p.sl - half
                valid = new_sl > tick.ask + stops
            if not better or not valid:
                continue
            try:
                self.broker.modify_sl(p, new_sl)
            except BrokerError as e:
                log.warning("Trail failed for #%s: %s", p.ticket, e)
                continue
            t = self.tracked.get(p.ticket)
            if t is not None:
                t["sl"] = new_sl
                t["trailed"] = True
            self.tg.send(f"🔒 TRAIL STOP | {ps.spec.symbol} {side_name(d)} | SL moved to "
                         f"{new_sl:.{ps.digits}f} | #{p.ticket}")

    # ── execution ───────────────────────────────────────────────────────────────────────
    def _execute_signal(self, ps: PairState, params: IndicatorParams, st: BarState, dec, mine: List[Any]) -> None:
        sym = ps.spec.symbol
        direction = dec.direction

        if dec.is_reversal:
            failed = False
            for p in mine:
                self.closing_reason[p.ticket] = "Reversal"
                try:
                    self.broker.close_position(p)
                except BrokerError as e:
                    failed = True
                    self.closing_reason.pop(p.ticket, None)
                    log.error("Reversal close failed for #%s: %s", p.ticket, e)
                    self.tg.error(f"close-{p.ticket}", f"{sym}: could not close #{p.ticket} for the reversal: {e}", cooldown=0)
            self.sync_positions()
            mine = [p for p in self.positions.values() if p.symbol == sym]
            if failed or mine:
                self.tg.error(f"rev-{sym}", f"{sym}: reversal to {side_name(direction)} NOT opened because the old "
                                            f"position is still open.", cooldown=0)
                return
        elif mine:
            log.info("%s: signal %s ignored, a position is already open", sym, side_name(direction))
            return

        plan = plan_entry(params, st, direction)
        if plan is None:
            self.tg.send(f"ℹ️ {side_name(direction)} signal on {sym} skipped: no valid stop distance (ATR not ready).")
            return

        if len(mine) >= self.cfg.max_trades_per_pair:
            self.tg.send(f"ℹ️ {side_name(direction)} signal on {sym} skipped: max {self.cfg.max_trades_per_pair} trade(s) per pair.")
            return
        if self.cfg.max_open_trades and len(self.positions) >= self.cfg.max_open_trades:
            self.tg.send(f"ℹ️ {side_name(direction)} signal on {sym} skipped: max open trades "
                         f"({self.cfg.max_open_trades}) reached.")
            return
        self._open_trade(ps, plan)

    def _open_trade(self, ps: PairState, plan: EntryPlan) -> None:
        sym, tf = ps.spec.symbol, ps.spec.timeframe
        info = self.broker.symbol_info(sym)
        tick = self.broker.tick(sym)
        if info is None or tick is None:
            self.tg.error(f"open-{sym}", f"{sym}: no price available, {side_name(plan.direction)} signal not traded.", cooldown=0)
            return
        stops = info.trade_stops_level * info.point
        d = plan.direction
        if d == 1:
            bad = not (plan.sl < tick.bid - stops) or not (plan.tp3 > tick.ask + stops)
        else:
            bad = not (plan.sl > tick.ask + stops) or not (plan.tp3 < tick.bid - stops)
        if bad:
            self.tg.send(f"ℹ️ {side_name(d)} signal on {sym} skipped: price ({tick.bid}/{tick.ask}) is too close to "
                         f"or beyond the stop levels (SL {plan.sl:.{ps.digits}f}, TP3 {plan.tp3:.{ps.digits}f}).")
            return
        try:
            lot = self.broker.normalize_volume(info, ps.spec.lot)
            comment = f"KSTS t1={plan.tp1:.{ps.digits}f}"
            before = set(self.positions.keys())
            result = self.broker.open_market(sym, d, lot, plan.sl, plan.tp3, comment)
        except BrokerError as e:
            hint = ""
            if str(RETCODE_AUTOTRADING_DISABLED) in str(e):
                hint = " (algo trading is disabled in the terminal)"
            log.error("Order failed for %s: %s", sym, e)
            self.tg.error(f"open-{sym}", f"{side_name(d)} order on {sym} FAILED: {e}{hint}", cooldown=0)
            return

        self.sync_positions()
        new = [p for p in self.positions.values() if p.symbol == sym and p.ticket not in before]
        pos = new[0] if new else None
        fill = pos.price_open if pos is not None else (getattr(result, "price", 0.0) or tick.ask)
        ticket = pos.ticket if pos is not None else getattr(result, "order", 0)
        dg = ps.digits
        icon = "🟢" if d == 1 else "🔴"
        self.tg.send(
            f"{icon} {side_name(d)} OPENED | {sym} | {tf}\n"
            f"Lot {lot:g} | Fill {fill:.{dg}f}\n"
            f"SL {plan.sl:.{dg}f} | TP1 {plan.tp1:.{dg}f} | TP2 {plan.tp2:.{dg}f} | TP3 {plan.tp3:.{dg}f}\n"
            f"Score {plan.score}/100 | #{ticket}", group=True)
