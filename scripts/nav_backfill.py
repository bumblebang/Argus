"""NAV 백필 (0-C 2/2) — `argus nav-backfill` / `python scripts/nav_backfill.py`.

  argus nav-backfill                      # dry-run: 검증표만(기준점 오차·보유 대조), 쓰기 없음
  argus nav-backfill --apply              # nav_daily 에 source=backfill 로 기록(live 행은 보존)
  argus nav-backfill --tx-file data/nav_backfill_tx.json   # 저장된 거래내역 재사용(API 미호출)
  argus nav-backfill --sleeves            # 0-D 슬리브(밸류·뇌·close_scan·기타) 기여 + 대사

현재 실계좌(data/account_snapshot.json)를 기준으로 거래내역을 되감는다(src/eval/nav_backfill).
--root 는 다른 체크아웃(개발 worktree)에서 운영 데이터·.env·토큰 캐시를 쓰기 위한 옵션이다 —
토큰 캐시를 공유해야 재발급으로 데몬 토큰을 무효화하지 않는다.
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from datetime import date as Date, datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))


def _fmt_ts(ts: float) -> str:
    return datetime.fromtimestamp(ts).strftime("%m-%d %H:%M")


def load_anchors(store, book: str, since_ts: float) -> list[tuple[float, float]]:
    """live_sync·reconcile 이벤트의 실제 현금(장부 통화). 조회 실패 행은 제외."""
    out = []
    rows = store.conn.execute(
        "SELECT ts, payload FROM events WHERE kind IN ('live_sync','reconcile') AND ts>=? ORDER BY ts",
        (since_ts,)).fetchall()
    for ts, payload in rows:
        try:
            p = json.loads(payload or "{}")
        except ValueError:
            continue
        if p.get("cash_ok") is False or p.get("error"):
            continue
        c = (p.get("cash") or {}).get(book)
        if isinstance(c, (int, float)):
            out.append((float(ts), float(c)))
    return out


def load_qty_anchors(store, since_ts: float) -> list[tuple[float, dict]]:
    """live_sync 의 실제 보유 수량 {symbol: qty} (시장 구분 없음)."""
    out = []
    for ts, payload in store.conn.execute(
            "SELECT ts, payload FROM events WHERE kind='live_sync' AND ts>=? ORDER BY ts",
            (since_ts,)).fetchall():
        try:
            p = json.loads(payload or "{}")
        except ValueError:
            continue
        pos = p.get("positions")
        if isinstance(pos, list):
            out.append((float(ts), {str(x.get("symbol")): float(x.get("qty") or 0) for x in pos}))
    return out


HIST_MAX_AGE_H = 6   # fetch_history 캐시는 기본 무기한 — 오래된 캐시(예: 몇 달 전 일봉)를 막는다


def _series(df) -> dict:
    if df is None or len(df) == 0:
        return {}
    return {str(t)[:10]: float(c) for t, c in zip(df["time"], df["close"])}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="NAV 백필")
    ap.add_argument("--since", default="2026-07-15")
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--tx-file", default=None, help="저장된 거래내역 JSON(없으면 API 조회 후 저장)")
    ap.add_argument("--root", default=None, help="운영 체크아웃 경로(데이터·.env·토큰 캐시)")
    ap.add_argument("--books", default="KR,US")
    ap.add_argument("--sleeves", action="store_true", help="슬리브 기여 계산(--apply 시 sleeve_daily 기록)")
    args = ap.parse_args(argv)

    root = Path(args.root).resolve() if args.root else ROOT
    if args.root:
        from dotenv import load_dotenv
        load_dotenv(root / ".env", override=False)
        from src import paths
        paths.set_data_root(root)
        import src.toss_client as tc
        tc._TOKEN_CACHE = root / "data" / ".token.json"

    from src.config import load_config
    from src.engine.store import Store
    from src.eval import nav as N
    from src.eval import nav_backfill as B
    from src.eval.nav_recorder import nav_cfg
    from src.datasources.history import fetch_history as _fetch

    def fetch_history(sym, **kw):
        return _fetch(sym, max_age_hours=HIST_MAX_AGE_H, **kw)
    from src.market_hours import HOLIDAYS

    cfg = load_config(root / "config.yaml")
    ncfg = nav_cfg(cfg.raw)
    store = Store(root / "data" / "state" / "bot.db")
    snap = json.loads((root / "data" / "account_snapshot.json").read_text(encoding="utf-8"))
    now_ts = float(snap["ts"])
    since_ts = datetime.fromisoformat(args.since).replace(tzinfo=N.KST).timestamp()
    print(f"기준 스냅샷: {_fmt_ts(now_ts)} (나이 {int(time.time() - now_ts)}s)")

    tx_path = Path(args.tx_file) if args.tx_file else root / "data" / "nav_backfill_tx.json"
    if args.tx_file and tx_path.exists():
        txs = json.loads(tx_path.read_text(encoding="utf-8"))
        print(f"거래내역 {len(txs)}건 (파일 {tx_path.name})")
    else:
        from src.toss_client import TossClient
        seq = (cfg.raw.get("broker") or {}).get("account_seq")
        client = TossClient(cfg.creds)
        d0 = (Date.fromisoformat(args.since) - timedelta(days=7)).isoformat()
        txs = client.list_transactions_all(seq, date_from=d0, max_pages=100)
        tx_path.write_text(json.dumps(txs, ensure_ascii=False), encoding="utf-8")
        print(f"거래내역 {len(txs)}건 조회 → {tx_path}")
    kinds = {}
    for t in txs:
        k = f"{t.get('marketCountry')}:{t.get('transactionType')}"
        kinds[k] = kinds.get(k, 0) + 1
    print("  유형별:", ", ".join(f"{k}={v}" for k, v in sorted(kinds.items())))

    items = snap.get("items") or []
    fx_series = _series(fetch_history("KRW=X", interval="1d", range_="1y", market="US"))
    qty_anchors = load_qty_anchors(store, since_ts)
    first_live = {b: next((r["date"] for r in store.nav_rows(b) if r["source"] == "live"), None)
                  for b in ("KR", "US")}
    def pct(v):
        return "—" if v is None else f"{v * 100:+.2f}%"

    all_rows, all_sleeves = [], []
    smap = None
    if args.sleeves:
        from src.eval import sleeves as S
        pos = [dict(r) for r in store.conn.execute(
            "SELECT symbol, market, strategy, meta, opened_at FROM positions").fetchall()]
        smap = S.SleeveMap(pos)
    for book in [b.strip() for b in args.books.split(",") if b.strip()]:
        bsnap = (snap.get("books") or {}).get(book) or {}
        cash_now = N._num(bsnap.get("cash"))
        if cash_now is None:
            print(f"[{book}] 스냅샷 현금 없음 — 건너뜀")
            continue
        qty_now = {str(it["symbol"]): float(it["qty"]) for it in items if it.get("market") == book}
        anchors = load_anchors(store, book, since_ts)
        lag, st = B.pick_lag(book, txs, anchors, cash_now=cash_now, qty_now=qty_now,
                             now_ts=now_ts, holidays=HOLIDAYS)
        effs = B.effects(txs, book, {book: lag}, HOLIDAYS)
        print(f"\n[{book}] 결제지연 lag={lag}영업일 · 현금 기준점 {st['n']}개 오차 중앙값 "
              f"{st.get('median_abs') if st.get('median_abs') is None else round(st['median_abs'], 2)}"
              f" · 평균 {None if st['mae'] is None else round(st['mae'], 2)}"
              f" · 최대 {None if st['max_abs'] is None else round(st['max_abs'], 2)}")
        for ts, act, est in st["worst"][:3]:
            print(f"    최대 오차 후보 {_fmt_ts(ts)} 실제 {act:,.2f} / 복원 {est:,.2f}")
        # 보유 수량 대조(live_sync)
        mism = 0
        for ts, actual in qty_anchors:
            _, q = B.state_at(ts, effs, cash_now, qty_now, now_ts)
            mine = {s: v for s, v in actual.items() if (s.isdigit() == (book == "KR"))}
            if {s: round(v, 4) for s, v in q.items()} != {s: round(v, 4) for s, v in mine.items() if v}:
                mism += 1
        print(f"    보유 수량 대조: live_sync {len(qty_anchors)}개 중 불일치 {mism}")

        bench_sym = ncfg["bench"].get(book)
        bench = _series(fetch_history(bench_sym, interval="1d", range_="1y", market=book))
        end = first_live[book] or "9999-12-31"
        last_due = None
        for back in range(0, 7):
            cand = N.record_due(book, now_ts - back * 86400)
            if cand:
                last_due = cand
                break
        dates = [d for d in sorted(bench) if args.since <= d < end and (last_due is None or d <= last_due)]
        syms = set(qty_now) | {s for e in effs for s in e["qty"]}
        closes = {bench_sym: bench}
        for s in sorted(syms):
            closes[s] = _series(fetch_history(s, interval="1d", range_="1y", market=book))
        stale = sorted(s for s, ser in closes.items()
                       if dates and (s in qty_now or s == bench_sym) and (not ser or max(ser) < dates[-1]))
        if stale:
            print(f"    [경고] 마지막 복원일({dates[-1]})까지 종가가 없는 종목(직전 종가 이월): {', '.join(stale)}")
        rows = B.reconstruct(book, dates, effs, cash_now=cash_now, qty_now=qty_now, now_ts=now_ts,
                             closes=closes, bench_symbol=bench_sym, fx=fx_series)
        noted = [r for r in rows if r.get("note") and r["note"] != "baseline"]
        print(f"    복원 {len(rows)}일 ({dates[0] if dates else '-'} ~ {dates[-1] if dates else '-'}),"
              f" 주석 있는 날 {len(noted)}")
        for r in noted[:5]:
            print(f"      {r['date']} {r['note']}")
        if rows:
            last = rows[-1]
            print(f"    마지막 복원일 equity {last['equity']:,.2f} / 현재 스냅샷 equity "
                  f"{N._num(bsnap.get('equity')) or 0:,.2f}")
            daily = N.daily_returns(rows, bench_key=bench_sym)
            s = N.summarize(daily, rf_annual=ncfg["risk_free_annual"])
            print(f"    TWR {pct(s['twr'])} · 지수 {pct(s.get('bench'))} · 지수 대비 {pct(s.get('excess'))}"
                  f" · 노출 매칭 초과 {pct(s.get('exposure_matched_excess'))}"
                  f" · 최대낙폭 {pct(s['max_drawdown'])} · 평균 노출 {pct(s.get('avg_exposure'))}")
        all_rows += rows
        if smap is not None and rows:
            live = {r["date"]: r for r in store.nav_rows(book) if r["source"] == "live"}
            eq = {r["date"]: r["equity"] for r in rows}
            eq.update({d: r["equity"] for d, r in live.items()})
            fl = {d: r["ext_flow"] for d, r in live.items()}
            srows = S.sleeve_daily(book, [r["date"] for r in rows], effs, cash_now=cash_now,
                                   qty_now=qty_now, now_ts=now_ts, closes=closes, smap=smap,
                                   equity=eq, flows=fl)
            bret = {d["date"]: d.get("bench_r") for d in N.daily_returns(rows, bench_key=bench_sym)}
            ss = S.summarize(srows, equity=eq, bench_ret=bret)
            ccy = "원" if book == "KR" else "$"
            print(f"    슬리브 기여 (대사 잔차 최대 {ss['_check']['max_abs_residual']:,.2f}{ccy}):")
            for sl in (*S.SLEEVES, "income", "residual"):
                e = ss.get(sl)
                if not e:
                    continue
                roc = e.get("return_on_capital")
                print(f"      {sl:10s} 손익 {e['pnl']:>12,.2f}{ccy}  기여 {pct(e.get('contrib'))}"
                      + (f"  실현 {e['realized']:>11,.2f}  평균원가 {e['avg_cost_basis']:>12,.2f}"
                         f"  원가대비 {pct(roc)}  초과 {pct(e.get('exposure_matched_excess'))}"
                         f"  보유일 {e['days_held']}" if sl in S.SLEEVES else ""))
            all_sleeves += srows

    if not args.apply:
        print("\n(dry-run — 기록하지 않음. --apply 로 nav_daily 에 source=backfill 기록)")
        return 0
    existing = {(r["date"], r["book"]): r["source"] for r in store.nav_rows()}
    n = 0
    for r in all_rows:
        if existing.get((r["date"], r["book"])) == "live":
            continue
        n += int(store.upsert_nav(r, replace=True))
    print(f"\n기록 {n}행 (live 행 보존)")
    if all_sleeves:
        print(f"sleeve_daily 기록 {store.upsert_sleeves(all_sleeves)}행")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
