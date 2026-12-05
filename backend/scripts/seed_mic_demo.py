"""写入“分麦”演示场景的历史证据与两位馆员账号。

- 幂等：可重复执行，场次/样本/用户均按主键冲突跳过或更新密码。
- 历史带麦型读样 91 条，按语种/指令/麦型构造明确的换麦收益与暴露次数；
- 基础 48 条无麦型旧读样由 domain.seed.seed 写入，只供 L1 风险模型作风险参考；
- 新建 librarian-a / librarian-b 两个 operator 账号，模拟两位馆员同时申请。

运行（在 backend/ 目录）：
    DATABASE_URL=... REDIS_URL=... PROJECT_ID=... JWT_SECRET=... \
    /opt/solo2611/python/bin/python -m scripts.seed_mic_demo
"""
import json
from datetime import datetime, timedelta, timezone

from core.bootstrap import migrate
from core.db import transaction
from core.passwords import encode_password
from domain import mic_allocation, mic_policy
from domain.seed import seed as seed_base

TZ8 = timezone(timedelta(hours=8))

DEMO_USERS = [
    ("admin", "admin-wangxu-demo", "admin"),
    ("operator", "operator-wangxu-demo", "operator"),
    ("viewer", "viewer-wangxu-demo", "viewer"),
    ("librarian-a", "librarian-a-wangxu-demo", "operator"),
    ("librarian-b", "librarian-b-wangxu-demo", "operator"),
]

# (历史场次, 语种, 指令, 实际麦型, 样本数, 成功数, 锚定日期)
# 设计意图：zh-CN ask-hours / print-receipt 与 en-GB ask-hours 收益高且指向麦暴露极少；
# find-book 暴露最多、收益中等；renew-loan 收益很小。
HISTORY_GROUPS = [
    ("MIC-HIST-2611A", "zh-CN", "find-book", "directional", 16, 13, (2026, 11, 9)),
    ("MIC-HIST-2611A", "zh-CN", "find-book", "original", 18, 11, (2026, 11, 10)),
    ("MIC-HIST-2611A", "zh-CN", "ask-hours", "directional", 2, 2, (2026, 11, 11)),
    ("MIC-HIST-2611A", "zh-CN", "ask-hours", "original", 6, 3, (2026, 11, 11)),
    ("MIC-HIST-2611A", "zh-CN", "print-receipt", "directional", 1, 1, (2026, 11, 12)),
    ("MIC-HIST-2611A", "zh-CN", "print-receipt", "original", 5, 2, (2026, 11, 12)),
    ("MIC-HIST-2611A", "zh-CN", "renew-loan", "directional", 8, 6, (2026, 11, 13)),
    ("MIC-HIST-2611A", "zh-CN", "renew-loan", "original", 10, 7, (2026, 11, 13)),
    ("MIC-HIST-2611B", "en-GB", "find-book", "directional", 8, 7, (2026, 11, 23)),
    ("MIC-HIST-2611B", "en-GB", "find-book", "original", 12, 8, (2026, 11, 24)),
    ("MIC-HIST-2611B", "en-GB", "ask-hours", "directional", 1, 1, (2026, 11, 26)),
    ("MIC-HIST-2611B", "en-GB", "ask-hours", "original", 4, 2, (2026, 11, 26)),
]

SESSIONS = [
    ("MIC-HIST-2611A", "2026-11-13T11:30:00+08:00", "11月上半月试读场（历史）"),
    ("MIC-HIST-2611B", "2026-11-27T11:30:00+08:00", "11月下半月试读场（历史）"),
]


def seed_users(conn):
    for username, password, role in DEMO_USERS:
        conn.execute(
            "INSERT INTO users (username,password,role) VALUES (%s,%s,%s) "
            "ON CONFLICT (username) DO UPDATE SET password=EXCLUDED.password, role=EXCLUDED.role",
            (username, encode_password(password), role),
        )


def seed_history_sessions(conn):
    for code, cutoff, title in SESSIONS:
        cutoff_dt = datetime.fromisoformat(cutoff)
        conn.execute(
            "INSERT INTO mic_sessions (code,kiosk,title,status,seed,cutoff_at,created_by) "
            "VALUES (%s,'KIOSK-EAST',%s,'closed',%s,%s,'seed') ON CONFLICT (code) DO NOTHING",
            (code, title, mic_policy.session_seed(code), cutoff_dt),
        )
        recovered_at = cutoff_dt + timedelta(days=1, hours=2)
        seq = 0
        for gidx, (sess, locale, intent, mic, n, k, anchor) in enumerate(HISTORY_GROUPS):
            if sess != code:
                continue
            for i in range(n):
                seq += 1
                ref = f"MS-HIST-{gidx * 100 + i + 1:04d}"
                event_at = datetime(anchor[0], anchor[1], anchor[2],
                                    9 + (i % 3), (i * 7) % 60, tzinfo=TZ8)
                arrived_at = event_at + timedelta(hours=1 + (i % 4), minutes=(i * 13) % 60)
                reader = f"RH-{gidx + 1:02d}-{i + 1:02d}"
                conn.execute(
                    "INSERT INTO mic_reading_samples ("
                    "ref,session,reader,intent,locale,mic_type,assigned_mic,responded,"
                    "understood,arrived_at,event_at,recovered,recovered_at,"
                    "gain_eligible,exclude_reason) VALUES ("
                    "%s,%s,%s,%s,%s,%s,NULL,true,%s,%s,%s,true,%s,true,'') "
                    "ON CONFLICT (ref) DO NOTHING",
                    (ref, code, reader, intent, locale, mic, i < k,
                     arrived_at, event_at, recovered_at),
                )


def main():
    migrate()
    with transaction() as conn:
        conn.execute("SELECT pg_advisory_xact_lock(884311)")
        seed_users(conn)
        seed_base(conn)
        seed_history_sessions(conn)
        report = mic_allocation.uplift_report(conn)
        counts = conn.execute(
            "SELECT (SELECT count(*) FROM mic_reading_samples) AS mic_samples, "
            "(SELECT count(*) FROM training_trials) AS legacy_samples, "
            "(SELECT count(*) FROM users) AS users"
        ).fetchone()
    print(json.dumps({
        "seeded": True,
        "mic_samples": counts["mic_samples"],
        "legacy_samples_without_mic_type": counts["legacy_samples"],
        "users": counts["users"],
        "uplift": [
            {
                "locale": loc["locale"],
                "directional_rate": loc["directional"]["rate"],
                "directional_n": loc["directional"]["n"],
                "original_rate": loc["original"]["rate"],
                "original_n": loc["original"]["n"],
                "uplift": loc["uplift"],
                "evidence": loc["evidence"],
            }
            for loc in report["locales"]
        ],
        "intent_directional_exposure": report["intent_directional_exposure"],
    }, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
