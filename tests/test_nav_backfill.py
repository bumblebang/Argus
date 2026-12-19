"""0-C 2/2 NAV 백필 — 거래일 추정·효과 부호·되감기·복원 행·기준점 오차·lag 선택."""
from datetime import datetime

import pytest

from src.eval import nav as N
from src.eval import nav_backfill as B

HOL = {"KR": {"2026-10-09"}, "US": set()}


def _kst(y, mo, d, h=12, mi=0):
    return datetime(y, mo, d, h, mi, tzinfo=N.KST).timestamp()


def _trade(typ, sym, qty, net, settle, book="KR"):
    return {"transactionType": typ, "marketCountry": book, "symbol": sym, "quantity": str(qty),
            "netAmount": str(net), "settlementDate": settle, "settled": True,
            "transactionTime": f"{settle}T00:15:00+09:00", "isCancellation": False}


def _cash(typ, amt, when, book="KR", cancel=False):
    return {"transactionType": typ, "marketCountry": book, "symbol": None, "quantity": None,
            "netAmount": str(amt), "settlementDate": "x", "settled": True,
            "transactionTime": datetime.fromtimestamp(when, N.KST).isoformat(),
            "isCancellation": cancel}


def test_sub_business_days_skips_weekend_and_holiday():
    assert B.sub_business_days("2026-10-12", 2, HOL["KR"]) == "2026-10-07"   # 금 휴장·주말
    assert B.sub_business_days("2026-10-14", 2, HOL["KR"]) == "2026-10-12"
    assert B.sub_business_days("2026-10-14", 0) == "2026-10-14"


def test_effects_signs_and_trade_date():
    txs = [_trade("BUY", "A", 3, 300, "2026-10-14"), _trade("SELL", "A", 1, 110, "2026-10-15"),
           _cash("DEPOSIT", 1000, _kst(2026, 10, 13, 9)),
           _cash("EXCHANGE_OUT", 500, _kst(2026, 10, 13, 10)),
           _cash("DIVIDEND", 30, _kst(2026, 10, 13, 11)),
           _cash("FEE", 2, _kst(2026, 10, 13, 11)),
           _cash("DEPOSIT", 40, _kst(2026, 10, 13, 11), cancel=True),
           _trade("BUY", "Z", 1, 10, "2026-10-14", book="US")]
    effs = B.effects(txs, "KR", {"KR": 2}, HOL)
    by = {e["type"] + (str(e["cash"]) if e["type"] == "DEPOSIT" else ""): e for e in effs}
    buy = next(e for e in effs if e["type"] == "BUY")
    assert buy["cash"] == -300 and buy["qty"] == {"A": 3.0}
    assert datetime.fromtimestamp(buy["ts"], N.KST).date().isoformat() == "2026-10-12"
    sell = next(e for e in effs if e["type"] == "SELL")
    assert sell["cash"] == 110 and sell["qty"] == {"A": -1.0} and sell["flow"] == 0
    assert by["DEPOSIT1000.0"]["flow"] == 1000
    assert by["DEPOSIT-40.0"]["flow"] == -40                       # 입금 취소 = 유출
    assert next(e for e in effs if e["type"] == "EXCHANGE_OUT")["flow"] == -500
    assert next(e for e in effs if e["type"] == "DIVIDEND")["dividend"] == 30
    assert next(e for e in effs if e["type"] == "FEE")["fee"] == 2
    assert all(e["type"] != "BUY" or "Z" not in e["qty"] for e in effs)   # 다른 장부 제외
    assert [e["ts"] for e in effs] == sorted(e["ts"] for e in effs)


def test_state_at_rewinds_from_now():
    effs = [{"ts": 10.0, "cash": -300.0, "qty": {"A": 3.0}},
            {"ts": 20.0, "cash": 110.0, "qty": {"A": -1.0}}]
    now_cash, now_qty = 810.0, {"A": 2.0}
    assert B.state_at(25, effs, now_cash, now_qty, 30) == (810.0, {"A": 2.0})
    assert B.state_at(15, effs, now_cash, now_qty, 30) == (700.0, {"A": 3.0})
    assert B.state_at(5, effs, now_cash, now_qty, 30) == (1000.0, {})


def test_reconstruct_rows_equity_flows_and_bench():
    # 10-12(월) 매수 A 3주@100, 10-13 입금 1000, 10-14 A 1주 매도@110. 현재 = 10-14 이후.
    txs = [_trade("BUY", "A", 3, 300, "2026-10-14"),           # 거래일 10-12
           _cash("DEPOSIT", 1000, _kst(2026, 10, 13, 9)),
           _trade("SELL", "A", 1, 110, "2026-10-16")]          # 거래일 10-14
    effs = B.effects(txs, "KR", {"KR": 2}, HOL)
    now = _kst(2026, 10, 15, 9)
    closes = {"A": {"2026-10-12": 100.0, "2026-10-13": 105.0, "2026-10-14": 110.0},
              "IDX": {"2026-10-12": 50.0, "2026-10-13": 51.0, "2026-10-14": 51.0}}
    rows = B.reconstruct("KR", ["2026-10-12", "2026-10-13", "2026-10-14"], effs,
                         cash_now=1810.0, qty_now={"A": 2.0}, now_ts=now, closes=closes,
                         bench_symbol="IDX")
    assert [r["equity"] for r in rows] == pytest.approx([700 + 300, 1700 + 315, 1810 + 220])
    assert rows[0]["note"] == "baseline" and rows[0]["source"] == "backfill"
    assert rows[1]["ext_flow"] == 1000 and rows[2]["ext_flow"] == 0
    assert rows[1]["bench"] == {"IDX": 51.0}
    d = N.daily_returns(rows, bench_key="IDX")
    assert d[0]["r"] == pytest.approx((2015 - 1000) / 1000 - 1)


def test_reconstruct_marks_missing_close_and_carries_forward():
    effs = []
    rows = B.reconstruct("KR", ["2026-10-13", "2026-10-14"], effs, cash_now=100.0,
                         qty_now={"A": 1.0, "B": 2.0}, now_ts=_kst(2026, 10, 15),
                         closes={"A": {"2026-10-12": 10.0}}, bench_symbol=None)
    assert rows[0]["equity"] == 110.0                          # A 직전 종가 이월
    assert "missing_close:B" in rows[1]["note"]


def test_anchor_errors_and_pick_lag():
    txs = [_trade("BUY", "A", 1, 100, "2026-10-14")]         # 실제 거래일 10-12 (T+2)
    now = _kst(2026, 10, 20)
    anchors = [(_kst(2026, 10, 12, 18), 900.0), (_kst(2026, 10, 9, 18), 1000.0),
               (_kst(2026, 10, 13, 18), 900.0)]
    lag, st = B.pick_lag("KR", txs, anchors, cash_now=900.0, qty_now={"A": 1.0},
                         now_ts=now, holidays=HOL)
    assert lag == 2 and st["mae"] == 0
    bad = B.anchor_errors(anchors, B.effects(txs, "KR", {"KR": 0}, HOL), cash_now=900.0,
                          qty_now={"A": 1.0}, now_ts=now)
    assert bad["max_abs"] == 100.0 and bad["n"] == 3
    assert B.anchor_errors([], [], cash_now=0, qty_now={}, now_ts=0)["n"] == 0


def test_record_ts_matches_live_recorder():
    t = B.record_ts("KR", "2026-12-18")
    assert N.record_due("KR", t, {"KR": set()}) == "2026-12-18"
    assert N.record_due("KR", t - 60, {"KR": set()}) is None
    u = B.record_ts("US", "2026-12-18")
    assert N.record_due("US", u, {"US": set()}) == "2026-12-18"
