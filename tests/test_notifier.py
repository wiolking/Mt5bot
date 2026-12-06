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

if __name__ == "__main__":
    test_routing(); print("PASS test_routing")
