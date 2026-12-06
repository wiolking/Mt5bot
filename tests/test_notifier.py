import os, sys, time
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from bot.notifier import Notifier

class R:
    def __init__(self, code): self.status_code = code; self.text = "x"
    def json(self): return {}

class S:
    def __init__(self): self.calls = []
    def post(self, url, json=None, timeout=0):
        self.calls.append(json["chat_id"]); return R(200)

def test_routing():
    s = S(); n = Notifier("tok", "111", "-100222", session=s)
    n.send("info only"); n.send("order", group=True); n.flush()
    assert s.calls == ["111", "111", "-100222"]

def test_commands_only_from_owner_private_chat():
    n = Notifier("tok", "111", "-100222", session=S())
    n._owner_id = 111
    now = 1_000_000.0
    def upd(chat_id, user_id, text, ctype="private", date=now, key="message"):
        return {key: {"chat": {"id": chat_id, "type": ctype}, "from": {"id": user_id}, "text": text, "date": date}}
    assert n.parse_command(upd(111, 111, "/Status@MyBot"), now) == "/status"
    assert n.parse_command(upd(111, 111, "/close  XAUUSD "), now) == "/close XAUUSD"
    assert n.parse_command(upd(222, 222, "/close all confirm"), now) is None            # someone else
    assert n.parse_command(upd(-100222, 111, "/close all confirm", "supergroup"), now) is None   # group, even from owner
    assert n.parse_command(upd(111, 222, "/status"), now) is None                       # wrong sender
    assert n.parse_command(upd(111, 111, "hello"), now) is None                         # not a command
    assert n.parse_command(upd(111, 111, "/status", date=now - 1000), now) is None      # too old
    assert n.parse_command(upd(111, 111, "/status", key="edited_message"), now) is None  # edits ignored
    assert n.start_polling.__self__ is n


def test_polling_needs_private_numeric_chat_id():
    assert Notifier("tok", "-100222", "", session=S()).start_polling() is False
    assert Notifier("tok", "abc", "", session=S()).start_polling() is False

if __name__ == "__main__":
    test_routing(); print("PASS test_routing")
    test_commands_only_from_owner_private_chat(); print("PASS test_commands_only_from_owner_private_chat")
    test_polling_needs_private_numeric_chat_id(); print("PASS test_polling_needs_private_numeric_chat_id")
