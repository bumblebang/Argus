"""멈춘 값 감지 + 시황 병합·시장폭·24시간 시장 등락 회귀(2027-01-01 발견분)."""
import json
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from src.datasources import krx_market as KM
from src.datasources.base import SourceContext
from src.datasources.fear_greed import apply_kr_rating
from src.datasources.markets import _closes_with_time, _yahoo_market
from src.frozen_inputs import LIMIT_DAYS, frozen_reasons, multiples_reasons, observe
from src.market_state import MarketState
from src.ops_playbook import actions_for

KST = ZoneInfo("Asia/Seoul")
MON = datetime(2027, 1, 4, 10, 0, tzinfo=KST)


def _ms(px, **extra):
    return {"markets": {"KOSPI": {"last": px, "asof": "x", **extra}}}


def _run(days, make, start=MON):
    st = {}
    for i in range(days):
        t = start + timedelta(days=i)
        st = observe(st, make(i), t.timestamp())
        st = observe(st, make(i), (t + timedelta(hours=3)).timestamp())   # 같은 날 재관측
    return st


# ── 감지기 ───────────────────────────────────────────────────────
def test_frozen_key_is_reported_while_neighbours_move():
    # 평일 7일째(다음 주 화요일)에 울린다 — 주말은 세지 않는다.
    make = lambda i: _ms(5000 + i, chg_session=0.0208)
    assert frozen_reasons(_run(8, make)) == []
    r = frozen_reasons(_run(9, make))
    assert r == ["멈춘 시황 값: markets.KOSPI.chg_session=0.0208(01-04부터)"]
    assert LIMIT_DAYS == 7
    assert frozen_reasons(_run(11, make)) == r          # 문구가 날마다 바뀌지 않는다
    assert any("MarketState.merge" in a for a in actions_for(r, brain_mode="ok"))


def test_any_change_resets_the_count():
    st = _run(9, lambda i: _ms(5000))
    assert frozen_reasons(st)
    st = observe(st, _ms(5001), (MON + timedelta(days=9)).timestamp())
    assert frozen_reasons(st) == []


def test_normal_constants_do_not_alarm():
    ms = {"regime": {"US": {"n": 2, "breadth_above_ma20": 1.0, "label": "risk_on"}},
          "sentiment": {"fear_greed": {"stale": False, "components": {
              "market_volatility_vix": 50.0, "stock_price_breadth": 0.0}}},
          "flows_market": {"KOSPI": {"foreign_net_p90": 1e12}},
          "macro": {"fed_funds": 3.88}}
    assert frozen_reasons(_run(20, lambda i: ms)) == []


def test_stale_flag_stuck_on_is_reported():
    st = _run(9, lambda i: {"sentiment": {"fear_greed": {"score": 40 + i, "stale": True}}})
    assert "fear_greed.stale" in frozen_reasons(st)[0]


def test_multiples_alarm_uses_latest_valued_at():
    wl = {"A": {"market": "KR", "fundamentals": {"valued_at": "2027-01-04"}},
          "B": {"market": "KR", "fundamentals": {"pb": 1}},
          "C": {"market": "US", "fundamentals": {"valued_at": "2027-03-01"}}}
    assert multiples_reasons(wl, (MON + timedelta(days=5)).timestamp()) == []
    assert "2027-01-04" in multiples_reasons(wl, (MON + timedelta(days=6)).timestamp())[0]
    assert multiples_reasons({"B": wl["B"]}, MON.timestamp()) == []       # 첫 재계산 전


def test_alert_check_keeps_state_between_runs(tmp_path, monkeypatch):
    from scripts import alert_check as A
    f = tmp_path / "ms.json"
    monkeypatch.setattr(A, "MARKET_STATE", f)
    monkeypatch.setattr(A, "VALUE_WATCHLIST", tmp_path / "wl.json")
    monkeypatch.setattr(A, "FROZEN_STATE", tmp_path / "state" / "frozen.json")
    assert A._frozen_reasons(MON.timestamp()) == []
    for i in range(9):
        f.write_text(json.dumps(_ms(5000 + i, chg_session=0.0208)), encoding="utf-8")
        r = A._frozen_reasons((MON + timedelta(days=i)).timestamp())
    assert "chg_session" in r[0]


# ── 병합: 더는 만들지 않는 키가 남지 않는다 ───────────────────────
def test_merge_drops_keys_the_source_no_longer_makes():
    s = MarketState(
        markets={"KOSPI": {"last": 1, "chg_session": 0.0208}, "BTC": {"last": 9}},
        sentiment={"vix": 17, "fear_kr": {"score": 50, "score_pct": 99.6},
                   "fear_greed": {"score": 40, "stale": True}})
    s.merge({"markets": {"KOSPI": {"last": 2}},
             "sentiment": {"fear_kr": {"score": 55}, "fear_greed": {"score": 41}}})
    assert s.markets == {"KOSPI": {"last": 2}, "BTC": {"last": 9}}   # 조회 실패 항목은 직전값
    assert s.sentiment == {"vix": 17, "fear_kr": {"score": 55}, "fear_greed": {"score": 41}}


def test_merge_keeps_krx_breadth_across_intraday_refresh():
    s = MarketState(regime={"KR": {"label": "risk_on", "breadth_up_pct": 0.0, "ts": 1}})
    s.merge({"regime": {"KR": {"label": "neutral", "n": 2}}})
    s.merge({"regime": {"KR": {"krx_breadth": {"date": "2026-12-30", "breadth_up_pct": 0.6}}}})
    assert s.regime["KR"] == {"label": "neutral", "n": 2,
                              "krx_breadth": {"date": "2026-12-30", "breadth_up_pct": 0.6}}
    s.merge({"regime": {"KR": {"label": "risk_off", "n": 2}}})
    assert s.regime["KR"]["label"] == "risk_off"
    assert s.regime["KR"]["krx_breadth"]["breadth_up_pct"] == 0.6


def test_merge_still_enriches_other_slots():
    s = MarketState(flows={"005930": {"foreign_net": 1, "foreign_hold_ratio": "45%"}})
    s.merge({"flows": {"005930": {"foreign_net": 2}}})
    assert s.flows["005930"] == {"foreign_net": 2, "foreign_hold_ratio": "45%"}


# ── 국내 시장폭: 장전 '-' 를 보합으로 세지 않는다 ──────────────────
class _Krx:
    def __init__(self, by_day):
        self.by_day, self.asked = by_day, []

    def get_rows(self, bld, *, mktId, trdDd, **kw):
        self.asked.append(trdDd)
        return self.by_day.get(trdDd, [{"FLUC_TP_CD": "0", "FLUC_RT": "-"}] * 60)


@pytest.fixture
def krx(monkeypatch):
    class _D(date):
        @classmethod
        def today(cls):
            return cls(2027, 1, 4)                        # 월요일 08:30 배치
    monkeypatch.setattr(KM, "date", _D)
    store = {}
    monkeypatch.setattr(KM, "cache_get", lambda slot, d: store.get(d))
    monkeypatch.setattr(KM, "cache_put", lambda slot, d, v: store.__setitem__(d, v))
    rows = ([{"FLUC_TP_CD": "1", "FLUC_RT": "1.07"}] * 30
            + [{"FLUC_TP_CD": "2", "FLUC_RT": "-2.10"}] * 15
            + [{"FLUC_TP_CD": "3", "FLUC_RT": "0.00"}] * 5)
    client = _Krx({"20261230": rows})
    monkeypatch.setattr(KM, "connect", lambda **k: client)
    return client, store


def test_breadth_uses_last_day_with_trades(krx):
    client, store = krx
    store["20270104"] = {"breadth_up_pct": 0.0, "n_up": 0, "n_down": 0, "n_flat": 2775}  # 옛 캐시
    out = KM.KrxBreadthSource().fetch(SourceContext())["regime"]["KR"]["krx_breadth"]
    assert out["date"] == "2026-12-30" and out["breadth_up_pct"] == 0.6
    assert (out["n_up"], out["n_down"], out["n_flat"]) == (60, 30, 10)
    assert "20270102" not in client.asked                 # 주말은 묻지 않는다
    n = len(client.asked)
    again = KM.KrxBreadthSource().fetch(SourceContext())["regime"]["KR"]["krx_breadth"]
    assert again == out and "20261230" not in client.asked[n:]   # 확정된 날은 캐시


def test_breadth_today_is_not_cached_as_final(krx):
    client, store = krx
    client.by_day["20270104"] = [{"FLUC_RT": "3.0"}] * 60
    out = KM.KrxBreadthSource().fetch(SourceContext())["regime"]["KR"]["krx_breadth"]
    assert out["date"] == "2027-01-04" and out["breadth_up_pct"] == 1.0
    assert "20270104" not in store


def test_breadth_without_any_trading_day_returns_nothing(krx):
    krx[0].by_day.clear()
    assert KM.KrxBreadthSource().fetch(SourceContext()) == {}


# ── 24시간 시장: 오늘 봉과 현재가를 두 번 세지 않는다 ──────────────
@pytest.mark.parametrize("name,sym,bar_utc,now_utc", [
    ("BTC", "BTC-USD", "2027-01-01T00:00", "2027-01-01T09:34"),
    ("USDKRW", "KRW=X", "2027-01-01T00:00", "2027-01-01T08:30"),
    ("USDKRW", "KRW=X", "2026-07-30T23:00", "2026-07-31T08:30"),   # 런던 서머타임
])
def test_round_the_clock_markets_compare_with_yesterday(name, sym, bar_utc, now_utc):
    bar, now = (int(datetime.fromisoformat(x + "+00:00").timestamp()) for x in (bar_utc, now_utc))
    res = {"timestamp": [bar - 86400, bar],
           "indicators": {"quote": [{"close": [100.0, 103.0]}]},
           "meta": {"regularMarketTime": now, "regularMarketPrice": 103.0}}
    pairs = _closes_with_time(res, market=_yahoo_market(name, sym))
    assert [p for _, p in pairs] == [100.0, 103.0]


def test_kr_fear_note_does_not_claim_history_when_absolute():
    kr = apply_kr_rating({"score": 55.4, "score_pct": 99.6}, [50.0] * 5)
    assert kr["rating_basis"] == "absolute" and "score_pct" not in kr
