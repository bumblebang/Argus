"""1-B 뇌 도전자 채점 — 같은 사이클·같은 입력에서 현 뇌(A) vs 도전자(B).

A 는 decisions.jsonl(본선), B 는 brain_ab_b.jsonl(그림자 호출). 같은 사이클에 둘 다 있고
모델이 같은 것만 짝으로 쓴다 — 교대 방식이던 2026-12-20~28 기록은 짝이 없어 자동으로 빠진다.
20일(지수 대비) 에피소드를 만든다. 측정 전용(매매 경로 무관).

- arm 별: BUY−HOLD 스프레드(+종목 부트스트랩 CI), BUY 절대수익. HOLD 비교군에서 밸류 보유
  종목은 뺀다(뇌가 팔 수 없는 종목의 HOLD 는 판단이 아니다).
- B BUY vs A BUY.
- 오버레이(사후 규칙): R1 KR 위험회피 국면 BUY 제외 · R2 당일 뉴스/공시 BUY 제외 ·
  R3 얕은 눌림(−5~−10%) BUY 만 · R4 강세 도시에 있는 BUY 만.
- 확신도: 코드(v1) · LLM 자체 · v2(코드 − 셋업·안정화 항목, LLM 50% 혼합) IC.
- SELL: 건수와 20일 뒤 결과를 참고로만 적는다(판정에 넣지 않는다).
- 판정(미리 고정, 사용자 브리핑 대상): B BUY−HOLD > 0 & CI 하단 > 0 & 양쪽 n≥30 &
  B BUY 초과 > A BUY 초과 & B BUY 절대수익 > 0. 이 표본으로 통과하려면 필요한 차이를
  함께 적는다 — 미통과가 "효과 없음"으로 읽히지 않게.
"""
from __future__ import annotations

import json
import re
from datetime import timedelta
from pathlib import Path
from typing import Callable

from . import signals as S
from ..agents.brain_challenger import B_JOURNAL, CHALLENGERS

WINDOW = 20
MIN_N = 30
# 이 시각 이전 짝은 채점하지 않는다 — 그때까지 두 뇌 모두 9월 초 헤드라인을 읽고 있었다(뉴스 시점 결함).
VALID_FROM = {"b2": "2027-01-02T00:00:00+00:00"}
LATEST_JSON = "brain_ab_latest.json"
LATEST_MD = "brain_ab_latest.md"
_NUM = re.compile(r"([+-]\d+(?:\.\d+)?)\s*$")
V2_DROP = ("셋업", "안정화")
V2_LLM_W = 0.5
FLOOR, CAP = 0.22, 0.82          # conviction.FLOOR/CAP 과 동일(사후 재계산용)


def _part_delta(label: str) -> float:
    m = _NUM.search(label)
    return float(m.group(1)) if m else 0.0


def conviction_v2(cc: dict | None) -> float | None:
    """코드 확신도에서 셋업·안정화 항목을 빼고 LLM 확신도와 혼합."""
    if not cc or cc.get("code") is None:
        return None
    drop = sum(_part_delta(str(p)) for p in cc.get("parts") or []
               if str(p).split(" ")[0].startswith(V2_DROP))
    v = min(CAP, max(FLOOR, float(cc["code"]) - drop))
    llm = cc.get("llm")
    if isinstance(llm, (int, float)):
        v = (1 - V2_LLM_W) * v + V2_LLM_W * float(llm)
    return round(v, 4)


def _features(ctx: dict | None, sym: str, market: str) -> dict:
    if not ctx:
        return {}
    cand = next((c for c in ctx.get("candidates") or [] if str(c.get("symbol")) == sym), None)
    reg = (((ctx.get("market") or {}).get("regime") or {}).get(market) or {}).get("label")
    discs = {str(d.get("symbol")) for d in ctx.get("recent_disclosures") or []
             if isinstance(d, dict)}
    ers = {str(d.get("symbol")) for d in ctx.get("earnings_results") or []
           if isinstance(d, dict)}
    f = {"regime": reg}
    if cand:
        f.update({"news": bool(cand.get("news")) or sym in discs or sym in ers,
                  "drawdown": cand.get("drawdown_pct"),
                  "dossier_stance": (cand.get("dossier") or {}).get("stance")})
    return f


def _rows(path: Path):
    if not path.is_file():
        return
    with path.open(encoding="utf-8") as f:
        for line in f:
            try:
                r = json.loads(line)
            except ValueError:
                continue
            if isinstance(r, dict):
                yield r


def _model(r: dict) -> str | None:
    d = (r.get("manager") or {}).get("decision") or {}
    return d.get("model_resolved") or d.get("model")


def load_obs(journal: Path, b_journal: Path, *, cid: str = CHALLENGERS[-1],
             ctx_loader: Callable[[str], dict | None] | None = None,
             valid_from: str | None = None) -> tuple[list[dict], dict]:
    """같은 사이클의 A·B 판단 짝 → (관측, 짝 통계)."""
    from .archive import load_context, parse_context

    def _ctx(ref):
        try:
            return parse_context(load_context(journal, ref))
        except Exception:
            return None
    loader = ctx_loader or _ctx
    stats = {"challenger": cid, "tried": 0, "failed": 0, "pairs": 0, "since": None,
             "excluded": 0}
    valid_from = VALID_FROM.get(cid, "") if valid_from is None else valid_from
    b_rows: dict[str, dict] = {}
    for r in _rows(b_journal):
        if r.get("challenger") != cid or not r.get("ts"):
            continue
        if r["ts"] < valid_from:                 # 둘 다 UTC ISO 문자열 — 사전순 = 시간순
            stats["excluded"] += 1
            continue
        stats["tried"] += 1
        if r.get("error") or r.get("proposals") is None:
            stats["failed"] += 1
            continue
        b_rows[r["ts"]] = r
    out: list[dict] = []
    if not b_rows:
        return out, stats
    for a in _rows(journal):
        b = b_rows.pop(a.get("ts"), None)
        if b is None:
            continue
        if a.get("context_sha256") not in (None, b.get("context_sha256")) or _model(a) != _model(b):
            continue
        stats["pairs"] += 1
        stats["since"] = min(stats["since"] or a["ts"], a["ts"])
        ctx = loader(a["context_ref"]) if a.get("context_ref") else None
        value_held = set(b.get("value_held") or [])
        for arm, r in (("A", a), ("B", b)):
            cc_all = r.get("conviction_code") or {}
            for p in r.get("proposals") or []:
                side, sym = p.get("side"), str(p.get("symbol") or "")
                if side not in ("BUY", "HOLD", "SELL") or (side != "BUY" and sym in value_held):
                    continue
                mkt = p.get("market") or S.symbol_market(sym)
                cc = cc_all.get(sym) if side == "BUY" else None
                out.append({"symbol": sym, "market": mkt, "ts": a["ts"],
                            "label": f"{arm}:{side}",
                            "meta": {"arm": arm, "side": side,
                                     "horizon": p.get("horizon"),
                                     "conv_code": (cc or {}).get("code"),
                                     "conv_llm": (cc or {}).get("llm"),
                                     "conv_v2": conviction_v2(cc),
                                     **_features(ctx, sym, mkt)}})
    return out, stats


def need_pp(st: dict) -> float | None:
    """지금 표본의 흩어짐이면 CI 하단이 0 을 넘는 데 필요한 BUY−HOLD 차이(CI 반폭)."""
    ci = st.get("ci95")
    return round((ci[1] - ci[0]) / 2, 2) if ci else None


def _with_abs(rows: list[dict], series) -> list[dict]:
    for r in rows:
        s = S._window_return(series(r["symbol"]), r["start"], r["start"] + timedelta(days=WINDOW))
        r["abs_pct"] = s * 100 if s is not None else None
    return rows


def _avg(xs):
    xs = [x for x in xs if x is not None]
    return round(sum(xs) / len(xs), 3) if xs else None


def _sel(rows, arm=None, side=None, pred=None):
    return [r for r in rows if (arm is None or r["meta"]["arm"] == arm)
            and (side is None or r["meta"]["side"] == side) and (pred is None or pred(r["meta"]))]


OVERLAYS: list[tuple[str, str, Callable[[dict], bool]]] = [
    ("R1", "KR 위험회피 국면 BUY 제외",
     lambda m: not (m.get("regime") == "risk_off" and _mk(m) == "KR")),
    ("R2", "당일 뉴스·공시 BUY 제외", lambda m: not m.get("news")),
    ("R3", "얕은 눌림(−5~−10%) BUY 만",
     lambda m: isinstance(m.get("drawdown"), (int, float)) and -10 <= m["drawdown"] <= -5),
    ("R4", "강세 도시에 있는 BUY 만", lambda m: m.get("dossier_stance") == "bullish"),
]


def _mk(m):
    return m.get("_market")


def score(obs: list[dict], series: Callable[[str], list]) -> dict:
    for o in obs:
        o["meta"]["_market"] = o["market"]
    rows, skipped = S.episodes(obs, window_days=WINDOW, series=series)
    _with_abs(rows, series)
    out: dict = {"n_obs": len(obs), "n_episodes": len(rows), "skipped": skipped, "arms": {}}
    for arm in ("A", "B"):
        buy, hold = _sel(rows, arm, "BUY"), _sel(rows, arm, "HOLD")
        sell = _sel(rows, arm, "SELL")
        st = S.spread_stats(buy, hold)
        ov = {}
        for oid, _lab, pred in OVERLAYS:
            kept = [r for r in buy if pred(r["meta"])]
            gone = [r for r in buy if not pred(r["meta"])]
            ov[oid] = {"kept_n": len(kept), "kept_pp": _avg(r["excess_pp"] for r in kept),
                       "removed_n": len(gone), "removed_pp": _avg(r["excess_pp"] for r in gone),
                       "kept_vs_hold": S.spread_stats(kept, hold)}
        conv = {}
        for k in ("conv_code", "conv_llm", "conv_v2"):
            conv[k] = S.ic_stats([{**r, "value": r["meta"].get(k)} for r in buy])
        out["arms"][arm] = {"buy_n": len(buy), "hold_n": len(hold),
                            "buy_pp": _avg(r["excess_pp"] for r in buy),
                            "buy_abs_pct": _avg(r["abs_pct"] for r in buy),
                            "spread": st, "need_pp": need_pp(st),
                            "sell_n": len(sell),
                            "sell_pp": _avg(r["excess_pp"] for r in sell),
                            "overlays": ov, "conviction": conv}
    a, b = out["arms"]["A"], out["arms"]["B"]
    out["b_vs_a_buy"] = S.spread_stats(_sel(rows, "B", "BUY"), _sel(rows, "A", "BUY"))
    out["verdict"] = verdict(out)
    return out


def verdict(res: dict) -> dict:
    b, a = res["arms"]["B"], res["arms"]["A"]
    sp = b["spread"]
    ci = sp.get("ci95")
    checks = {
        "n": b["buy_n"] >= MIN_N and b["hold_n"] >= MIN_N,
        "b_buy_minus_hold": bool(sp.get("spread_pp") is not None and sp["spread_pp"] > 0
                                 and ci and ci[0] > 0),
        "b_beats_a": (b["buy_pp"] is not None and a["buy_pp"] is not None
                      and b["buy_pp"] > a["buy_pp"]),
        "b_abs_positive": b["buy_abs_pct"] is not None and b["buy_abs_pct"] > 0,
    }
    return {"checks": checks, "pass": all(checks.values())}


def build(data_dir: Path | str, *, journal: Path | None = None, b_journal: Path | None = None,
          series: Callable[[str], list] | None = None) -> dict:
    data_dir = Path(data_dir)
    if journal is None:
        journal = data_dir / "ledgers" / "decisions.jsonl"
    if series is None:
        from ..shadow_ledger import load_daily_series
        cache: dict = {}

        def series(sym):
            if sym not in cache:
                cache[sym] = load_daily_series(data_dir, sym)
            return cache[sym]
    obs, pairs = load_obs(journal, b_journal or journal.parent / B_JOURNAL)
    res = score(obs, series)
    res["pairs"] = pairs
    res["arms_obs"] = {arm: {side: sum(1 for o in obs if o["label"] == f"{arm}:{side}")
                             for side in ("BUY", "SELL")} for arm in ("A", "B")}
    return res


def _pp(x):
    return "—" if x is None else f"{x:+.2f}"


def _ci(st):
    ci = st.get("ci95")
    return "—" if not ci else f"[{ci[0]:+.2f}, {ci[1]:+.2f}]"


def to_markdown(res: dict) -> str:
    pr, ob = res.get("pairs") or {}, res.get("arms_obs") or {}
    md = ["# 뇌 도전자 비교 (1-B) — 20일 지수 대비", "",
          f"같은 입력 짝 {pr.get('pairs', 0)}사이클(도전자 {pr.get('challenger')}, 시작 "
          f"{str(pr.get('since') or '—')[:10]}) · 도전자 호출 {pr.get('tried', 0)}회 중 실패 "
          f"{pr.get('failed', 0)}회" + (f" · 뉴스 수정 전 {pr['excluded']}회 제외" if pr.get("excluded") else ""),
          f"관측 {res.get('n_obs')} · 성숙 에피소드 {res.get('n_episodes')} · BUY 제안(미성숙 포함) "
          f"A {(ob.get('A') or {}).get('BUY')} / B {(ob.get('B') or {}).get('BUY')}",
          "", "| arm | BUY n | HOLD n | BUY 초과 | BUY 절대 | BUY−HOLD | 95% CI | 통과에 필요한 차이 |",
          "|---|---|---|---|---|---|---|---|"]
    for arm, lab in (("A", "A 현 뇌"), ("B", "B 도전자")):
        a = res["arms"][arm]
        md.append(f"| {lab} | {a['buy_n']} | {a['hold_n']} | {_pp(a['buy_pp'])} | "
                  f"{_pp(a['buy_abs_pct'])} | {_pp(a['spread'].get('spread_pp'))} | {_ci(a['spread'])} | "
                  f"{_pp(a['need_pp'])} |")
    md += ["", "'통과에 필요한 차이'는 지금 표본으로 가려낼 수 있는 최소 차이다. 실제 차이가 이보다 "
           "작으면 미통과여도 효과가 없다는 뜻은 아니다. HOLD 에는 밸류 보유 종목을 넣지 않는다."]
    bva = res.get("b_vs_a_buy") or {}
    md += ["", f"B BUY − A BUY: {_pp(bva.get('spread_pp'))} {_ci(bva)}", "",
           "## 오버레이 (BUY 를 규칙으로 걸렀다면)", "",
           "| 규칙 | arm | 남김 n | 남김 초과 | 뺀 n | 뺀 초과 | 남김−HOLD | CI |", "|---|---|---|---|---|---|---|---|"]
    for oid, lab, _ in OVERLAYS:
        for arm in ("A", "B"):
            o = res["arms"][arm]["overlays"][oid]
            md.append(f"| {oid} {lab} | {arm} | {o['kept_n']} | {_pp(o['kept_pp'])} | {o['removed_n']} | "
                      f"{_pp(o['removed_pp'])} | {_pp(o['kept_vs_hold'].get('spread_pp'))} | "
                      f"{_ci(o['kept_vs_hold'])} |")
    md += ["", "## SELL (참고 — 판정에 넣지 않음)", "",
           "| arm | 제안 | 채점됨 | 20일 뒤 지수 대비 |", "|---|---|---|---|"]
    for arm in ("A", "B"):
        a = res["arms"][arm]
        md.append(f"| {arm} | {(ob.get(arm) or {}).get('SELL')} | {a['sell_n']} | {_pp(a['sell_pp'])} |")
    md += ["", "## 확신도 IC (BUY, 20일 초과와 순위상관)", "", "| arm | 코드 v1 | LLM | v2 |", "|---|---|---|---|"]
    for arm in ("A", "B"):
        c = res["arms"][arm]["conviction"]
        md.append(f"| {arm} | " + " | ".join(
            f"{c[k].get('ic') if c[k].get('ic') is not None else '—'} (n{c[k].get('n')})"
            for k in ("conv_code", "conv_llm", "conv_v2")) + " |")
    v = res.get("verdict") or {}
    md += ["", "## 판정 (B 승격 후보 — 모두 충족 시 브리핑, 자동 변경 없음)", ""]
    names = {"n": f"양쪽 n≥{MIN_N}", "b_buy_minus_hold": "B BUY−HOLD>0 & CI 하단>0",
             "b_beats_a": "B BUY 초과 > A BUY 초과", "b_abs_positive": "B BUY 절대수익>0"}
    for k, lab in names.items():
        md.append(f"- {'✅' if (v.get('checks') or {}).get(k) else '⬜'} {lab}")
    md.append(f"\n**{'통과 — 브리핑 대상' if v.get('pass') else '미통과(측정 계속)'}**")
    return "\n".join(md)


def weekly_lines(res: dict) -> list[str]:
    a, b = res["arms"]["A"], res["arms"]["B"]
    v = res.get("verdict") or {}
    head = "뇌 모의 대결(사자고 한 종목이 관망 종목보다 얼마나 나았나)"
    pr = res.get("pairs") or {}
    fail = f" · 도전자 응답 실패 {pr['failed']}/{pr['tried']}회" if pr.get("failed") else ""
    if not a["buy_n"] and not b["buy_n"]:
        return [f"{head}: 아직 채점할 결과 없음{fail}"]

    def _arm(x: dict) -> str:
        s = x["spread"].get("spread_pp")
        return f"{'비교 불가' if s is None else f'{s:+.1f}%p'}({x['buy_n']}건)"
    return [f"{head}: 현재 뇌 {_arm(a)} · 도전자 {_arm(b)} · "
            f"{'결론: 도전자 통과' if v.get('pass') else '아직 측정 중'}{fail}"]


def save(res: dict, data_dir: Path | str) -> None:
    d = Path(data_dir)
    (d / LATEST_JSON).write_text(json.dumps(res, ensure_ascii=False, indent=1, default=str),
                                 encoding="utf-8")
    (d / LATEST_MD).write_text(to_markdown(res), encoding="utf-8")
