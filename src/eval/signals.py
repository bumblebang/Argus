"""0-E 신호 레지스트리 v0 — 흩어진 판단 라벨을 같은 잣대(지수 대비 전방 초과)로 채점.

신호 = 관측(종목·시각·라벨 또는 연속값) 목록을 만드는 함수 + 비교 규칙.
  spread: 비교쌍 (treat, base) 마다 treat 평균 초과 − base 평균 초과. 기대 방향은 항상 +.
  ic:     한 라벨 안에서 연속값(확신도 등)과 초과의 순위상관 + 중앙값 상·하위 절반 스프레드.

표본 = 종목 에피소드(stance_excess 와 같은 규칙): 같은 (종목, 라벨)이 창 안에 다시 찍히면
첫 건만. 창이 안 끝난 관측은 뺀다. 신뢰구간은 종목 단위 부트스트랩(같은 종목 반복 관측의
상관을 무시하면 CI 가 과하게 좁아진다).

상태(사전 고정): effective = n ≥ 30(양쪽) 이고 CI 하한 > 0 / harmful = n ≥ 30 이고 CI 상한 < 0
/ inconclusive = 그 외 / no_data = 관측 없음. **매매 경로에는 연결하지 않는다(측정 전용).**
"""
from __future__ import annotations

import json
import random
import statistics
import time
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Iterable

from . import plain
from .labels import asof_local_date, parse_asof, symbol_market
from .stance_excess import BENCHMARKS, _window_return

MIN_N_STATUS = 30
BOOT_ITERS = 2000
BOOT_SEED = 20261220
RECENT_DAYS = 60
# 0-B 이전 데이터는 모델 기록이 없어 날짜 경계로 구간을 나눈다.
ERAS = (("~10-31", None, date(2026, 11, 1)),
        ("11-01~11-11 sonnet drift", date(2026, 11, 1), date(2026, 11, 12)),
        ("11-12~ athena 5.5 high", date(2026, 11, 12), None))


def era_of(d: date) -> str:
    for name, lo, hi in ERAS:
        if (lo is None or d >= lo) and (hi is None or d < hi):
            return name
    return ERAS[-1][0]


@dataclass
class Signal:
    id: str
    source: str
    observe: Callable[[dict], list[dict]]
    kind: str = "spread"                       # spread | ic
    comparisons: tuple = ()                    # spread: ((treat, base), ...)
    ic_label: str | None = None                # ic: 이 라벨 안에서만
    horizon: str = "swing"
    note: str = ""


# ---------------------------------------------------------------- 에피소드


def episodes(obs: Iterable[dict], *, window_days: int, series: Callable[[str], list],
             benchmarks: dict | None = None) -> tuple[list[dict], dict]:
    """관측 → 성숙 에피소드 [{symbol, market, label, value, start, excess_pp, meta}]."""
    bench = benchmarks or BENCHMARKS
    rows, skipped = [], {}
    prepared = []
    for o in obs:
        dt = parse_asof(o.get("ts"))
        sym = str(o.get("symbol") or "")
        if dt is None or not sym or o.get("label") is None:
            continue
        prepared.append((dt, sym, o))
    prepared.sort(key=lambda r: r[0])
    until: dict = {}
    for dt, sym, o in prepared:
        mkt = o.get("market") or symbol_market(sym)
        start = asof_local_date(dt, mkt)
        key = (sym, str(o["label"]))
        if key in until and start < until[key]:
            skipped["dup_episode"] = skipped.get("dup_episode", 0) + 1
            continue
        end = start + timedelta(days=window_days)
        b = bench.get(mkt)
        b_ret = _window_return(series(b), start, end) if b else None
        s_ret = _window_return(series(sym), start, end)
        if s_ret is None or b_ret is None:
            skipped["immature_or_no_data"] = skipped.get("immature_or_no_data", 0) + 1
            continue
        until[key] = end
        rows.append({"symbol": sym, "market": mkt, "label": str(o["label"]),
                     "value": o.get("value"), "start": start,
                     "excess_pp": (s_ret - b_ret) * 100, "meta": o.get("meta") or {}})
    return rows, skipped


# ---------------------------------------------------------------- 통계


def _by_symbol(rows: list[dict]) -> list[list[float]]:
    g: dict[str, list[float]] = {}
    for r in rows:
        g.setdefault(r["symbol"], []).append(r["excess_pp"])
    return list(g.values())


def _resample_mean(clusters: list[list[float]], rng: random.Random) -> float | None:
    pick = [x for _ in clusters for x in clusters[rng.randrange(len(clusters))]]
    return sum(pick) / len(pick) if pick else None


def spread_stats(treat: list[dict], base: list[dict], *, iters: int = BOOT_ITERS,
                 seed: int = BOOT_SEED) -> dict:
    t = [r["excess_pp"] for r in treat]
    b = [r["excess_pp"] for r in base]
    out = {"n_treat": len(t), "n_base": len(b),
           "n_symbols_treat": len({r["symbol"] for r in treat}),
           "treat_avg_pp": _r(statistics.mean(t)) if t else None,
           "base_avg_pp": _r(statistics.mean(b)) if b else None,
           "spread_pp": None, "spread_median_pp": None, "ci95": None,
           "beat_rate_treat": _r(sum(1 for x in t if x > 0) / len(t), 3) if t else None}
    if not t or not b:
        return out
    out["spread_pp"] = _r(statistics.mean(t) - statistics.mean(b))
    out["spread_median_pp"] = _r(statistics.median(t) - statistics.median(b))
    ct, cb = _by_symbol(treat), _by_symbol(base)
    if iters > 0 and len(ct) >= 2 and len(cb) >= 2:
        rng = random.Random(seed)
        diffs = sorted(_resample_mean(ct, rng) - _resample_mean(cb, rng) for _ in range(iters))
        out["ci95"] = [_r(diffs[int(0.025 * iters)]), _r(diffs[int(0.975 * iters) - 1])]
    return out


def _ranks(xs: list[float]) -> list[float]:
    order = sorted(range(len(xs)), key=lambda i: xs[i])
    ranks = [0.0] * len(xs)
    i = 0
    while i < len(order):
        j = i
        while j + 1 < len(order) and xs[order[j + 1]] == xs[order[i]]:
            j += 1
        avg = (i + j) / 2.0 + 1.0
        for k in range(i, j + 1):
            ranks[order[k]] = avg
        i = j + 1
    return ranks


def spearman(xs: list[float], ys: list[float]) -> float | None:
    if len(xs) < 3:
        return None
    rx, ry = _ranks(xs), _ranks(ys)
    mx, my = statistics.mean(rx), statistics.mean(ry)
    sxy = sum((a - mx) * (b - my) for a, b in zip(rx, ry))
    sx = sum((a - mx) ** 2 for a in rx) ** 0.5
    sy = sum((b - my) ** 2 for b in ry) ** 0.5
    return sxy / (sx * sy) if sx > 0 and sy > 0 else None


def ic_stats(rows: list[dict], *, iters: int = BOOT_ITERS, seed: int = BOOT_SEED) -> dict:
    """연속값 vs 초과: 순위상관(+종목 부트스트랩 CI) · 중앙값 분할 스프레드(상위−하위)."""
    rows = [r for r in rows if isinstance(r.get("value"), (int, float))]
    out = {"n": len(rows), "ic": None, "ic_ci95": None}
    if len(rows) < 3:
        out.update(spread_stats([], []))
        return out
    out["ic"] = _r(spearman([r["value"] for r in rows], [r["excess_pp"] for r in rows]), 3)
    med = statistics.median(r["value"] for r in rows)
    hi = [r for r in rows if r["value"] > med]
    lo = [r for r in rows if r["value"] <= med]
    out.update(spread_stats(hi, lo, iters=iters, seed=seed))
    g: dict[str, list[dict]] = {}
    for r in rows:
        g.setdefault(r["symbol"], []).append(r)
    clusters = list(g.values())
    if iters >= 4 and len(clusters) >= 3:
        rng = random.Random(seed + 1)
        ics = []
        for _ in range(iters // 4):
            pick = [r for _ in clusters for r in clusters[rng.randrange(len(clusters))]]
            v = spearman([r["value"] for r in pick], [r["excess_pp"] for r in pick])
            if v is not None:
                ics.append(v)
        if ics:
            ics.sort()
            out["ic_ci95"] = [_r(ics[int(0.025 * len(ics))], 3),
                              _r(ics[int(0.975 * len(ics)) - 1], 3)]
    return out


def status_of(st: dict, min_n: int = MIN_N_STATUS) -> str:
    n_t, n_b = st.get("n_treat") or 0, st.get("n_base") or 0
    if n_t == 0 and n_b == 0:
        return "no_data"
    ci = st.get("ci95")
    if min(n_t, n_b) >= min_n and ci:
        if ci[0] > 0:
            return "effective"
        if ci[1] < 0:
            return "harmful"
    return "inconclusive"


def _r(x, nd: int = 2):
    return None if x is None else round(float(x), nd)


# ---------------------------------------------------------------- 평가


def _segments(rows: list[dict], key: Callable[[dict], str | None]) -> dict[str, list[dict]]:
    out: dict[str, list[dict]] = {}
    for r in rows:
        k = key(r)
        if k:
            out.setdefault(k, []).append(r)
    return out


def evaluate_signal(sig: Signal, rows: list[dict], *, today: date,
                    iters: int = BOOT_ITERS) -> dict:
    """에피소드 → {markets: {mkt: [비교 결과]}}."""
    res: dict[str, Any] = {"id": sig.id, "source": sig.source, "kind": sig.kind,
                           "horizon": sig.horizon, "note": sig.note, "markets": {}}
    cut = today - timedelta(days=RECENT_DAYS)
    for mkt in sorted({r["market"] for r in rows}):
        mrows = [r for r in rows if r["market"] == mkt]
        comps = []
        if sig.kind == "spread":
            for treat, base in sig.comparisons:
                t = [r for r in mrows if r["label"] == treat]
                b = [r for r in mrows if r["label"] == base]
                st = spread_stats(t, b, iters=iters)
                st["status"] = status_of(st)
                rt = [r for r in t if r["start"] >= cut]
                rb = [r for r in b if r["start"] >= cut]
                st["recent60"] = {k: v for k, v in spread_stats(rt, rb, iters=200).items()
                                  if k in ("n_treat", "n_base", "spread_pp")}
                st["by_era"] = _seg_spreads(t, b, lambda r: era_of(r["start"]))
                st["by_model"] = _seg_spreads(t, b, lambda r: r["meta"].get("model"))
                comps.append({"name": f"{treat} − {base}", **st})
        else:
            sub = [r for r in mrows if sig.ic_label is None or r["label"] == sig.ic_label]
            st = ic_stats(sub, iters=iters)
            st["status"] = status_of(st)
            st["by_era"] = {k: {"n": len(v), "ic": ic_stats(v, iters=0)["ic"]}
                            for k, v in _segments(sub, lambda r: era_of(r["start"])).items()}
            comps.append({"name": f"{sig.ic_label or '전체'} 내 상위 − 하위 절반", **st})
        res["markets"][mkt] = comps
    return res


def _seg_spreads(t: list[dict], b: list[dict], key) -> dict:
    st, sb = _segments(t, key), _segments(b, key)
    out = {}
    for k in sorted(set(st) | set(sb)):
        s = spread_stats(st.get(k, []), sb.get(k, []), iters=0)
        out[k] = {"n_treat": s["n_treat"], "n_base": s["n_base"], "spread_pp": s["spread_pp"]}
    return out


def run_registry(signals: list[Signal], ctx: dict, *, window_days: dict[str, int],
                 series: Callable[[str], list], today: date | None = None,
                 iters: int = BOOT_ITERS) -> dict:
    today = today or datetime.now(timezone.utc).date()
    out = {"asof": time.time(), "today": today.isoformat(), "min_n": MIN_N_STATUS,
           "window_days": window_days, "signals": {}}
    for sig in signals:
        try:
            obs = sig.observe(ctx)
        except Exception as e:      # 한 신호가 깨져도 나머지는 채점
            out["signals"][sig.id] = {"id": sig.id, "error": f"{type(e).__name__}: {e}",
                                      "markets": {}}
            continue
        rows, skipped = episodes(obs, window_days=window_days.get(sig.horizon, 20),
                                 series=series)
        r = evaluate_signal(sig, rows, today=today, iters=iters)
        r["n_obs"] = len(obs)
        r["skipped"] = skipped
        out["signals"][sig.id] = r
    return out


def status_map(result: dict) -> dict[str, str]:
    out = {}
    for sid, s in (result.get("signals") or {}).items():
        for mkt, comps in (s.get("markets") or {}).items():
            for c in comps:
                out[f"{sid}|{mkt}|{c['name']}"] = c.get("status")
    return out


def status_changes(prev: dict | None, cur: dict) -> list[str]:
    """이전 결과 대비 상태가 effective/harmful 로 바뀌었거나 거기서 벗어난 항목."""
    if not prev:
        return []
    a, b = status_map(prev), status_map(cur)
    lines = []
    for k, s in sorted(b.items()):
        p = a.get(k)
        if p and p != s and ({p, s} & {"effective", "harmful"}):
            sid, mkt, name = k.split("|", 2)
            lines.append(plain.signal_change(sid, mkt, name, p, s))
    return lines


STATUS_KO = {"effective": "유효", "harmful": "역효과", "inconclusive": "판단 보류",
             "no_data": "데이터 없음"}


def to_markdown(result: dict) -> str:
    lines = [f"# 신호 레지스트리 — {result.get('today')}", "",
             f"창(캘린더일) {result.get('window_days')} · 상태 기준 n ≥ {result.get('min_n')} "
             "양쪽, 종목 부트스트랩 95% CI", "",
             "| 신호 | 시장 | 비교 | n(처리/기준) | 스프레드 %p | 95% CI | 최근60일 | IC | 상태 |",
             "|---|---|---|---|---|---|---|---|---|"]
    for sid, s in (result.get("signals") or {}).items():
        if s.get("error"):
            lines.append(f"| {sid} | — | 오류 | — | — | — | — | — | {s['error']} |")
            continue
        if not s.get("markets"):
            lines.append(f"| {sid} | — | — | 0 | — | — | — | — | 데이터 없음 |")
        for mkt, comps in s["markets"].items():
            for c in comps:
                ci = c.get("ci95")
                rec = (c.get("recent60") or {}).get("spread_pp")
                lines.append(
                    f"| {sid} | {mkt} | {c['name']} | {c.get('n_treat')}/{c.get('n_base')} | "
                    f"{_fmt(c.get('spread_pp'))} | {'—' if not ci else f'[{ci[0]:+.2f}, {ci[1]:+.2f}]'} | "
                    f"{_fmt(rec)} | {c.get('ic') if c.get('ic') is not None else '—'} | "
                    f"{STATUS_KO.get(c.get('status'), c.get('status'))} |")
    lines += ["", "측정 전용 — 매매 경로에 연결하지 않음. 같은 기간 표본이라 국면 편중 주의."]
    return "\n".join(lines) + "\n"


def _fmt(v) -> str:
    return "—" if v is None else f"{v:+.2f}"


# ---------------------------------------------------------------- 관측 소스


def _json(s) -> dict:
    if isinstance(s, dict):
        return s
    try:
        v = json.loads(s or "{}")
        return v if isinstance(v, dict) else {}
    except (TypeError, ValueError):
        return {}


def obs_athena(ctx: dict) -> list[dict]:
    store = ctx["store"]
    with store._lock:
        rows = store.conn.execute(
            "SELECT symbol, market, created_at, conviction, evidence FROM dossiers "
            "WHERE created_at >= ?", (ctx["since"],)).fetchall()
    out = []
    for r in rows:
        ev = _json(r["evidence"])
        st = str(ev.get("stance") or "").lower()
        if not st:
            continue
        out.append({"symbol": r["symbol"], "market": r["market"], "ts": float(r["created_at"]),
                    "label": st, "value": r["conviction"],
                    "meta": {"model": ev.get("llm_model_resolved") or ev.get("llm_model"),
                             "prompt_rev": ev.get("prompt_rev")}})
    return out


def _decisions(ctx: dict, where: str) -> list:
    store = ctx["store"]
    with store._lock:
        return store.conn.execute(
            f"SELECT ts, symbol, action, verdict, payload FROM decisions "
            f"WHERE ts >= ? AND {where}", (ctx["since"],)).fetchall()


def _decision_model(payload: dict) -> str | None:
    m = ((payload.get("manager") or {}).get("decision") or {})
    return m.get("model_resolved") or m.get("model")


def _is_challenger(payload: dict) -> bool:
    """도전자(B) 프롬프트의 판단인가 — 본선 뇌의 신호로 세지 않는다(brain_ab 이 따로 채점)."""
    return (payload.get("manager") or {}).get("arm") == "B"


def obs_brain_selection(ctx: dict) -> list[dict]:
    out = []
    for r in _decisions(ctx, "action IN ('BUY','HOLD')"):
        p = _json(r["payload"])
        if _is_challenger(p):
            continue
        out.append({"symbol": r["symbol"], "ts": float(r["ts"]),
                    "label": "buy" if r["action"] == "BUY" else "hold",
                    "meta": {"model": _decision_model(p)}})
    return out


def obs_validator(ctx: dict) -> list[dict]:
    out = []
    for r in _decisions(ctx, "action='BUY' AND verdict IN ('approved','vetoed')"):
        p = _json(r["payload"])
        if _is_challenger(p):
            continue
        out.append({"symbol": r["symbol"], "ts": float(r["ts"]), "label": r["verdict"],
                    "meta": {"model": _decision_model(p)}})
    return out


def _jsonl(path: Path) -> list[dict]:
    if not path.is_file():
        return []
    out = []
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            v = json.loads(line)
        except ValueError:
            continue
        if isinstance(v, dict):
            out.append(v)
    return out


def _ts(v) -> float | None:
    if isinstance(v, (int, float)):
        return float(v)
    dt = parse_asof(v)
    return dt.timestamp() if dt else None


def obs_value_stance(ctx: dict) -> list[dict]:
    out = []
    for rec in _jsonl(Path(ctx["data_dir"]) / "value_stance_history.jsonl"):
        ts = _ts(rec.get("ts"))
        if ts is None or ts < ctx["since"] or not rec.get("stance"):
            continue
        out.append({"symbol": rec.get("symbol"), "ts": ts, "label": str(rec["stance"]),
                    "value": rec.get("conviction"), "meta": {}})
    return out


def obs_value_timing(ctx: dict) -> list[dict]:
    """타이밍 게이트 탈락(funnel dropped stage=timing) vs 통과(LLM 에 넘긴 후보).

    funnel 에는 탈락 종목만 있어, 통과 종목은 value_decisions 의 context_archive 에 보관된
    candidates(= 게이트 통과 후보, funnel gated 수와 일치)에서 읽는다.
    """
    import gzip

    d = Path(ctx["data_dir"])
    out = []
    for f in _jsonl(d / "value_funnel.jsonl"):
        ts = _ts(f.get("ts"))
        if ts is None or ts < ctx["since"]:
            continue
        for x in f.get("dropped") or []:
            if x.get("stage") == "timing":
                out.append({"symbol": str(x.get("symbol")), "market": f.get("market"),
                            "ts": ts, "label": "fail", "meta": {}})
    for rec in _jsonl(d / "value_decisions.jsonl"):
        ts = _ts(rec.get("ts"))
        ref = rec.get("context_ref")
        if ts is None or ts < ctx["since"] or not ref:
            continue
        try:
            c = json.loads(gzip.open(d / ref).read())
        except (OSError, ValueError):
            continue
        model = _decision_model({"manager": _json(rec.get("manager"))})
        for x in c.get("candidates") or []:
            if isinstance(x, dict) and x.get("symbol"):
                out.append({"symbol": str(x["symbol"]), "market": c.get("market"), "ts": ts,
                            "label": "pass", "meta": {"model": model}})
    return out


def obs_strategy_fit(ctx: dict) -> list[dict]:
    """뇌 BUY 제안(그림자 포함)의 전략이 그 시점 best 전략이었나. 점수 이력이 있어야 한다."""
    hist = sorted(((h["asof"], h.get("best") or {})
                   for h in _jsonl(Path(ctx["data_dir"]) / "strategy_scores_history.jsonl")
                   if isinstance(h.get("asof"), (int, float))), key=lambda x: x[0])
    if not hist:
        return []
    store = ctx["store"]
    with store._lock:
        rows = store.conn.execute(
            "SELECT symbol, strategy, entry_ts AS ts FROM shadow_positions "
            "WHERE sleeve='brain' AND strategy IS NOT NULL AND entry_ts >= ? "
            "UNION ALL SELECT symbol, strategy, opened_at AS ts FROM positions "
            "WHERE strategy IS NOT NULL AND strategy != 'value' AND opened_at >= ?",
            (ctx["since"], ctx["since"])).fetchall()
    asofs = [h[0] for h in hist]
    from bisect import bisect_right
    out = []
    for r in rows:
        ts = float(r["ts"] or 0)
        i = bisect_right(asofs, ts) - 1
        if i < 0:
            continue
        best = hist[i][1].get(str(r["symbol"]))
        if not best:
            continue
        out.append({"symbol": r["symbol"], "ts": ts,
                    "label": "fit" if r["strategy"] == best else "other", "meta": {}})
    return out


SIGNALS: list[Signal] = [
    Signal("athena.stance", "dossiers", obs_athena,
           comparisons=(("bullish", "neutral"), ("neutral", "bearish")),
           note="Athena 강세가 중립보다, 중립이 약세보다 나은가"),
    Signal("athena.conviction", "dossiers", obs_athena, kind="ic", ic_label="bullish",
           note="강세 도시에 안에서 확신도가 높을수록 나은가"),
    Signal("brain.selection", "decisions", obs_brain_selection,
           comparisons=(("buy", "hold"),),
           note="뇌가 매수 제안한 종목이 같은 기간 관망한 후보보다 나은가"),
    Signal("validator.verdict", "decisions", obs_validator,
           comparisons=(("approved", "vetoed"),),
           note="검증 승인 BUY 가 거부 BUY 보다 나은가"),
    Signal("value.stance", "value_stance_history", obs_value_stance,
           comparisons=(("undervalued", "fair"), ("fair", "value_trap")),
           note="밸류 저평가가 적정보다, 적정이 가치함정보다 나은가"),
    Signal("value.timing_gate", "value_funnel", obs_value_timing,
           comparisons=(("pass", "fail"),),
           note="밸류 타이밍 게이트 통과(LLM 후보)가 탈락보다 나은가"),
    Signal("strategy.fit", "strategy_scores_history", obs_strategy_fit,
           comparisons=(("fit", "other"),),
           note="그 시점 백테스트 best 전략으로 낸 뇌 제안이 나머지보다 나은가(12-20부터 이력 축적)"),
]


# ---------------------------------------------------------------- 실행·저장

LATEST_JSON = "signal_registry_latest.json"
LATEST_MD = "signal_registry_latest.md"


def build_and_save(store, data_dir: Path | str, cfg: dict | None = None, *,
                   since_days: float = 365.0, now: float | None = None,
                   iters: int = BOOT_ITERS) -> tuple[dict, list[str]]:
    """전 신호 채점 → data/signal_registry_latest.{json,md}. 반환 (결과, 상태 전이 줄)."""
    from ..shadow_ledger import horizon_calendar_days, load_daily_series

    data_dir = Path(data_dir)
    now = now or time.time()
    cache: dict[str, list] = {}

    def series(sym: str) -> list:
        if sym not in cache:
            cache[sym] = load_daily_series(data_dir, sym)
        return cache[sym]

    ctx = {"store": store, "data_dir": data_dir, "since": now - since_days * 86400}
    wd = {"swing": horizon_calendar_days("swing", cfg)}
    result = run_registry(SIGNALS, ctx, window_days=wd, series=series,
                          today=datetime.fromtimestamp(now, timezone.utc).date(), iters=iters)
    p = data_dir / LATEST_JSON
    prev = None
    if p.is_file():
        try:
            prev = json.loads(p.read_text(encoding="utf-8"))
        except ValueError:
            prev = None
    lines = status_changes(prev, result)
    p.write_text(json.dumps(result, ensure_ascii=False, indent=1, default=str), encoding="utf-8")
    (data_dir / LATEST_MD).write_text(to_markdown(result), encoding="utf-8")
    return result, lines
