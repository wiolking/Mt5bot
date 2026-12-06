"""
Telegram notifier.

* Every alert goes to the private chat (TELEGRAM_CHAT_ID).
* Alerts flagged `group=True` (order alerts only) also go to the group (TELEGRAM_GROUP_ID).
* Sending happens in a background thread, so a slow or failing Telegram never delays trading.
* The bot token is never written to the logs.
* Commands (/status, /pause, /close ...) are read by `start_polling()`. Only a message sent by the
  owner in the PRIVATE chat (TELEGRAM_CHAT_ID) is accepted. Anything else (other people, groups,
  edited or old messages) is ignored silently. Accepted commands are put in `self.commands` and are
  executed by the trader's main loop, never by the polling thread.
"""

from __future__ import annotations

import json
import logging
import queue
import threading
import time
from typing import Dict, List, Optional

import requests

log = logging.getLogger("notifier")

MAX_LEN = 4000
MAX_COMMAND_AGE = 300  # seconds: older messages are never executed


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
        self.commands: "queue.Queue[str]" = queue.Queue(maxsize=50)
        self._owner_id: Optional[int] = None
        self._poll_thread: Optional[threading.Thread] = None
        self._offset: Optional[int] = None

    # ── commands (owner only) ───────────────────────────────────────────────────────────
    def start_polling(self) -> bool:
        """Start reading commands. Needs TELEGRAM_CHAT_ID to be your numeric PRIVATE chat id."""
        if self._poll_thread is not None:
            return True
        try:
            owner = int(str(self.dm).strip())
        except ValueError:
            log.warning("TELEGRAM_CHAT_ID is not a number: Telegram commands are disabled")
            return False
        if owner <= 0:
            log.warning("TELEGRAM_CHAT_ID is not a private chat id: Telegram commands are disabled")
            return False
        self._owner_id = owner
        self._poll_thread = threading.Thread(target=self._poll_loop, name="telegram-commands", daemon=True)
        self._poll_thread.start()
        return True

    def parse_command(self, update: dict, now: Optional[float] = None) -> Optional[str]:
        """Return 'command args' (command lower-case, no @botname) only for a fresh message that the
        owner sent in the private chat. Everything else returns None."""
        msg = update.get("message")
        if not isinstance(msg, dict) or self._owner_id is None:
            return None
        chat = msg.get("chat") or {}
        sender = msg.get("from") or {}
        if chat.get("type") != "private" or chat.get("id") != self._owner_id \
                or sender.get("id") != self._owner_id or sender.get("is_bot"):
            log.warning("Ignored a message from an unauthorized chat/user (chat %s)", chat.get("id"))
            return None
        now = time.time() if now is None else now
        if now - float(msg.get("date") or 0) > MAX_COMMAND_AGE:
            return None
        text = (msg.get("text") or "").strip()
        if not text.startswith("/"):
            return None
        cmd, _, rest = text.partition(" ")
        cmd = cmd.split("@", 1)[0].lower()
        return (cmd + " " + " ".join(rest.split())).strip()

    def _updates_url(self) -> str:
        return f"https://api.telegram.org/bot{self.token}/getUpdates"

    def _skip_backlog(self) -> None:
        """Messages sent while the bot was down are discarded, so an old /close is never replayed."""
        while True:
            try:
                r = self.http.get(self._updates_url(), params={"offset": -1, "timeout": 0}, timeout=20)
                if r.status_code == 200:
                    res = r.json().get("result", [])
                    self._offset = res[-1]["update_id"] + 1 if res else None
                    return
                if r.status_code == 409:
                    time.sleep(10)
                    continue
                log.warning("Telegram getUpdates HTTP %s while starting the command listener", r.status_code)
            except Exception as e:
                log.warning("Telegram getUpdates failed: %s", self._scrub(str(e)))
            time.sleep(5)

    def _poll_loop(self) -> None:
        self._skip_backlog()
        log.info("Telegram commands enabled for the owner chat")
        while True:
            try:
                params = {"timeout": 25, "allowed_updates": json.dumps(["message"])}
                if self._offset is not None:
                    params["offset"] = self._offset
                r = self.http.get(self._updates_url(), params=params, timeout=40)
                if r.status_code == 409:      # another copy of the bot is polling: wait
                    time.sleep(10)
                    continue
                if r.status_code != 200:
                    log.warning("Telegram getUpdates HTTP %s", r.status_code)
                    time.sleep(30 if r.status_code in (401, 404) else 5)
                    continue
                for upd in r.json().get("result", []):
                    self._offset = upd["update_id"] + 1
                    cmd = self.parse_command(upd)
                    if cmd:
                        try:
                            self.commands.put_nowait(cmd)
                        except queue.Full:
                            log.error("Command queue is full, command dropped")
            except Exception as e:  # never let the listener die
                log.warning("Telegram command listener error: %s", self._scrub(str(e)))
                time.sleep(5)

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
