"""총 입금액 자동 집계(토스 입출금 내역) — 합산·갱신 주기·순입금 대비 누적수익률."""
import http.client
import threading
import time
from http.server import ThreadingHTTPServer

import pytest

from tests.test_account_snapshot import dash  # 같은 모듈 객체(scripts 경로 import)
from src.datasources import account_snapshot as acc
from src.eval import deposits as D
from tests.test_account_snapshot import _FakeClient, _HOLDINGS, _base_d


def _tx(typ, amt, *, ccy="KRW", mkt="KR", t="2026-07-13T21:47:59+09:00", **kw):
    return {"transactionType": typ, "netAmount": str(amt), "currency": ccy,
            "marketCountry": mkt, "transactionTime": t, "settled": True, **kw}


# ── 합산 ────────────────────────────────────────────────────────────
def test_summarize_deposits_minus_withdrawals():
    led = D.summarize([
        _tx("DEPOSIT", 1_000_000),
        _tx("DEPOSIT", 2_000_000, t="2026-08-27T13:03:55+09:00"),
        _tx("WITHDRAWAL", 30, t="2026-09-30T13:30:15+09:00"),
        _tx("EXCHANGE_OUT", 500_000),          # 환전은 계좌 안 이동 — 제외
        _tx("DIVIDEND", 1_000),                # 배당은 수익 — 제외
    ])
    krw = led["by_ccy"]["KRW"]
    assert krw == {"deposit": 3_000_000, "withdrawal": 30, "net": 2_999_970}
    assert led["n_deposit"] == 2 and led["n_withdrawal"] == 1
    assert led["first"] == "2026-07-13" and led["last"] == "2026-09-30"


def test_summarize_cancellation_unsettled_and_bad_amount():
    led = D.summarize([
        _tx("DEPOSIT", 100_000),
        _tx("DEPOSIT", 100_000, isCancellation=True),   # 취소 = 방향 반대
        _tx("DEPOSIT", 999, settled=False),             # 미결제 제외
        {"transactionType": "DEPOSIT", "netAmount": None, "amount": "x"},
        {"transactionType": "DEPOSIT", "amount": "50", "marketCountry": "US"},  # currency 없으면 장부 통화
    ])
    assert led["by_ccy"]["KRW"]["net"] == 0
    assert led["by_ccy"]["USD"]["net"] == 50


def test_net_krw_converts_usd_and_needs_fx():
    led = {"by_ccy": {"KRW": {"net": 1_000_000}, "USD": {"net": 100}}}
    assert D.net_krw(led, 1_400.0) == pytest.approx(1_140_000)
    assert D.net_krw(led, None) is None                  # USD 있는데 환율 없음
    assert D.net_krw({"by_ccy": {"KRW": {"net": 5}}}, None) == 5
    assert D.net_krw({"by_ccy": {"JPY": {"net": 5}}}, 1.0) is None
    assert D.net_krw(None, 1.0) is None


# ── 갱신 주기 ───────────────────────────────────────────────────────
def test_maybe_refresh_fetches_full_history_and_throttles(tmp_path):
    p = tmp_path / "state" / "deposits_auto.json"
    calls = []

    def list_tx(**kw):
        calls.append(kw)
        return [_tx("DEPOSIT", 1_000_000)]

    now = 1_800_000_000.0
    assert D.maybe_refresh(list_tx, p, now=now) is True
    assert calls[0]["types"] == ["DEPOSIT", "WITHDRAWAL"]
    assert calls[0]["date_from"] == D.HISTORY_FROM and calls[0]["date_to"]
    got = D.load(p)
    assert got["by_ccy"]["KRW"]["net"] == 1_000_000 and got["updated_at"] == now
    assert D.maybe_refresh(list_tx, p, now=now + 60) is False      # 15분 안엔 재조회 안 함
    assert D.maybe_refresh(list_tx, p, now=now + 901) is True
    assert len(calls) == 2


def test_maybe_refresh_failure_keeps_previous(tmp_path):
    p = tmp_path / "d.json"
    D.save({"by_ccy": {"KRW": {"net": 7}}, "updated_at": 0}, p)

    def boom(**kw):
        raise RuntimeError("api down")

    assert D.maybe_refresh(boom, p, now=10_000) is False
    assert D.load(p)["by_ccy"]["KRW"]["net"] == 7
    assert D.maybe_refresh(None, p) is False


def test_load_rejects_corrupt(tmp_path):
    p = tmp_path / "d.json"
    for body in ("{", "[]", '{"by_ccy": 3}'):
        p.write_text(body, encoding="utf-8")
        assert D.load(p) is None
    assert D.load(tmp_path / "missing.json") is None


# ── 대시보드 표시 ───────────────────────────────────────────────────
def test_deposit_return():
    led = {"by_ccy": {"KRW": {"net": 3_000_000}}}
    r, pnl, dep = dash.deposit_return(3_300_000, led)
    assert r == pytest.approx(0.10) and pnl == pytest.approx(300_000) and dep == 3_000_000
    assert dash.deposit_return(None, led)[:2] == (None, None)
    assert dash.deposit_return(100, None) == (None, None, None)
    assert dash.deposit_return(100, {"by_ccy": {"KRW": {"net": 0}}})[:2] == (None, None)


def _snap():
    return acc.fetch_account_snapshot(_FakeClient({"KR": {"cashBuyingPower": "732463"}},
                                                  _HOLDINGS), 1)


def test_asset_html_uses_auto_deposits():
    d = _base_d(_snap(), paper={"start_cash": {"KR": 1_000_000}})
    d["deposits"] = {"by_ccy": {"KRW": {"deposit": 900_030, "withdrawal": 30, "net": 900_000}},
                     "n_deposit": 2, "n_withdrawal": 1, "first": "2026-07-13",
                     "last": "2026-12-24", "updated_at": time.time()}
    html = dash._asset_html(d)
    # 총자산 1,005,963 / 순입금 900,000 − 1 = +11.77%
    assert "순입금 대비" in html and "+11.77%" in html
    assert "순입금 ₩900,000" in html and "손익 ₩+105,963" in html
    assert "입금 2회·출금 1회" in html and "최근 12-24" in html and "자동" in html
    assert "원금대비" not in html.split("평가손익")[0]
    assert "갱신 지연" not in html
    assert "action=/deposits" not in html and "<form" not in html


def test_asset_html_flags_stale_ledger():
    d = _base_d(_snap(), paper={"start_cash": {"KR": 1_000_000}})
    d["deposits"] = {"by_ccy": {"KRW": {"net": 900_000}}, "updated_at": time.time() - 7200}
    assert "입금내역 갱신 지연" in dash._asset_html(d)


def test_asset_html_falls_back_to_seed_without_ledger():
    html = dash._asset_html(_base_d(_snap(), paper={"start_cash": {"KR": 1_000_000}}))
    assert "원금대비" in html and "입금내역 조회 전" in html


def test_post_is_gone():
    """수동 입력 폼을 없앴으니 대시보드는 다시 순수 읽기전용(POST 미지원)."""
    srv = ThreadingHTTPServer(("127.0.0.1", 0), dash.Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        c = http.client.HTTPConnection("127.0.0.1", srv.server_address[1], timeout=5)
        c.request("POST", "/deposits", body=b"total_krw=1",
                  headers={"Content-Type": "application/x-www-form-urlencoded"})
        r = c.getresponse()
        r.read()
        assert r.status == 501
    finally:
        srv.shutdown()
