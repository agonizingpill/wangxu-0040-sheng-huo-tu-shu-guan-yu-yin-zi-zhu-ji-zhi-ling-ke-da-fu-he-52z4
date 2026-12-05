"""HTTP 层冒烟：鉴权、幂等申请、概率查询与角色权限。

需要 httpx（FastAPI TestClient 依赖）；环境未安装时自动跳过。
真实多线程并发由 test_mic_integration 与 scripts/run_mic_demo.py 覆盖。
"""
import pytest

pytest.importorskip("httpx")

from fastapi.testclient import TestClient  # noqa: E402

from core.db import transaction  # noqa: E402
from core.passwords import encode_password  # noqa: E402
from domain.seed import seed as seed_base  # noqa: E402
from main import app  # noqa: E402

HTTP_SESSION = "TST-MIC-HTTP-1"


@pytest.fixture(scope="module")
def client():
    with TestClient(app) as c:
        with transaction() as conn:
            seed_base(conn)  # KIOSK-EAST + 无麦型旧读样
            conn.execute(
                "INSERT INTO users (username,password,role) VALUES "
                "('tst-mic-op',%s,'operator'),"
                "('tst-mic-op2',%s,'operator'),"
                "('tst-mic-view',%s,'viewer') "
                "ON CONFLICT (username) DO UPDATE SET password=EXCLUDED.password",
                (encode_password("tst-op-pass-123"),
                 encode_password("tst-op2-pass-123"),
                 encode_password("tst-view-pass-123")),
            )
            for table in ("mic_arrangements", "mic_applications", "mic_reading_samples",
                          "mic_candidates"):
                conn.execute(f"DELETE FROM {table} WHERE session=%s", (HTTP_SESSION,))
            conn.execute("DELETE FROM mic_sessions WHERE code=%s", (HTTP_SESSION,))
        yield c


def _token(client, username, password):
    r = client.post("/auth/login", json={"username": username, "password": password})
    assert r.status_code == 200, r.text
    return r.json()["access_token"]


def test_full_http_flow_and_permissions(client):
    op = _token(client, "tst-mic-op", "tst-op-pass-123")
    op2 = _token(client, "tst-mic-op2", "tst-op2-pass-123")
    view = _token(client, "tst-mic-view", "tst-view-pass-123")
    op_h = {"Authorization": f"Bearer {op}"}
    op2_h = {"Authorization": f"Bearer {op2}"}
    view_h = {"Authorization": f"Bearer {view}"}

    assert client.get("/mic-sessions").status_code == 401  # 无令牌

    r = client.post("/mic-sessions", headers=view_h,
                    json={"code": HTTP_SESSION, "title": "权限测试"})
    assert r.status_code == 403  # viewer 不能建场

    r = client.post("/mic-sessions", headers=op_h,
                    json={"code": HTTP_SESSION, "kiosk": "KIOSK-EAST",
                          "cutoff_at": "2026-12-05T11:30:00+08:00"})
    assert r.status_code == 201, r.text

    r = client.post(f"/mic-sessions/{HTTP_SESSION}/candidates", headers=op_h, json={"candidates": [
        {"reader": "R-HTTP-1", "intent": "find-book", "locale": "zh-CN",
         "words_per_min": 140, "noise_db": 45, "onset_ms": 300, "repeat_prompt": False},
        {"reader": "R-HTTP-2", "intent": "ask-hours", "locale": "zh-CN"},
    ]})
    assert r.status_code == 201, r.text

    # 两位馆员先后提交同场申请：第一位创建（201），第二位拿到同一份安排（200）
    r1 = client.post(f"/mic-sessions/{HTTP_SESSION}/arrangement", headers=op_h)
    assert r1.status_code == 201, r1.text
    plan1 = r1.json()
    r2 = client.post(f"/mic-sessions/{HTTP_SESSION}/arrangement", headers=op2_h)
    assert r2.status_code == 200, r2.text
    plan2 = r2.json()
    assert plan2["checksum"] == plan1["checksum"]
    assert plan2["assignee"] == plan1["assignee"]
    assert plan2["probabilities"] == plan1["probabilities"]
    assert plan2["reused"] is True

    r = client.get(f"/mic-sessions/{HTTP_SESSION}/probabilities", headers=view_h)
    assert r.status_code == 200
    body = r.json()
    assert sum(body["probabilities"].values()) == pytest.approx(1.0, abs=1e-9)
    assert all(p > 0 for p in body["probabilities"].values())

    r = client.get(f"/mic-sessions/{HTTP_SESSION}/arrangement", headers=view_h)
    assert r.status_code == 200 and r.json()["checksum"] == plan1["checksum"]

    r = client.get(f"/mic-sessions/{HTTP_SESSION}/applications", headers=view_h)
    assert r.status_code == 200 and len(r.json()) == 2

    # viewer 不能录入记录
    r = client.post(f"/mic-sessions/{HTTP_SESSION}/records", headers=view_h, json={
        "ref": "TST-HTTP-REC-1", "reader": "R-HTTP-1", "intent": "find-book",
        "locale": "zh-CN", "mic_type": "original", "responded": True, "understood": True})
    assert r.status_code == 403

    # 操作员按安排分派的麦型录入（避免被正确识别为用错麦）
    r_http1_mic = next(c["assigned_mic"] for c in plan1["candidates"]
                       if c["reader"] == "R-HTTP-1")
    r = client.post(f"/mic-sessions/{HTTP_SESSION}/records", headers=op_h, json={
        "ref": "TST-HTTP-REC-1", "reader": "R-HTTP-1", "intent": "find-book",
        "locale": "zh-CN", "mic_type": r_http1_mic, "responded": True, "understood": True})
    assert r.status_code == 201, r.text
    assert r.json()["gain_eligible"] is True

    r = client.get("/openapi.json")
    assert r.status_code == 200
    paths = r.json()["paths"]
    for path in ["/mic-sessions", "/mic-sessions/{code}/arrangement",
                 "/mic-sessions/{code}/probabilities", "/mic-uplift",
                 "/mic-records/{ref}/recover"]:
        assert path in paths
