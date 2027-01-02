"""국내 실적 공시 읽기 · 예상치 비교 · 공시 워처 연동."""
from __future__ import annotations

import json

import pytest

from src.datasources.dart import (fetch_earnings_actuals, fetch_nine_months,
                                  parse_earnings_document_xml)
from src.datasources.kr_earnings import clean_amount, compare
from src.engine.disclosure import (DisclosureWatcher, EARNINGS_KEYWORDS,
                                   is_earnings_actuals_report)
from src.engine.store import Store


def _interim(rows, *, unit="백만원", start="2026-07-01", end="2026-09-30", scope="연결",
             subsidiary=None, before=""):
    """영업(잠정)실적(공정공시) 원문 서식. rows = {항목: (당기, 전기)}."""
    head = "연결재무제표기준영업(잠정)실적(공정공시)" if scope == "연결" else "영업(잠정)실적(공정공시)"
    sub = f"<p>자회사인 {subsidiary} 의 주요경영사항신고</p>" if subsidiary else ""
    body = "".join(
        f"<tr><td>{k}</td><td>당해실적</td><td>{a}</td><td>{b}</td><td>8.3</td><td>-</td></tr>"
        f"<tr><td>누계실적</td><td>9,999,999</td><td>-</td></tr>" for k, (a, b) in rows.items())
    return (f"<html><title>회사/{head}/(2026.10.08)</title><body><p>{head}</p>{sub}{before}"
            f"<p>실적기간</p><table><tr><td>당기실적</td><td>{start}</td><td>~</td><td>{end}</td></tr>"
            f"<tr><td>전기실적</td><td>2026-04-01</td><td>~</td><td>2026-06-30</td></tr></table>"
            f"<p>1. {'연결' if scope == '연결' else ''}실적내용</p><p>단위 : {unit}, %</p>"
            f"<table>{body}</table><p>별도 기준이 아닌 연결 기준 안내, 1주당 100원</p></body></html>"
            ).encode("utf-8")


def _annual(rows, *, unit="천원", scope="연결"):
    """매출액또는손익구조 변경 원문 서식. rows = {항목: (당해, 직전)}."""
    body = "".join(f"<tr><td>- {k}</td><td>{a}</td><td>{b}</td><td>1</td><td>6.3</td></tr>"
                   for k, (a, b) in rows.items())
    return (f"<html><body><p>매출액또는손익구조30%(대규모법인은15%)이상변경</p>"
            f"<p>1. 재무제표의 종류</p><p>{scope}</p><p>2. 결산기간 당해사업연도 직전사업연도</p>"
            f"<p>- 시작일</p><p>2026-01-01</p><p>2025-01-01</p><p>- 종료일</p><p>2026-12-31</p>"
            f"<p>2025-12-31</p><p>3. 변동내용(단위:{unit})</p><table>{body}</table></body></html>"
            ).encode("utf-8")


def _cons(period="202609", **v):
    return {"period": period, "revenue": 1000.0, "op_profit": 200.0, "net_income": 150.0,
            "unit": "억원", **v}


_PREV = {"period": "202606", "revenue": 900.0, "op_profit": 180.0, "net_income": 140.0}
_ROWS = {"매출액": ("110,000", "90,000"), "영업이익": ("22,000", "18,000"),
         "당기순이익": ("15,000", "14,000")}
_BASIS = {"prev_quarter": _PREV}


def _form(**kw):
    return parse_earnings_document_xml(_interim(_ROWS, **kw))


# ── 읽기 ────────────────────────────────────────────────────────────
def test_clean_amount():
    assert clean_amount("1,234") == 1234.0
    assert clean_amount("(500)") == -500.0
    assert clean_amount("-1,368") == -1368.0
    assert clean_amount("△430") == -430.0
    assert clean_amount("-") is None and clean_amount("") is None


def test_read_quarter_form():
    f = _form()
    assert f["parse_ok"] and f["kind"] == "quarter" and f["subsidiary"] is None
    assert (f["revenue"], f["op_profit"], f["net_income"]) == (1100.0, 220.0, 150.0)   # 누계 아님
    assert f["prev"] == {"revenue": 900.0, "op_profit": 180.0, "net_income": 140.0}
    assert f["scope"] == "consolidated" and f["unit"] == "억원" and f["end"] == "2026-09-30"


@pytest.mark.parametrize("unit,rev,eok", [
    ("조원", "195.00", 1950000.0),              # 삼성전자 2026-10-08: '원' 으로 읽어 -100% 였다
    ("억원", "1,100", 1100.0), ("백만원", "110,000", 1100.0),
    ("천원", "110,000,000", 1100.0), ("원", "110,000,000,000", 1100.0),
])
def test_every_unit_becomes_eok(unit, rev, eok):
    f = parse_earnings_document_xml(_interim({"매출액": (rev, "-")}, unit=unit))
    assert f["revenue"] == eok and f["op_profit"] is None and f["prev"]["revenue"] is None


def test_scope_from_title_not_from_footnote():
    assert _form(scope="별도")["scope"] == "separate"     # 각주에 '연결' 이 있어도 별도


def test_correction_reads_final_form_not_the_diff_table():
    """정정 공시 앞의 '정정전/정정후' 표에 틀렸던 기간·금액이 먼저 나온다(대우건설 2026-02-09)."""
    diff = ("<p>정정항목 정정전 정정후 당기실적 2026-06-01~2026-09-30 2026-07-01~2026-09-30 "
            "단위 : 원 매출액 당해실적 777 888 </p>")
    f = _form(before=diff)
    assert f["start"] == "2026-07-01" and f["revenue"] == 1100.0


def test_month_subsidiary_and_year_forms():
    assert _form(start="2026-08-01", end="2026-08-31")["kind"] == "month"
    assert _form(start="2026-01-01")["kind"] == "other"                    # 누적 9개월
    assert _form(subsidiary="에이치디현대삼호(주)")["subsidiary"] == "에이치디현대삼호(주)"
    y = parse_earnings_document_xml(_annual({
        "매출액": ("430,000,000", "360,000,000"), "영업이익": ("△3,000,000", "52,000,000")}))
    assert (y["kind"], y["revenue"], y["op_profit"]) == ("year", 4300.0, -30.0)
    assert y["prev"]["revenue"] == 3600.0 and y["scope"] == "consolidated"


def test_dash_only_table_is_not_ok():
    """월별 공정공시가 표는 비우고 대수만 각주에 넣는 경우 — 숫자를 지어내지 않는다."""
    f = parse_earnings_document_xml(_interim({k: ("-", "-") for k in _ROWS},
                                             start="2026-08-01", end="2026-08-31"))
    assert f["parse_ok"] is False and f["revenue"] is None


def test_unknown_document_is_soft():
    f = parse_earnings_document_xml(b"<not><earnings/></not>")
    assert f["parse_ok"] is False and "kind" not in f


# ── 비교 ────────────────────────────────────────────────────────────
def test_compare_same_basis():
    r = compare(_form(), _cons(), _BASIS)
    assert r["is_result"] and r["note"] is None and r["period"] == "202609"
    assert r["surprises"] == {"revenue_surprise_pct": 10.0, "op_profit_surprise_pct": 10.0,
                              "net_income_surprise_pct": 0.0}


@pytest.mark.parametrize("kw,word", [
    ({"subsidiary": "신한은행"}, "자회사 신한은행"),
    ({"start": "2026-08-01", "end": "2026-08-31"}, "2026년 8월 한 달"),
    ({"start": "2026-01-01"}, "2026-01-01~2026-09-30"),
])
def test_not_this_companys_quarter(kw, word):
    r = compare(_form(**kw), _cons(), _BASIS)
    assert not r["is_result"] and r["surprises"] == {} == r["estimates"] and word in r["note"]


def test_separate_statement_against_consolidated_estimate():
    """카카오 2026-11-05: 별도 실적을 연결 예상치와 비교해 -53% 였다."""
    other = {"prev_quarter": {**_PREV, "revenue": 1900.0, "op_profit": 260.0}}
    r = compare(_form(scope="별도"), _cons(), other)
    assert r["is_result"] and r["revenue"] == 1100.0          # 실적 자체는 그 회사 것이다
    assert r["surprises"] == {} and "별도" in r["note"]
    # 한 항목만 우연히 같으면 별도는 비교하지 않는다(포스코퓨처엠 2026-11-02)
    r = compare(_form(scope="별도"), _cons(), {"prev_quarter": {**_PREV, "revenue": 1900.0}})
    assert r["surprises"] == {}
    # 자회사가 없어 예상치도 별도 기준인 회사는 비교한다
    assert compare(_form(scope="별도"), _cons(), _BASIS)["surprises"]["op_profit_surprise_pct"] == 10.0


def test_consolidated_compares_only_matching_metrics():
    r = compare(_form(), _cons(), {"prev_quarter": {**_PREV, "revenue": 5000.0}})
    assert set(r["surprises"]) == {"op_profit_surprise_pct", "net_income_surprise_pct"}
    assert "revenue" not in r["estimates"]


@pytest.mark.parametrize("cons,basis", [
    (_cons("202612"), _BASIS),                                  # 예상치가 다음 분기로 넘어감
    (_cons(), {"prev_quarter": {**_PREV, "period": "202603"}}),  # 대조할 분기가 다름
    (_cons(), None), (None, _BASIS),
])
def test_no_surprise_without_matching_period(cons, basis):
    r = compare(_form(), cons, basis)
    assert r["is_result"] and r["surprises"] == {}


_YEAR = {"매출액": ("430,000,000", "360,000,000"), "영업이익": ("80,000,000", "52,000,000"),
         "당기순이익": ("50,000,000", "40,000,000")}
_LAST = {"last_year": {"period": "202512", "revenue": 3600.0, "op_profit": 520.0}}


def test_year_filing_gives_fourth_quarter():
    asked = []
    r = compare(parse_earnings_document_xml(_annual(_YEAR)), _cons("202612"), _LAST,
                lambda y, sc: asked.append((y, sc)) or {"revenue": 3200.0, "op_profit": 580.0})
    assert asked == [(2026, "consolidated")]
    assert r["is_result"] and (r["revenue"], r["op_profit"]) == (1100.0, 220.0)
    assert r["net_income"] is None and "4분기 계산값" in r["note"]   # 연간 순이익을 분기로 내지 않는다
    assert r["surprises"] == {"revenue_surprise_pct": 10.0, "op_profit_surprise_pct": 10.0}


@pytest.mark.parametrize("cons,basis,nine", [
    (_cons("202612"), {"last_year": {**_LAST["last_year"], "revenue": 9.0, "op_profit": 9.0}},
     {"revenue": 3200.0}),                                       # 전년 숫자가 달라 기준이 다름
    (_cons("202612"), _LAST, None),                              # 9개월 누적을 못 구함
    (_cons("202612"), _LAST, {"revenue": 4300.0}),               # 4분기 매출이 0 이하
    (_cons("202703"), _LAST, {"revenue": 3200.0}), (None, _LAST, {"revenue": 3200.0}),
])
def test_year_filing_stays_a_disclosure_when_unsure(cons, basis, nine):
    r = compare(parse_earnings_document_xml(_annual(_YEAR)), cons, basis, lambda y, sc: nine)
    assert not r["is_result"] and r["surprises"] == {} and "한 해 실적" in r["note"]


def test_fetch_nine_months(monkeypatch, tmp_path):
    cache = tmp_path / "corp.json"
    cache.write_text(json.dumps({"005380": "00164742"}), encoding="utf-8")
    rows = [{"fs_div": "OFS", "sj_div": "IS", "account_nm": "매출액", "thstrm_add_amount": "1"},
            {"fs_div": "CFS", "sj_div": "BS", "account_nm": "매출액", "thstrm_add_amount": "2"},
            {"fs_div": "CFS", "sj_div": "IS", "account_nm": "매출액",
             "thstrm_amount": "5", "thstrm_add_amount": "320,000,000,000"},
            {"fs_div": "CFS", "sj_div": "IS", "account_nm": "영업이익",
             "thstrm_add_amount": "-58,000,000,000"}]
    seen = {}

    class _R:
        def raise_for_status(self): pass
        def json(self): return {"list": rows}

    monkeypatch.setattr("src.datasources.dart.requests.get",
                        lambda url, params=None, **k: seen.update(params) or _R())
    out = fetch_nine_months("K", "005380", 2026, "consolidated", cache=cache)
    assert out == {"revenue": 3200.0, "op_profit": -580.0}
    assert seen["reprt_code"] == "11014" and seen["bsns_year"] == "2026"
    assert fetch_nine_months("K", "999999", 2026, "consolidated", cache=cache) is None


# ── 공시 워처 ───────────────────────────────────────────────────────
_NM = "연결재무제표기준영업(잠정)실적(공정공시)"


def _watch(tmp_path, raw, *, report_nm=_NM, held=True, earn=None, **kw):
    """공시 하나가 들어왔을 때의 (각성 payload 목록, disclosure, earnings_result 목록)."""
    store = Store(tmp_path / "t.db")
    if held:
        store.open_position("005930", "KR", 10, 70000)
    woke, filings = [], []
    earn = {"consensus": _cons(), "basis": _BASIS} if earn is None else earn
    w = DisclosureWatcher(store, lambda: list(filings), lambda: {"005930"},
                          on_wake=lambda why, p: woke.extend(p), earnings_fn=lambda s: earn,
                          actuals_fn=lambda r: parse_earnings_document_xml(raw), **kw)
    w.poll_once()
    filings.append({"rcept_no": "R_EARN", "stock_code": "005930", "corp_name": "삼성전자",
                    "report_nm": report_nm, "rcept_dt": "20261008"})
    w.poll_once()
    ev = [json.loads(r["payload"]) for r in store.recent_events("disclosure", 0)]
    return woke, ev, [json.loads(r["payload"]) for r in store.recent_events("earnings_result", 0)]


def test_watcher_records_result_in_one_unit(tmp_path):
    woke, ev, res = _watch(tmp_path, _interim(_ROWS))
    assert woke[0]["surprise_pct"]["op_profit_surprise_pct"] == 10.0
    assert woke[0]["consensus"]["op_profit"] == 200.0
    er = res[0]
    assert (er["revenue_actual"], er["revenue_estimate"], er["unit"]) == (1100.0, 1000.0, "억원")
    assert er["period"] == "202609" and er["revenue_surprise_pct"] == 10.0 and er["route"] == "wake"


@pytest.mark.parametrize("kw,nm", [
    ({"subsidiary": "신한은행"}, _NM + "(자회사의 주요경영사항)"),
    ({"start": "2026-08-01", "end": "2026-08-31"}, "영업(잠정)실적(공정공시)"),
])
def test_watcher_keeps_other_figures_out_of_results(tmp_path, kw, nm):
    woke, ev, res = _watch(tmp_path, _interim(_ROWS, **kw), report_nm=nm)
    assert res == []                              # 실적 결과(뇌·종목 보고서·확신 점수)에 안 들어간다
    assert len(woke) == 1 and "비교하지 않았다" in woke[0]["note"]
    assert "consensus" not in woke[0] and "surprise_pct" not in woke[0]
    assert ev[0]["actuals"]["revenue"] == 1100.0


def test_watcher_drops_estimate_when_monthly_table_is_empty(tmp_path):
    raw = _interim({k: ("-", "-") for k in _ROWS}, start="2026-08-01", end="2026-08-31")
    woke, ev, res = _watch(tmp_path, raw, report_nm="영업(잠정)실적(공정공시)")
    assert res == [] and len(woke) == 1 and "consensus" not in woke[0]


def test_watcher_derives_fourth_quarter(tmp_path):
    asked = []
    woke, ev, res = _watch(
        tmp_path, _annual(_YEAR), report_nm="매출액또는손익구조30%(대규모법인은15%)이상변경",
        earn={"consensus": _cons("202612"), "basis": _LAST},
        nine_months_fn=lambda *a: asked.append(a) or {"revenue": 3200.0, "op_profit": 580.0})
    assert asked == [("005930", 2026, "consolidated")]
    assert res[0]["op_profit_actual"] == 220.0 and res[0]["op_profit_surprise_pct"] == 10.0
    assert "계산값" in res[0]["note"]


def test_result_note_and_period_reach_the_brain(tmp_path):
    from src.agents.pipeline import CycleRunner
    store = Store(tmp_path / "b.db")
    store.log_event("earnings_result", "005930", {"market": "KR", "period": "202612",
                                                  "note": "계산값", "parse_ok": True})
    store.log_event("disclosure", "005930", {"report_nm": _NM, "note": "자회사"})
    runner = CycleRunner.__new__(CycleRunner)
    runner.store = store
    assert runner._recent_earnings_results()[0]["note"] == "계산값"
    assert runner._recent_earnings_results()[0]["period"] == "202612"
    assert runner._recent_disclosures()[0]["note"] == "자회사"


def test_fetch_actuals_empty_without_key():
    out = fetch_earnings_actuals("", "20260101000001")
    assert out["parse_ok"] is False


def test_earnings_keywords_include_잠정():
    assert any("잠정" in k for k in EARNINGS_KEYWORDS)
    assert is_earnings_actuals_report("연결재무제표기준영업(잠정)실적(공정공시)")
    assert is_earnings_actuals_report("매출액또는손익구조30%(대규모법인은15%)이상변경")
    assert not is_earnings_actuals_report("결산실적공시예고(안내공시)")
    assert not is_earnings_actuals_report("영업실적등에관한전망(공정공시)")


def test_parse_opendart_error_014_retryable():
    from src.datasources.dart import _parse_opendart_error
    err = _parse_opendart_error(
        b"<?xml version='1.0'?><result><status>014</status>"
        b"<message>file does not exist</message></result>")
    assert err["status"] == "014"
    assert _parse_opendart_error(b"PK\x03\x04rest") is None


def test_fetch_nonzip_xml_error_is_retryable(monkeypatch):
    class _Resp:
        content = (b"<?xml version='1.0'?><result><status>014</status>"
                   b"<message>not found</message></result>")
        headers = {}
        def raise_for_status(self):
            return None
    monkeypatch.setattr("src.datasources.dart.requests.get",
                        lambda *a, **k: _Resp())
    out = fetch_earnings_actuals("dummy-key", "20260813800552")
    assert out["parse_ok"] is False
    assert out["retryable"] is True
    assert out["dart_status"] == "014"


def test_disclosure_retries_then_logs_earnings_result(tmp_path):
    clock = {"t": 1_000.0}
    calls = {"n": 0}

    def actuals(r):
        calls["n"] += 1
        if calls["n"] == 1:
            return {"parse_ok": False, "retryable": True, "rcept_no": r}
        return parse_earnings_document_xml(_interim(_ROWS))

    store = Store(tmp_path / "t.db")
    filings = [{
        "rcept_no": "R_OLD", "stock_code": "003550", "corp_name": "LG",
        "report_nm": "연결재무제표기준영업(잠정)실적(공정공시)", "rcept_dt": "20260813",
    }]
    w = DisclosureWatcher(
        store, lambda: list(filings), lambda: {"003550"},
        actuals_fn=actuals, now_fn=lambda: clock["t"],
    )
    w.poll_once()  # prime
    filings.append({
        "rcept_no": "20260813800552", "stock_code": "003550", "corp_name": "LG",
        "report_nm": "연결재무제표기준영업(잠정)실적(공정공시)", "rcept_dt": "20260813",
    })
    w.poll_once()  # fail → enqueue
    assert store.recent_events("earnings_result", 0) == []
    assert "20260813800552" in w._pending_actuals
    clock["t"] += 601
    res = w.poll_once()  # retry success, cover only → no wake
    events = store.recent_events("earnings_result", 0, limit=5)
    assert len(events) == 1
    payload = json.loads(events[0]["payload"])
    assert payload["revenue_actual"] == 1100.0
    assert payload["unit"] == "억원"
    assert payload.get("recovered") is True
    assert res["woke"] == []


def test_recover_unparsed_earnings_from_store(tmp_path):
    store = Store(tmp_path / "t.db")
    store.log_event("disclosure", "003550", {
        "rcept_no": "20260813800552",
        "report_nm": "연결재무제표기준영업(잠정)실적(공정공시)",
        "keyword": "영업(잠정)실적", "route": "queue", "rcept_dt": "20260813",
    })
    w = DisclosureWatcher(
        store, lambda: [], lambda: {"003550"},
        actuals_fn=lambda r: parse_earnings_document_xml(_interim(_ROWS)),
    )
    w.poll_once()  # prime + recover + immediate fetch
    events = store.recent_events("earnings_result", 0, limit=5)
    assert len(events) == 1
    payload = json.loads(events[0]["payload"])
    assert payload["revenue_actual"] == 1100.0
    assert payload.get("recovered") is True


def test_delayed_subsidiary_figures_do_not_wake_again(tmp_path):
    clock = {"t": 1_000.0}
    raw = _interim(_ROWS, subsidiary="신한은행")
    answers = [{"parse_ok": False, "retryable": True}, parse_earnings_document_xml(raw)]
    store = Store(tmp_path / "t.db")
    store.open_position("055550", "KR", 10, 70000)
    filings = []
    w = DisclosureWatcher(store, lambda: list(filings), lambda: set(),
                          actuals_fn=lambda r: answers.pop(0), now_fn=lambda: clock["t"])
    w.poll_once()
    filings.append({"rcept_no": "R1", "stock_code": "055550", "corp_name": "신한지주",
                    "report_nm": _NM + "(자회사의 주요경영사항)", "rcept_dt": "20261027"})
    assert w.poll_once()["woke"] == ["055550"]            # 공시 자체로 한 번
    clock["t"] += 601
    assert w.poll_once()["woke"] == [] and w._pending_actuals == {}
    assert store.recent_events("earnings_result", 0) == []


def test_recent_earnings_results_kr_fields(tmp_path):
    from src.agents.pipeline import CycleRunner
    store = Store(tmp_path / "t.db")
    store.log_event("earnings_result", "003550", {
        "market": "KR", "symbol": "003550", "date": "20260813",
        "rcept_no": "20260813800552",
        "revenue_actual": 2139622.0, "op_profit_actual": 532978.0,
        "net_income_actual": 533838.0, "unit": "백만원",
        "scope": "consolidated", "parse_ok": True, "route": "queue",
    })
    runner = CycleRunner.__new__(CycleRunner)
    runner.store = store
    out = runner._recent_earnings_results()
    assert out[0]["revenue_actual"] == 2139622.0
    assert out[0]["op_profit_actual"] == 532978.0
    assert out[0]["unit"] == "백만원"
    assert "eps_actual" in out[0]  # US 키는 유지(값은 None)


def test_예고_does_not_call_actuals_fn(tmp_path):
    store = Store(tmp_path / "t.db")
    called = []
    filings = [{"rcept_no": "R0", "stock_code": "005930", "corp_name": "삼성",
                "report_nm": "결산실적공시예고", "rcept_dt": "20260801"}]
    w = DisclosureWatcher(
        store, lambda: list(filings), lambda: {"005930"},
        actuals_fn=lambda r: called.append(r) or {"parse_ok": False},
    )
    w.poll_once()
    filings.append({"rcept_no": "R_NOTICE", "stock_code": "005930",
                    "corp_name": "삼성", "report_nm": "결산실적공시예고(안내공시)",
                    "rcept_dt": "20260801"})
    w.poll_once()
    assert called == []
    assert store.recent_events("earnings_result", 0) == []
