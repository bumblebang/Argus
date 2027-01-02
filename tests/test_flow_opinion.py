"""투자 지도 4단계 — 의견서 검사와 저장, 채점, 신호 비교, 화면."""
import copy
import json
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from src import dashboard_map, dashboard_opinion
from src.flow import issues as I
from src.flow import opinion as O
from src.flow import score as K
from src.flow.llm import Caller
from src.flow.sources import KR_SERIES, SECTOR_ETF, SERIES
from src.flow.store import FlowStore

KST = ZoneInfo("Asia/Seoul")
DAY = date(2027, 1, 5)                                   # 화요일


def at(day: date, hour: float = 7) -> float:
    return datetime(day.year, day.month, day.day, tzinfo=KST).timestamp() + hour * 3600


def weekdays(start: date, n: int) -> list[str]:
    out, d = [], start
    while len(out) < n:
        if d.weekday() < 5:
            out.append(d.isoformat())
        d += timedelta(days=1)
    return out


DAYS = weekdays(date(2025, 6, 2), 470)


@pytest.fixture
def db(tmp_path):
    """지수는 조금씩 오르고, 업종 ETF 는 이름 순서대로 더 빨리 오른다."""
    path = tmp_path / "flow.db"
    with FlowStore(path) as st:
        for name in ("sp500", "kospi"):
            st.add_series(name, [(d, 100 * 1.0005 ** i) for i, d in enumerate(DAYS)], now=1.0)
        for m, by in SECTOR_ETF.items():
            for k, s in enumerate(by.values()):
                st.add_series(s, [(d, 100 * (1 + 0.0002 * k) ** i) for i, d in enumerate(DAYS)], now=1.0)
        st.add_series("us_10y", [(d, 5.0) for d in DAYS[:400]], now=1.0)
    return path


def body(**kw) -> dict:
    names = {m: list(SECTOR_ETF[m]) for m in SECTOR_ETF}
    pick = lambda s: {"sector": s, "why": "이익 전망이 오르는 중", "refs": ["us_10y"]}          # noqa: E731
    return {"summary": "금리가 높은 수준에서 멈춰 있다.", "changed": "없음",
            "scenarios": [{"name": "금리 부담 지속", "prob": 50, "us": "보합", "kr": "보합", "story": "금리가 그대로다.", "refs": ["us_10y"]},
                          {"name": "긴축 충격", "prob": 20, "us": "내림", "kr": "내림", "story": "금리가 더 오른다.", "refs": ["us_10y"]},
                          {"name": "완화 안도", "prob": 30, "us": "오름", "kr": "보합", "story": "금리가 내린다.", "refs": ["us_10y"]}],
            **{m.lower(): {"good": [pick(s) for s in names[m][-2:]], "bad": [pick(s) for s in names[m][:2]]} for m in names},
            "watch": [{"key": "us_10y", "op": "위로", "level": 5.3, "then": "위험을 더 줄인다"},
                      {"key": "us_10y", "op": "아래로", "level": 4.7, "then": "성장주를 좋게 본다"}], **kw}


class Fake:
    model = "fake"
    last_usage = {"cost_usd": 0.05}

    def __init__(self, answers, log):
        self.answers, self.log = answers, log

    def structured(self, system, user, schema):
        self.log.append(json.loads(user))
        return schema.model_validate(self.answers[min(len(self.log), len(self.answers)) - 1])


def write(db, answers, log, now):
    with FlowStore(db) as st:
        return O.write(st, Caller(db, lambda: Fake(answers, log), now=now), now=now, sector_of={})


def test_opinion_is_saved_with_the_yardstick_of_that_day(db):
    log = []
    op = write(db, [body()], log, at(DAY))
    assert O.probabilities(op["body"], "US") == pytest.approx({"내림": .2, "보합": .5, "오름": .3})
    assert O.probabilities(op["body"], "KR") == pytest.approx({"내림": .2, "보합": .8, "오름": 0})
    assert op["body"]["usual"]["US"] == {"내림": 0, "보합": 1, "오름": 0} and op["body"]["env_then"] == {"us_10y": 5.0}
    assert log[0]["previous"] is None and "부동산" not in log[0]["choices"]["KR"]
    write(db, [body()], log, at(DAY + timedelta(1)))
    assert log[1]["previous"]["date"] == str(DAY)


@pytest.mark.parametrize("change,word", [
    (lambda b: b["scenarios"][0].update(prob=60), "합"),
    (lambda b: b["scenarios"][0].update(story="금리가 7.77%까지 오른다."), "7.77%"),
    (lambda b: b["scenarios"][0].update(refs=["i999"]), "refs"),
    (lambda b: b["kr"]["good"][0].update(sector="부동산"), "고를 수 없는"),
    (lambda b: b["us"]["good"][0].update(sector=b["us"]["bad"][0]["sector"]), "겹치지"),
    (lambda b: b["watch"][0].update(level=4.9), "이미 닿았다"),
    (lambda b: b["watch"][0].update(key="bitcoin"), "없는 key"),
])
def test_unscorable_opinion_is_rewritten_once_then_refused(db, change, word):
    bad = copy.deepcopy(body())
    change(bad)
    log = []
    assert write(db, [bad, body()], log, at(DAY))["id"] and word in " ".join(log[1]["problems"])
    with pytest.raises(ValueError, match="통과하지 못함"):
        write(db, [bad, bad], [], at(DAY))
    with FlowStore(db) as st:
        assert st.conn.execute("SELECT count(*) FROM opinions").fetchone()[0] == 1
        assert st.conn.execute("SELECT sum(rejected>0) FROM ai_runs").fetchone()[0] == 3


def test_a_changed_view_needs_a_reason(db):
    write(db, [body()], [], at(DAY))
    moved = copy.deepcopy(body())
    moved["scenarios"][0]["prob"], moved["scenarios"][1]["prob"] = 45, 25
    log = []
    write(db, [moved, {**moved, "changed": "이란 충돌이 재개돼 내림 확률을 올렸다."}], log, at(DAY + timedelta(1)))
    assert "없음" in log[1]["problems"][0]
    log = []
    write(db, [{**moved, "summary": "문장만 달라졌다."}], log, at(DAY + timedelta(2)))
    assert len(log) == 1                                  # 확률과 업종이 그대로면 '없음'이 맞다


def test_rps_rewards_being_close():
    sure = {"내림": 0.0, "보합": 0.0, "오름": 1.0}
    assert K.rps(sure, "오름") == 0 and K.rps(sure, "내림") == 1 and K.rps(sure, "보합") == 0.5


def test_opinion_is_scored_after_twenty_sessions_from_the_first_close_after_it(db):
    write(db, [body()], [], at(DAY))                      # 화요일 07:00 → 두 나라 모두 화요일 종가부터
    i = DAYS.index("2027-01-05")
    end = date.fromisoformat(DAYS[i + 20])
    with FlowStore(db) as st:
        assert K.score_opinions(st, now=at(end, 12)) == 0                 # 아직 어느 장도 안 닫혔다
        assert K.score_opinions(st, now=at(end, 16)) == 1                 # 한국 15:30 마감
        assert K.score_opinions(st, now=at(end + timedelta(1), 7)) == 1   # 미국 다음 날 새벽 마감
        assert K.score_opinions(st, now=at(end + timedelta(9))) == 0      # 두 번 세지 않는다
        r = {x["market"]: dict(x) for x in st.conn.execute("SELECT * FROM opinion_scores")}
        assert (r["US"]["base_date"], r["US"]["end_date"]) == ("2027-01-05", end.isoformat())
        assert r["US"]["outcome"] == "보합" and r["US"]["rps_usual"] == 0
        assert r["US"]["rps"] == pytest.approx((0.2 ** 2 + 0.3 ** 2) / 2)
        assert r["US"]["spread"] > 0 and r["US"]["spread_momentum"] > 0
        s = K.summary(st)["opinions"]["US"]
        assert s["n"] == 1 and s["separate"] == 1 and s["spread_hit"] == 1 and K.track(st) is None


def test_base_is_the_first_close_after_the_call():
    days = ["2027-01-04", "2027-01-05"]
    assert K.base_at(days, "US", at(DAY, 4.5)) == 0                       # 월요일 미국장이 아직 열려 있다
    assert K.base_at(days, "US", at(DAY, 7)) == 1                         # 이미 본 월요일 종가는 쓰지 않는다
    assert K.base_at(days, "KR", at(DAY, 7)) == 1 and K.base_at(days, "KR", at(DAY, 16)) is None
    friday = at(date(2027, 1, 8), 24)
    days = ["2027-01-07", "2027-01-08", "2027-01-11"]
    assert K.base_at(days, "KR", friday) == 2 and K.base_at(days, "US", friday) == 1     # 금요일 저녁 공시는 월요일부터


def test_signals_compare_flagged_names_with_the_rest(db):
    fri = date(2027, 1, 8)
    with FlowStore(db) as st:
        st.add_estimates([{"asof": str(fri), "symbol": "X", "market": "US", "source": "yahoo", "horizon": "Y",
                           "fiscal_end": "2027-12-31", "eps": 1.0, "learned_at": 1.0}])
        for k in range(12):
            sym, bad = f"{k:06d}", k < 6
            st.add_facts([{"source": "s", "title": f"{sym} {n}", "symbol": sym, "url": f"u{sym}{n}",
                           "published": datetime.fromtimestamp(at(fri, 6), KST).isoformat()} for n in "ab"], now=at(fri, 6.5))
            ids = [f"f{r[0]}" for r in st.conn.execute("SELECT id FROM facts WHERE symbol=?", (sym,))]
            fs = {f"f{r['id']}": dict(r) for r in st.conn.execute("SELECT * FROM facts")}
            fs[ids[1]]["source"] = "other"                                  # 두 곳이 쓴 소식이라 바로 받아들인다
            I.apply(st, I.SYMBOL, sym, [I.Draft("new", "쟁점", "진행", "악재" if bad else "호재", "일이 있었다.", ids)], fs,
                    asof=str(fri), ts=at(fri))
            st.put_closes(sym, [(d, 100 * (0.99 if bad else 1.01) ** i) for i, d in enumerate(DAYS[-130:]) if d <= "2027-02-08"])
        assert K.score_signals(st, now=at(fri + timedelta(10))) == 0
        assert K.score_signals(st, now=at(fri + timedelta(30))) == 1
        r = dict(st.conn.execute("SELECT * FROM signal_scores").fetchone())
        assert (r["signal"], r["market"], r["days"], r["n_on"], r["n_off"]) == ("악재 진행", "KR", 20, 6, 6)
        assert r["mean_on"] == pytest.approx(0.99 ** 20 - 1) and r["mean_off"] == pytest.approx(1.01 ** 20 - 1)
        s = K.summary(st)["signals"][0]
        assert s["worse"] == 1 and s["gap"] < 0


def test_sector_funds_are_collected_like_other_series():
    for m, by in SECTOR_ETF.items():
        for name in by.values():
            assert SERIES[name][0] == "yahoo" and (name in KR_SERIES) is (m == "KR")


def test_page_and_screen(db, tmp_path):
    with FlowStore(db) as st:
        assert K.page(st, now=at(DAY)) is None and K.summary(st)["opinions"] == {}
    write(db, [body(summary="금리가 <b>높다</b>.")], [], at(DAY))
    with FlowStore(db) as st:
        st.add_series("us_10y", [(str(DAY), 5.35)], now=at(DAY, 8))
        page = K.page(st, now=at(DAY, 9))
    assert [w["met"] for w in page["watch"]] == [True, False]
    html = dashboard_opinion.render(json.loads(json.dumps(page)), at(DAY, 9))
    assert "금리 부담 지속" in html and "&lt;b&gt;" in html and "닿음" in html and "아직 채점할 수 있는" in html
    assert "미국 10년 금리" in html and "표시 오류" not in html and "갱신 멈춤" not in html
    assert "갱신 멈춤" in dashboard_opinion.render(page, at(DAY + timedelta(5)))
    assert "표시 오류" in dashboard_opinion.render({"made_at": 0}, 0) and dashboard_opinion.render(None, 0) == ""
    assert "금리 부담 지속" in dashboard_map.render({"generated_at": at(DAY), "env": [], "outlook": {}, "links": {}}, at(DAY), page)
    with FlowStore(db) as st:
        K.score_opinions(st, now=at(date(2027, 3, 1)))
        assert "12주가 되어야" in dashboard_opinion.render(K.page(st, now=at(date(2027, 3, 1))), at(DAY))


def test_opinion_job_rests_on_sunday_and_when_ai_is_off(tmp_path):
    from src.flow import collect as C
    sunday = date(2027, 1, 10)
    ctx = C.Ctx(data_dir=tmp_path, db=tmp_path / "flow.db", http=None, now=at(sunday), raw={"flow": {"ai": {"enabled": True}}},
                _universe=[])
    assert C.run_job("opinion", ctx) is None
    ctx.now, ctx.raw = at(DAY), {}
    assert C.run_job("opinion", ctx) is None
    assert C.run_job("score", ctx).ok
