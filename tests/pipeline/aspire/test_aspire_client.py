import pytest

from dkc_finance_mart.connectors.aspire import client as C


class Resp:
    def __init__(self, status, body=None, headers=None):
        self.status_code = status
        self._body = body
        self.headers = headers or {}
        self.text = str(body)

    def json(self):
        return self._body


def make(responses, monkeypatch):
    c = C.AspireClient(base_url="https://x")
    c._token = "t"
    sent = []

    def send(path, params):
        sent.append(dict(params))
        return responses.pop(0)

    monkeypatch.setattr(c, "_send", send)
    monkeypatch.setattr(C.time, "sleep", lambda s: None)
    return c, sent


def test_keyset_pages_until_short_page(monkeypatch):
    pages = [Resp(200, [{"K": 1}, {"K": 2}]), Resp(200, [{"K": 3}])]
    c, sent = make(pages, monkeypatch)
    rows = list(c.iter_keyset("Things", "K", filt="U ge 2026-01-01T00:00:00Z", page_size=2))
    assert [r["K"] for r in rows] == [1, 2, 3]
    assert sent[0]["$filter"] == "(U ge 2026-01-01T00:00:00Z)" and sent[0]["$orderby"] == "K"
    assert sent[1]["$filter"] == "(U ge 2026-01-01T00:00:00Z) and K gt 2"


def test_keyset_refuses_to_loop(monkeypatch):
    c, _ = make([Resp(200, [{"K": None}, {"K": None}])], monkeypatch)
    with pytest.raises(RuntimeError, match="no progress"):
        list(c.iter_keyset("Things", "K", page_size=2))


def test_retries_429_and_5xx_then_succeeds(monkeypatch):
    c, sent = make([Resp(429, headers={"Retry-After": "1"}), Resp(503), Resp(200, [])], monkeypatch)
    assert c.get_page("Things", {}) == []
    assert len(sent) == 3


def test_reauthorizes_once_on_401(monkeypatch):
    c, sent = make([Resp(401), Resp(200, [{"K": 1}])], monkeypatch)
    monkeypatch.setattr(c, "_authorize", lambda: "new")
    assert c.get_page("Things", {}) == [{"K": 1}]


def test_client_error_is_not_retried(monkeypatch):
    c, sent = make([Resp(400, "bad filter")], monkeypatch)
    with pytest.raises(RuntimeError, match="400"):
        c.get("Things")
    assert len(sent) == 1

