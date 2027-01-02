"""data/state/flow.db — 투자 지도의 원자료 저장소.

규칙
- 날짜를 두 개 적는다: 사건이 일어난 때(event_*·date)와 봇이 안 때(learned_at). "그날 봇이
  무엇을 알고 있었나"를 나중에 그대로 되살리기 위해서다.
- 지우거나 덮어쓰지 않는다. 같은 사실은 한 번만 남고, 고쳐진 숫자는 새 줄로 쌓인다.
- bot.db 와 파일을 나눠 매매 기록에 부담을 주지 않는다.
"""
from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import time
from pathlib import Path
from typing import Iterable

from .. import paths
from ..news_time import FUTURE_SLACK_SEC, news_date, parse_news_ts

SCHEMA = """
CREATE TABLE IF NOT EXISTS facts(
  id INTEGER PRIMARY KEY,
  kind TEXT NOT NULL,            -- news | disclosure | report | central_bank
  source TEXT NOT NULL,
  symbol TEXT, market TEXT,
  title TEXT NOT NULL, summary TEXT, url TEXT,
  event_ts REAL NOT NULL, event_date TEXT NOT NULL,
  learned_at REAL NOT NULL,
  backfill INTEGER NOT NULL DEFAULT 0,   -- 1 = 나중에 한꺼번에 넣은 과거분(채점에 쓰지 않는다)
  important INTEGER NOT NULL DEFAULT 0,  -- 1 = 증자·합병·실적 같은 중요 공시
  dup_of INTEGER,                        -- 같은 제목이 먼저 들어온 사건
  extra TEXT,
  ukey TEXT NOT NULL UNIQUE
);
CREATE INDEX IF NOT EXISTS ix_facts_date ON facts(event_date);
CREATE INDEX IF NOT EXISTS ix_facts_symbol ON facts(symbol, event_date);
CREATE INDEX IF NOT EXISTS ix_facts_source ON facts(source, event_ts);
CREATE INDEX IF NOT EXISTS ix_facts_title ON facts(title);

-- 이익 전망: 하루 한 장. 회계연도 끝(fiscal_end)으로 구분해 해가 바뀌어도 같은 해끼리 비교된다.
CREATE TABLE IF NOT EXISTS estimates(
  asof TEXT NOT NULL, symbol TEXT NOT NULL, source TEXT NOT NULL,
  horizon TEXT NOT NULL,         -- Y(연간) | Q(분기)
  fiscal_end TEXT NOT NULL,
  market TEXT, rel TEXT,         -- rel: 0y, +1y, 0q, +1q
  eps REAL, eps_7d REAL, eps_30d REAL, eps_60d REAL, eps_90d REAL,
  analysts INTEGER, up_7d INTEGER, up_30d INTEGER, down_7d INTEGER, down_30d INTEGER,
  revenue REAL, currency TEXT, learned_at REAL NOT NULL,
  PRIMARY KEY(asof, symbol, source, horizon, fiscal_end)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS ix_est_symbol ON estimates(symbol, horizon, fiscal_end, asof);

CREATE TABLE IF NOT EXISTS consensus(
  asof TEXT NOT NULL, symbol TEXT NOT NULL, source TEXT NOT NULL,
  market TEXT, target_mean REAL, target_median REAL, target_high REAL, target_low REAL,
  target_n INTEGER, rating REAL, price REAL, learned_at REAL NOT NULL,
  PRIMARY KEY(asof, symbol, source)
) WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS targets(
  symbol TEXT NOT NULL, source TEXT NOT NULL, firm TEXT NOT NULL, date TEXT NOT NULL,
  market TEXT, prior REAL, current REAL NOT NULL, grade TEXT, action TEXT,
  learned_at REAL NOT NULL, backfill INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY(symbol, source, firm, date, current)
) WITHOUT ROWID;

-- 금리·신용·환율. 나중에 수정된 값은 새 줄로 남긴다(가장 늦게 안 값이 지금 값).
CREATE TABLE IF NOT EXISTS series(
  name TEXT NOT NULL, date TEXT NOT NULL, learned_at REAL NOT NULL, value REAL NOT NULL,
  PRIMARY KEY(name, date, learned_at)
) WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS symbols(
  symbol TEXT PRIMARY KEY, market TEXT, name TEXT, yahoo TEXT, updated_at REAL
) WITHOUT ROWID;

-- 시장·금리·유가 민감도: 한 주에 한 번 새로 잰다. 업종 묶음은 symbol 이 '@금융' 모양
CREATE TABLE IF NOT EXISTS links(
  asof TEXT NOT NULL, market TEXT NOT NULL, symbol TEXT NOT NULL, factor TEXT NOT NULL,
  beta REAL NOT NULL, t REAL, weeks INTEGER, members INTEGER, learned_at REAL NOT NULL,
  PRIMARY KEY(asof, market, symbol, factor)      -- 업종 이름은 두 시장이 같다
) WITHOUT ROWID;

-- 경고가 켜지고 꺼진 때. 나중에 '그 경고가 맞았나'를 채점하는 재료
CREATE TABLE IF NOT EXISTS marks(
  id INTEGER PRIMARY KEY, kind TEXT NOT NULL, subject TEXT NOT NULL, market TEXT,
  event TEXT NOT NULL,           -- on(켜짐) | more(더 나빠짐·새로 보유) | off(꺼짐)
  asof TEXT NOT NULL, learned_at REAL NOT NULL, value REAL, detail TEXT
);
CREATE INDEX IF NOT EXISTS ix_marks ON marks(kind, subject, id);

-- 쟁점 = 여러 날에 걸쳐 시장·업종·종목을 움직이는 원인 하나. 규칙은 issues.py
CREATE TABLE IF NOT EXISTS issues(
  id INTEGER PRIMARY KEY, layer TEXT NOT NULL,   -- common | sector | symbol
  subject TEXT NOT NULL,                         -- 공통은 '', 업종 이름, 종목 코드
  title TEXT NOT NULL, state TEXT NOT NULL, side TEXT, affects TEXT,
  since TEXT NOT NULL, last_event TEXT NOT NULL, merged_into INTEGER,
  learned_at REAL NOT NULL, updated_at REAL NOT NULL, backfill INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS ix_issues ON issues(layer, subject, state);

-- '지금 상태' 문장의 모든 판. 지금 판은 valid_to 가 비어 있다
CREATE TABLE IF NOT EXISTS issue_versions(
  id INTEGER PRIMARY KEY, issue_id INTEGER NOT NULL,
  asof TEXT NOT NULL,                            -- 이 날까지의 사건을 읽고 썼다
  valid_from REAL NOT NULL, valid_to REAL,       -- 봇이 이 문장을 믿고 있던 기간
  state TEXT, side TEXT, now TEXT, refs TEXT, affects TEXT, run_id INTEGER
);
CREATE INDEX IF NOT EXISTS ix_issue_versions ON issue_versions(issue_id, valid_to);

CREATE TABLE IF NOT EXISTS issue_points(
  id INTEGER PRIMARY KEY, issue_id INTEGER NOT NULL, date TEXT NOT NULL, text TEXT NOT NULL, refs TEXT NOT NULL,
  stage TEXT NOT NULL,                           -- 가안 | 확정
  learned_at REAL NOT NULL, ended_at REAL, ended_why TEXT, replaced_by INTEGER, run_id INTEGER
);
CREATE INDEX IF NOT EXISTS ix_issue_points ON issue_points(issue_id, ended_at);

-- 공통 쟁점이 업종에 어떻게 닿는가
CREATE TABLE IF NOT EXISTS issue_links(
  id INTEGER PRIMARY KEY, common_id INTEGER NOT NULL, sector TEXT NOT NULL, how TEXT NOT NULL, refs TEXT,
  valid_from REAL NOT NULL, valid_to REAL, maker TEXT, run_id INTEGER
);
CREATE INDEX IF NOT EXISTS ix_issue_links ON issue_links(sector, valid_to);

-- 투자 의견서. 하루 한 장, 고치지 않는다
CREATE TABLE IF NOT EXISTS opinions(
  id INTEGER PRIMARY KEY, asof TEXT NOT NULL, made_at REAL NOT NULL, run_id INTEGER, body TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS opinion_scores(
  opinion_id INTEGER NOT NULL, market TEXT NOT NULL, base_date TEXT, end_date TEXT, scored_at REAL,
  move REAL, outcome TEXT, rps REAL, rps_usual REAL,      -- 지수 확률: 의견서와 '평소 비율'의 점수(작을수록 좋다)
  spread REAL, spread_momentum REAL,                       -- 좋게 − 나쁘게 본 업종, 같은 일을 단순 규칙으로 했을 때
  PRIMARY KEY(opinion_id, market)
) WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS signal_scores(
  asof TEXT NOT NULL, signal TEXT NOT NULL, market TEXT NOT NULL, days INTEGER NOT NULL,
  n_on INTEGER, n_off INTEGER, mean_on REAL, mean_off REAL, median_on REAL, median_off REAL, scored_at REAL,
  PRIMARY KEY(asof, signal, market, days)
) WITHOUT ROWID;

-- 종목 종가(신호 채점용). 한 주에 한 번, 최근 구간을 통째로 새 값으로 바꾼다 — 주식 분할이 섞이지 않게
CREATE TABLE IF NOT EXISTS closes(symbol TEXT NOT NULL, date TEXT NOT NULL, close REAL NOT NULL,
  PRIMARY KEY(symbol, date)) WITHOUT ROWID;

-- 어디까지 읽었나. 실패하면 움직이지 않아 다음 회차가 이어 읽는다
CREATE TABLE IF NOT EXISTS cursors(key TEXT PRIMARY KEY, learned_at REAL NOT NULL) WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS ai_runs(
  id INTEGER PRIMARY KEY, task TEXT NOT NULL, started_at REAL NOT NULL, ended_at REAL, ok INTEGER,
  model TEXT, prompt_rev TEXT, cost_usd REAL, tokens_in INTEGER, tokens_out INTEGER,
  facts INTEGER, kept INTEGER, rejected INTEGER, backfill INTEGER NOT NULL DEFAULT 0, detail TEXT
);
CREATE INDEX IF NOT EXISTS ix_ai_runs ON ai_runs(started_at);

CREATE TABLE IF NOT EXISTS runs(
  id INTEGER PRIMARY KEY, job TEXT NOT NULL, started_at REAL NOT NULL, ended_at REAL,
  ok INTEGER, seen INTEGER, added INTEGER, detail TEXT
);
CREATE INDEX IF NOT EXISTS ix_runs_job ON runs(job, started_at);
"""

_SPACE = re.compile(r"\s+")
SUMMARY_MAX = 300
DUP_WINDOW_DAYS = 3
BACKFILL_DAYS = 7                # 이보다 오래된 사건을 이제 알았으면 과거분으로 표시


def db_path(root: Path | None = None) -> Path:
    return (root or paths.data_root()) / "data" / "state" / "flow.db"


def clean(text: object, limit: int | None = None) -> str:
    s = _SPACE.sub(" ", str(text or "")).strip()
    return s if limit is None or len(s) <= limit else s[:limit - 1].rstrip() + "…"


def _ukey(kind: str, symbol: str | None, url: str, title: str, event_date: str) -> str:
    """주소가 있으면 주소로, 없으면 제목+날짜로 같은 사실을 알아본다."""
    what = url or f"{title}|{event_date}"
    return hashlib.sha1(f"{kind}|{symbol or ''}|{what}".encode("utf-8")).hexdigest()


class FlowStore:
    def __init__(self, path: Path | None = None, *, readonly: bool = False):
        self.path = Path(path) if path else db_path()
        if readonly:
            self.conn = sqlite3.connect(f"file:{self.path.as_posix()}?mode=ro", uri=True, timeout=30)
        else:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self.conn = sqlite3.connect(self.path, timeout=60)
            self.conn.execute("PRAGMA journal_mode=WAL")
            self.conn.execute("PRAGMA synchronous=NORMAL")
            self.conn.executescript(SCHEMA)
        self.conn.row_factory = sqlite3.Row

    def close(self) -> None:
        self.conn.close()

    def __enter__(self) -> "FlowStore":
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    # ── 사건 ────────────────────────────────────────────────────────────
    def add_facts(self, items: Iterable[dict], *, now: float | None = None,
                  backfill: bool = False) -> dict:
        """뉴스 모양 dict 를 사건으로 저장. 날짜를 못 읽거나 미래인 것은 넣지 않는다.

        필요한 키: source·title·published. 선택: kind·symbol·market·summary·url·important·extra·
        learned_at(이미 알고 있던 시각이 기록된 경우).
        """
        ts_now = time.time() if now is None else float(now)
        out = {"seen": 0, "added": 0, "undated": 0}
        with self.conn:
            for it in items:
                title = clean(it.get("title"), 400)
                if not title:
                    continue
                out["seen"] += 1
                ts, day = parse_news_ts(it), news_date(it)
                if ts is None or day is None or ts - ts_now > FUTURE_SLACK_SEC:
                    out["undated"] += 1
                    continue
                kind, symbol = it.get("kind") or "news", it.get("symbol") or None
                url, d = str(it.get("url") or "").strip(), day.isoformat()
                ukey = _ukey(kind, symbol, url, title, d)
                if self.conn.execute("SELECT 1 FROM facts WHERE ukey=?", (ukey,)).fetchone():
                    continue
                dup = self.conn.execute(
                    "SELECT id FROM facts WHERE title=? AND kind=? AND symbol IS ? AND dup_of IS NULL"
                    " AND abs(event_ts-?)<=? ORDER BY id LIMIT 1",
                    (title, kind, symbol, ts, DUP_WINDOW_DAYS * 86400)).fetchone()
                # 정기 공시는 제목이 같아도 접수번호(주소)가 다르면 서로 다른 사실이다
                dup_of = dup["id"] if dup and kind != "disclosure" else None
                extra = it.get("extra")
                learned = float(it.get("learned_at") or ts_now)
                # 다른 작업이 같은 기사를 막 넣었을 수 있다 → 충돌은 조용히 넘긴다
                cur = self.conn.execute(
                    "INSERT OR IGNORE INTO facts(kind,source,symbol,market,title,summary,url,event_ts,event_date,"
                    "learned_at,backfill,important,dup_of,extra,ukey) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (kind, it.get("source") or "?", symbol, it.get("market"), title,
                     clean(it.get("summary"), SUMMARY_MAX) or None, url or None, ts, d,
                     learned, int(backfill or learned - ts > BACKFILL_DAYS * 86400),
                     int(bool(it.get("important"))),
                     dup_of, json.dumps(extra, ensure_ascii=False) if extra else None, ukey))
                out["added"] += cur.rowcount
        return out

    def known_urls(self, kind: str, since_date: str) -> set[str]:
        return {r["url"] for r in self.conn.execute(
            "SELECT url FROM facts WHERE kind=? AND event_date>=? AND url IS NOT NULL",
            (kind, since_date))}

    # ── 숫자 ────────────────────────────────────────────────────────────
    def insert(self, table: str, rows: list[dict], verb: str) -> int:
        if not rows:
            return 0
        cols = list(rows[0])
        before = self.conn.total_changes
        with self.conn:
            self.conn.executemany(
                f"{verb} INTO {table}({','.join(cols)}) VALUES({','.join('?' * len(cols))})",
                [tuple(r.get(c) for c in cols) for r in rows])
        return self.conn.total_changes - before

    def add_estimates(self, rows: list[dict]) -> int:
        """같은 날 다시 받으면 그날 줄을 새 값으로 바꾼다(하루 한 장)."""
        return self.insert("estimates", rows, "INSERT OR REPLACE")

    def add_consensus(self, rows: list[dict]) -> int:
        return self.insert("consensus", rows, "INSERT OR REPLACE")

    def add_links(self, rows: list[dict]) -> int:
        return self.insert("links", rows, "INSERT OR REPLACE")

    def add_mark(self, kind: str, subject: str, event: str, *, asof: str, now: float,
                 market: str | None = None, value: float | None = None, detail: dict | None = None) -> None:
        with self.conn:
            self.conn.execute(
                "INSERT INTO marks(kind,subject,market,event,asof,learned_at,value,detail) VALUES(?,?,?,?,?,?,?,?)",
                (kind, subject, market, event, asof, now, value, json.dumps(detail or {}, ensure_ascii=False)))

    def active_marks(self, kind: str) -> dict[str, dict]:
        """지금 켜져 있는 경고: 대상 → 마지막 기록."""
        return {r["subject"]: {**dict(r), "detail": json.loads(r["detail"] or "{}")} for r in self.conn.execute(
            "SELECT * FROM marks WHERE id IN (SELECT max(id) FROM marks WHERE kind=? GROUP BY subject)"
            " AND event<>'off'", (kind,))}

    def add_targets(self, rows: list[dict]) -> int:
        return self.insert("targets", rows, "INSERT OR IGNORE")

    def add_series(self, name: str, points: Iterable[tuple[str, float]], *,
                   now: float | None = None) -> int:
        """새 날짜이거나 값이 고쳐진 것만 추가한다."""
        ts_now = time.time() if now is None else float(now)
        pts = list(points)
        if not pts:
            return 0
        have = self.series(name, since=min(d for d, _ in pts))
        rows = [(name, d, ts_now, float(v)) for d, v in pts if have.get(d) != float(v)]
        with self.conn:
            self.conn.executemany("INSERT OR REPLACE INTO series VALUES(?,?,?,?)", rows)
        return len(rows)

    def series(self, name: str, *, since: str = "", known_at: float | None = None) -> dict[str, float]:
        """날짜 → 값. known_at 을 주면 그 시각에 알고 있던 값으로 돌려준다."""
        q = "SELECT date, value FROM series WHERE name=? AND date>=?"
        args: list = [name, since]
        if known_at is not None:
            q += " AND learned_at<=?"
            args.append(float(known_at))
        return {r["date"]: r["value"] for r in
                self.conn.execute(q + " ORDER BY date, learned_at", args)}

    def last_series_date(self, name: str) -> str | None:
        return self.conn.execute("SELECT max(date) FROM series WHERE name=?", (name,)).fetchone()[0]

    # ── 종목·실행 기록 ──────────────────────────────────────────────────
    def yahoo_symbols(self) -> dict[str, str]:
        return {r["symbol"]: r["yahoo"] for r in
                self.conn.execute("SELECT symbol, yahoo FROM symbols WHERE yahoo IS NOT NULL")}

    def upsert_symbols(self, rows: Iterable[dict], *, now: float | None = None) -> None:
        ts_now = time.time() if now is None else float(now)
        with self.conn:
            self.conn.executemany(
                "INSERT INTO symbols(symbol,market,name,yahoo,updated_at) VALUES(?,?,?,?,?)"
                " ON CONFLICT(symbol) DO UPDATE SET market=excluded.market,"
                " name=coalesce(excluded.name,name), yahoo=coalesce(excluded.yahoo,yahoo),"
                " updated_at=excluded.updated_at",
                [(r["symbol"], r.get("market"), r.get("name"), r.get("yahoo"), ts_now) for r in rows])

    def log_run(self, job: str, started_at: float, *, ok: bool, seen: int = 0, added: int = 0,
                detail: dict | None = None, ended_at: float | None = None) -> None:
        with self.conn:
            self.conn.execute(
                "INSERT INTO runs(job,started_at,ended_at,ok,seen,added,detail) VALUES(?,?,?,?,?,?,?)",
                (job, started_at, time.time() if ended_at is None else ended_at, int(ok), seen, added,
                 json.dumps(detail or {}, ensure_ascii=False)))

    def put_closes(self, symbol: str, points: list[tuple[str, float]]) -> None:
        with self.conn:
            self.conn.executemany("INSERT OR REPLACE INTO closes VALUES(?,?,?)", [(symbol, d, v) for d, v in points])

    def cursor(self, key: str) -> float:
        r = self.conn.execute("SELECT learned_at FROM cursors WHERE key=?", (key,)).fetchone()
        return r[0] if r else 0.0

    def move_cursors(self, keys: Iterable[str], ts: float) -> None:
        with self.conn:
            self.conn.executemany("INSERT INTO cursors VALUES(?,?) ON CONFLICT(key) DO UPDATE SET"
                                  " learned_at=max(learned_at, excluded.learned_at)", [(k, ts) for k in keys])

    def last_ok(self, job: str) -> float | None:
        return self.conn.execute("SELECT max(started_at) FROM runs WHERE job=? AND ok=1",
                                 (job,)).fetchone()[0]
