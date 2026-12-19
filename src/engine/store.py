"""SQLite 저장소 — 엔진의 단일 진실 소스(상태 + 기록).

거래뿐 아니라 모든 관측·판단·트리거를 시계열로 남긴다.
상주 프로세스가 죽어도 여기서 포지션 상태를 복원할 수 있어야 한다.

테이블:
  positions — 보유 포지션 + 상태기계(state) + thesis + 목표/손절가. 24h 트래킹의 심장.
  events    — 모든 트리거/판단/주문/검증 이벤트(타임스탬프). 사후 추적·디버깅.
  snapshots — 가격 틱 관측(대시보드·섀도/Athena 폴백용 단기 캐시).
              기본 보존 24h — 장기 백테는 Yahoo/캔들. prune_snapshots 로 만료분 삭제.
  decisions — LLM 판단 저널(action/conviction/thesis/verdict).

ts 는 전부 unix epoch(REAL) — 정렬·범위쿼리가 쉽다.
"""
from __future__ import annotations

import json
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any, Iterable

from ..logging_setup import get_logger
from .. import paths as _paths

log = get_logger("engine.store")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS positions (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    symbol      TEXT NOT NULL,
    market      TEXT NOT NULL,
    strategy    TEXT,                       -- 배정된 전략 템플릿명 (장투/스윙/데이트)
    state       TEXT NOT NULL DEFAULT 'open', -- armed / open / closing / closed
    qty         REAL NOT NULL DEFAULT 0,
    avg_price   REAL NOT NULL DEFAULT 0,
    thesis      TEXT,                       -- 진입 사유(왜 샀나). 깨지면 청산 신호.
    target_price REAL,
    stop_price  REAL,
    opened_at   REAL NOT NULL,
    updated_at  REAL NOT NULL,
    closed_at   REAL,
    exit_price  REAL,                       -- 청산 체결가(성과귀속용)
    pnl         REAL,                       -- 실현손익 (exit-avg)×qty, 수수료 제외
    exit_reason TEXT,                       -- stop_hit/target_hit/strategy:x/session_end/brain...
    meta        TEXT                        -- 전략 파라미터 등 (JSON)
);
CREATE INDEX IF NOT EXISTS idx_positions_open ON positions(state, symbol);

CREATE TABLE IF NOT EXISTS events (
    id      INTEGER PRIMARY KEY AUTOINCREMENT,
    ts      REAL NOT NULL,
    kind    TEXT NOT NULL,                  -- trigger / order / veto / fill / error ...
    symbol  TEXT,
    payload TEXT                            -- JSON
);
CREATE INDEX IF NOT EXISTS idx_events_ts ON events(ts);
CREATE INDEX IF NOT EXISTS idx_events_kind ON events(kind, ts);
-- 종목별 최근 이벤트(쿨다운 판정·큐 집계) 용. (kind, ts) 만으로는 창 안의 전 행을
-- 훑어야 해서 이벤트가 많은 kind 에서 비싸다.
CREATE INDEX IF NOT EXISTS idx_events_kind_symbol ON events(kind, symbol, ts);

CREATE TABLE IF NOT EXISTS snapshots (
    id      INTEGER PRIMARY KEY AUTOINCREMENT,
    ts      REAL NOT NULL,
    symbol  TEXT NOT NULL,
    price   REAL,
    payload TEXT                            -- 지표/호가/시황 등 (JSON)
);
CREATE INDEX IF NOT EXISTS idx_snapshots_symbol_ts ON snapshots(symbol, ts);
CREATE INDEX IF NOT EXISTS idx_snapshots_ts ON snapshots(ts);

CREATE TABLE IF NOT EXISTS dossiers (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    symbol      TEXT NOT NULL,
    market      TEXT NOT NULL,
    created_at  REAL NOT NULL,
    expires_at  REAL,                        -- 이후엔 stale(뇌가 근거로 못 씀)
    thesis      TEXT,                        -- 딥리서치 결론(왜 사/팔/관망인가)
    entry_low   REAL,                        -- 진입 존 하단
    entry_high  REAL,                        -- 진입 존 상단
    invalidation REAL,                       -- 무효화 가격(손절 근거)
    target      REAL,                        -- 목표가
    rr          REAL,                        -- 기대 손익비
    conviction  REAL,                        -- 0~1
    evidence    TEXT,                        -- 증거 목록 JSON(재무/수급/기술/베이스레이트/공시)
    source      TEXT DEFAULT 'athena'
);
CREATE INDEX IF NOT EXISTS idx_dossiers_symbol ON dossiers(symbol, created_at);

CREATE TABLE IF NOT EXISTS decisions (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    ts         REAL NOT NULL,
    symbol     TEXT,
    action     TEXT,                        -- BUY / SELL / HOLD ...
    conviction REAL,
    thesis     TEXT,
    verdict    TEXT,                        -- approved / vetoed / ...
    payload    TEXT                         -- 원본 제안/검증 (JSON)
);
CREATE INDEX IF NOT EXISTS idx_decisions_ts ON decisions(ts);

CREATE TABLE IF NOT EXISTS shadow_positions (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    cycle_ts        REAL NOT NULL,
    cycle_ts_iso    TEXT,
    sleeve          TEXT NOT NULL,
    symbol          TEXT NOT NULL,
    market          TEXT NOT NULL,
    block_status    TEXT NOT NULL,
    block_bucket    TEXT,
    block_reason    TEXT,
    verifier_reason TEXT,
    concerns        TEXT,
    conviction      REAL,
    horizon         TEXT,
    target_weight   REAL,
    thesis          TEXT,
    strategy        TEXT,
    proposal_json   TEXT,
    entry_price     REAL NOT NULL,
    entry_ts        REAL NOT NULL,
    state           TEXT NOT NULL DEFAULT 'open',
    exit_price      REAL,
    exit_ts         REAL,
    exit_reason     TEXT,
    ret_pct         REAL,
    scored_at       REAL,
    meta            TEXT,
    UNIQUE(cycle_ts, symbol, sleeve)
);
CREATE INDEX IF NOT EXISTS idx_shadow_state ON shadow_positions(state);
CREATE INDEX IF NOT EXISTS idx_shadow_bucket ON shadow_positions(block_bucket);

-- 접수됐지만 종결되지 않은 실주문. 토스 API 에 '미체결 주문 목록' 조회가 없어
-- (order_get 단건뿐) 프로세스가 죽으면 고아 주문을 발견할 방법이 이 표뿐이다.
-- settled_at 이 찍힌 행은 종결됐지만 아직 원장 귀속(J3)이 안 된 체결분이다 —
-- 재대사가 실체결가 출처로 소비한 뒤 삭제한다.
CREATE TABLE IF NOT EXISTS working_orders (
    order_id        TEXT PRIMARY KEY,
    symbol          TEXT NOT NULL,
    market          TEXT NOT NULL,
    side            TEXT NOT NULL,           -- BUY / SELL
    qty             REAL NOT NULL,
    price           REAL NOT NULL,
    filled_qty      REAL NOT NULL DEFAULT 0, -- 마지막 조회의 누적 체결수량
    filled_avg      REAL,                    -- 누적 평균체결가
    fee             REAL,                    -- 누적 수수료+세금
    applied_qty     REAL NOT NULL DEFAULT 0, -- 이미 원장에 반영된 체결수량
    applied_notional REAL NOT NULL DEFAULT 0,
    applied_fee     REAL NOT NULL DEFAULT 0,
    status          TEXT NOT NULL,           -- PENDING / PARTIAL_FILLED / ...
    placed_at       REAL NOT NULL,
    last_checked    REAL,
    settled_at      REAL,                    -- 종결 확인 시각(귀속 대기)
    reason          TEXT,
    meta            TEXT                     -- JSON
);
CREATE INDEX IF NOT EXISTS idx_working_symbol ON working_orders(symbol);
-- 0-C 일별 NAV 원장. 장부(book)=KR(KRW)·US(USD). 계산은 src/eval/nav.py.
-- live 는 마감 후 첫 스냅샷 1회만(INSERT OR IGNORE), backfill·manual 은 덮어쓸 수 있다.
CREATE TABLE IF NOT EXISTS nav_daily (
    date            TEXT NOT NULL,           -- 장부 거래일(KR=KST, US=ET 세션일)
    book            TEXT NOT NULL,           -- KR / US
    ccy             TEXT NOT NULL,
    equity          REAL,
    cash            REAL,
    mv              REAL,
    ext_flow        REAL,                    -- 순 외부흐름(입출금·환전). NULL = 조회 실패
    dividend        REAL,
    interest        REAL,
    fee             REAL,
    realized_pnl    REAL,
    unrealized_pnl  REAL,
    gross_exposure  REAL,                    -- mv / equity
    n_positions     INTEGER,
    sleeve_mv       TEXT,                    -- JSON (0-D)
    bench           TEXT,                    -- JSON {"069500": close} 등
    fx_usdkrw       REAL,
    source          TEXT NOT NULL,           -- live / backfill / manual
    note            TEXT,
    created_at      REAL NOT NULL,
    PRIMARY KEY (date, book)
);
-- 0-D 슬리브(트랙) 일별 손익. sleeve = value/brain/close_scan/other + 대사용 income/residual.
-- 장부·날짜별 Σpnl = NAV 변화 − 외부흐름 (계산: src/eval/sleeves.py).
CREATE TABLE IF NOT EXISTS sleeve_daily (
    date            TEXT NOT NULL,
    book            TEXT NOT NULL,
    sleeve          TEXT NOT NULL,
    pnl             REAL,                    -- 평가 변화 + 매매 현금(장부 통화)
    realized        REAL,                    -- 그날 매도분 실현손익(이동평균 원가)
    cost_basis      REAL,                    -- 마감 시 보유 원가
    mv              REAL,                    -- 마감 시 평가액
    n               INTEGER,                 -- 마감 시 보유 종목 수
    source          TEXT NOT NULL,
    created_at      REAL NOT NULL,
    PRIMARY KEY (date, book, sleeve)
);
"""


def _dumps(obj: Any) -> str | None:
    if obj is None:
        return None
    return json.dumps(obj, ensure_ascii=False, default=str)


class Store:
    def __init__(self, path: str | Path = "data/bot.db", *,
                 readonly: bool = False) -> None:
        self.path = _paths.resolve("db", configured=path)
        self.readonly = bool(readonly)
        self._lock = threading.Lock()
        if self.readonly:
            # 대시보드 등 관측 경로 — migrate/dedupe 쓰기 금지, WAL 체크포인트 없음.
            if not self.path.exists():
                raise FileNotFoundError(f"DB 없음(readonly): {self.path}")
            uri = self.path.resolve().as_uri() + "?mode=ro"
            self.conn = sqlite3.connect(uri, uri=True, check_same_thread=False,
                                       timeout=2.0)
            self.conn.row_factory = sqlite3.Row
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        # check_same_thread=False + 내부 Lock 으로 멀티스레드 호출 직렬화.
        self.conn = sqlite3.connect(str(self.path), check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL;")     # 상시 쓰기 동시성
        self.conn.execute("PRAGMA synchronous=NORMAL;")
        self.conn.executescript(_SCHEMA)
        self._migrate()
        self.conn.commit()

    def _migrate(self) -> None:
        """기존 DB 에 새 컬럼 추가(멱등). CREATE IF NOT EXISTS 는 기존 테이블을 못 바꾼다."""
        if self.readonly:
            return
        cols = {r["name"] for r in self.conn.execute("PRAGMA table_info(positions)")}
        for name, ddl in (("exit_price", "exit_price REAL"), ("pnl", "pnl REAL"),
                          ("exit_reason", "exit_reason TEXT"),
                          ("parent_id", "parent_id INTEGER")):
            if name not in cols:
                self.conn.execute(f"ALTER TABLE positions ADD COLUMN {ddl}")
        wcols = {r["name"] for r in self.conn.execute("PRAGMA table_info(working_orders)")}
        for name, ddl in (("filled_avg", "filled_avg REAL"), ("fee", "fee REAL"),
                          ("applied_qty", "applied_qty REAL NOT NULL DEFAULT 0"),
                          ("applied_notional", "applied_notional REAL NOT NULL DEFAULT 0"),
                          ("applied_fee", "applied_fee REAL NOT NULL DEFAULT 0"),
                          ("settled_at", "settled_at REAL")):
            if name not in wcols:
                self.conn.execute(f"ALTER TABLE working_orders ADD COLUMN {ddl}")
        self._dedupe_open_positions()
        self.conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_positions_one_open_per_symbol "
            "ON positions(symbol) WHERE state='open'")
        # prune_snapshots(WHERE ts < ?) 용 — (symbol, ts) 복합만으로는 ts 범위 삭제가 비싸다.
        self.conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_snapshots_ts ON snapshots(ts)")

    def _dedupe_open_positions(self) -> None:
        """symbol 당 open 2행 이상이면 최신 id만 남기고 나머지는 closed 처리."""
        if self.readonly:
            return
        dupes = self.conn.execute(
            "SELECT symbol FROM positions WHERE state='open' "
            "GROUP BY symbol HAVING COUNT(*) > 1").fetchall()
        if not dupes:
            return
        now = time.time()
        for row in dupes:
            sym = row["symbol"]
            ids = [int(r["id"]) for r in self.conn.execute(
                "SELECT id FROM positions WHERE symbol=? AND state='open' ORDER BY id",
                (sym,)).fetchall()]
            keep = ids[-1]
            for rid in ids[:-1]:
                self.conn.execute(
                    "UPDATE positions SET state='closed', closed_at=?, updated_at=?,"
                    " exit_reason=? WHERE id=?",
                    (now, now, "dedupe:duplicate_open", rid))
        self.conn.commit()

    def close(self) -> None:
        """연결 종료. WAL 을 메인에 합쳐 강제 종료·컷오버 시 꼬리 유실을 줄인다."""
        with self._lock:
            if not self.readonly:
                try:
                    self.conn.execute("PRAGMA wal_checkpoint(TRUNCATE);")
                except Exception:
                    pass
            self.conn.close()
    # ── 미체결 주문 레지스트리 (J2) ────────────────────────
    def upsert_working_order(self, *, order_id: str, symbol: str, market: str,
                             side: str, qty: float, price: float,
                             status: str, filled_qty: float = 0.0,
                             filled_avg: float | None = None,
                             fee: float | None = None,
                             applied_qty: float = 0.0,
                             applied_notional: float = 0.0,
                             applied_fee: float = 0.0,
                             placed_at: float | None = None,
                             reason: str | None = None,
                             meta: dict | None = None) -> None:
        """미체결 주문 기록(멱등). 같은 order_id 재접수 시 체결 스냅샷을 갱신.

        applied_* 는 '이미 원장에 반영된' 체결분이다. ON CONFLICT 때는 **증가만**
        허용한다 — PENDING(applied=0) 위에 부분체결을 재등록해도 기준선이 0으로
        덮이지 않아 J3 귀속이 누적 VWAP 을 그대로 쓰지 않는다.
        """
        now = time.time()
        with self._lock:
            self.conn.execute(
                "INSERT INTO working_orders(order_id, symbol, market, side, qty,"
                " price, filled_qty, filled_avg, fee, applied_qty, applied_notional,"
                " applied_fee, status, placed_at, last_checked, reason, meta)"
                " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)"
                " ON CONFLICT(order_id) DO UPDATE SET"
                " filled_qty=excluded.filled_qty,"
                " filled_avg=COALESCE(excluded.filled_avg, working_orders.filled_avg),"
                " fee=COALESCE(excluded.fee, working_orders.fee),"
                " applied_qty=MAX(working_orders.applied_qty, excluded.applied_qty),"
                " applied_notional=MAX(working_orders.applied_notional,"
                "                      excluded.applied_notional),"
                " applied_fee=MAX(working_orders.applied_fee, excluded.applied_fee),"
                " status=excluded.status,"
                " last_checked=excluded.last_checked",
                (order_id, symbol, market, side, float(qty), float(price),
                 float(filled_qty), filled_avg, fee, float(applied_qty),
                 float(applied_notional), float(applied_fee),
                 status, placed_at or now, now, reason, _dumps(meta)))
            self.conn.commit()

    def update_working_order(self, order_id: str, *, status: str | None = None,
                             filled_qty: float | None = None,
                             filled_avg: float | None = None,
                             fee: float | None = None,
                             settled_at: float | None = None,
                             applied_qty: float | None = None,
                             applied_notional: float | None = None,
                             applied_fee: float | None = None) -> None:
        sets, vals = ["last_checked=?"], [time.time()]
        for col, val in (("status", status), ("filled_qty", filled_qty),
                         ("filled_avg", filled_avg), ("fee", fee),
                         ("settled_at", settled_at), ("applied_qty", applied_qty),
                         ("applied_notional", applied_notional),
                         ("applied_fee", applied_fee)):
            if val is None:
                continue
            sets.append(f"{col}=?")
            vals.append(val if col == "status" else float(val))
        vals.append(order_id)
        with self._lock:
            self.conn.execute(
                f"UPDATE working_orders SET {', '.join(sets)} WHERE order_id=?", vals)
            self.conn.commit()

    def rekey_working_order(self, old_order_id: str, new_order_id: str, *,
                            status: str | None = None) -> None:
        """local:<uuid> → 실 orderId 전환. DELETE+INSERT 금지(한 번의 UPDATE)."""
        if old_order_id == new_order_id and status is None:
            return
        sets, vals = ["order_id=?", "last_checked=?"], [new_order_id, time.time()]
        if status is not None:
            sets.append("status=?")
            vals.append(status)
        vals.append(old_order_id)
        with self._lock:
            cur = self.conn.execute(
                f"UPDATE working_orders SET {', '.join(sets)} WHERE order_id=?", vals)
            if cur.rowcount < 1:
                raise KeyError(f"working_order 없음: {old_order_id}")
            self.conn.commit()

    def delete_working_order(self, order_id: str) -> None:
        with self._lock:
            self.conn.execute("DELETE FROM working_orders WHERE order_id=?", (order_id,))
            self.conn.commit()

    def get_working_orders(self, symbol: str | None = None, *,
                           side: str | None = None,
                           settled: bool | None = None) -> list[dict]:
        """settled=None 전체 / False 진행 중만 / True 귀속 대기분만."""
        sql, args = "SELECT * FROM working_orders", []
        where = []
        if symbol:
            where.append("symbol=?")
            args.append(symbol)
        if side:
            where.append("side=?")
            args.append(side)
        if settled is True:
            where.append("settled_at IS NOT NULL")
        elif settled is False:
            where.append("settled_at IS NULL")
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += " ORDER BY placed_at"
        return [dict(r) for r in self.conn.execute(sql, tuple(args)).fetchall()]

    def has_working_order(self, symbol: str, side: str | None = None) -> bool:
        """진행 중인(종결 미확인) 주문이 있는지. 귀속 대기분은 재발주를 막지 않는다.

        side 를 주면 같은 방향만 본다 — 미체결 BUY 가 손절 SELL 을 막지 않게.
        """
        sql = ("SELECT 1 FROM working_orders WHERE symbol=? AND settled_at IS NULL")
        args: list[Any] = [symbol]
        if side:
            sql += " AND side=?"
            args.append(side)
        sql += " LIMIT 1"
        row = self.conn.execute(sql, tuple(args)).fetchone()
        return row is not None

    # ── 이벤트/스냅샷/판단 기록 ───────────────────────────
    # ── 0-C NAV 원장 ────────────────────────────────────────────
    _NAV_COLS = ("date", "book", "ccy", "equity", "cash", "mv", "ext_flow", "dividend",
                 "interest", "fee", "realized_pnl", "unrealized_pnl", "gross_exposure",
                 "n_positions", "sleeve_mv", "bench", "fx_usdkrw", "source", "note",
                 "created_at")

    def upsert_nav(self, row: dict, *, replace: bool = False) -> bool:
        """nav_daily 1행. replace=False 면 이미 있으면 그대로 둔다(live 1회 기록). 반환=썼는지."""
        vals = []
        for c in self._NAV_COLS:
            v = row.get(c)
            if c in ("sleeve_mv", "bench"):
                v = _dumps(v) if v else None
            elif c == "created_at" and v is None:
                v = time.time()
            vals.append(v)
        verb = "INSERT OR REPLACE" if replace else "INSERT OR IGNORE"
        with self._lock:
            cur = self.conn.execute(
                f"{verb} INTO nav_daily({','.join(self._NAV_COLS)})"
                f" VALUES({','.join('?' * len(self._NAV_COLS))})", vals)
            self.conn.commit()
            return cur.rowcount > 0

    def nav_rows(self, book: str | None = None, since: str | None = None) -> list[dict]:
        """nav_daily → dict 목록(날짜순). bench/sleeve_mv 는 JSON 해제."""
        q, args = "SELECT * FROM nav_daily WHERE 1=1", []
        if book:
            q += " AND book=?"
            args.append(book)
        if since:
            q += " AND date>=?"
            args.append(since)
        q += " ORDER BY date, book"
        with self._lock:
            try:
                rows = self.conn.execute(q, args).fetchall()
            except sqlite3.OperationalError:     # readonly 로 옛 DB 를 열면 테이블이 없다
                return []
        out = []
        for r in rows:
            d = dict(r)
            for k in ("bench", "sleeve_mv"):
                if d.get(k):
                    try:
                        d[k] = json.loads(d[k])
                    except ValueError:
                        d[k] = None
            out.append(d)
        return out

    _SLEEVE_COLS = ("date", "book", "sleeve", "pnl", "realized", "cost_basis", "mv", "n",
                    "source", "created_at")

    def upsert_sleeves(self, rows: list[dict]) -> int:
        """sleeve_daily 덮어쓰기(재계산 가능한 파생값). 반환=쓴 행 수."""
        now = time.time()
        vals = [tuple(r.get(c) if not (c == "created_at" and r.get(c) is None) else now
                      for c in self._SLEEVE_COLS) for r in rows]
        if not vals:
            return 0
        with self._lock:
            self.conn.executemany(
                f"INSERT OR REPLACE INTO sleeve_daily({','.join(self._SLEEVE_COLS)})"
                f" VALUES({','.join('?' * len(self._SLEEVE_COLS))})", vals)
            self.conn.commit()
        return len(vals)

    def sleeve_rows(self, book: str | None = None, since: str | None = None) -> list[dict]:
        q, args = "SELECT * FROM sleeve_daily WHERE 1=1", []
        if book:
            q += " AND book=?"
            args.append(book)
        if since:
            q += " AND date>=?"
            args.append(since)
        q += " ORDER BY date, book, sleeve"
        with self._lock:
            try:
                return [dict(r) for r in self.conn.execute(q, args).fetchall()]
            except sqlite3.OperationalError:
                return []

    def last_nav(self, book: str) -> dict | None:
        rows = self.nav_rows(book)
        return rows[-1] if rows else None

    def log_event(self, kind: str, symbol: str | None = None,
                  payload: dict | None = None, ts: float | None = None) -> int:
        return self._insert(
            "INSERT INTO events(ts, kind, symbol, payload) VALUES(?,?,?,?)",
            (ts or time.time(), kind, symbol, _dumps(payload)))

    def record_snapshot(self, symbol: str, price: float | None = None,
                        payload: dict | None = None, ts: float | None = None) -> int:
        return self._insert(
            "INSERT INTO snapshots(ts, symbol, price, payload) VALUES(?,?,?,?)",
            (ts or time.time(), symbol, price, _dumps(payload)))

    def record_snapshots(self, rows: list[dict], ts: float | None = None) -> int:
        """배치 기록: [{symbol, price, payload?}]. /prices 1콜 결과를 한 번에 저장."""
        ts = ts or time.time()
        params = [(ts, r["symbol"], r.get("price"), _dumps(r.get("payload"))) for r in rows]
        with self._lock:
            self.conn.executemany(
                "INSERT INTO snapshots(ts, symbol, price, payload) VALUES(?,?,?,?)", params)
            self.conn.commit()
        return len(params)

    def prune_snapshots(self, *, older_than_sec: float = 86400.0,
                        now: float | None = None,
                        batch_limit: int = 200_000,
                        max_batches: int = 5) -> dict:
        """ts < now - older_than_sec 인 snapshots 를 배치 삭제.

        기본 24h. 억 단위면 한 번에 지우지 않고 batch_limit 행씩 끊는다
        (watch 틱을 오래 막지 않기 위해). 반환: {cutoff, deleted, batches, done}.
        done=False 면 호출측이 다음 주기에 이어서 지우면 된다.
        VACUUM 은 하지 않는다(장중 금지 — 별도 스크립트).
        """
        if self.readonly:
            return {"cutoff": None, "deleted": 0, "batches": 0, "done": True}
        retain = max(60.0, float(older_than_sec or 86400.0))
        cutoff = float(now if now is not None else time.time()) - retain
        limit = max(1, int(batch_limit or 200_000))
        deleted = 0
        batches = 0
        # 한 호출에서 너무 오래 잡지 않게 최대 배치 수(watch 기본 ≈100만 행/회).
        cap = max(1, int(max_batches or 5))
        with self._lock:
            while batches < cap:
                cur = self.conn.execute(
                    "DELETE FROM snapshots WHERE rowid IN ("
                    "  SELECT rowid FROM snapshots WHERE ts < ? LIMIT ?"
                    ")",
                    (cutoff, limit),
                )
                n = int(cur.rowcount or 0)
                self.conn.commit()
                batches += 1
                deleted += n
                if n < limit:
                    return {
                        "cutoff": cutoff, "deleted": deleted,
                        "batches": batches, "done": True,
                    }
        return {
            "cutoff": cutoff, "deleted": deleted,
            "batches": batches, "done": False,
        }

    #: 고빈도 관측 이벤트 — 보존기간 지나면 지워도 원장·귀속에 영향 없음.
    PRUNABLE_EVENT_KINDS = ("athena_queue", "athena_scan")

    def prune_events(self, *, kinds: Iterable[str] | None = None,
                     older_than_sec: float = 7 * 86400.0,
                     now: float | None = None,
                     batch_limit: int = 50_000,
                     max_batches: int = 5) -> dict:
        """지정 kind 의 만료 events 를 배치 삭제. 기본 7일·관측용 kind 만.

        원장·귀속이 읽는 kind(decision·fill·live_order…)는 기본값에 없다.
        prune_snapshots 와 같은 계약: {cutoff, deleted, batches, done, kinds}.
        done=False 면 호출측이 다음 주기에 이어서 지운다. VACUUM 은 하지 않는다.
        """
        ks = [str(k) for k in (kinds if kinds is not None
                               else self.PRUNABLE_EVENT_KINDS) if k]
        if self.readonly or not ks:
            return {"cutoff": None, "deleted": 0, "batches": 0, "done": True,
                    "kinds": ks}
        retain = max(60.0, float(older_than_sec or 7 * 86400.0))
        cutoff = float(now if now is not None else time.time()) - retain
        limit = max(1, int(batch_limit or 50_000))
        cap = max(1, int(max_batches or 5))
        marks = ",".join("?" for _ in ks)
        deleted = 0
        batches = 0
        with self._lock:
            while batches < cap:
                cur = self.conn.execute(
                    "DELETE FROM events WHERE rowid IN ("
                    f"  SELECT rowid FROM events WHERE kind IN ({marks}) AND ts < ?"
                    "  LIMIT ?"
                    ")",
                    (*ks, cutoff, limit),
                )
                n = int(cur.rowcount or 0)
                self.conn.commit()
                batches += 1
                deleted += n
                if n < limit:
                    return {"cutoff": cutoff, "deleted": deleted,
                            "batches": batches, "done": True, "kinds": ks}
        return {"cutoff": cutoff, "deleted": deleted,
                "batches": batches, "done": False, "kinds": ks}

    def nearest_snapshot_price(self, symbol: str, ts: float, *,
                               window_sec: float = 3600) -> float | None:
        """ts 근처 snapshots 가격 — shadow_ledger 등 Store._lock 경유 조회용."""
        with self._lock:
            row = self.conn.execute(
                "SELECT price FROM snapshots WHERE symbol=? AND ts BETWEEN ? AND ? "
                "ORDER BY ABS(ts-?) LIMIT 1",
                (symbol, ts - window_sec, ts + window_sec, ts),
            ).fetchone()
            if row and row[0]:
                return float(row[0])
        return None

    def latest_snapshot_prices(self, symbols: list[str], *,
                               max_age_sec: float | None = 3 * 86400,
                               now: float | None = None) -> dict[str, float]:
        """심볼별 최신 스냅샷 가격. max_age_sec 이내면만(None=나이 무시)."""
        out: dict[str, float] = {}
        if not symbols:
            return out
        import time as _time
        now_ts = float(now if now is not None else _time.time())
        with self._lock:
            for sym in symbols:
                row = self.conn.execute(
                    "SELECT price, ts FROM snapshots WHERE symbol=? AND price IS NOT NULL "
                    "ORDER BY ts DESC LIMIT 1",
                    (str(sym),),
                ).fetchone()
                if not row or row[0] is None:
                    continue
                if max_age_sec is not None and (now_ts - float(row[1])) > float(max_age_sec):
                    continue
                try:
                    px = float(row[0])
                except (TypeError, ValueError):
                    continue
                if px > 0:
                    out[str(sym)] = px
        return out

    def latest_snapshot_refs(self, symbols: list[str], *,
                             max_age_sec: float | None = 86400.0,
                             now: float | None = None) -> dict[str, tuple[float, float]]:
        """심볼별 최신 스냅샷 (가격, ts). 가격 가드 재기동 시드용."""
        out: dict[str, tuple[float, float]] = {}
        import time as _time
        now_ts = float(now if now is not None else _time.time())
        with self._lock:
            for sym in symbols or []:
                row = self.conn.execute(
                    "SELECT price, ts FROM snapshots WHERE symbol=? AND price IS NOT NULL "
                    "ORDER BY ts DESC LIMIT 1", (str(sym),)).fetchone()
                if not row or row[0] is None:
                    continue
                ts = float(row[1])
                if max_age_sec is not None and now_ts - ts > float(max_age_sec):
                    continue
                try:
                    px = float(row[0])
                except (TypeError, ValueError):
                    continue
                if px > 0:
                    out[str(sym)] = (px, ts)
        return out

    def closed_position_fidelity(self, since: float | None = None) -> dict:
        """closed+pnl NULL 행을 armed 해제 vs 실체결 손익누락으로 나눈다.

        armed 은 open_position 전에 close_position(reason=disarm:*) 되는 경우가 많아
        qty=0·exit_price NULL·pnl NULL 로 남는다. 이걸 '청산 손익 누락'으로 읽으면 안 된다.
        """
        sql = ("SELECT id, symbol, qty, avg_price, exit_price, exit_reason "
               "FROM positions WHERE state='closed' AND pnl IS NULL")
        params: list[Any] = []
        if since is not None:
            sql += " AND closed_at >= ?"
            params.append(since)
        with self._lock:
            rows = self.conn.execute(sql, params).fetchall()

        armed_cancelled = 0
        filled_null_pnl = 0
        by_reason: dict[str, int] = {}
        for r in rows:
            reason = str(r["exit_reason"] or "?")
            try:
                qty = float(r["qty"] or 0)
            except (TypeError, ValueError):
                qty = 0.0
            is_disarm = reason.startswith("disarm:")
            never_filled = qty <= 0
            if is_disarm or never_filled:
                armed_cancelled += 1
                by_reason[reason] = by_reason.get(reason, 0) + 1
            else:
                filled_null_pnl += 1
                by_reason[f"filled_null:{reason}"] = (
                    by_reason.get(f"filled_null:{reason}", 0) + 1)
        return {
            "armed_cancelled": armed_cancelled,
            "filled_null_pnl": filled_null_pnl,
            "by_reason": by_reason,
            "note": ("armed_cancelled=미체결 해제(성과 표본 아님). "
                     "filled_null_pnl>0 만 손익 위생 구멍."),
        }

    def count_closed_null_pnl(self, since: float | None = None) -> int:
        """하위호환 — 실체결인데 pnl NULL 건수만(armed 해제 제외)."""
        return int(self.closed_position_fidelity(since=since)["filled_null_pnl"])

    def count_shadow_skipped(self, since: float | None = None) -> dict[str, int]:
        """그림자 skipped 사유별 건수."""
        sql = ("SELECT COALESCE(exit_reason, '?') r, COUNT(*) c FROM shadow_positions "
               "WHERE state='skipped'")
        params: list[Any] = []
        if since is not None:
            sql += " AND COALESCE(scored_at, entry_ts) >= ?"
            params.append(since)
        sql += " GROUP BY r"
        with self._lock:
            rows = self.conn.execute(sql, params).fetchall()
        return {str(r[0]): int(r[1]) for r in rows}

    def record_decision(self, symbol: str | None, action: str | None,
                        conviction: float | None = None, thesis: str | None = None,
                        verdict: str | None = None, payload: dict | None = None,
                        ts: float | None = None) -> int:
        return self._insert(
            "INSERT INTO decisions(ts, symbol, action, conviction, thesis, verdict, payload)"
            " VALUES(?,?,?,?,?,?,?)",
            (ts or time.time(), symbol, action, conviction, thesis, verdict, _dumps(payload)))

    # ── 포지션 상태기계 ───────────────────────────────────
    def open_position(self, symbol: str, market: str, qty: float, avg_price: float,
                      strategy: str | None = None, thesis: str | None = None,
                      target_price: float | None = None, stop_price: float | None = None,
                      meta: dict | None = None) -> int:
        """open 포지션 등록. 동일 symbol open 행이 있으면 qty/avg 갱신(중복 open 방지)."""
        now = time.time()
        with self._lock:
            dup = self.conn.execute(
                "SELECT id FROM positions WHERE symbol=? AND state='open'", (symbol,)
            ).fetchone()
            if dup:
                pid = int(dup["id"])
                self.conn.execute(
                    "UPDATE positions SET qty=?, avg_price=?, updated_at=? WHERE id=?",
                    (qty, avg_price, now, pid))
                self.conn.commit()
                return pid
            cur = self.conn.execute(
                "INSERT INTO positions(symbol, market, strategy, state, qty, avg_price, thesis,"
                " target_price, stop_price, opened_at, updated_at, meta)"
                " VALUES(?,?,?,'open',?,?,?,?,?,?,?,?)",
                (symbol, market, strategy, qty, avg_price, thesis,
                 target_price, stop_price, now, now, _dumps(meta)))
            self.conn.commit()
            return int(cur.lastrowid)

    def get_open_positions(self) -> list[sqlite3.Row]:
        """실보유 포지션만(armed 진입대기 제외). 감시 루프의 손절/익절·전략청산 대상."""
        with self._lock:
            cur = self.conn.execute(
                "SELECT * FROM positions WHERE state NOT IN ('closed','armed')"
                " ORDER BY opened_at")
            return cur.fetchall()

    # ── 진입 대기(armed) — 코드 자율 진입 ─────────────────
    def arm_candidate(self, symbol: str, market: str, *, strategy: str | None = None,
                      thesis: str | None = None, target_price: float | None = None,
                      stop_price: float | None = None, meta: dict | None = None) -> int:
        """진입 대기 후보 등록(state='armed', qty=0). 뇌가 종목·전략·파라미터를 배정하면
        감시 루프가 그 종목 캔들에 전략 decide() 를 돌려 BUY 신호 시 실제 진입(promote)."""
        now = time.time()
        return self._insert(
            "INSERT INTO positions(symbol, market, strategy, state, qty, avg_price, thesis,"
            " target_price, stop_price, opened_at, updated_at, meta)"
            " VALUES(?,?,?,'armed',0,0,?,?,?,?,?,?)",
            (symbol, market, strategy, thesis, target_price, stop_price, now, now, _dumps(meta)))

    def get_armed(self) -> list[sqlite3.Row]:
        with self._lock:
            cur = self.conn.execute(
                "SELECT * FROM positions WHERE state='armed' ORDER BY opened_at")
            return cur.fetchall()

    def promote_armed(self, pos_id: int, qty: float, avg_price: float, *,
                      target_price: float | None = None, stop_price: float | None = None,
                      meta: dict | None = None) -> None:
        """armed → open 전환(실제 진입 체결 시). 진입가 기준 목표/손절을 확정한다."""
        now = time.time()
        sets = ["state='open'", "qty=?", "avg_price=?", "opened_at=?", "updated_at=?"]
        vals: list[Any] = [qty, avg_price, now, now]
        if target_price is not None:
            sets.append("target_price=?"); vals.append(target_price)
        if stop_price is not None:
            sets.append("stop_price=?"); vals.append(stop_price)
        if meta is not None:
            sets.append("meta=?"); vals.append(_dumps(meta))
        with self._lock:
            sym_row = self.conn.execute(
                "SELECT symbol FROM positions WHERE id=?", (pos_id,)).fetchone()
            if sym_row:
                sym = sym_row["symbol"]
                for row in self.conn.execute(
                        "SELECT id FROM positions WHERE symbol=? AND state='open' AND id!=?",
                        (sym, pos_id)).fetchall():
                    self.conn.execute(
                        "UPDATE positions SET state='closed', closed_at=?, updated_at=?,"
                        " exit_reason=? WHERE id=?",
                        (now, now, "dedupe:promote_merge", int(row["id"])))
            self.conn.execute(f"UPDATE positions SET {', '.join(sets)} WHERE id=?",
                              (*vals, pos_id))
            self.conn.commit()

    def update_position(self, pos_id: int, **fields: Any) -> None:
        if not fields:
            return
        fields["updated_at"] = time.time()
        cols = ", ".join(f"{k}=?" for k in fields)
        vals = [_dumps(v) if k == "meta" else v for k, v in fields.items()]
        with self._lock:
            self.conn.execute(f"UPDATE positions SET {cols} WHERE id=?", (*vals, pos_id))
            self.conn.commit()

    def disarm_symbol(self, symbol: str, *, exclude_id: int | None = None,
                      reason: str = "disarm:already_held") -> int:
        """보유 중인 종목의 stale armed 행을 해제(피라미딩 누수 방지). promote 대상은 exclude."""
        now = time.time()
        with self._lock:
            rows = self.conn.execute(
                "SELECT id FROM positions WHERE symbol=? AND state='armed'",
                (symbol,)).fetchall()
            n = 0
            for row in rows:
                rid = int(row["id"])
                if exclude_id is not None and rid == int(exclude_id):
                    continue
                self.conn.execute(
                    "UPDATE positions SET state='closed', closed_at=?, updated_at=?,"
                    " exit_reason=? WHERE id=?",
                    (now, now, reason, rid))
                n += 1
            if n:
                self.conn.commit()
            return n

    def record_partial_exit(self, pos_id: int, sell_qty: float, exit_price: float,
                            *, reason: str | None = None, fee: float = 0.0) -> None:
        """부분 매도 귀속 — 매도 slice 를 closed 행으로 기록하고 open qty 를 줄인다."""
        now = time.time()
        with self._lock:
            row = self.conn.execute(
                "SELECT * FROM positions WHERE id=?", (pos_id,)).fetchone()
            if not row or row["state"] != "open":
                return
            old_qty = float(row["qty"] or 0)
            avg = float(row["avg_price"] or 0)
            sell_qty = min(float(sell_qty), old_qty)
            if sell_qty <= 1e-9 or not avg:
                return
            pnl = (float(exit_price) - avg) * sell_qty - float(fee or 0)
            new_qty = old_qty - sell_qty
            self.conn.execute(
                "INSERT INTO positions(symbol, market, strategy, state, qty, avg_price, thesis,"
                " target_price, stop_price, opened_at, updated_at, closed_at, exit_price, pnl,"
                " exit_reason, meta, parent_id)"
                " VALUES(?,?,?,'closed',?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (row["symbol"], row["market"], row["strategy"], sell_qty, avg,
                 row["thesis"], row["target_price"], row["stop_price"],
                 row["opened_at"], now, now, exit_price, pnl,
                 reason or "partial_exit", row["meta"], pos_id))
            if new_qty <= 1e-9:
                self.conn.execute(
                    "UPDATE positions SET state='closed', qty=0, closed_at=?, updated_at=?,"
                    " exit_reason=?, parent_id=? WHERE id=?",
                    (now, now, reason or "partial_exit", pos_id, pos_id))
            else:
                self.conn.execute(
                    "UPDATE positions SET qty=?, updated_at=? WHERE id=?",
                    (new_qty, now, pos_id))
            self.conn.commit()

    def close_position(self, pos_id: int, *, exit_price: float | None = None,
                       reason: str | None = None, fee: float = 0.0) -> None:
        """청산 처리 + 성과귀속 기록. exit_price 가 있으면 pnl=(exit-avg)×qty-fee 를 확정.

        pnl 은 account.realized_pnl(수수료 포함)과 맞춘다. exit_price 없이 닫으면 pnl NULL.
        """
        now = time.time()
        with self._lock:
            pnl = None
            parent_id = pos_id
            if exit_price is not None:
                row = self.conn.execute(
                    "SELECT qty, avg_price FROM positions WHERE id=?", (pos_id,)).fetchone()
                if row and row["qty"] and row["avg_price"]:
                    pnl = ((float(exit_price) - float(row["avg_price"])) * float(row["qty"])
                           - float(fee or 0))
            self.conn.execute(
                "UPDATE positions SET state='closed', closed_at=?, updated_at=?,"
                " exit_price=?, pnl=?, exit_reason=?, parent_id=? WHERE id=?",
                (now, now, exit_price, pnl, reason, parent_id, pos_id))
            self.conn.commit()

    def get_closed_positions(self, since: float | None = None,
                             limit: int | None = None) -> list[sqlite3.Row]:
        """청산 완료(pnl 확정) 포지션 — 성과귀속(attribution)의 원천. 최신순."""
        sql = "SELECT * FROM positions WHERE state='closed' AND pnl IS NOT NULL"
        params: list[Any] = []
        if since is not None:
            sql += " AND closed_at >= ?"
            params.append(since)
        sql += " ORDER BY closed_at DESC"
        if limit is not None:
            sql += " LIMIT ?"
            params.append(limit)
        with self._lock:
            return self.conn.execute(sql, params).fetchall()

    def closed_trades(self, symbols: list[str] | None = None) -> list[sqlite3.Row]:
        """실제 진입됐다 청산된 포지션(qty>0) — 종목별 회고(lessons)용. 최신순.

        get_closed_positions 와 달리 pnl 결손도 포함한다: 진입은 됐으나 청산 손익이
        기록 안 된 거래도 "과거 이 종목을 샀었다"는 회고 재료다. armed 만 됐다 해제된
        행(qty=0, 실제 매수 없음)은 거래가 아니므로 제외. symbols 주면 그 종목만.
        """
        sql = "SELECT * FROM positions WHERE state='closed' AND qty>0"
        params: list[Any] = []
        if symbols:
            marks = ",".join("?" for _ in symbols)
            sql += f" AND symbol IN ({marks})"
            params.extend(symbols)
        sql += " ORDER BY closed_at DESC"
        with self._lock:
            return self.conn.execute(sql, params).fetchall()

    # ── 도시에(Athena 딥리서치 결과) ──────────────────────
    def save_dossier(self, symbol: str, market: str, *, thesis: str | None = None,
                     entry_low: float | None = None, entry_high: float | None = None,
                     invalidation: float | None = None, target: float | None = None,
                     rr: float | None = None, conviction: float | None = None,
                     evidence: dict | list | None = None, source: str = "athena",
                     ttl_hours: float = 48.0) -> int:
        now = time.time()
        return self._insert(
            "INSERT INTO dossiers(symbol, market, created_at, expires_at, thesis,"
            " entry_low, entry_high, invalidation, target, rr, conviction, evidence, source)"
            " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (symbol, market, now, now + ttl_hours * 3600, thesis, entry_low, entry_high,
             invalidation, target, rr, conviction, _dumps(evidence), source))

    def get_fresh_dossier(self, symbol: str, now: float | None = None) -> sqlite3.Row | None:
        """유효기간 내 최신 도시에 1건. 없으면 None(뇌는 그 종목을 얕은 근거로 못 산다)."""
        now = now or time.time()
        with self._lock:
            return self.conn.execute(
                "SELECT * FROM dossiers WHERE symbol=? AND expires_at > ?"
                " ORDER BY created_at DESC LIMIT 1", (symbol, now)).fetchone()

    def dossier_coverage(self, now: float | None = None) -> list[sqlite3.Row]:
        """종목별 최신 도시에 나이 — Athena 가 '오래된 것부터 갱신'할 때 쓰는 커버리지 맵."""
        now = now or time.time()
        with self._lock:
            return self.conn.execute(
                "SELECT symbol, market, MAX(created_at) AS created_at,"
                " MAX(expires_at) AS expires_at FROM dossiers GROUP BY symbol"
                " ORDER BY created_at ASC").fetchall()

    def list_fresh_dossiers(self, now: float | None = None) -> list[sqlite3.Row]:
        """유효기간 내 심볼별 최신 도시에 1건 — 품질 리포트·대시보드 공용."""
        now = now or time.time()
        with self._lock:
            return self.conn.execute(
                "SELECT * FROM dossiers d WHERE expires_at > ? AND created_at = "
                "(SELECT MAX(created_at) FROM dossiers WHERE symbol = d.symbol)"
                " ORDER BY created_at DESC",
                (now,)).fetchall()

    def list_fresh_bullish_symbols(self, now: float | None = None) -> list[str]:
        """유효기간 내 최신 도시에 stance=bullish 인 심볼(순서 유지·중복 제거)."""
        out: list[str] = []
        seen: set[str] = set()
        for row in self.list_fresh_dossiers(now):
            sym = str(row["symbol"] or "")
            if not sym or sym in seen:
                continue
            try:
                ev = json.loads(row["evidence"] or "{}")
            except (TypeError, ValueError, json.JSONDecodeError):
                ev = {}
            if ev.get("stance") == "bullish":
                seen.add(sym)
                out.append(sym)
        return out

    def recent_events(self, kind: str, since: float, limit: int = 20, *,
                      symbol: str | None = None) -> list[sqlite3.Row]:
        """특정 종류의 최근 이벤트(최신순) — 예: 뇌 컨텍스트에 실을 최근 공시.

        symbol 을 주면 그 종목으로 먼저 좁힌다. 종목별 쿨다운 판정에서 limit 을
        kind 전체에 걸면 이벤트가 많은 kind 는 대상 종목이 창에서 밀려 나가
        쿨다운이 무력화된다(이벤트가 늘수록 더 나빠지는 양성 피드백).
        """
        sql = "SELECT * FROM events WHERE kind=? AND ts>=?"
        params: list[Any] = [kind, since]
        if symbol is not None:
            sql += " AND symbol=?"
            params.append(symbol)
        sql += " ORDER BY ts DESC LIMIT ?"
        params.append(limit)
        with self._lock:
            return self.conn.execute(sql, params).fetchall()

    def recent_events_by_symbol(self, kind: str, since: float,
                                limit: int = 200) -> list[sqlite3.Row]:
        """창 안에서 **종목별 최신 1건**(최신순). 종목 수 기준 limit.

        `recent_events(limit=N)` 은 행 기준이라 한 종목이 창을 가득 채우면 나머지
        종목이 보이지 않는다. 큐 집계처럼 "창 안에 등장한 종목 전량"이 필요한
        곳에서 쓴다. MAX(ts) 집계 쿼리의 bare column 은 그 최대 행의 값이다(SQLite).
        """
        with self._lock:
            return self.conn.execute(
                "SELECT symbol, payload, MAX(ts) AS ts FROM events"
                " WHERE kind=? AND ts>=? AND symbol IS NOT NULL"
                " GROUP BY symbol ORDER BY ts DESC LIMIT ?",
                (kind, since, limit)).fetchall()

    def decision_counts(self, since: float) -> list[sqlite3.Row]:
        """액션×판정별 결정 건수(since 이후). 성과귀속(attribution)용 — 락으로 직렬화."""
        with self._lock:
            return self.conn.execute(
                "SELECT action, verdict, COUNT(*) n FROM decisions WHERE ts >= ?"
                " GROUP BY action, verdict", (since,)).fetchall()

    # ── 그림자 장부 (반사실 페이퍼) ─────────────────────────
    def insert_shadow_position(self, **fields: Any) -> int | None:
        """차단된 BUY 제안을 그림자 페이퍼로 등록. (cycle_ts,symbol,sleeve) 중복 시 None."""
        cols = [k for k in fields if fields[k] is not None]
        if not cols:
            return None
        ph = ", ".join("?" * len(cols))
        names = ", ".join(cols)
        vals = [_dumps(fields[k]) if k in ("concerns", "proposal_json", "meta")
                else fields[k] for k in cols]
        try:
            with self._lock:
                cur = self.conn.execute(
                    f"INSERT INTO shadow_positions ({names}) VALUES ({ph})", vals)
                self.conn.commit()
                return int(cur.lastrowid)
        except sqlite3.IntegrityError:
            return None

    def has_live_shadow(self, symbol: str, sleeve: str) -> bool:
        """같은 종목·슬리브의 채점 전(open/pending) 그림자가 있으면 True."""
        with self._lock:
            row = self.conn.execute(
                "SELECT 1 FROM shadow_positions WHERE symbol=? AND sleeve=?"
                " AND state IN ('open','pending') LIMIT 1", (symbol, sleeve)).fetchone()
            return row is not None

    def get_open_shadow_positions(self) -> list[sqlite3.Row]:
        with self._lock:
            return self.conn.execute(
                "SELECT * FROM shadow_positions WHERE state='open' ORDER BY entry_ts"
            ).fetchall()

    def get_pending_shadow_positions(self) -> list[sqlite3.Row]:
        with self._lock:
            return self.conn.execute(
                "SELECT * FROM shadow_positions WHERE state='pending' ORDER BY entry_ts"
            ).fetchall()

    def get_scorable_shadow_positions(self) -> list[sqlite3.Row]:
        """open + pending — 채점 대상."""
        with self._lock:
            return self.conn.execute(
                "SELECT * FROM shadow_positions WHERE state IN ('open','pending')"
                " ORDER BY entry_ts"
            ).fetchall()

    def cancel_shadow_positions(self, symbol: str,
                                  after_ts: float | None = None) -> int:
        now = time.time()
        sql = ("UPDATE shadow_positions SET state='cancelled',"
               " exit_reason='filled_actual', scored_at=? WHERE symbol=?"
               " AND state IN ('pending','open')")
        params: list[Any] = [now, symbol]
        if after_ts is not None:
            sql += " AND entry_ts >= ?"
            params.append(after_ts)
        with self._lock:
            cur = self.conn.execute(sql, params)
            self.conn.commit()
            return cur.rowcount

    def is_symbol_armed(self, symbol: str) -> bool:
        with self._lock:
            row = self.conn.execute(
                "SELECT 1 FROM positions WHERE symbol=? AND state='armed' LIMIT 1",
                (symbol,)).fetchone()
            return row is not None

    def has_open_since(self, symbol: str, since_ts: float) -> bool:
        with self._lock:
            row = self.conn.execute(
                "SELECT 1 FROM positions WHERE symbol=? AND state='open'"
                " AND opened_at >= ? LIMIT 1",
                (symbol, since_ts)).fetchone()
            return row is not None

    def had_position_since(self, symbol: str, since_ts: float) -> bool:
        """since 이후 실제 진입(open 또는 이미 청산)이 있었는지.

        has_open_since 는 지금 들고 있는 것만 본다. 그림자 채점 시점에 이미
        청산됐으면 '막아서 손해'로 남고, 실제로는 그 종목을 샀었다.
        """
        with self._lock:
            row = self.conn.execute(
                "SELECT 1 FROM positions WHERE symbol=? AND state IN ('open','closed')"
                " AND IFNULL(qty,0) > 0 AND opened_at >= ? LIMIT 1",
                (symbol, since_ts)).fetchone()
            return row is not None

    def get_scored_shadow_positions(self, *, since: float | None = None,
                                    limit: int | None = None) -> list[sqlite3.Row]:
        sql = "SELECT * FROM shadow_positions WHERE state='scored'"
        params: list[Any] = []
        if since is not None:
            sql += " AND scored_at >= ?"
            params.append(since)
        sql += " ORDER BY scored_at DESC"
        if limit is not None:
            sql += " LIMIT ?"
            params.append(limit)
        with self._lock:
            return self.conn.execute(sql, params).fetchall()

    def score_shadow_position(self, shadow_id: int, *, exit_price: float,
                              exit_ts: float, exit_reason: str,
                              ret_pct: float) -> None:
        now = time.time()
        with self._lock:
            self.conn.execute(
                "UPDATE shadow_positions SET state='scored', exit_price=?, exit_ts=?,"
                " exit_reason=?, ret_pct=?, scored_at=? WHERE id=?"
                " AND state IN ('open','pending')",
                (exit_price, exit_ts, exit_reason, ret_pct, now, shadow_id))
            self.conn.commit()

    def update_shadow_ret_pct(self, shadow_id: int, ret_pct: float) -> None:
        """이미 scored 된 행의 ret_pct 만 갱신(비용 재채점). scored_at 유지."""
        with self._lock:
            self.conn.execute(
                "UPDATE shadow_positions SET ret_pct=? WHERE id=? AND state='scored'",
                (float(ret_pct), shadow_id))
            self.conn.commit()

    def rescore_shadow_exit(self, shadow_id: int, *, exit_price: float,
                            ret_pct: float) -> None:
        """이미 scored 된 행의 청산가·수익률 교정(낡은 히스토리 재채점). scored_at 유지."""
        with self._lock:
            self.conn.execute(
                "UPDATE shadow_positions SET exit_price=?, ret_pct=? WHERE id=?"
                " AND state='scored'", (float(exit_price), float(ret_pct), shadow_id))
            self.conn.commit()

    def void_shadow_score(self, shadow_id: int, reason: str) -> None:
        """scored 행을 skipped 로 — 채점가를 검증할 수 없어 표본에서 뺀다."""
        with self._lock:
            self.conn.execute(
                "UPDATE shadow_positions SET state='skipped', exit_reason=? WHERE id=?"
                " AND state='scored'", (reason, shadow_id))
            self.conn.commit()

    def skip_shadow_position(self, shadow_id: int, reason: str) -> None:
        now = time.time()
        with self._lock:
            self.conn.execute(
                "UPDATE shadow_positions SET state='skipped', exit_reason=?, scored_at=?"
                " WHERE id=? AND state IN ('open','pending')",
                (reason, now, shadow_id))
            self.conn.commit()

    # ── 내부 ──────────────────────────────────────────────
    def _insert(self, sql: str, params: tuple) -> int:
        with self._lock:
            cur = self.conn.execute(sql, params)
            self.conn.commit()
            return int(cur.lastrowid)
