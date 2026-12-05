"""分麦子系统数据库集成测试：幂等并发申请、记录口径过滤、收回后闭环、概率查询。

需要可连接的 PostgreSQL（DATABASE_URL，默认本机 18199 验证库）；不可达时跳过。
"""
import os
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest
import psycopg

from core.config import DATABASE_URL
from core.db import transaction
from domain import mic_allocation, mic_models, mic_records
from domain.seed import seed as seed_base


def _db_available() -> bool:
    try:
        conn = psycopg.connect(DATABASE_URL, connect_timeout=3)
        conn.close()
        return True
    except Exception:
        return False


pytestmark = pytest.mark.skipif(not _db_available(), reason="PostgreSQL 不可达，跳过集成测试")

FLOW = "TST-MIC-FLOW-1"
CONC = "TST-MIC-CONC-1"
NEXT = "TST-MIC-NEXT-1"
HIST_A = "TST-MIC-HIST-A"


def _cleanup():
    with transaction() as conn:
        conn.execute(
            "DELETE FROM mic_reading_samples WHERE session IN (%s,%s,%s,%s)",
            (FLOW, CONC, NEXT, HIST_A),
        )
        conn.execute("DELETE FROM mic_arrangements WHERE session IN (%s,%s,%s,%s)",
                     (FLOW, CONC, NEXT, HIST_A))
        conn.execute("DELETE FROM mic_applications WHERE session IN (%s,%s,%s,%s)",
                     (FLOW, CONC, NEXT, HIST_A))
        conn.execute("DELETE FROM mic_candidates WHERE session IN (%s,%s,%s,%s)",
                     (FLOW, CONC, NEXT, HIST_A))
        conn.execute("DELETE FROM mic_sessions WHERE code IN (%s,%s,%s,%s)",
                     (FLOW, CONC, NEXT, HIST_A))


@pytest.fixture(scope="module", autouse=True)
def _bootstrap():
    from core.bootstrap import migrate
    migrate()
    _cleanup()
    with transaction() as conn:
        seed_base(conn)  # KIOSK-EAST + 48 条无麦型旧读样（风险参考）
        conn.execute(
            "INSERT INTO mic_sessions (code,kiosk,title,status,seed,cutoff_at,created_by) "
            "VALUES (%s,'KIOSK-EAST','历史证据场','closed',%s,now() - interval '10 days','tst')",
            (HIST_A, 123456),
        )
        # 历史带麦型证据：zh-CN ask-hours 高收益稀有；find-book 高频
        groups = [
            ("ZH-AH", "zh-CN", "ask-hours", "directional", 2, 2),
            ("ZH-AH", "zh-CN", "ask-hours", "original", 6, 3),
            ("ZH-FB", "zh-CN", "find-book", "directional", 16, 13),
            ("ZH-FB", "zh-CN", "find-book", "original", 18, 11),
        ]
        seq = 0
        for prefix, locale, intent, mic, n, k in groups:
            for i in range(n):
                seq += 1
                conn.execute(
                    "INSERT INTO mic_reading_samples (ref,session,reader,intent,locale,"
                    "mic_type,responded,understood,recovered,recovered_at,gain_eligible) "
                    "VALUES (%s,%s,'R-HIST',%s,%s,%s,true,%s,true,now(),true)",
                    (f"TST-H-{seq:03d}", HIST_A, intent, locale, mic, i < k),
                )
    yield
    _cleanup()


def _candidates():
    return mic_models.CandidateBatch(candidates=[
        mic_models.CandidateIn(reader="R-ZH-AH-01", label="丙", intent="ask-hours",
                               locale="zh-CN", words_per_min=140, noise_db=42,
                               onset_ms=260, repeat_prompt=False),
        mic_models.CandidateIn(reader="R-ZH-FB-01", label="甲", intent="find-book",
                               locale="zh-CN", words_per_min=150, noise_db=48,
                               onset_ms=320, repeat_prompt=False),
        mic_models.CandidateIn(reader="R-ZH-PR-01", label="丁", intent="print-receipt",
                               locale="zh-CN", words_per_min=110, noise_db=70,
                               onset_ms=700, repeat_prompt=True),
    ])


def test_session_candidates_and_idempotent_arrangement():
    with transaction() as conn:
        mic_allocation.create_session(conn, mic_models.SessionIn(
            code=FLOW, kiosk="KIOSK-EAST", title="测试场",
            cutoff_at="2026-12-05T11:30:00+08:00"), "lib-a")
        added = mic_allocation.add_candidates(conn, FLOW, _candidates())
        assert len(added) == 3

        payload1, reused1 = mic_allocation.apply_arrangement(conn, FLOW, "lib-a")
        assert reused1 is False and payload1["reused"] is False
        checksum = payload1["checksum"]
        assert len(checksum) == 64 and payload1["assignee"] in payload1["probabilities"]
        assert sum(payload1["probabilities"].values()) == pytest.approx(1.0, abs=1e-9)

        payload2, reused2 = mic_allocation.apply_arrangement(conn, FLOW, "lib-b")
        assert reused2 is True
        assert payload2["checksum"] == checksum
        assert payload2["assignee"] == payload1["assignee"]
        assert payload2["probabilities"] == payload1["probabilities"]

        apps = mic_allocation.list_applications(conn, FLOW)
        assert len(apps) == 2 and {a["applicant"] for a in apps} == {"lib-a", "lib-b"}
        count = conn.execute("SELECT count(*) AS n FROM mic_arrangements WHERE session=%s",
                              (FLOW,)).fetchone()["n"]
        assert count == 1

        probs = mic_allocation.get_probabilities(conn, FLOW)
        assert set(probs["probabilities"]) == {"R-ZH-AH-01", "R-ZH-FB-01", "R-ZH-PR-01"}
        # 旧读样风险参考被挂上（zh-CN 有 48 条旧样，模型可训练）
        zh_ah = next(r for r in probs["readers"] if r["reader"] == "R-ZH-AH-01")
        assert zh_ah["estimated_gain"] > 0


def test_concurrent_applications_return_same_arrangement():
    with transaction() as conn:
        mic_allocation.create_session(conn, mic_models.SessionIn(code=CONC, kiosk="KIOSK-EAST"),
                                      "lib-a")
        mic_allocation.add_candidates(conn, CONC, _candidates())

    barrier = threading.Barrier(4)
    results = []
    errors = []

    def apply_one(applicant):
        try:
            barrier.wait()
            with transaction() as conn:
                payload, reused = mic_allocation.apply_arrangement(conn, CONC, applicant)
            results.append((applicant, payload["checksum"], payload["assignee"], reused))
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(apply_one, ["lib-a", "lib-b", "lib-a2", "lib-b2"]))

    assert not errors, errors
    checksums = {r[1] for r in results}
    assignees = {r[2] for r in results}
    assert len(checksums) == 1 and len(assignees) == 1
    with transaction() as conn:
        assert conn.execute("SELECT count(*) AS n FROM mic_arrangements WHERE session=%s",
                            (CONC,)).fetchone()["n"] == 1
        assert conn.execute("SELECT count(*) AS n FROM mic_applications WHERE session=%s",
                            (CONC,)).fetchone()["n"] == 4


def test_records_late_wrong_mic_no_response_and_recovery_loop():
    with transaction() as conn:
        plan = mic_allocation.get_arrangement(conn, FLOW)
        assigned = {c["reader"]: c["assigned_mic"] for c in plan["candidates"]}
        assignee = plan["assignee"]

        # 1) 晚到但口径有效：归回原场，打 late 标记
        late_reader = "R-ZH-AH-01"
        late = mic_records.ingest(conn, FLOW, mic_models.MicRecordIn(
            ref="TST-REC-LATE", reader=late_reader, intent="ask-hours", locale="zh-CN",
            mic_type=assigned[late_reader], responded=True, understood=True,
            arrived_at="2026-12-06T09:12:00+08:00"))
        assert late["session"] == FLOW and late["late"] is True
        assert late["gain_eligible"] is True and late["exclude_reason"] == ""

        # 2) 用错麦：非领麦读者实际用了指向麦 -> 剔除
        wrong_reader = next(r for r, m in assigned.items() if r != assignee)
        wrong = mic_records.ingest(conn, FLOW, mic_models.MicRecordIn(
            ref="TST-REC-WRONG", reader=wrong_reader,
            intent="find-book" if wrong_reader == "R-ZH-FB-01" else "print-receipt",
            locale="zh-CN", mic_type="directional", responded=True, understood=True))
        assert wrong["gain_eligible"] is False and wrong["exclude_reason"] == "wrong_mic"

        # 3) 没回音 -> 剔除
        noresp = mic_records.ingest(conn, FLOW, mic_models.MicRecordIn(
            ref="TST-REC-NORESP", reader="R-ZH-PR-01", intent="print-receipt",
            locale="zh-CN", mic_type=assigned["R-ZH-PR-01"], responded=False, understood=None))
        assert noresp["gain_eligible"] is False and noresp["exclude_reason"] == "no_response"

        records = mic_records.list_records(conn, FLOW)
        assert {r["ref"]: r["session"] for r in records} == {
            "TST-REC-LATE": FLOW, "TST-REC-WRONG": FLOW, "TST-REC-NORESP": FLOW}

        recovered = mic_records.recover_session(conn, FLOW, None, "lib-a")
        assert recovered["recovered_count"] == 3
        report = mic_allocation.uplift_report(conn)
        # 历史 42 条（AH 8 + FB 34）+ 晚到有效 1 条；错麦/无回音不计
        assert report["evidence_rows"] == 43
        reasons = {r["exclude_reason"]: r["n"] for r in report["excluded_by_reason"]}
        assert reasons.get("wrong_mic") == 1 and reasons.get("no_response") == 1

        # 下场安排使用已收回结果：证据摘要包含新收回的晚到记录
        mic_allocation.create_session(conn, mic_models.SessionIn(code=NEXT, kiosk="KIOSK-EAST"),
                                      "lib-a")
        mic_allocation.add_candidates(conn, NEXT, _candidates())
        next_payload, reused = mic_allocation.apply_arrangement(conn, NEXT, "lib-a")
        assert reused is False
        assert next_payload["evidence_digest"] != plan["evidence_digest"]
        assert next_payload["evidence_digest"] == report["evidence_digest"]


def test_unknown_session_404():
    from core.errors import DomainError
    with transaction() as conn:
        with pytest.raises(DomainError) as exc:
            mic_allocation.get_arrangement(conn, "TST-DOES-NOT-EXIST")
        assert exc.value.status == 404
