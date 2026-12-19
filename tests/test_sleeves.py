"""0-D 슬리브 기여 — 판정 규칙·시점 귀속·일별 손익 대사·실현·요약."""
from datetime import datetime

import pytest

from src.eval import nav as N
from src.eval import nav_backfill as B
from src.eval import sleeves as S

HOL = {"KR": set(), "US": set()}


def _kst(y, mo, d, h=12):
    return datetime(y, mo, d, h, tzinfo=N.KST).timestamp()


def _trade(typ, sym, qty, net, settle):
    return {"transactionType": typ, "marketCountry": "KR", "symbol": sym, "quantity": str(qty),
            "netAmount": str(net), "settlementDate": settle, "isCancellation": False}


def test_sleeve_of_rules():
    assert S.sleeve_of("value", {"horizon": "position"}) == "value"
    assert S.sleeve_of("macd", '{"horizon": "close_scan"}') == "close_scan"
    assert S.sleeve_of("macd", {"horizon": "swing"}) == "brain"
    assert S.sleeve_of(None, {"source": "reconcile_adopted"}) == "other"
    assert S.sleeve_of("ma_crossover", "not json") == "brain"


def test_sleeve_map_picks_latest_opened_with_slack():
    m = S.SleeveMap([
        {"symbol": "A", "opened_at": _kst(2026, 10, 1), "strategy": "macd", "meta": {"horizon": "swing"}},
        {"symbol": "A", "opened_at": _kst(2026, 10, 10, 8), "strategy": "value", "meta": {}},
    ])
    assert m.at("A", _kst(2026, 9, 1)) == "other"
    assert m.at("A", _kst(2026, 10, 5)) == "brain"
    assert m.at("A", _kst(2026, 10, 9, 12)) == "value"      # 여유 1일 안
    assert m.at("B", _kst(2026, 10, 5)) == "other"


def _scenario():
    # 10-12 brain A 3주 매수@100(300), 10-13 value B 2주 매수@50(100), 10-14 A 1주 매도 110.
    txs = [_trade("BUY", "A", 3, 300, "2026-10-14"), _trade("BUY", "B", 2, 100, "2026-10-15"),
           _trade("SELL", "A", 1, 110, "2026-10-16"),
           {"transactionType": "DIVIDEND", "marketCountry": "KR", "symbol": None,
            "netAmount": "7", "transactionTime": "2026-10-14T09:00:00+09:00",
            "isCancellation": False}]
    effs = B.effects(txs, "KR", {"KR": 2}, HOL)
    smap = S.SleeveMap([
        {"symbol": "A", "opened_at": _kst(2026, 10, 12, 9), "strategy": "macd", "meta": {"horizon": "swing"}},
        {"symbol": "B", "opened_at": _kst(2026, 10, 13, 9), "strategy": "value", "meta": {}},
    ])
    closes = {"A": {"2026-10-09": 100.0, "2026-10-12": 100.0, "2026-10-13": 104.0, "2026-10-14": 112.0},
              "B": {"2026-10-13": 55.0, "2026-10-14": 52.0}}
    dates = ["2026-10-09", "2026-10-12", "2026-10-13", "2026-10-14"]
    # 현재: 현금 1000−300−100+110+7 = 717, A 2주, B 2주
    kw = dict(cash_now=717.0, qty_now={"A": 2.0, "B": 2.0}, now_ts=_kst(2026, 10, 20),
              closes=closes, smap=smap)
    return effs, dates, kw


def test_sleeve_daily_pnl_realized_and_reconciles():
    effs, dates, kw = _scenario()
    rows = S.sleeve_daily("KR", dates, effs, **kw)
    get = {(r["date"], r["sleeve"]): r for r in rows}
    assert get[("2026-10-09", "brain")]["pnl"] == 0 and ("2026-10-09", "income") not in get
    assert get[("2026-10-12", "brain")]["pnl"] == pytest.approx(0.0)      # 300 매수, 평가 300
    assert get[("2026-10-13", "brain")]["pnl"] == pytest.approx(12.0)     # 3×(104−100)
    assert get[("2026-10-13", "value")]["pnl"] == pytest.approx(10.0)     # 2×55 − 100
    # 10-14: A 1주 110 매도 + 2×112 − 3×104 = 110 + 224 − 312
    assert get[("2026-10-14", "brain")]["pnl"] == pytest.approx(22.0)
    assert get[("2026-10-14", "brain")]["realized"] == pytest.approx(10.0)   # 110 − 100
    assert get[("2026-10-14", "brain")]["cost_basis"] == pytest.approx(200.0)
    assert get[("2026-10-14", "value")]["mv"] == pytest.approx(104.0)
    assert get[("2026-10-14", "income")]["pnl"] == pytest.approx(7.0)
    assert all(abs(r["pnl"]) < 1e-9 for r in rows if r["sleeve"] == "residual")


def test_residual_flags_equity_mismatch_and_flows():
    effs, dates, kw = _scenario()
    eq = {"2026-10-09": 1000.0, "2026-10-12": 1000.0, "2026-10-13": 1022.0,
          "2026-10-14": 1045.0 + 500.0}                    # 10-14 에 500 입금이 있었다고 가정
    rows = S.sleeve_daily("KR", dates, effs, equity=eq, flows={"2026-10-14": 500.0}, **kw)
    res = {r["date"]: r["pnl"] for r in rows if r["sleeve"] == "residual"}
    assert res["2026-10-14"] == pytest.approx(0.0)
    eq["2026-10-14"] += 3.0
    rows = S.sleeve_daily("KR", dates, effs, equity=eq, flows={"2026-10-14": 500.0}, **kw)
    res = {r["date"]: r["pnl"] for r in rows if r["sleeve"] == "residual"}
    assert res["2026-10-14"] == pytest.approx(3.0)


def test_summarize_contrib_sums_to_daily_return():
    effs, dates, kw = _scenario()
    rows = S.sleeve_daily("KR", dates, effs, **kw)
    nav_rows = B.reconstruct("KR", dates, effs, bench_symbol=None, **{
        k: v for k, v in kw.items() if k != "smap"})
    eq = {r["date"]: r["equity"] for r in nav_rows}
    s = S.summarize(rows, equity=eq, bench_ret={"2026-10-13": 0.01, "2026-10-14": 0.0})
    total = sum(v["contrib"] for k, v in s.items() if k != "_check")
    daily = N.daily_returns(nav_rows)
    assert total == pytest.approx(sum(d["r"] for d in daily))
    assert s["brain"]["realized"] == pytest.approx(10.0)
    assert s["brain"]["avg_cost_basis"] == pytest.approx((0 + 300 + 300 + 200) / 4)
    # 10-13 brain: 12/1000 − (300/1000)×0.01
    assert s["brain"]["exposure_matched_excess"] == pytest.approx(
        12 / 1000 - 0.003 + 22 / eq["2026-10-13"])
    assert s["_check"]["max_abs_residual"] < 1e-9


def test_store_sleeve_roundtrip(tmp_path):
    from src.engine.store import Store
    st = Store(tmp_path / "b.db")
    rows = [{"date": "2026-10-14", "book": "KR", "sleeve": "value", "pnl": 1.0, "realized": 0.0,
             "cost_basis": 2.0, "mv": 3.0, "n": 1, "source": "backfill"}]
    assert st.upsert_sleeves(rows) == 1
    rows[0]["pnl"] = 5.0
    st.upsert_sleeves(rows)
    got = st.sleeve_rows("KR")
    assert len(got) == 1 and got[0]["pnl"] == 5.0 and got[0]["created_at"]
    assert st.upsert_sleeves([]) == 0
