"""0-C NAV 원장 — 흐름 분류·기록 시각·TWR·노출 매칭·KRW 합산·저장·기록기·리포트."""
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from src.engine.store import Store
from src.eval import nav as N
from src.eval import nav_recorder as R

KST = ZoneInfo("Asia/Seoul")
ET = ZoneInfo("America/New_York")


def _ts(y, mo, d, h, mi, tz=KST):
    return datetime(y, mo, d, h, mi, tzinfo=tz).timestamp()


def _tx(typ, book, amt, when, *, cancel=False, settled=True, net=None):
    return {"transactionType": typ, "marketCountry": book, "amount": str(amt),
            "netAmount": None if net is None else str(net), "settled": settled,
            "isCancellation": cancel,
            "transactionTime": datetime.fromtimestamp(when, KST).isoformat()}


# ── 흐름 분류 ───────────────────────────────────────────────────
def test_classify_flows_directions_and_window():
    t0, t1 = _ts(2026, 12, 14, 20, 10), _ts(2026, 12, 15, 20, 10)
    mid = _ts(2026, 12, 15, 9, 0)
    txs = [
        _tx("DEPOSIT", "KR", 1_000_000, mid),
        _tx("WITHDRAWAL", "KR", 200_000, mid),
        _tx("EXCHANGE_OUT", "KR", 138_500, mid),          # KR→US 환전 = KR 유출
        _tx("EXCHANGE_IN", "US", 100, mid),               # 다른 장부 — 무시
        _tx("DIVIDEND", "KR", 3610, mid, net=3054),       # 세후 netAmount 우선
        _tx("INTEREST", "KR", 1230, mid, net=1050),
        _tx("FEE", "KR", 90, mid),
        _tx("DEPOSIT", "KR", 50_000, mid, cancel=True),   # 입금 취소 = 유출
        _tx("DEPOSIT", "KR", 9_999, t0),                  # 구간 시작 경계(제외)
        _tx("DEPOSIT", "KR", 7_777, t1 + 1),              # 구간 밖
        _tx("BUY", "KR", 500_000, mid, settled=False),    # 미결제 매매
        {"transactionType": "SECURITIES_TRANSFER_IN", "marketCountry": "KR", "amount": None,
         "settled": True, "transactionTime": datetime.fromtimestamp(mid, KST).isoformat()},
    ]
    f = N.classify_flows(txs, "KR", t0, t1)
    assert f["ext_flow"] == pytest.approx(1_000_000 - 200_000 - 138_500 - 50_000)
    assert f["dividend"] == 3054 and f["interest"] == 1050 and f["fee"] == 90
    assert f["n_transfer"] == 1
    us = N.classify_flows(txs, "US", t0, t1)
    assert us["ext_flow"] == 100


def test_nav_tx_types_exclude_trades():
    assert "BUY" not in N.NAV_TX_TYPES and "SELL" not in N.NAV_TX_TYPES
    assert {"DEPOSIT", "EXCHANGE_IN", "DIVIDEND", "FEE"} <= set(N.NAV_TX_TYPES)


# ── 기록 시각 ───────────────────────────────────────────────────
def test_record_due_kr_and_us():
    hol = {"KR": {"2026-12-25"}, "US": {"2026-12-25"}}
    assert N.record_due("KR", _ts(2026, 12, 18, 20, 9), hol) is None
    assert N.record_due("KR", _ts(2026, 12, 18, 20, 10), hol) == "2026-12-18"
    assert N.record_due("KR", _ts(2026, 12, 19, 21, 0), hol) is None      # 토요일
    assert N.record_due("KR", _ts(2026, 12, 25, 21, 0), hol) is None      # 휴장
    # US 12-18(금) 세션 → KST 12-19(토) 07:10 = ET 12-18 17:10
    assert N.record_due("US", _ts(2026, 12, 19, 7, 10), hol) == "2026-12-18"
    assert N.record_due("US", _ts(2026, 12, 19, 6, 50), hol) is None      # ET 16:50
    assert N.record_due("XX", _ts(2026, 12, 18, 21, 0), hol) is None


# ── 행·수익률 ───────────────────────────────────────────────────
def _row(date, equity, mv, flow=0.0, bench=None, book="KR", fx=None):
    return N.build_nav_row(book, date, {"equity": equity, "mv": mv, "cash": equity - mv,
                                        "ccy": "KRW" if book == "KR" else "USD"},
                           flows={"ext_flow": flow, "dividend": 0, "interest": 0, "fee": 0,
                                  "n_transfer": 0},
                           bench=bench, n_positions=1, fx_usdkrw=fx)


def test_build_row_exposure_and_unknown_flow():
    r = _row("2026-12-15", 1000.0, 400.0)
    assert r["gross_exposure"] == pytest.approx(0.4) and r["note"] is None
    u = N.build_nav_row("KR", "d", {"equity": 1.0, "mv": 0.0}, flows=None, bench=None,
                        n_positions=0, fx_usdkrw=None)
    assert u["ext_flow"] is None and u["note"] == "flow_unknown"


def test_daily_returns_twr_with_flow_and_exposure_matched():
    rows = [
        _row("2026-12-14", 1000.0, 500.0, bench={"IDX": 100.0}),
        # 입금 500 후 자산 1530 → 운용수익 30 → r = (1530−500)/1000 − 1 = 3%
        _row("2026-12-15", 1530.0, 1000.0, flow=500.0, bench={"IDX": 102.0}),
        _row("2026-12-16", 1500.0, 1000.0, bench={"IDX": 102.0}),
    ]
    d = N.daily_returns(rows, bench_key="IDX")
    assert [x["date"] for x in d] == ["2026-12-15", "2026-12-16"]
    assert d[0]["r"] == pytest.approx(0.03)
    assert d[0]["bench_r"] == pytest.approx(0.02)
    # 노출 매칭: 전일 노출 0.5 × 지수 2% = 1% → 초과 2%
    assert d[0]["active"] == pytest.approx(0.03 - 0.5 * 0.02)
    assert d[1]["r"] == pytest.approx(1500 / 1530 - 1)
    s = N.summarize(d, rf_annual=0.0)
    assert s["twr"] == pytest.approx(1.03 * (1500 / 1530) - 1)
    assert s["bench"] == pytest.approx(0.02)
    assert s["excess"] == pytest.approx(s["twr"] - 0.02)
    assert s["max_drawdown"] == pytest.approx(1500 / 1530 - 1)
    assert s["vol_annual"] is not None and s["sharpe"] is not None


def test_summarize_small_samples():
    assert N.summarize([])["twr"] is None
    one = N.summarize([{"date": "d", "r": 0.01, "bench_r": None, "exposure_prev": None,
                        "active": None}])
    assert one["twr"] == pytest.approx(0.01) and one["vol_annual"] is None
    assert one["exposure_matched_excess"] is None


def test_beta():
    daily = [{"date": str(i), "r": 2 * b, "bench_r": b, "exposure_prev": 1.0, "active": b}
             for i, b in enumerate([0.01, -0.02, 0.015, 0.0])]
    assert N.summarize(daily)["beta"] == pytest.approx(2.0)


def test_total_krw_pairs_previous_us_session_and_nets_exchange():
    kr = [_row("2026-12-15", 1_000_000.0, 0.0), _row("2026-12-16", 862_000.0, 0.0, flow=-138_000.0)]
    us = [_row("2026-12-14", 1000.0, 500.0, book="US", fx=1380.0),
          _row("2026-12-15", 1100.0, 600.0, flow=100.0, book="US", fx=1380.0)]
    tot = N.total_krw(kr, us)
    assert [t["date"] for t in tot] == ["2026-12-15", "2026-12-16"]
    assert tot[0]["us_date"] == "2026-12-14" and tot[1]["us_date"] == "2026-12-15"
    assert tot[0]["equity"] == pytest.approx(1_000_000 + 1000 * 1380)
    # 환전 KR −138,000 / US +100×1380 = 상쇄 → 합산 흐름 0
    assert tot[1]["ext_flow"] == pytest.approx(0.0)
    d = N.daily_returns(tot)
    assert d[0]["r"] == pytest.approx((862_000 + 1100 * 1380) / (1_000_000 + 1000 * 1380) - 1)


# ── 저장 ────────────────────────────────────────────────────────
def test_store_upsert_ignore_then_replace(tmp_path):
    st = Store(tmp_path / "bot.db")
    r = _row("2026-12-15", 1000.0, 400.0, bench={"069500": 80000.0})
    assert st.upsert_nav(r) is True
    assert st.upsert_nav({**r, "equity": 1.0}) is False          # live 는 1회만
    assert st.last_nav("KR")["equity"] == 1000.0
    assert st.upsert_nav({**r, "equity": 2.0, "source": "manual"}, replace=True) is True
    got = st.nav_rows("KR")
    assert len(got) == 1 and got[0]["equity"] == 2.0 and got[0]["bench"] == {"069500": 80000.0}
    assert st.nav_rows("US") == []


# ── 기록기 ──────────────────────────────────────────────────────
def _snap():
    return {"books": {"KR": {"equity": 1_700_000.0, "mv": 900_000.0, "cash": 800_000.0, "ccy": "KRW",
                             "pnl": 12_000.0},
                      "US": {"equity": 1180.0, "mv": 600.0, "cash": 580.0, "ccy": "USD"}},
            "fx": {"USDKRW": 1385.0},
            "items": [{"market": "KR"}, {"market": "KR"}, {"market": "US"}]}


def test_maybe_record_nav_writes_once_after_close(tmp_path):
    st = Store(tmp_path / "bot.db")
    calls = []

    def list_tx(**kw):
        calls.append(kw)
        return [_tx("DEPOSIT", "KR", 300_000, _ts(2026, 12, 18, 12, 0))]

    now = _ts(2026, 12, 18, 20, 15)
    got = R.maybe_record_nav(st, _snap(), now=now, list_tx=list_tx,
                             bench_close=lambda s, b, d: 80_000.0, markets=("KR", "US"))
    assert got == ["KR:2026-12-18"]                                # US 는 아직 마감 전 아님(ET 06:15)
    row = st.last_nav("KR")
    assert row["ext_flow"] == 300_000 and row["n_positions"] == 2
    assert row["bench"] == {"069500": 80_000.0} and row["fx_usdkrw"] == 1385.0
    assert calls[0]["date_to"] == "2026-12-18" and "DEPOSIT" in calls[0]["types"]
    # 같은 날 다시 불러도 기록 안 함
    assert R.maybe_record_nav(st, _snap(), now=now + 300, list_tx=list_tx,
                              bench_close=lambda *a: None) == []
    # 다음 날: 흐름 구간은 직전 기록 시각부터
    nxt = _ts(2026, 12, 21, 20, 20)
    R.maybe_record_nav(st, _snap(), now=nxt, list_tx=lambda **kw: [
        _tx("WITHDRAWAL", "KR", 1000, now - 60),                  # 직전 기록 이전 → 제외
        _tx("WITHDRAWAL", "KR", 2000, now + 600)], bench_close=lambda *a: None, markets=("KR",))
    assert st.last_nav("KR")["date"] == "2026-12-21" and st.last_nav("KR")["ext_flow"] == -2000


def test_maybe_record_nav_flow_failure_marks_unknown(tmp_path):
    st = Store(tmp_path / "bot.db")

    def boom(**kw):
        raise RuntimeError("429")
    got = R.maybe_record_nav(st, _snap(), now=_ts(2026, 12, 19, 7, 30), list_tx=boom,
                             bench_close=lambda *a: None, markets=("US",))
    assert got == ["US:2026-12-18"]
    row = st.last_nav("US")
    assert row["ext_flow"] is None and "flow_unknown" in row["note"] and row["bench"] is None


def test_maybe_record_nav_guards(tmp_path):
    st = Store(tmp_path / "bot.db")
    before = _ts(2026, 12, 18, 15, 0)
    assert R.maybe_record_nav(st, _snap(), now=before, markets=("KR",)) == []
    assert R.maybe_record_nav(st, None, now=_ts(2026, 12, 18, 21, 0)) == []
    assert R.maybe_record_nav(st, _snap(), now=_ts(2026, 12, 18, 21, 0),
                              cfg_raw={"nav": {"enabled": False}}) == []
    assert R.maybe_record_nav(st, {"books": {"KR": {"equity": None}}},
                              now=_ts(2026, 12, 18, 21, 0), markets=("KR",)) == []


def test_nav_cfg_defaults():
    c = R.nav_cfg({})
    assert c["enabled"] and c["bench"] == {"KR": "069500", "US": "SPY"} and c["risk_free_annual"] == 0.0
    assert R.nav_cfg({"nav": {"bench": {"US": "VOO"}}})["bench"]["US"] == "VOO"


# ── 토스 클라이언트 페이징 ──────────────────────────────────────
def test_list_transactions_all_pages_and_cap():
    from src.toss_client import TossClient
    c = TossClient.__new__(TossClient)
    pages = [{"transactions": [{"i": 1}], "hasNext": True, "nextCursor": "a"},
             {"transactions": [{"i": 2}], "hasNext": False, "nextCursor": None}]
    seen = []

    def fake(seq, **kw):
        seen.append(kw.get("cursor"))
        return pages[len(seen) - 1]
    c.list_transactions = fake
    assert c.list_transactions_all(1, types=["DEPOSIT"]) == [{"i": 1}, {"i": 2}]
    assert seen == [None, "a"]
    c.list_transactions = lambda seq, **kw: {"transactions": [], "hasNext": True, "nextCursor": "x"}
    with pytest.raises(RuntimeError):
        c.list_transactions_all(1, max_pages=3)


def test_list_transactions_params():
    from src.toss_client import TossClient
    c = TossClient.__new__(TossClient)
    cap = {}

    def req(key, **kw):
        cap.update(key=key, **kw)
        return {"transactions": [], "hasNext": False}
    c._request = req
    c.list_transactions(7, types=["DEPOSIT", "FEE"], date_from="2026-12-01", date_to="2026-12-18")
    assert cap["key"] == "transactions" and cap["account_seq"] == 7
    assert cap["params"] == {"transactionTypes": "DEPOSIT,FEE", "from": "2026-12-01",
                             "to": "2026-12-18", "limit": 100}


# ── 리포트 ──────────────────────────────────────────────────────
def test_report_build_and_format(tmp_path):
    import importlib.util
    from pathlib import Path
    spec = importlib.util.spec_from_file_location("nav_report", Path("scripts/nav_report.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    st = Store(tmp_path / "bot.db")
    for d, e, b in (("2026-12-15", 1000.0, 100.0), ("2026-12-16", 1010.0, 101.0),
                    ("2026-12-17", 1005.0, 100.5)):
        st.upsert_nav(_row(d, e, 500.0, bench={"069500": b}))
    rep = mod.build_report(st)
    kr = rep["books"]["KR"]["summary"]
    assert kr["n_days"] == 2 and kr["twr"] == pytest.approx(0.005)
    text = mod.format_report(rep)
    assert "[KR]" in text and "노출 매칭 초과" in text and "[US]" in text
