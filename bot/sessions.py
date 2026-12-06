"""
Session / weekend filter, ported from the indicator.

Pine evaluates the session on the bar's OPEN time. MT5 bar times are in broker server time,
so the caller passes the server UTC offset (seconds) to convert them to real UTC first.
Presets use local exchange hours, so daylight saving is handled by the time zone database.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import List, Optional, Set, Tuple
from zoneinfo import ZoneInfo

PRESET_WINDOWS = {
    "london": ("0800-1700", "Europe/London"),
    "ny": ("0800-1700", "America/New_York"),
    "asia": ("0900-1800", "Asia/Tokyo"),
}
ALL_DAYS = set(range(1, 8))  # Pine dayofweek: 1 = Sunday ... 7 = Saturday


def pine_dayofweek(dt: datetime) -> int:
    return (dt.weekday() + 1) % 7 + 1  # Mon(0)->2 ... Sat(5)->7, Sun(6)->1


def parse_window(text: str) -> Tuple[int, int, Set[int]]:
    """'0900-1700' or '0900-1700:23456' -> (start minute, end minute, Pine weekday numbers)."""
    text = text.strip()
    days = set(ALL_DAYS)
    if ":" in text:
        text, day_part = text.split(":", 1)
        days = {int(ch) for ch in day_part if ch.isdigit() and 1 <= int(ch) <= 7}
        if not days:
            days = set(ALL_DAYS)
    try:
        a, b = text.split("-")
        start = int(a[:2]) * 60 + int(a[2:4])
        end = int(b[:2]) * 60 + int(b[2:4])
    except Exception:
        raise ValueError(f"Invalid session window '{text}'. Use HHMM-HHMM, e.g. 0900-1700")
    return start, end, days


def in_window(local: datetime, start: int, end: int, days: Set[int]) -> bool:
    minutes = local.hour * 60 + local.minute
    dow = pine_dayofweek(local)
    if start == end:
        return dow in days  # 24h window
    if start < end:
        return start <= minutes < end and dow in days
    # overnight window such as 2200-0600: the evening part belongs to the start day,
    # the morning part to the previous day
    if minutes >= start:
        return dow in days
    if minutes < end:
        prev = (dow - 2) % 7 + 1
        return prev in days
    return False


class SessionFilter:
    def __init__(self, enabled: bool, preset: str, custom_window: str, custom_tz: str, skip_weekends: bool):
        self.enabled = enabled
        self.preset = preset
        self.skip_weekends = skip_weekends
        self.custom_tz = custom_tz
        self.windows: List[Tuple[int, int, Set[int], str]] = []
        if preset == "lny":
            names = ["london", "ny"]
        elif preset in ("london", "ny", "asia"):
            names = [preset]
        else:
            names = []
        for nm in names:
            w, tz = PRESET_WINDOWS[nm]
            s, e, d = parse_window(w)
            self.windows.append((s, e, d, tz))
        if preset == "custom":
            s, e, d = parse_window(custom_window)
            self.windows.append((s, e, d, custom_tz))
        for _, _, _, tz in self.windows:
            if tz.lower() not in ("exchange", "utc"):
                ZoneInfo(tz)  # raises early if the zone name is unknown
        if skip_weekends and custom_tz.lower() not in ("exchange", "utc"):
            ZoneInfo(custom_tz)

    @staticmethod
    def _local(utc_epoch: float, tz: str, server_offset_sec: float) -> datetime:
        utc_dt = datetime.fromtimestamp(utc_epoch, tz=timezone.utc)
        t = tz.lower()
        if t == "utc":
            return utc_dt
        if t == "exchange":  # broker server time
            return (utc_dt + timedelta(seconds=server_offset_sec)).replace(tzinfo=None)
        return utc_dt.astimezone(ZoneInfo(tz))

    def ok(self, utc_epoch: float, server_offset_sec: float, is_dwm_timeframe: bool = False) -> bool:
        """isSessionOk: True when a NEW entry from flat is allowed at this bar open time."""
        in_session = True
        if self.enabled and not is_dwm_timeframe:
            in_session = any(
                in_window(self._local(utc_epoch, tz, server_offset_sec), s, e, d)
                for (s, e, d, tz) in self.windows
            )
        weekend_ok = True
        if self.skip_weekends:
            loc = self._local(utc_epoch, self.custom_tz, server_offset_sec)
            dow = pine_dayofweek(loc)
            weekend_ok = dow not in (1, 7)
        return in_session and weekend_ok
