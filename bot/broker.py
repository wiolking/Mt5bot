"""
Thin wrapper around the MetaTrader5 Python package (running under Wine on Railway).
The `mt5` module can be injected so the trading logic can be tested with a fake broker.
"""

from __future__ import annotations

import glob
import logging
import math
import os
import subprocess
import tempfile
import time
from decimal import Decimal
from typing import Any, Dict, List, Optional, Sequence, Tuple

log = logging.getLogger("broker")

RETCODE_REQUOTE = 10004
RETCODE_PRICE_CHANGED = 10020
RETCODE_DONE = 10009
RETCODE_NO_CHANGES = 10025
RETCODE_INVALID_FILL = 10030
RETCODE_AUTOTRADING_DISABLED = 10027


class BrokerError(Exception):
    pass


def volume_decimals(step: float) -> int:
    exp = Decimal(str(step)).normalize().as_tuple().exponent
    return max(0, -int(exp))


class MT5Broker:
    def __init__(self, cfg, mt5_module: Any = None):
        self.cfg = cfg
        if mt5_module is None:
            import MetaTrader5 as mt5_module  # type: ignore
        self.mt5 = mt5_module
        self._terminal_proc: Optional[subprocess.Popen] = None
        self._server_offset_sec: Optional[float] = None

    # ── connection ──────────────────────────────────────────────────────────────────────
    def find_terminal(self) -> str:
        if self.cfg.mt5_path and os.path.exists(self.cfg.mt5_path):
            return self.cfg.mt5_path
        patterns = [
            r"C:\Program Files\MetaTrader 5*\terminal64.exe",
            r"C:\Program Files (x86)\MetaTrader 5*\terminal64.exe",
            r"C:\Program Files\*\terminal64.exe",
            r"C:\Program Files (x86)\*\terminal64.exe",
        ]
        for pat in patterns:
            hits = glob.glob(pat)
            if hits:
                return hits[0]
        raise BrokerError("terminal64.exe not found. Set MT5_PATH or check the MT5 installation in the image.")

    def _launch_terminal(self, path: str) -> None:
        """
        Start the terminal ourselves with a startup config so that algorithmic trading is
        enabled (MT5 startup config file: [Experts] AllowLiveTrading / Enabled). The password is
        NOT written to disk; it is passed to initialize() below. Best effort: if this fails,
        initialize() starts the terminal by itself.
        """
        if os.environ.get("MT5_TERMINAL_STARTED") == "1":
            log.info("Terminal was started by start.sh, attaching to it")
            return
        try:
            if self._terminal_proc is not None and self._terminal_proc.poll() is None:
                return
            ini = os.path.join(tempfile.gettempdir(), "ksts_startup.ini")
            with open(ini, "w", encoding="ascii") as f:
                f.write("[Common]\r\n")
                f.write(f"Login={self.cfg.mt5_login}\r\n")
                f.write(f"Server={self.cfg.mt5_server}\r\n")
                f.write("[Experts]\r\n")
                f.write("AllowLiveTrading=1\r\n")
                f.write("AllowDllImport=0\r\n")
                f.write("Enabled=1\r\n")
            self._terminal_proc = subprocess.Popen([path, "/portable", f"/config:{ini}"])
            log.info("Started MT5 terminal (pid %s), waiting %ss", self._terminal_proc.pid, self.cfg.terminal_start_wait)
            time.sleep(self.cfg.terminal_start_wait)
        except Exception as e:
            log.warning("Could not pre-start the terminal (%s); initialize() will start it", e)

    def _dump_terminal_log(self, path: str) -> None:
        """Print the end of the terminal's own journal: it says why the login or the IPC failed."""
        try:
            logs_dir = os.path.join(os.path.dirname(path), "logs")
            files = sorted(glob.glob(os.path.join(logs_dir, "*.log")), key=os.path.getmtime)
            if not files:
                log.warning("No terminal log file found in %s", logs_dir)
                return
            with open(files[-1], "rb") as f:
                raw = f.read()
            text = raw.decode("utf-16", errors="replace") if b"\x00" in raw[:200] else raw.decode("utf-8", errors="replace")
            for line in text.splitlines()[-25:]:
                log.warning("terminal log: %s", line.strip()[:220])
        except Exception as e:
            log.warning("Could not read the terminal log: %s", e)

    def _logged_in(self) -> bool:
        acc = self.mt5.account_info()
        if acc is not None and acc.login == self.cfg.mt5_login:
            log.info("Connected: account %s, server %s, balance %.2f %s",
                     acc.login, acc.server, acc.balance, acc.currency)
            return True
        return False

    def connect(self) -> None:
        mt5 = self.mt5
        cfg = self.cfg
        path = self.find_terminal()
        self._launch_terminal(path)

        servers = [cfg.mt5_server]
        if cfg.mt5_server_address:
            servers.append(f"{cfg.mt5_server_address}:{cfg.mt5_server_port}")
        wait = min(cfg.init_timeout_ms, 60000)
        last: Any = None

        # 1) Attach to the terminal that start.sh already started (it logged in by itself).
        log.info("MT5: attaching to the running terminal (%s)", path)
        if mt5.initialize(path=path, timeout=wait):
            if self._logged_in():
                return
            for server in servers:
                if mt5.login(cfg.mt5_login, password=cfg.mt5_password, server=server, timeout=wait) and self._logged_in():
                    return
            last = mt5.last_error()
            log.warning("Attached to the terminal but the login failed: %s", last)
        else:
            last = mt5.last_error()
            log.warning("Attach failed: %s", last)
        mt5.shutdown()

        # 2) / 3) initialize() with the credentials, portable first, then normal mode.
        for portable in (True, False):
            for server in servers:
                log.info("MT5: initialize (portable=%s) server '%s' login %s", portable, server, cfg.mt5_login)
                ok = mt5.initialize(path=path, login=cfg.mt5_login, password=cfg.mt5_password,
                                    server=server, timeout=wait, portable=portable)
                if ok and self._logged_in():
                    return
                last = mt5.last_error()
                log.warning("initialize failed: %s", last)
                mt5.shutdown()
                ipc_problem = isinstance(last, tuple) and last and last[0] == -10005
                if ipc_problem:
                    break  # the terminal itself does not answer: another server name will not help
        self._dump_terminal_log(path)
        raise BrokerError(f"Could not connect to MT5: {last}")

    def shutdown(self) -> None:
        try:
            self.mt5.shutdown()
        except Exception:
            pass

    def is_connected(self) -> bool:
        ti = self.mt5.terminal_info()
        return ti is not None and bool(ti.connected) and self.mt5.account_info() is not None

    def terminal_info(self):
        return self.mt5.terminal_info()

    def account_info(self):
        return self.mt5.account_info()

    # ── symbols and market data ─────────────────────────────────────────────────────────
    def tf_const(self, name: str) -> int:
        const = getattr(self.mt5, "TIMEFRAME_" + name, None)
        if const is None:
            raise BrokerError(f"Timeframe {name} is not supported by the MT5 module")
        return const

    def ensure_symbol(self, symbol: str):
        info = self.mt5.symbol_info(symbol)
        if info is None:
            raise BrokerError(f"Symbol '{symbol}' not found on this server. Check the exact name (suffix?).")
        if not info.visible:
            if not self.mt5.symbol_select(symbol, True):
                raise BrokerError(f"Could not add '{symbol}' to Market Watch")
            info = self.mt5.symbol_info(symbol)
        return info

    def symbol_info(self, symbol: str):
        return self.mt5.symbol_info(symbol)

    def tick(self, symbol: str):
        return self.mt5.symbol_info_tick(symbol)

    def current_bar_time(self, symbol: str, tf: str) -> Optional[int]:
        rates = self.mt5.copy_rates_from_pos(symbol, self.tf_const(tf), 0, 1)
        if rates is None or len(rates['time']) == 0:
            return None
        return int(rates['time'][-1])

    def closed_bars(self, symbol: str, tf: str, count: int):
        """Last `count` CLOSED bars (position 1 and older; the forming bar is excluded)."""
        rates = self.mt5.copy_rates_from_pos(symbol, self.tf_const(tf), 1, count)
        if rates is None or len(rates['time']) == 0:
            return None
        times = [int(x) for x in rates['time']]
        highs = [float(x) for x in rates['high']]
        lows = [float(x) for x in rates['low']]
        closes = [float(x) for x in rates['close']]
        return times, highs, lows, closes

    def estimate_server_offset(self, symbols: Sequence[str]) -> Optional[float]:
        """Broker server time minus UTC in seconds, from the freshest tick. None if unsure."""
        best = None
        for s in symbols:
            t = self.tick(s)
            if t is not None and (best is None or t.time > best.time):
                best = t
        if best is None:
            return self._server_offset_sec
        raw = best.time - time.time()
        rounded = round(raw / 1800.0) * 1800.0
        if abs(raw - rounded) <= 300 and -14 * 3600 <= rounded <= 14 * 3600:
            self._server_offset_sec = rounded
        return self._server_offset_sec

    # ── positions and history ───────────────────────────────────────────────────────────
    def positions(self, magic: int, symbol: Optional[str] = None) -> Optional[list]:
        """Positions opened by this bot. Returns None if the terminal call failed."""
        res = self.mt5.positions_get(symbol=symbol) if symbol else self.mt5.positions_get()
        if res is None:
            return None
        return [p for p in res if p.magic == magic]

    def closing_info(self, position_ticket: int) -> Optional[Dict[str, Any]]:
        deals = self.mt5.history_deals_get(position=position_ticket)
        if not deals:
            return None
        outs = [d for d in deals if d.entry in (self.mt5.DEAL_ENTRY_OUT, self.mt5.DEAL_ENTRY_INOUT,
                                                 getattr(self.mt5, "DEAL_ENTRY_OUT_BY", 3))]
        if not outs:
            return None
        last = max(outs, key=lambda d: (d.time, d.ticket))
        total = sum(d.profit + d.commission + d.swap + getattr(d, "fee", 0.0) for d in deals)
        return {"price": last.price, "reason": last.reason, "profit": total, "time": last.time}

    # ── orders ──────────────────────────────────────────────────────────────────────────
    def normalize_volume(self, info, lot: float) -> float:
        step = info.volume_step or 0.01
        vmin, vmax = info.volume_min, info.volume_max
        if lot < vmin - 1e-12:
            raise BrokerError(f"Lot {lot} is below the minimum {vmin} for {info.name}")
        steps = math.floor(lot / step + 1e-9)
        vol = round(steps * step, volume_decimals(step))
        if vol < vmin:
            vol = vmin
        if vol > vmax:
            log.warning("Lot %s above maximum %s for %s, using the maximum", lot, vmax, info.name)
            vol = vmax
        return vol

    def _fill_modes(self, info) -> List[int]:
        mt5 = self.mt5
        flags = info.filling_mode
        modes: List[int] = []
        if flags & 2:
            modes.append(mt5.ORDER_FILLING_IOC)
        if flags & 1:
            modes.append(mt5.ORDER_FILLING_FOK)
        modes.append(mt5.ORDER_FILLING_RETURN)
        return modes

    def _send_deal(self, symbol: str, order_type: int, volume: float, sl: float, tp: float,
                   comment: str, position: Optional[int] = None):
        mt5 = self.mt5
        info = mt5.symbol_info(symbol)
        if info is None:
            raise BrokerError(f"symbol_info({symbol}) returned nothing")
        last_text = ""
        for fill in self._fill_modes(info):
            for _ in range(3):  # requote / price changed -> refresh price and retry
                tick = mt5.symbol_info_tick(symbol)
                if tick is None:
                    raise BrokerError(f"No tick for {symbol}")
                price = tick.ask if order_type == mt5.ORDER_TYPE_BUY else tick.bid
                request = {
                    "action": mt5.TRADE_ACTION_DEAL,
                    "symbol": symbol,
                    "volume": volume,
                    "type": order_type,
                    "price": round(price, info.digits),
                    "deviation": self.cfg.deviation,
                    "magic": self.cfg.magic,
                    "comment": comment,
                    "type_time": mt5.ORDER_TIME_GTC,
                    "type_filling": fill,
                }
                if position is not None:
                    request["position"] = position
                else:
                    if sl:
                        request["sl"] = round(sl, info.digits)
                    if tp:
                        request["tp"] = round(tp, info.digits)
                result = mt5.order_send(request)
                if result is None:
                    raise BrokerError(f"order_send returned None: {mt5.last_error()}")
                if result.retcode == RETCODE_DONE:
                    return result
                last_text = f"retcode {result.retcode}: {result.comment}"
                if result.retcode in (RETCODE_REQUOTE, RETCODE_PRICE_CHANGED):
                    continue
                break
            if "retcode %d" % RETCODE_INVALID_FILL in last_text:
                continue  # try the next filling mode
            raise BrokerError(last_text)
        raise BrokerError(last_text or "order failed")

    def open_market(self, symbol: str, direction: int, volume: float, sl: float, tp: float, comment: str):
        mt5 = self.mt5
        otype = mt5.ORDER_TYPE_BUY if direction == 1 else mt5.ORDER_TYPE_SELL
        return self._send_deal(symbol, otype, volume, sl, tp, comment)

    def close_position(self, position, comment: str = "KSTS close"):
        mt5 = self.mt5
        otype = mt5.ORDER_TYPE_SELL if position.type == mt5.POSITION_TYPE_BUY else mt5.ORDER_TYPE_BUY
        return self._send_deal(position.symbol, otype, position.volume, 0.0, 0.0, comment, position=position.ticket)

    def modify_sl(self, position, new_sl: float) -> None:
        mt5 = self.mt5
        info = mt5.symbol_info(position.symbol)
        request = {
            "action": mt5.TRADE_ACTION_SLTP,
            "symbol": position.symbol,
            "position": position.ticket,
            "sl": round(new_sl, info.digits),
            "tp": position.tp,
            "magic": self.cfg.magic,
        }
        result = mt5.order_send(request)
        if result is None:
            raise BrokerError(f"modify returned None: {mt5.last_error()}")
        if result.retcode not in (RETCODE_DONE, RETCODE_NO_CHANGES):
            raise BrokerError(f"modify failed, retcode {result.retcode}: {result.comment}")
