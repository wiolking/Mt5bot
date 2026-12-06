"""
Telegram notifier.

* Every alert goes to the private chat (TELEGRAM_CHAT_ID).
* Alerts flagged `group=True` (order alerts only) also go to the group (TELEGRAM_GROUP_ID).
* Sending happens in a background thread, so a slow or failing Telegram never delays trading.
* The bot token is never written to the logs.
"""

from __future__ import annotations

import logging
import queue
import threading
import time
from typing import Dict, List, Optional

import requests

log = logging.getLogger("notifier")

MAX_LEN = 4000


class Notifier:
    def __init__(self, token: str, dm_chat_id: str, group_chat_id: str, session: Optional[requests.Session] = None):
        self.token = token
        self.dm = dm_chat_id
        self.group = group_chat_id
        self.http = session or requests.Session()
        self.q: "queue.Queue[tuple]" = queue.Queue(maxsize=2000)
        self._throttle: Dict[str, float] = {}
        self._lock = threading.Lock()
        self._thread = threading.Thread(target=self._worker, name="telegram", daemon=True)
        self._thread.start()

    # ── public API ──────────────────────────────────────────────────────────────────────
    def send(self, text: str, group: bool = False) -> None:
        """Queue a message. group=True => also post it in the group (order alerts only)."""
        targets: List[str] = []
        if self.dm:
            targets.append(self.dm)
        if group and self.group and self.group not in targets:
            targets.append(self.group)
        if not targets:
            return
        try:
            self.q.put_nowait((text[:MAX_LEN], targets))
        except queue.Full:
            log.error("Telegram queue is full, message dropped")

    def error(self, key: str, text: str, cooldown: float = 600.0) -> None:
        """Private-chat error alert, repeated at most once per `cooldown` seconds per key."""
        now = time.time()
        with self._lock:
            last = self._throttle.get(key, 0.0)
            if now - last < cooldown:
                return
            self._throttle[key] = now
        self.send("⚠️ " + text, group=False)

    def flush(self, timeout: float = 15.0) -> None:
        deadline = time.time() + timeout
        while time.time() < deadline and self.q.unfinished_tasks:
            time.sleep(0.2)

    # ── internals ───────────────────────────────────────────────────────────────────────
    def _scrub(self, text: str) -> str:
        return text.replace(self.token, "***") if self.token else text

    def _worker(self) -> None:
        while True:
            text, targets = self.q.get()
            try:
                for chat_id in targets:
                    self._post(chat_id, text)
            except Exception as e:  # never let the worker die
                log.error("Telegram worker error: %s", self._scrub(str(e)))
            finally:
                self.q.task_done()

    def _post(self, chat_id: str, text: str) -> bool:
        url = f"https://api.telegram.org/bot{self.token}/sendMessage"
        payload = {"chat_id": chat_id, "text": text, "disable_web_page_preview": True}
        for attempt in range(1, 5):
            try:
                r = self.http.post(url, json=payload, timeout=15)
            except requests.RequestException as e:
                log.warning("Telegram send failed (attempt %d): %s", attempt, self._scrub(str(e)))
                time.sleep(2 * attempt)
                continue
            if r.status_code == 200:
                return True
            if r.status_code == 429:
                try:
                    wait = float(r.json().get("parameters", {}).get("retry_after", 5))
                except Exception:
                    wait = 5.0
                time.sleep(min(wait + 1, 60))
                continue
            if r.status_code in (400, 401, 403, 404):
                # bad token / chat id / bot removed from group: retrying will not help
                log.error("Telegram rejected the message for chat %s: HTTP %s %s",
                          chat_id, r.status_code, self._scrub(r.text[:200]))
                return False
            log.warning("Telegram HTTP %s (attempt %d)", r.status_code, attempt)
            time.sleep(2 * attempt)
        log.error("Telegram message to %s dropped after retries", chat_id)
        return False
