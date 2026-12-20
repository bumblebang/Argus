"""사전등록 평가 프로토콜 — 변경 전에 가설·kill 기준을 등록.

그림자 Δ·얇은 표본만으로 메인/슬리브/게이트를 바꾸지 않는다.
`data/eval_registry.json` 에 등록된 실험만 '검토 후보'로 취급.
"""
from __future__ import annotations

import json
import operator
import time
from pathlib import Path
from typing import Any

from .logging_setup import get_logger

log = get_logger("eval_protocol")

DEFAULT_PATH = Path("data/eval_registry.json")

# 승격 금지 대상 (thin-sample / 그림자만으로는 못 건드림)
PROTECTED = frozenset({
    "main_sleeve", "flat_sleeve", "exit_policy", "risk_gate",
    "conviction_weights", "validation_rules",
})

# 리플레이·널 Δ 는 실험 등록과 무관하게 승격 불가 (판단 단위 측정일 뿐).
NO_PROMOTE = frozenset({
    "replay_score", "null_manager", "context_replay", "consistency",
})


def _empty() -> dict:
    return {"version": 1, "experiments": []}


# 실행 중 바뀌는 필드 — 정의 파일(git 추적)이 아니라 옆의 *_state.json(미추적)에 쓴다.
# 정의 파일이 매일 수정되면 라이브 checkout 이 dirty 해져 pull 이 막힌다.
RUNTIME_KEYS = frozenset({
    "status", "status_reason", "evidence_n", "last_n", "last_metrics", "evaluated_at",
})


def state_path_for(path: Path | str) -> Path:
    p = Path(path)
    return p.with_name(f"{p.stem}_state{p.suffix}")


def _read_json(p: Path) -> dict | None:
    if not p.exists():
        return None
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, ValueError) as e:
        log.warning("eval_registry 읽기 실패 %s: %s", p.name, e)
        return None


def load_registry(path: Path | str = DEFAULT_PATH) -> dict:
    """정의(path) 위에 실행 상태(*_state.json)를 덮어 돌려준다."""
    reg = _read_json(Path(path)) or _empty()
    state = (_read_json(state_path_for(path)) or {}).get("experiments") or {}
    for exp in reg.get("experiments") or []:
        over = state.get(exp.get("id"))
        if isinstance(over, dict):
            exp.update({k: v for k, v in over.items() if k in RUNTIME_KEYS})
    return reg


def save_registry(reg: dict, path: Path | str = DEFAULT_PATH) -> None:
    """실행 상태는 state 파일에, 정의 파일은 새 실험이 생겼을 때만 덧붙인다.

    이미 정의 파일에 있는 실험은 그 파일에서 건드리지 않는다(사람이 PR 로 바꾼다).
    """
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    exps = reg.get("experiments") or []
    # 실제로 채점된(evaluated_at) 실험만 state 에 — 등록만 된 실험의 초기 status 가
    # state 로 굳으면 사람이 정의 파일에서 고친 값을 덮어쓴다.
    state = {"experiments": {
        e["id"]: {k: e[k] for k in RUNTIME_KEYS if k in e}
        for e in exps if e.get("id") and e.get("evaluated_at")}}
    state_path_for(p).write_text(json.dumps(state, ensure_ascii=False, indent=2),
                                 encoding="utf-8")
    on_disk = _read_json(p)
    if on_disk is None:
        on_disk = {k: v for k, v in reg.items() if k != "experiments"}
        on_disk.setdefault("version", 1)
        on_disk["experiments"] = []
    have = {e.get("id") for e in on_disk.get("experiments") or []}
    new = [e for e in exps if e.get("id") not in have]
    if new or not p.exists():
        on_disk.setdefault("experiments", []).extend(new)
        p.write_text(json.dumps(on_disk, ensure_ascii=False, indent=2) + "\n",
                     encoding="utf-8")


_OPS = {
    "<": operator.lt, "<=": operator.le,
    ">": operator.gt, ">=": operator.ge,
    "==": operator.eq, "!=": operator.ne,
}


def register_experiment(*, name: str, hypothesis: str, metric: str,
                        kill_if: str = "", min_n: int = 20,
                        kill: dict | None = None,
                        touches: list[str] | None = None,
                        path: Path | str = DEFAULT_PATH) -> dict:
    """실험 사전등록. touches 에 PROTECTED 가 있으면 승격에 등록 필수.

    kill_if 문자열은 사람용 메모일 뿐 **eval 하지 않는다**.
    집행은 kill={metric, op, threshold, min_n} 구조화 필드 + apply_kill_rules.
    """
    kill_spec = None
    if isinstance(kill, dict) and kill.get("threshold") is not None:
        try:
            kill_spec = {
                "metric": str(kill.get("metric") or metric),
                "op": str(kill.get("op") or "<"),
                "threshold": float(kill["threshold"]),
                "min_n": int(kill.get("min_n") or min_n),
            }
        except (TypeError, ValueError) as e:
            log.warning("kill 스펙 무시: %s", e)
    reg = load_registry(path)
    n_exist = len(reg.get("experiments") or [])
    exp = {
        "id": f"exp_{int(time.time())}_{n_exist}",
        "name": name,
        "hypothesis": hypothesis,
        "metric": metric,
        "kill_if": kill_if,
        "kill": kill_spec,
        "min_n": min_n,
        "touches": list(touches or []),
        "status": "registered",   # registered | running | pass | kill | shadow_only
        "created_at": time.time(),
    }
    reg.setdefault("experiments", []).append(exp)
    save_registry(reg, path)
    return exp


def apply_kill_rules(*, metrics: dict[str, Any], n: int | None = None,
                     path: Path | str = DEFAULT_PATH) -> list[dict]:
    """구조화 kill 만으로 status 를 갱신. 문자열 kill_if 는 읽지 않는다.

    kill 충족 + 표본 충분 → kill (되돌리지 않음).
    표본 부족 → shadow_only.
    표본 충분·조건 미충족 → pass (registered/running/shadow_only 에서만).
    """
    reg = load_registry(path)
    changed: list[dict] = []
    dirty = False
    for exp in reg.get("experiments") or []:
        if exp.get("status") == "kill":
            continue
        kill = exp.get("kill")
        if not isinstance(kill, dict) or kill.get("threshold") is None:
            continue
        metric = str(kill.get("metric") or exp.get("metric") or "")
        # 이 실험의 지표가 안 들어온 호출은 건너뛴다 — 그림자 채점이 남의 실험
        # evidence_n 을 그림자 표본 수로 덮어쓰던 결함(10-05).
        if metric not in metrics:
            continue
        val = metrics.get(metric)
        min_n = int(kill.get("min_n") or exp.get("min_n") or 20)
        obs_n = n
        n_key = f"{metric}__n"
        if n_key in metrics:
            try:
                obs_n = int(metrics[n_key])
            except (TypeError, ValueError):
                pass
        if obs_n is None:
            continue
        exp["evidence_n"] = int(obs_n)
        exp["last_n"] = int(obs_n)
        exp["evaluated_at"] = time.time()
        if metrics:
            exp["last_metrics"] = dict(metrics)
        dirty = True
        reason = None
        new_status = None
        if obs_n < min_n:
            new_status, reason = "shadow_only", f"n={obs_n} < min_n={min_n}"
        elif val is None:
            continue
        else:
            try:
                val_f, thr = float(val), float(kill["threshold"])
            except (TypeError, ValueError):
                continue
            fn = _OPS.get(str(kill.get("op") or "<"))
            if fn is None:
                log.warning("unknown kill op %s — skip %s", kill.get("op"), exp.get("id"))
                continue
            if fn(val_f, thr):
                new_status = "kill"
                reason = f"{metric} {val_f} {kill.get('op')} {thr} (n={obs_n})"
            else:
                reason = f"{metric} {val_f} not {kill.get('op')} {thr} (n={obs_n})"
                if exp.get("status") in ("registered", "running", "shadow_only"):
                    new_status = "pass"
        if new_status and new_status != exp.get("status"):
            exp["status"] = new_status
            exp["status_reason"] = reason
            changed.append(dict(exp))
        elif reason:
            # 상태가 그대로여도 근거는 최신 지표로 — 첫 판정(n=41) 문구에 멈춰 있던 결함(12-19).
            exp["status_reason"] = reason
    if dirty:                       # 상태 전이 없이 표본·지표만 갱신돼도 남긴다
        save_registry(reg, path)
    return changed


def experiment_evidence_n(exp: dict | None) -> int | None:
    """실험 레코드에 적재된 관측 표본 n. 없으면 None(승격 검사 불가)."""
    if not isinstance(exp, dict):
        return None
    for key in ("evidence_n", "last_n", "n"):
        try:
            n = int(exp.get(key))
            if n >= 0:
                return n
        except (TypeError, ValueError):
            continue
    lm = exp.get("last_metrics")
    if isinstance(lm, dict):
        metric = str(exp.get("metric") or "")
        for key in ("n", f"{metric}__n" if metric else ""):
            if not key:
                continue
            try:
                n = int(lm.get(key))
                if n >= 0:
                    return n
            except (TypeError, ValueError):
                continue
    return None


def record_experiment_evidence(*, experiment_id: str,
                             n: int,
                             metrics: dict[str, Any] | None = None,
                             path: Path | str = DEFAULT_PATH) -> bool:
    """score/apply_kill 후 실험에 표본 n 영속. 성공 시 True."""
    reg = load_registry(path)
    exps = reg.get("experiments") or []
    for exp in exps:
        if exp.get("id") != experiment_id:
            continue
        exp["evidence_n"] = int(n)
        exp["last_n"] = int(n)
        exp["evaluated_at"] = time.time()
        if metrics:
            exp["last_metrics"] = dict(metrics)
        save_registry(reg, path)
        return True
    return False


def can_promote(*, change: str, evidence_n: int | None, registry_path: Path | str = DEFAULT_PATH,
                experiment_id: str | None = None) -> tuple[bool, str]:
    """승격 허용 여부. PROTECTED 변경은 등록+표본+kill 미해당이어야 함.

    그림자 장부 Δ만으로는 항상 False.
    """
    if change in NO_PROMOTE or change.startswith("replay"):
        return False, "리플레이/널 Δ 로는 승격 불가"
    if change in PROTECTED or change.startswith("main") or change.startswith("sleeve"):
        reg = load_registry(registry_path)
        if not experiment_id:
            return False, "PROTECTED 변경은 eval_registry 실험 id 필수"
        exps = {e["id"]: e for e in reg.get("experiments") or []}
        exp = exps.get(experiment_id)
        if not exp:
            return False, f"미등록 실험 {experiment_id}"
        if exp.get("status") not in ("pass", "running"):
            return False, f"실험 status={exp.get('status')} — pass/running 만"
        min_n = int(exp.get("min_n") or 20)
        if evidence_n is None:
            return False, "표본 n 미제공 — experiment evidence_n 또는 --evidence-n 필요"
        if evidence_n < min_n:
            return False, f"표본 {evidence_n} < min_n {min_n}"
        if change not in (exp.get("touches") or []) and "any" not in (exp.get("touches") or []):
            return False, f"{change} 가 실험 touches 에 없음"
        return True, "ok"
    return True, "unprotected"


def shadow_only_label(evidence: dict | None = None) -> str:
    """대시보드/리포트용 — 승격 문구 금지."""
    n = (evidence or {}).get("n") or 0
    return f"관심 섀도(n={n}) — 메인/슬리브 승격 금지"
