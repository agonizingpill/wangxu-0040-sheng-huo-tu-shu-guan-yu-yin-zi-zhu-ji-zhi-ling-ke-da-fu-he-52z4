"""分麦场次与安排的持久化服务。

关键并发性质：POST 同场分麦申请在场次行上取 FOR UPDATE 锁，先查 mic_arrangements；
两位馆员同时提交时只有一个事务计算并落盘，另一个直接取回同一份安排
（checksum、概率向量、实领读者完全一致）。
"""
from __future__ import annotations

from psycopg.types.json import Jsonb

from core.errors import DomainError
from domain import mic_policy
from domain.mic_records import get_session


def create_session(conn, body, actor: str) -> dict:
    if body.kiosk is not None:
        kiosk = conn.execute("SELECT code FROM kiosks WHERE code=%s", (body.kiosk,)).fetchone()
        if kiosk is None:
            raise DomainError(404, "终端不存在，无法建立分麦场次")
    exists = conn.execute("SELECT 1 FROM mic_sessions WHERE code=%s", (body.code,)).fetchone()
    if exists is not None:
        raise DomainError(409, f"分麦场次 {body.code} 已存在")
    seed = mic_policy.session_seed(body.code, mic_policy.POLICY_VERSION)
    return conn.execute(
        "INSERT INTO mic_sessions (code,kiosk,title,cutoff_at,created_by,seed) "
        "VALUES (%s,%s,%s,%s,%s,%s) RETURNING *",
        (body.code, body.kiosk, body.title, body.cutoff_at, actor, seed),
    ).fetchone()


def list_sessions(conn) -> list[dict]:
    return conn.execute(
        "SELECT s.*, "
        "(SELECT count(*) FROM mic_candidates c WHERE c.session=s.code) AS candidate_count, "
        "(SELECT count(*) FROM mic_reading_samples r WHERE r.session=s.code) AS record_count, "
        "a.checksum AS arrangement_checksum "
        "FROM mic_sessions s LEFT JOIN mic_arrangements a ON a.session=s.code "
        "ORDER BY s.created_at DESC, s.code"
    ).fetchall()


def add_candidates(conn, session_code: str, batch) -> list[dict]:
    get_session(conn, session_code, lock=True)
    readers = [c.reader for c in batch.candidates]
    if len(set(readers)) != len(readers):
        raise DomainError(409, "同一场次候选读者不得重复")
    rows = []
    for cand in batch.candidates:
        rows.append(conn.execute(
            "INSERT INTO mic_candidates (session,reader,label,intent,locale,"
            "words_per_min,noise_db,onset_ms,repeat_prompt) "
            "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s) "
            "ON CONFLICT (session,reader) DO UPDATE SET "
            "label=EXCLUDED.label,intent=EXCLUDED.intent,locale=EXCLUDED.locale,"
            "words_per_min=EXCLUDED.words_per_min,noise_db=EXCLUDED.noise_db,"
            "onset_ms=EXCLUDED.onset_ms,repeat_prompt=EXCLUDED.repeat_prompt "
            "RETURNING *",
            (session_code, cand.reader, cand.label, cand.intent, cand.locale,
             cand.words_per_min, cand.noise_db, cand.onset_ms, cand.repeat_prompt),
        ).fetchone())
    return rows


def list_candidates(conn, session_code: str) -> list[dict]:
    get_session(conn, session_code)
    return conn.execute(
        "SELECT * FROM mic_candidates WHERE session=%s ORDER BY id", (session_code,)
    ).fetchall()


def decision_evidence(conn) -> list[dict]:
    """已收回且通过口径过滤的带麦型读样——下场分麦的唯一收益证据。"""
    return conn.execute(
        "SELECT ref,session,reader,intent,locale,mic_type,understood "
        "FROM mic_reading_samples WHERE gain_eligible AND recovered ORDER BY ref"
    ).fetchall()


def uplift_report(conn, locale: str | None = None) -> dict:
    evidence = decision_evidence(conn)
    if locale is not None:
        evidence = [r for r in evidence if r["locale"] == locale]
    contrasts = mic_policy.locale_contrasts(evidence)
    exposure = mic_policy.intent_directional_exposure(evidence)
    excluded = conn.execute(
        "SELECT exclude_reason, count(*) AS n FROM mic_reading_samples "
        "WHERE NOT gain_eligible GROUP BY exclude_reason ORDER BY exclude_reason"
    ).fetchall()
    pending = conn.execute(
        "SELECT count(*) AS n FROM mic_reading_samples WHERE NOT recovered"
    ).fetchone()["n"]
    return {
        "policy_version": mic_policy.POLICY_VERSION,
        "scope_locale": locale,
        "evidence_rows": len(evidence),
        "evidence_digest": mic_policy.evidence_digest(evidence),
        "locales": list(contrasts.values()),
        "intent_directional_exposure": exposure,
        "excluded_by_reason": [dict(r) for r in excluded],
        "unrecovered_rows": pending,
        "note": "仅使用已收回、有回音且麦型与安排一致的同语种读样；无麦型旧读样只作风险参考。",
    }


def _legacy_risk_reference(conn, candidate: dict) -> dict | None:
    """复用既有 L1 逻辑回归，把无麦型旧读样作为候选读者的风险参考（不参与收益）。"""
    metrics = ("words_per_min", "noise_db", "onset_ms", "repeat_prompt")
    if any(candidate.get(k) is None for k in metrics):
        return None
    history = conn.execute(
        "SELECT * FROM training_trials WHERE locale=%s ORDER BY ref", (candidate["locale"],)
    ).fetchall()
    if len(history) < 24:
        return {"available": False, "training_rows": len(history),
                "reason": "旧读样不足 24 条，风险模型不启用"}
    try:
        from domain.sparse_failure import analyze  # 延迟导入，避免纯策略测试依赖 sklearn

        result = analyze(candidate, history)
    except DomainError as exc:
        return {"available": False, "training_rows": len(history), "reason": exc.detail}
    return {"available": True, "failure_risk": result["risk"],
            "retained_metrics": result["retained_metrics"], "training_rows": result["training_rows"],
            "source_sha256": result["source_sha256"]}


def build_plan(conn, session: dict) -> dict:
    candidates = list_candidates(conn, session["code"])
    if not candidates:
        raise DomainError(409, "场次还没有候选读者，无法生成分麦安排")
    evidence = decision_evidence(conn)
    contrasts = mic_policy.locale_contrasts(evidence)
    exposure = mic_policy.intent_directional_exposure(evidence)

    enriched = []
    for cand in candidates:
        item = dict(cand)
        risk = _legacy_risk_reference(conn, cand)
        if risk is not None:
            item["legacy_risk"] = risk.get("failure_risk") if risk.get("available") else None
            item["legacy_risk_detail"] = risk
        enriched.append(item)

    plan = mic_policy.allocate(
        enriched, contrasts, exposure,
        session_code=session["code"], evidence_rows=evidence,
        policy_version=session["policy_version"], seed=session["seed"],
    )
    # 把风险参考明细挂到候选条目上（不影响分配分数）。
    for entry, cand in zip(plan["candidates"], enriched, strict=True):
        detail = cand.get("legacy_risk_detail")
        if detail is not None:
            entry["legacy_risk_detail"] = detail
    return plan


def _arrangement_payload(row: dict, *, reused: bool) -> dict:
    plan = row["plan"]
    return {
        **plan,
        "session": plan.get("session") or row["session"],
        "checksum": row["checksum"],
        "arrangement_created_at": row["created_at"],
        "arrangement_created_by": row["created_by"],
        "reused": reused,
    }


def apply_arrangement(conn, session_code: str, applicant: str) -> tuple[dict, bool]:
    """提交分麦申请：幂等返回同场唯一安排。返回 (载荷, 是否复用既有安排)。"""
    session = get_session(conn, session_code, lock=True)
    existing = conn.execute(
        "SELECT * FROM mic_arrangements WHERE session=%s", (session_code,)
    ).fetchone()
    if existing is not None:
        conn.execute(
            "INSERT INTO mic_applications (session,applicant,reused) VALUES (%s,%s,true)",
            (session_code, applicant),
        )
        return _arrangement_payload(existing, reused=True), True

    plan = build_plan(conn, session)
    checksum = plan["checksum"]
    row = conn.execute(
        "INSERT INTO mic_arrangements (session,plan,checksum,created_by) "
        "VALUES (%s,%s,%s,%s) RETURNING *",
        (session_code, Jsonb(plan), checksum, applicant),
    ).fetchone()
    conn.execute("UPDATE mic_sessions SET status='arranged' WHERE code=%s", (session_code,))
    conn.execute(
        "INSERT INTO mic_applications (session,applicant,reused) VALUES (%s,%s,false)",
        (session_code, applicant),
    )
    return _arrangement_payload(row, reused=False), False


def get_arrangement(conn, session_code: str) -> dict:
    get_session(conn, session_code)
    row = conn.execute(
        "SELECT * FROM mic_arrangements WHERE session=%s", (session_code,)
    ).fetchone()
    if row is None:
        raise DomainError(404, "本场尚未提交分麦申请，暂无安排")
    return _arrangement_payload(row, reused=True)


def get_probabilities(conn, session_code: str) -> dict:
    payload = get_arrangement(conn, session_code)
    return {
        "session": session_code,
        "checksum": payload["checksum"],
        "policy_version": payload["policy_version"],
        "seed": payload["seed"],
        "assignee": payload["assignee"],
        "directional_mic_count": payload["directional_mic_count"],
        "probability_floor": payload["probability_floor"],
        "probabilities": payload["probabilities"],
        "readers": [
            {
                "reader": c["reader"], "label": c.get("label"),
                "intent": c["intent"], "locale": c["locale"],
                "probability": c["probability"], "assigned_mic": c["assigned_mic"],
                "estimated_gain": c["estimated_gain"],
                "intent_directional_exposures": c["intent_directional_exposures"],
                "score": c["score"],
            }
            for c in payload["candidates"]
        ],
    }


def list_applications(conn, session_code: str) -> list[dict]:
    get_session(conn, session_code)
    return conn.execute(
        "SELECT id,session,applicant,reused,created_at FROM mic_applications "
        "WHERE session=%s ORDER BY id", (session_code,)
    ).fetchall()
