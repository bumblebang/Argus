"""판정 이력에 당시 적정가 밴드·지표·재무가 남는지."""
import json

from src.value_scan import STANCE_HISTORY_NAME, _judgment_inputs, load_watchlist, run_scan
from tests.test_value_scan import TestRunScan, _cfg, _ok_llm


def test_inputs_drop_missing_and_keep_zero():
    out = _judgment_inputs({"fair_low_pct": 0.0, "fair_high_pct": None},
                           {"price": 1, "drawdown_1y_pct": -30.0, "ret_60d_pct": None},
                           {"pb": 0.4, "pe_trailing": None, "roe": 0.0})
    assert out == {"fair_low_pct": 0.0, "metrics": {"drawdown_1y_pct": -30.0},
                   "fundamentals": {"pb": 0.4, "roe": 0.0}}
    assert _judgment_inputs({}, {}, None) == {}


def test_scan_writes_band_and_metrics_matching_watchlist(tmp_path):
    kw = TestRunScan()._setup(tmp_path)
    run_scan(_cfg(), _ok_llm(), limit=2, **kw)
    wl = load_watchlist(kw["watchlist_path"])
    rows = [json.loads(x) for x in
            (tmp_path / STANCE_HISTORY_NAME).read_text(encoding="utf-8").splitlines()]
    assert len(rows) == 2
    for r in rows:
        e = wl[r["symbol"]]
        assert (r["fair_low_pct"], r["fair_high_pct"]) == (10, 30)
        assert r["ts"] == e["ts"] and r["price"] == e["metrics"]["price"]
        assert r["metrics"]["drawdown_1y_pct"] == e["metrics"]["drawdown_1y_pct"]
