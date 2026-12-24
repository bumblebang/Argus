"""대시보드 총 입금액 — 저장·파싱·입금액 대비 누적수익률·POST 출처 제한."""
import http.client
import threading
import time
from http.server import ThreadingHTTPServer

import pytest

from tests.test_account_snapshot import dash  # 같은 모듈 객체(scripts 경로 import)
from src.datasources import account_snapshot as acc
from tests.test_account_snapshot import _FakeClient, _HOLDINGS, _base_d


@pytest.mark.parametrize("raw,want", [
    ("3,000,000", 3_000_000), (" ₩1 234 567원 ", 1_234_567), ("2500000.4", 2_500_000),
    ("", 0.0), ("abc", None), ("-5", None), ("1e13", None), ("nan", None),
])
def test_parse_deposit(raw, want):
    assert dash.parse_deposit(raw) == want


def test_save_load_and_clear(tmp_path):
    p = tmp_path / "state" / "deposits.json"
    assert dash.load_deposits(p) is None
    dash.save_deposits(3_000_000, p)
    got = dash.load_deposits(p)
    assert got["total_krw"] == 3_000_000 and got["updated_at"]
    dash.save_deposits(0, p)                       # 0 = 삭제
    assert not p.exists() and dash.load_deposits(p) is None
    dash.save_deposits(0, p)                       # 없는 파일 삭제도 예외 없음


def test_load_rejects_corrupt_or_nonpositive(tmp_path):
    p = tmp_path / "d.json"
    for body in ("{", '{"total_krw": -1}', '{"total_krw": "x"}', "[]"):
        p.write_text(body, encoding="utf-8")
        assert dash.load_deposits(p) is None


def test_deposit_return():
    r, pnl = dash.deposit_return(3_300_000, {"total_krw": 3_000_000})
    assert r == pytest.approx(0.10) and pnl == pytest.approx(300_000)
    assert dash.deposit_return(None, {"total_krw": 1}) == (None, None)
    assert dash.deposit_return(100, None) == (None, None)


def _snap():
    return acc.fetch_account_snapshot(_FakeClient({"KR": {"cashBuyingPower": "732463"}},
                                                  _HOLDINGS), 1)


def test_asset_html_uses_deposits_when_set():
    d = _base_d(_snap(), paper={"start_cash": {"KR": 1_000_000}})
    d["deposits"] = {"total_krw": 900_000.0, "updated_at": 1}
    html = dash._asset_html(d)
    # 총자산 1,005,963 / 입금 900,000 − 1 = +11.77%
    assert "입금액 대비" in html and "+11.77%" in html
    assert "입금 ₩900,000" in html and "손익 ₩+105,963" in html
    assert "원금대비" not in html.split("평가손익")[0]   # 히어로 수익률은 입금 기준으로 교체
    assert "총 입금액 ₩900,000 · 수정" in html and "action=/deposits" in html


def test_asset_html_falls_back_to_seed_without_deposits():
    html = dash._asset_html(_base_d(_snap(), paper={"start_cash": {"KR": 1_000_000}}))
    assert "원금대비" in html and "입금액 미입력" in html
    assert "총 입금액 입력" in html


# ── POST /deposits (실제 서버, 임시 포트) ───────────────────────────
@pytest.fixture
def server(tmp_path, monkeypatch):
    monkeypatch.setattr(dash, "DEPOSITS", tmp_path / "deposits.json")
    srv = ThreadingHTTPServer(("127.0.0.1", 0), dash.Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield srv, tmp_path / "deposits.json"
    srv.shutdown()


def _post(port, body, *, origin="self", host="self", path="/deposits"):
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    h = {"Content-Type": "application/x-www-form-urlencoded"}
    h["Host"] = f"127.0.0.1:{port}" if host == "self" else host
    if origin == "self":
        h["Origin"] = f"http://127.0.0.1:{port}"
    elif origin:
        h["Origin"] = origin
    c.request("POST", path, body=body.encode("utf-8"), headers=h)
    r = c.getresponse()
    r.read()
    return r


def test_post_saves_and_redirects(server):
    srv, p = server
    r = _post(srv.server_address[1], "total_krw=3%2C000%2C000")
    assert r.status == 303 and r.getheader("Location") == "/"
    assert dash.load_deposits(p)["total_krw"] == 3_000_000


def test_post_empty_clears(server):
    srv, p = server
    dash.save_deposits(5, p)
    assert _post(srv.server_address[1], "total_krw=").status == 303
    assert not p.exists()


@pytest.mark.parametrize("kw", [
    {"origin": "http://evil.example"}, {"origin": None},
    {"host": "evil.example:8787"}, {"path": "/other"},
])
def test_post_rejects_foreign_or_wrong_path(server, kw):
    srv, p = server
    r = _post(srv.server_address[1], "total_krw=100", **kw)
    assert r.status in (403, 404)
    assert not p.exists()


def test_post_rejects_bad_value_and_big_body(server):
    srv, p = server
    port = srv.server_address[1]
    assert _post(port, "total_krw=abc").status == 400
    assert _post(port, "total_krw=" + "1" * 2000).status == 413
    assert not p.exists()
