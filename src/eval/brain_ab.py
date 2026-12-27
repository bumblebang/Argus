"""1-B 뇌 그림자 A/B 채점 — 현 뇌(A) vs 도전자(B), 규칙 오버레이, 확신도 재계산.

decisions.jsonl 의 사이클 기록(manager.arm 이 있는 것)과 당시 입력 컨텍스트 아카이브로
20일(지수 대비) 에피소드를 만든다. 측정 전용(매매 경로 무관).

- arm 별: BUY−HOLD 스프레드(+종목 부트스트랩 CI), BUY 절대수익.
- B BUY vs A BUY.
- 오버레이(사후 규칙): R1 KR 위험회피 국면 BUY 제외 · R2 당일 뉴스/공시 BUY 제외 ·
  R3 얕은 눌림(−5~−10%) BUY 만 · R4 도시에 유무.
- 확신도: 코드(v1) · LLM 자체 · v2(코드 − 셋업·안정화 항목, LLM 50% 혼합) IC.
- 판정(미리 고정, 사용자 브리핑 대상): B BUY−HOLD > 0 & CI 하단 > 0 & 양쪽 n≥30 &
  B BUY 초과 > A BUY 초과 & B BUY 절대수익 > 0.
"""
from __future__ import annotations

import json
import re
from datetime import timedelta
from pathlib import Path
from typing import Callable

from . import signals as S

WINDOW = 20
MIN_N = 30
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
                  "dossier": bool(cand.get("dossier"))})
    return f


def load_obs(journal: Path, *, since_ts: float = 0.0,
             ctx_loader: Callable[[str], dict | None] | None = None) -> list[dict]:
    """A/B 사이클의 BUY/HOLD 제안 → 관측."""
    from .archive import load_context, parse_context

    def _ctx(ref):
        try:
            return parse_context(load_context(journal, ref))
        except Exception:
            return None
    loader = ctx_loader or _ctx
    out = []
    if not journal.is_file():
        return out
    for line in journal.read_text(encoding="utf-8").splitlines():
        try:
            r = json.loads(line)
        except ValueError:
            continue
        arm = (r.get("manager") or {}).get("arm")
        ts = S._ts(r.get("ts"))
        if arm not in ("A", "B") or ts is None or ts < since_ts:
            continue
        props = [p for p in r.get("proposals") or [] if p.get("side") in ("BUY", "HOLD")]
        if not props:
            continue
        ctx = loader(r["context_ref"]) if r.get("context_ref") else None
        cc_all = r.get("conviction_code") or {}
        for p in props:
            sym = str(p.get("symbol") or "")
            mkt = p.get("market") or S.symbol_market(sym)
            cc = cc_all.get(sym) if p["side"] == "BUY" else None
            out.append({"symbol": sym, "market": mkt, "ts": r.get("ts"),
                        "label": f"{arm}:{p['side']}",
                        "meta": {"arm": arm, "side": p["side"],
                                 "horizon": p.get("horizon"),
                                 "conv_code": (cc or {}).get("code"),
                                 "conv_llm": (cc or {}).get("llm"),
                                 "conv_v2": conviction_v2(cc),
                                 **_features(ctx, sym, mkt)}})
    return out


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
    ("R4", "bullish 도시에 있는 BUY 만", lambda m: bool(m.get("dossier"))),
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
                            "spread": st, "overlays": ov, "conviction": conv}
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


def build(data_dir: Path | str, *, journal: Path | None = None, since_ts: float = 0.0,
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
    obs = load_obs(journal, since_ts=since_ts)
    res = score(obs, series)
    res["arms_obs"] = {arm: sum(1 for o in obs if o["meta"]["arm"] == arm and
                                o["meta"]["side"] == "BUY") for arm in ("A", "B")}
    return res


def _pp(x):
    return "—" if x is None else f"{x:+.2f}"


def _ci(st):
    ci = st.get("ci95")
    return "—" if not ci else f"[{ci[0]:+.2f}, {ci[1]:+.2f}]"


def to_markdown(res: dict) -> str:
    md = ["# 뇌 그림자 A/B (1-B) — 20일 지수 대비", "",
          f"관측 {res.get('n_obs')} · 성숙 에피소드 {res.get('n_episodes')} · "
          f"BUY 제안(미성숙 포함) A {res.get('arms_obs', {}).get('A')} / B {res.get('arms_obs', {}).get('B')}",
          "", "| arm | BUY n | HOLD n | BUY 초과 | BUY 절대 | BUY−HOLD | 95% CI |",
          "|---|---|---|---|---|---|---|"]
    for arm, lab in (("A", "A 현 뇌"), ("B", "B 도전자")):
        a = res["arms"][arm]
        md.append(f"| {lab} | {a['buy_n']} | {a['hold_n']} | {_pp(a['buy_pp'])} | "
                  f"{_pp(a['buy_abs_pct'])} | {_pp(a['spread'].get('spread_pp'))} | {_ci(a['spread'])} |")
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
    if not a["buy_n"] and not b["buy_n"]:
        return [f"{head}: 아직 채점할 결과 없음"]

    def _arm(x: dict) -> str:
        s = x["spread"].get("spread_pp")
        return f"{'비교 불가' if s is None else f'{s:+.1f}%p'}({x['buy_n']}건)"
    return [f"{head}: 현재 뇌 {_arm(a)} · 도전자 {_arm(b)} · "
            f"{'결론: 도전자 통과' if v.get('pass') else '아직 측정 중'}"]


def save(res: dict, data_dir: Path | str) -> None:
    d = Path(data_dir)
    (d / LATEST_JSON).write_text(json.dumps(res, ensure_ascii=False, indent=1, default=str),
                                 encoding="utf-8")
    (d / LATEST_MD).write_text(to_markdown(res), encoding="utf-8")
