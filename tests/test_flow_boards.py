"""환경판·전망판·민감도 계산과 알림 — 방향·위치·분해가 말과 맞는지, 같은 알림이 되풀이되지 않는지."""
import json
import math
from datetime import date, datetime, timedelta, timezone

import pytest

from src.flow import board as B
from src.flow import collect as C
from src.flow import links as L
from src.flow import macro as M
from src.flow import outlook as O
from src.flow.store import FlowStore
from src.flow.universe import Sym

DAY = date(2027, 1, 2)
NOW = datetime(2027, 1, 2, 12, 0, tzinfo=timezone.utc).timestamp()


@pytest.fixture
def st(tmp_path):
    with FlowStore(tmp_path / "flow.db") as s:
        yield s


# ── 환경판 ──────────────────────────────────────────────────────────────
def _daily(fn, years=11):
    n = 365 * years
    return [((DAY - timedelta(days=n - i)), fn(n - i)) for i in range(n + 1)]


def _row(kind="rate", fn=M._raw, **kw):
    return M.Row("x", "금리", "지표", kind, ("x",), fn, "", **kw)


def _wobble(ago):                                       # 평소 한 달에 ±0.2 안팎 움직이는 지표
    return 0.2 * math.sin(ago / 17.0)


@pytest.mark.parametrize("extra,word", [
    (lambda a: 0.0, "제자리"),
    (lambda a: -a / 91 if a < 91 else -1.0, "오르는 중"),
    (lambda a: a / 91 if a < 91 else 1.0, "내리는 중"),
    (lambda a: (-a / 30 if a < 30 else -1.0 + (a - 30) / 30 * 1.0 if a < 60 else 0.0) * 2, "최근 오르기 시작"),
    (lambda a: a / 60 if a < 30 else 0.5 - (a - 30) / 61 * 3 if a < 91 else -2.5, "오르다 최근 꺾임")])
def test_trend_words(extra, word):
    base = _wobble(0)
    pts = _daily(lambda a: 4.0 + (_wobble(a) if a > 120 else base) + extra(a))
    assert M.read_row(_row(), [pts], today=DAY)["trend"] == word


def test_changes_and_place_in_ten_years():
    pts = _daily(lambda a: 5.0 - a / 1000)                # 꾸준히 올라 지금이 가장 높다
    r = M.read_row(_row(), [pts], today=DAY)
    assert r["m1"] == pytest.approx(0.030) and r["m3"] == pytest.approx(0.091) and r["m12"] == pytest.approx(0.365)
    assert r["pct"] == 100 and r["years"] == 10 and r["from_high"] is None
    p = M.read_row(_row("price"), [_daily(lambda a: 100.0 if a != 50 else 125.0)], today=DAY)
    assert p["pct"] is None and p["from_high"] == pytest.approx(-20) and p["m1"] == 0


def test_short_history_is_labelled_honestly():
    r = M.read_row(_row(), [_daily(lambda a: 3.0 + a % 7, years=3)], today=DAY)
    assert r["years"] == 3


def test_monthly_yoy_and_steps():
    pts = [(date(2024 + (m // 12), m % 12 + 1, 1), 100.0 * 1.01 ** m) for m in range(35)]
    r = M.read_row(_row("yoy", M._yoy, monthly=True), [pts], today=DAY)
    assert r["value"] == pytest.approx((1.01 ** 12 - 1) * 100) and r["date"] == "2026-11-01"
    s = M.read_row(_row("count", M._step, monthly=True), [pts], today=DAY)
    assert s["value"] == pytest.approx(pts[-1][1] - pts[-2][1])


def test_board_uses_only_what_was_known_then(st):
    days = [(d.isoformat(), 4.0) for d, _ in _daily(lambda a: 0, years=3)]
    st.add_series("us_10y", days, now=NOW - 9999)
    st.add_series("us_10y", [(days[-1][0], 9.0)], now=NOW)
    get = lambda **k: {r["key"]: r["value"] for r in M.read_board(st, today=DAY, **k)}      # noqa: E731
    assert get()["us_10y"] == 9.0 and get(known_at=NOW - 5000)["us_10y"] == 4.0


def test_credit_warning_only_when_high():
    row = {"key": "us_baa_spread", "label": "미국 BAA 회사채 금리차", "value": 2.5, "years": 10}
    assert M.warnings([{**row, "pct": 79}]) == [] and M.warnings([{**row, "pct": None}]) == []
    w = M.warnings([{**row, "pct": 91}])
    assert len(w) == 1 and "상위 9%" in w[0]["text"] and "2013년" in w[0]["basis"]


def test_every_board_row_has_a_collected_series():
    from src.flow.sources import SERIES
    assert {i for r in M.BOARD for i in r.inputs} <= set(SERIES)
    assert len({r.key for r in M.BOARD}) == len(M.BOARD)


# ── 전망판 ──────────────────────────────────────────────────────────────
def _est(symbol="SFM", asof=DAY, **kw):
    return {"asof": asof.isoformat(), "symbol": symbol, "source": "yahoo", "horizon": "Y", "fiscal_end": "2027-12-31",
            "market": "US", "rel": "+1y", "eps": 4.17, "eps_7d": 4.17, "eps_30d": 4.2, "eps_60d": 5.0, "eps_90d": 5.95,
            "analysts": 13, "up_30d": 0, "down_30d": 10, "learned_at": NOW, **kw}


def _rev(st, **kw):
    st.add_estimates([_est(**kw)])
    return O.revisions(st, today=DAY)[kw.get("symbol", "SFM")]


def test_cut_rule(st):
    r = _rev(st)
    assert r.chg90 == pytest.approx(-0.299, abs=1e-3) and r.cut
    assert not _rev(st, analysts=2).cut                                   # 분석가 부족
    assert not _rev(st, eps_90d=4.6).cut                                  # −9.3%
    bad = _rev(st, eps=3.0, eps_30d=4.2, down_30d=2)                      # 한 달 −29%인데 13명 중 2명만 움직임
    assert bad.suspect and not bad.cut
    assert _rev(st, eps=3.0, eps_30d=4.2, down_30d=4).cut


def test_loss_making_keeps_direction(st):
    assert _rev(st, eps=-0.8, eps_30d=-0.75, eps_90d=-0.5).chg90 == pytest.approx(-0.6)
    assert _rev(st, eps=-0.2, eps_30d=-0.22, eps_90d=-0.5).chg90 == pytest.approx(0.6)


def test_tiny_base_is_not_a_cut(st):
    st.add_consensus([{"asof": DAY.isoformat(), "symbol": "SFM", "source": "yahoo", "market": "US", "price": 50.0,
                       "learned_at": NOW}])
    r = _rev(st, eps=0.05, eps_30d=0.05, eps_90d=0.2)
    assert r.tiny and not r.cut


def test_old_estimates_are_ignored(st):
    st.add_estimates([_est(asof=DAY - timedelta(days=8))])
    assert O.revisions(st, today=DAY) == {}


def test_wise_compares_our_own_history(st):
    def rows(asof, eps):
        return [{"asof": asof.isoformat(), "symbol": "000001", "source": "wise", "horizon": "Y", "fiscal_end": f,
                 "market": "KR", "eps": e, "learned_at": NOW} for f, e in
                (("2026-12-31", 900.0), ("2027-12-31", eps), ("2028-12-31", 2000.0))]
    st.add_estimates(rows(DAY, 800.0))
    assert O.revisions(st, today=DAY)["000001"].chg90 is None              # 아직 쌓인 과거가 없다
    st.add_estimates(rows(DAY - timedelta(days=93), 1000.0))
    st.add_targets([{"symbol": "000001", "source": "wise", "firm": f, "date": "2026-12-01", "market": "KR",
                     "prior": None, "current": 1.0, "learned_at": NOW, "backfill": 0} for f in "가나다"])
    r = O.revisions(st, today=DAY)["000001"]
    assert r.chg90 == pytest.approx(-0.2) and r.analysts == 3 and r.cut
    st.add_estimates([_est("000001", market="KR", eps=1.0, eps_90d=1.0)])  # 야후 값이 있으면 그쪽
    assert O.revisions(st, today=DAY)["000001"].source == "yahoo"


def _tgt(firm, day, prior, cur, symbol="LRCX"):
    return {"symbol": symbol, "source": "yahoo", "firm": firm, "date": day, "market": "US", "prior": prior,
            "current": cur, "learned_at": NOW, "backfill": 0}


def test_target_moves_chain_each_firm_and_drop_splits(st):
    st.add_targets([_tgt("A", "2026-10-20", 400.0, 350.0), _tgt("A", "2026-12-20", 350.0, 200.0),   # 400→200
                    _tgt("B", "2026-07-01", None, 300.0), _tgt("B", "2026-12-01", None, 300.0),     # 앞선 기록으로 잇기
                    _tgt("C", "2026-12-08", 2250.0, 281.0),                                         # 8:1 분할
                    _tgt("D", "2026-12-08", None, 100.0)])                                          # 비교할 값 없음
    m = O.target_moves(st, today=DAY)["LRCX"]
    assert m.firms == 2 and m.cuts == 1 and m.raises == 0
    assert m.change == pytest.approx(math.sqrt(0.5) - 1)


@pytest.mark.parametrize("target,eps,label", [
    (-0.40, -0.30, "이익 전망이 내려감"), (-0.33, 0.01, "이익은 그대로, 배수만 낮춤"),
    (-0.33, 0.04, "이익 전망은 올랐는데 목표가는 내려감"), (-0.30, -0.05, "이익과 배수를 함께 낮춤"),
    (-0.01, -0.20, "목표가 거의 그대로"), (0.30, 0.25, "이익 전망이 올라감"),
    (0.30, -0.10, "이익 전망은 내려갔는데 목표가는 올라감"), (0.30, 0.0, "이익은 그대로, 배수만 높임")])
def test_split_target(target, eps, label):
    rev = O.Revision("X", "US", "yahoo", "", "", 10 * (1 + eps), chg90=eps, eps_90d=10.0, analysts=5)
    s = O.split_target(rev, O.TargetMove(3, target, 3, 0))
    assert s["label"] == label
    assert (1 + s["eps"]) * (1 + s["multiple"]) == pytest.approx(1 + target)


def test_split_target_stays_silent_when_it_cannot_tell():
    loss = O.Revision("X", "US", "yahoo", "", "", -1.0, chg90=-2.0, eps_90d=1.0, analysts=5)
    assert O.split_target(loss, O.TargetMove(3, -0.2, 3, 0))["label"] is None
    assert O.split_target(loss, O.TargetMove(1, -0.2, 1, 0)) is None and O.split_target(None, None) is None


def test_sector_table_needs_five_names(st):
    st.add_estimates([_est(f"S{i}", eps=5.95 * (1 + c), eps_30d=5.95 * (1 + c), up_30d=1, down_30d=3)
                      for i, c in enumerate((-0.2, -0.12, 0.0, 0.04, 0.05, -0.5))])
    sec = {f"S{i}": "소재" if i < 5 else "금융" for i in range(6)}
    t, = O.sector_table(O.revisions(st, today=DAY), sec)
    assert (t["sector"], t["n"], t["cut"], t["raised"]) == ("소재", 5, 0.4, 0.4)
    assert t["median90"] == pytest.approx(0) and t["breadth30"] == pytest.approx(-0.5)


# ── 민감도 ──────────────────────────────────────────────────────────────
def _closes(rets):
    out, p = [], 100.0
    start = DAY - timedelta(days=7 * len(rets) + 1)
    while start.weekday() != 4:
        start -= timedelta(days=1)
    for i, r in enumerate(rets):
        p *= 1 + r
        out.append(((start + timedelta(days=7 * i)).isoformat(), p))
    return out


def test_sensitivities_recover_known_numbers():
    import numpy as np
    rng = np.random.default_rng(0)
    n = 106
    mkt, semi = rng.normal(0, .02, n), rng.normal(0, .04, n)
    f = L.factor_returns({"kospi": dict(_closes(mkt)), "semis_etf": dict(_closes(semi))}, "KR", today=DAY)
    assert len(f) == L.WEEKS
    closes = {f"{i:06d}": _closes(1.2 * mkt + 0.5 * semi + rng.normal(0, .01, n)) for i in range(5)}
    closes["999999"] = closes["000000"][-40:]                              # 상장한 지 얼마 안 된 종목
    out = {(r["symbol"], r["factor"]): r for r in
           L.sensitivities(closes, f, {s: "정보기술" for s in closes}, market="KR", today=DAY)}
    sec = out[("@정보기술", "반도체")]
    assert sec["members"] == 5 and sec["beta"] * 100 == pytest.approx(0.5, abs=0.05) and sec["t"] > 10
    assert out[("@정보기술", "시장")]["beta"] * 100 == pytest.approx(1.2, abs=0.08)
    assert ("999999", "시장") not in out


def test_same_sector_name_in_two_markets_does_not_overwrite(st):
    row = {"asof": "2027-01-02", "symbol": "@금융", "factor": "시장", "t": 9.0, "weeks": 104, "members": 9,
           "learned_at": NOW}
    st.add_links([{**row, "market": "US", "beta": 0.011}, {**row, "market": "KR", "beta": 0.004}])
    got = B.latest_links(st)["sectors"]
    assert got["US|금융"]["시장"]["beta"] == 0.011 and got["KR|금융"]["시장"]["beta"] == 0.004


def test_unfinished_week_is_left_out():
    w = L.weekly({"2026-12-24": 1.0, "2026-12-31": 2.0, "2027-01-05": 3.0}, today=date(2027, 1, 6))
    assert list(w) == [1.0, 2.0]


# ── 경고의 켜짐·꺼짐과 알림 ─────────────────────────────────────────────
def _build(st, *, held=(), under=(), day=DAY):
    b, fresh = B.build(st, today=day, now=NOW, held=set(held), undervalued=set(under), sector_of={"SFM": "경기소비재"},
                       names={"SFM": "Sprouts"})
    st.log_run("boards", NOW, ok=True)
    return b, fresh


def _events(st):
    return [(r["subject"], r["event"]) for r in st.conn.execute("SELECT * FROM marks ORDER BY id")]


def test_first_day_sets_baseline_without_notice_then_only_news(st):
    st.add_estimates([_est(), _est("AAA", eps=5.95, eps_30d=5.95, down_30d=0)])
    b, fresh = _build(st, held=["SFM"], under=["AAA"])
    assert B.message(fresh) is None and _events(st) == [("SFM", "on")]
    assert [r["symbol"] for r in b["outlook"]["rows"]] == ["SFM", "AAA"] and b["outlook"]["rows"][0]["cut_since"]
    d2 = DAY + timedelta(days=1)
    st.add_estimates([_est(asof=d2), _est("AAA", asof=d2, eps=4.9, eps_30d=5.2)])
    _, fresh = _build(st, held=["SFM"], under=["AAA"], day=d2)
    msg = B.message(fresh)
    assert "저평가 목록: AAA -18%" in msg and "Sprouts" not in msg and "매매는 바뀌지 않습니다" in msg
    assert B.message(_build(st, held=["SFM"], under=["AAA"], day=d2)[1]) is None      # 같은 날 다시 돌려도 조용


def test_worse_cut_and_new_holding_are_told_again(st):
    st.add_estimates([_est(eps=5.2, eps_30d=5.4)])                         # −13%
    _build(st, under=["SFM"])
    assert B.message(_build(st, held=["SFM"], under=["SFM"])[1]).startswith("내년 이익 전망이")     # 샀다
    st.add_estimates([_est(eps=4.0, eps_30d=4.4)])                         # −33%
    assert "보유: Sprouts -33%" in B.message(_build(st, held=["SFM"])[1])
    assert _events(st) == [("SFM", "on"), ("SFM", "more"), ("SFM", "more")]


def test_mark_ends_on_recovery_or_exit_but_not_on_missing_data(st):
    st.add_estimates([_est()])
    _build(st, held=["SFM"])
    d = DAY + timedelta(days=10)                                            # 전망이 며칠째 안 들어옴
    _build(st, held=["SFM"], day=d)
    assert _events(st) == [("SFM", "on")]
    st.add_estimates([_est(asof=d, eps=5.45, eps_30d=5.45)])               # −8.4%: 아직 끄지 않는다
    _build(st, held=["SFM"], day=d)
    assert _events(st) == [("SFM", "on")]
    st.add_estimates([_est(asof=d, eps=5.8, eps_30d=5.8)])
    _build(st, held=["SFM"], day=d)
    assert _events(st)[-1] == ("SFM", "off") and st.active_marks("eps_cut") == {}
    st.add_estimates([_est(asof=d)])
    _build(st, held=["SFM"], day=d)
    _build(st, day=d)                                                       # 팔고 저평가에서도 빠짐
    assert _events(st)[-2:] == [("SFM", "on"), ("SFM", "off")]


# ── 작업 순서·파일·알림 전송 ────────────────────────────────────────────
def test_boards_run_last_and_links_weekly(tmp_path, monkeypatch):
    ctx = C.Ctx(data_dir=tmp_path, db=tmp_path / "flow.db", http=None, now=NOW, env={})
    ctx._universe = [Sym("SFM", "US", "Sprouts", True)]
    order = []
    for n in ("rates", "outlook", "links", "boards"):
        monkeypatch.setitem(C.JOBS, n, lambda c, s, n=n: order.append(n) or C.Result(True))
    C.run_jobs(["boards", "links", "rates", "outlook"], ctx)
    assert order[2:] == ["links", "boards"] and set(order[:2]) == {"rates", "outlook"}
    order.clear()
    ctx.now += 86400 * 3
    res = C.run_jobs(["links", "boards"], ctx)
    assert order == ["boards"] and res["links"] is None
    ctx.now += 86400 * 4
    C.run_jobs(["links"], ctx)
    assert order == ["boards", "links"]


def test_board_file_feeds_the_dashboard(tmp_path, st, monkeypatch):
    from src import dashboard_map as D
    for i, name in enumerate(C.S.SERIES):
        st.add_series(name, [(d.isoformat(), 2.0 + i + math.sin(k / 9)) for k, (d, _) in
                             enumerate(_daily(lambda a: 0, years=3))], now=NOW)
    st.add_estimates([_est(), _est("<b>X", eps=1.0, eps_30d=1.1, eps_90d=2.0)])
    st.add_links([{"asof": "2027-01-02", "symbol": "@금융", "market": "US", "factor": "금리", "beta": 0.01, "t": 3.0,
                   "weeks": 104, "members": 9, "learned_at": NOW}])
    monkeypatch.setattr(C, "roles", lambda d: ({"SFM"}, {"<b>X"}))
    ctx = C.Ctx(data_dir=tmp_path, db=st.path, http=None, now=NOW, env={})
    ctx._universe = []
    assert C.run_job("boards", ctx).ok
    board = D.load(tmp_path / B.FILE)
    page = D.render(board, NOW)
    assert all(w in page for w in ("환경판", "미국 10년 금리", "전망판", "SFM", "하향 01/02~", "무엇에 민감한가"))
    assert "<b>X" not in page and "&lt;b&gt;X" in page and "표시 오류" not in page and "갱신되지 않음" not in page
    assert "30시간 넘게 갱신되지 않음" in D.render(board, NOW + 31 * 3600)


def test_dashboard_tab_survives_missing_or_broken_file(tmp_path):
    from src import dashboard_map as D
    (tmp_path / "x.json").write_text("{끊긴", encoding="utf-8")
    assert D.load(tmp_path / "x.json") is None and D.load(tmp_path / "none.json") is None
    assert "아직 없습니다" in D.render(None, NOW)
    assert "지도 표시 오류" in D.render({"env": [{}], "generated_at": NOW}, NOW)


def test_failed_push_is_sent_next_time(tmp_path, monkeypatch):
    import sys
    from pathlib import Path
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
    import flow_collect
    import scripts.alert_check as ac
    sent, ok = [], [False, True]
    monkeypatch.setattr(ac, "_push", lambda t, m: sent.append(m) or ok.pop(0))
    p = tmp_path / "pending.txt"
    assert flow_collect.notify(None, p) and sent == []
    assert not flow_collect.notify("첫째", p) and p.is_file()
    assert flow_collect.notify("둘째", p) and sent[-1] == "첫째\n\n둘째" and not p.exists()


def test_message_is_short():
    cuts = [{"name": f"종목{i}", "chg90": -0.1 - i / 100, "held": False} for i in range(12)]
    m = B.message({"cuts": cuts, "env": []})
    assert "외 4종목" in m and m.count("종목") < 14
    json.dumps(m)
