"""试读记录落账：晚到归回原场，用错麦/无回音剔除，馆员收回后才供下场分配。"""
from core.errors import DomainError
from domain import mic_policy


def get_session(conn, code: str, *, lock: bool = False):
    sql = "SELECT * FROM mic_sessions WHERE code=%s"
    row = conn.execute(sql + (" FOR UPDATE" if lock else ""), (code,)).fetchone()
    if row is None:
        raise DomainError(404, "分麦场次不存在")
    return row


def get_record(conn, ref: str):
    row = conn.execute("SELECT * FROM mic_reading_samples WHERE ref=%s", (ref,)).fetchone()
    if row is None:
        raise DomainError(404, "试读记录不存在")
    return row


def _assigned_mic_for(conn, session_code: str, reader: str, override: str | None) -> str | None:
    """已生成安排时，分派麦型以冻结安排为准；否则采用申报值（历史样本场景）。"""
    arrangement = conn.execute(
        "SELECT plan FROM mic_arrangements WHERE session=%s", (session_code,)
    ).fetchone()
    if arrangement is None:
        return override
    assignee = arrangement["plan"].get("assignee")
    return mic_policy.DIR if reader == assignee else mic_policy.ORIG


def record_payload(row: dict, cutoff_at=None) -> dict:
    late = bool(
        cutoff_at is not None and row.get("arrived_at") is not None
        and row["arrived_at"] > cutoff_at
    )
    return {**row, "late": late}


def ingest(conn, session_code: str, body) -> dict:
    """登记一条试读记录。session 永远是路径上的原场 code，晚到也不会改投新场。"""
    session = get_session(conn, session_code, lock=True)
    candidate = conn.execute(
        "SELECT reader FROM mic_candidates WHERE session=%s AND reader=%s",
        (session_code, body.reader),
    ).fetchone()
    if candidate is None:
        raise DomainError(409, f"读者 {body.reader} 不在本场候选名单中")

    existing = conn.execute(
        "SELECT 1 FROM mic_reading_samples WHERE ref=%s", (body.ref,)
    ).fetchone()
    if existing is not None:
        raise DomainError(409, f"试读记录 {body.ref} 已存在")

    if not body.responded and body.understood is not None:
        raise DomainError(422, "没有回音的记录不得填写理解结果")

    assigned_mic = _assigned_mic_for(conn, session_code, body.reader, body.assigned_mic)
    eligible, reason = mic_policy.classify_record(
        responded=body.responded,
        understood=body.understood,
        assigned_mic=assigned_mic,
        mic_type=body.mic_type,
    )
    row = conn.execute(
        "INSERT INTO mic_reading_samples ("
        "ref,session,reader,intent,locale,mic_type,assigned_mic,responded,understood,"
        "words_per_min,noise_db,onset_ms,repeat_prompt,arrived_at,event_at,"
        "gain_eligible,exclude_reason) VALUES ("
        "%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,COALESCE(%s,now()),%s,%s,%s) RETURNING *",
        (body.ref, session_code, body.reader, body.intent, body.locale,
         body.mic_type, assigned_mic, body.responded, body.understood,
         body.words_per_min, body.noise_db, body.onset_ms, body.repeat_prompt,
         body.arrived_at, body.event_at, eligible, reason),
    ).fetchone()
    return record_payload(row, session["cutoff_at"])


def list_records(conn, session_code: str, *, eligible_only: bool = False) -> list[dict]:
    session = get_session(conn, session_code)
    sql = "SELECT * FROM mic_reading_samples WHERE session=%s"
    params: list = [session_code]
    if eligible_only:
        sql += " AND gain_eligible"
    sql += " ORDER BY arrived_at, ref"
    rows = conn.execute(sql, params).fetchall()
    return [record_payload(row, session["cutoff_at"]) for row in rows]


def recover_one(conn, ref: str, actor: str) -> dict:
    row = get_record(conn, ref)
    if not row["recovered"]:
        row = conn.execute(
            "UPDATE mic_reading_samples SET recovered=true, recovered_at=now() "
            "WHERE ref=%s RETURNING *",
            (ref,),
        ).fetchone()
    return record_payload(row, get_session(conn, row["session"])["cutoff_at"])


def recover_session(conn, session_code: str, refs: list[str] | None, actor: str) -> dict:
    """收回本场结果：指定 refs 时只收这些；否则收回本场全部已到记录。"""
    get_session(conn, session_code, lock=True)
    if refs:
        rows = conn.execute(
            "UPDATE mic_reading_samples SET recovered=true, recovered_at=now() "
            "WHERE session=%s AND ref = ANY(%s) RETURNING *",
            (session_code, refs),
        ).fetchall()
        if len(rows) != len(set(refs)):
            raise DomainError(404, "部分待收回记录不属于该场或不存在")
    else:
        rows = conn.execute(
            "UPDATE mic_reading_samples SET recovered=true, recovered_at=now() "
            "WHERE session=%s AND recovered=false RETURNING *",
            (session_code,),
        ).fetchall()
    return {
        "session": session_code,
        "recovered_count": len(rows),
        "refs": [r["ref"] for r in sorted(rows, key=lambda r: r["ref"])],
        "actor": actor,
    }
