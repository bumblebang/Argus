"""종목코드 → 시장 판정 일원화 + 갭 스캔의 보유 시장."""
from pathlib import Path

import pytest

from src.symbols import is_kr_code, market_of_code

ROOT = Path(__file__).resolve().parents[1]
NEW_KR = ["0126Z0", "0158J0", "0091L0", "0035S0", "0220WL"]
OLD_KR = ["005930", "000660", "00104K"]
US = ["AAPL", "BRK.B", "BRK-B", "F", "RDDT", "GOOGL", "BF.B"]


@pytest.mark.parametrize("sym", NEW_KR + OLD_KR)
def test_kr_codes(sym):
    assert is_kr_code(sym) and market_of_code(sym) == "KR"


@pytest.mark.parametrize("sym", US + ["", None, "^KS11", "KRW=X", "319660_dup", "12345", "0126z0"])
def test_not_kr_codes(sym):
    assert not is_kr_code(sym) and market_of_code(sym) == "US"


def test_same_result_as_old_rule_for_existing_symbols():
    """기존 6자리 숫자 코드와 미국 티커의 분류는 바뀌지 않는다."""
    for s in ["005930", "000660", "247540", *US]:
        assert is_kr_code(s) == (s.isdigit() and len(s) == 6)


def test_every_caller_agrees_on_new_codes():
    from src.agents.context import classify_news_item, infer_market_from_symbol
    from src.agents.serve_policy import _market_hint_from_wake, select_scan_candidates
    from src.datasources.finnhub import select_us_news_symbols
    from src.eval.labels import symbol_market
    for s in NEW_KR:
        assert symbol_market(s) == "KR"
        assert infer_market_from_symbol(s) == "KR"
        assert classify_news_item({"symbol": s}) == "KR"
        assert _market_hint_from_wake(None, s) == "KR"
        assert select_scan_candidates([], held=[s])[0]["market"] == "KR"
        assert select_us_news_symbols([s, "AAPL"], max_n=5) == ["AAPL"]


def test_yahoo_ticker_for_new_codes():
    from src.datasources.history import to_yahoo
    assert to_yahoo("0126Z0", "KR") == "0126Z0.KS"
    assert to_yahoo("0126Z0", "KR", info_cache={"0126Z0": {"market": "KOSDAQ"}}) == "0126Z0.KQ"
    assert to_yahoo("005930", "KR") == "005930.KS"
    for s in ("AAPL", "^KS11", "KRW=X"):
        assert to_yahoo(s, "US") == s and to_yahoo(s, "KR") == s


def test_no_scattered_kr_code_rule():
    """같은 판정을 다른 파일에 다시 적지 않는다."""
    hits = []
    for base in ("src", "scripts"):
        for p in (ROOT / base).rglob("*.py"):
            for i, ln in enumerate(p.read_text(encoding="utf-8").splitlines(), 1):
                if "isdigit()" in ln and "== 6" in ln:
                    hits.append(f"{p.name}:{i}")
    assert hits == []


# ── 갭 스캔(국장) ────────────────────────────────────────────────────────
@pytest.fixture
def gap(monkeypatch):
    import src.gap_decline_pool as gdp
    monkeypatch.setattr(gdp, "trading_date", lambda m, ts=None: "2026-12-28")
    data = {"_meta": {"pool_date": "2026-12-28"}, "KR": [{"symbol": "085620"}]}

    def run(held, market_fn=None, universe=()):
        return gdp.items_for_gap_scan("gap_rebound_scan", universe_items=list(universe),
                                      held=held, gap_data=data, market_fn=market_fn)
    return run


def test_gap_scan_drops_us_holdings(gap):
    book = {"RDDT": "US", "024110": "KR", "0126Z0": "KR"}
    out = gap(["RDDT", "024110", "0126Z0"], market_fn=book.get)
    assert [(i["symbol"], i["market"]) for i in out] == [
        ("085620", "KR"), ("024110", "KR"), ("0126Z0", "KR")]


def test_gap_scan_uses_universe_row_or_code_when_ledger_is_silent(gap):
    uni = [{"symbol": "AMKR", "market": "US"}, {"symbol": "005930"}]
    out = gap(["AMKR", "IAG", "005930", "000660"], market_fn=lambda s: None, universe=uni)
    assert [i["symbol"] for i in out] == ["085620", "005930", "000660"]
    assert all(i["market"] == "KR" for i in out)
