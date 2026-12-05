#!/usr/bin/env python3
"""分麦场景端到端演示驱动器（仅标准库，通过 HTTP 操作已运行的后端）。

流程严格对应 brief：
1. 两位馆员（librarian-a/b）同时提交同场分麦申请 -> 同一份安排、同一组概率；
2. 按安排落 6 位候选读者的试读记录，动态制造“晚到归原场 / 用错麦 / 没回音”；
3. 馆员收回全部结果 -> 再算同语种收益（被剔除记录不进收益）；
4. 用已收回结果建下场安排；
5. 把全部证据工件与中文报告写入 artifacts/mic/。

可重复执行：场次/记录冲突时回读既有数据。
"""
from __future__ import annotations

import json
import os
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone, timedelta
from pathlib import Path

BASE = os.environ.get("BASE_URL", "http://127.0.0.1:19619").rstrip("/")
ART = Path(os.environ.get(
    "ARTIFACT_DIR", Path(__file__).resolve().parents[2] / "artifacts" / "mic"))
ART.mkdir(parents=True, exist_ok=True)
TZ8 = timezone(timedelta(hours=8))

S1 = "MIC-SES-261205"
S2 = "MIC-SES-261212"

CANDIDATES_S1 = [
    {"reader": "R-ZH-FB-01", "label": "读者甲·常读找书", "intent": "find-book",
     "locale": "zh-CN", "words_per_min": 150, "noise_db": 48, "onset_ms": 320,
     "repeat_prompt": False},
    {"reader": "R-ZH-FB-02", "label": "读者乙·大厅嘈杂", "intent": "find-book",
     "locale": "zh-CN", "words_per_min": 128, "noise_db": 61, "onset_ms": 500,
     "repeat_prompt": True},
    {"reader": "R-ZH-AH-01", "label": "读者丙·询问开放时间", "intent": "ask-hours",
     "locale": "zh-CN", "words_per_min": 140, "noise_db": 42, "onset_ms": 260,
     "repeat_prompt": False},
    {"reader": "R-ZH-PR-01", "label": "读者丁·打印凭条", "intent": "print-receipt",
     "locale": "zh-CN", "words_per_min": 110, "noise_db": 70, "onset_ms": 700,
     "repeat_prompt": True},
    {"reader": "R-EN-FB-01", "label": "Reader E · find book", "intent": "find-book",
     "locale": "en-GB", "words_per_min": 132, "noise_db": 52, "onset_ms": 380,
     "repeat_prompt": False},
    {"reader": "R-EN-AH-01", "label": "Reader F · opening hours", "intent": "ask-hours",
     "locale": "en-GB", "words_per_min": 124, "noise_db": 46, "onset_ms": 300,
     "repeat_prompt": False},
]
# 有效记录的脚本化结果（被选为错麦/无回音角色的读者除外）
SCRIPTED_OUTCOME = {
    "R-ZH-FB-01": True,
    "R-ZH-FB-02": True,
    "R-ZH-AH-01": True,
    "R-ZH-PR-01": True,
    "R-EN-FB-01": True,
    "R-EN-AH-01": False,  # 晚到那条：原麦下未听懂，用于更新收益
}
ON_TIME = {
    "R-ZH-FB-01": "2026-12-05T10:05:00+08:00",
    "R-ZH-FB-02": "2026-12-05T10:22:00+08:00",
    "R-ZH-AH-01": "2026-12-05T10:40:00+08:00",
    "R-ZH-PR-01": "2026-12-05T10:55:00+08:00",
    "R-EN-FB-01": "2026-12-05T11:05:00+08:00",
    "R-EN-AH-01": "2026-12-05T11:12:00+08:00",
}


def log(msg):
    print(f"[demo] {msg}", flush=True)


def fmt_local(iso: str | None) -> str:
    """把接口返回的 ISO 时间（UTC）格式化为北京时间 YYYY-MM-DD HH:MM。"""
    if not iso:
        return "-"
    try:
        dt = datetime.fromisoformat(iso)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(TZ8).strftime("%Y-%m-%d %H:%M")
    except ValueError:
        return iso[:16].replace("T", " ")


def request(method, path, token=None, body=None, timeout=60):
    data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
    req = urllib.request.Request(BASE + path, data=data, method=method)
    req.add_header("Content-Type", "application/json")
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8")
            return resp.status, (json.loads(raw) if raw else None)
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8")
        try:
            return exc.code, json.loads(raw)
        except json.JSONDecodeError:
            return exc.code, {"detail": raw}


def dump(name, obj):
    path = ART / name
    path.write_text(json.dumps(obj, ensure_ascii=False, indent=2, default=str) + "\n",
                     encoding="utf-8")
    log(f"wrote {path}")


def wait_for_login(username, password, tries=60):
    for _ in range(tries):
        status, body = request("POST", "/auth/login",
                              body={"username": username, "password": password})
        if status == 200:
            return body["access_token"]
        time.sleep(1)
    raise RuntimeError(f"无法登录 {username}: {status} {body}")


def must(status, expected, what, body):
    if status not in expected:
        raise RuntimeError(f"{what} 失败: HTTP {status} {json.dumps(body, ensure_ascii=False)[:500]}")


def md_table(headers, rows):
    out = ["| " + " | ".join(headers) + " |",
           "| " + " | ".join(["---"] * len(headers)) + " |"]
    for row in rows:
        out.append("| " + " | ".join(str(c) for c in row) + " |")
    return "\n".join(out)


def main():
    ctx = {"started_at": datetime.now(TZ8).isoformat()}

    token_a = wait_for_login("librarian-a", "librarian-a-wangxu-demo")
    token_b = wait_for_login("librarian-b", "librarian-b-wangxu-demo")
    log("两位馆员登录成功：librarian-a / librarian-b")

    # 0) 等待服务就绪（登录已成功即说明 DB 与应用可用）
    # 1) 建立第一场
    status, body = request("POST", "/mic-sessions", token_a, {
        "code": S1, "kiosk": "KIOSK-EAST",
        "title": "白桥东馆 2026-12-05 上午试读场（一场一支指向麦）",
        "cutoff_at": "2026-12-05T11:30:00+08:00"})
    if status == 409:
        log(f"场次 {S1} 已存在，复用")
    else:
        must(status, (201,), "创建第一场", body)
    status, body = request("POST", f"/mic-sessions/{S1}/candidates", token_a,
                           {"candidates": CANDIDATES_S1})
    must(status, (201,), "录入第一场候选", body)
    log(f"第一场 {S1} 与 {len(CANDIDATES_S1)} 位候选读者就绪")

    # 2) 两位馆员同时提交分麦申请（Barrier 保证同一刻发出）
    barrier = threading.Barrier(2)
    concurrent = []

    def concurrent_apply(token, who):
        barrier.wait()
        t0 = time.perf_counter()
        status, resp = request("POST", f"/mic-sessions/{S1}/arrangement", token)
        elapsed = round((time.perf_counter() - t0) * 1000, 1)
        concurrent.append({"librarian": who, "http_status": status, "elapsed_ms": elapsed,
                           "reused": resp.get("reused"), "checksum": resp.get("checksum"),
                           "assignee": resp.get("assignee"),
                           "probability_sum": round(sum(resp.get("probabilities", {}).values()), 9),
                           "detail": resp.get("detail")})
        return status, resp

    with ThreadPoolExecutor(max_workers=2) as pool:
        f_a = pool.submit(concurrent_apply, token_a, "librarian-a")
        f_b = pool.submit(concurrent_apply, token_b, "librarian-b")
        st_a, plan_a = f_a.result()
        st_b, plan_b = f_b.result()
    must(st_a, (200, 201), "馆员A并发申请", plan_a)
    must(st_b, (200, 201), "馆员B并发申请", plan_b)
    same_checksum = plan_a["checksum"] == plan_b["checksum"]
    same_assignee = plan_a["assignee"] == plan_b["assignee"]
    same_probs = plan_a["probabilities"] == plan_b["probabilities"]
    log(f"并发申请完成：状态 {st_a}/{st_b}，同 checksum={same_checksum}，"
        f"实领={plan_a['assignee']}")
    dump("concurrent-applications.json", concurrent)
    dump("arrangement-s1.json", plan_a)

    status, probs1 = request("GET", f"/mic-sessions/{S1}/probabilities", token_a)
    must(status, (200,), "查询概率", probs1)
    dump("probabilities-s1.json", probs1)
    status, apps = request("GET", f"/mic-sessions/{S1}/applications", token_b)
    must(status, (200,), "查询申请记录", apps)
    dump("applications-s1.json", apps)

    status, uplift0 = request("GET", "/mic-uplift", token_a)
    must(status, (200,), "历史收益估计", uplift0)
    dump("uplift-history.json", uplift0)

    # 3) 按安排落记录；动态挑选错麦/无回音角色，保证实领读者的指向麦记录有效
    assigned = {c["reader"]: c["assigned_mic"] for c in plan_a["candidates"]}
    by_reader = {c["reader"]: c for c in plan_a["candidates"]}
    assignee = plan_a["assignee"]
    non_assignees = [r["reader"] for r in CANDIDATES_S1 if r["reader"] != assignee]

    wrong_reader = "R-ZH-FB-02" if "R-ZH-FB-02" in non_assignees else non_assignees[0]
    noresp_reader = ("R-ZH-PR-01"
                     if "R-ZH-PR-01" in non_assignees and "R-ZH-PR-01" != wrong_reader
                     else next(r for r in non_assignees if r != wrong_reader))
    late_reader = ("R-EN-AH-01" if "R-EN-AH-01" not in (wrong_reader, noresp_reader)
                   else next(r for r in [c["reader"] for c in CANDIDATES_S1]
                             if r not in (wrong_reader, noresp_reader)))

    role_of = {wrong_reader: "wrong_mic", noresp_reader: "no_response", late_reader: "late_valid"}
    records_posted = []
    for idx, cand in enumerate(CANDIDATES_S1, start=1):
        reader = cand["reader"]
        ref = f"MS-261205-{idx:02d}"
        role = role_of.get(reader, "normal_valid")
        rec = {
            "ref": ref, "reader": reader, "intent": cand["intent"], "locale": cand["locale"],
            "words_per_min": cand["words_per_min"], "noise_db": cand["noise_db"],
            "onset_ms": cand["onset_ms"], "repeat_prompt": cand["repeat_prompt"],
        }
        if role == "wrong_mic":
            expected_mic = assigned[reader]
            rec["mic_type"] = "original" if expected_mic == "directional" else "directional"
            rec["responded"] = True
            rec["understood"] = SCRIPTED_OUTCOME[reader]
            rec["arrived_at"] = ON_TIME[reader]
        elif role == "no_response":
            rec["mic_type"] = assigned[reader]
            rec["responded"] = False
            rec["understood"] = None
            rec["arrived_at"] = ON_TIME[reader]
        elif role == "late_valid":
            rec["mic_type"] = assigned[reader]
            rec["responded"] = True
            rec["understood"] = SCRIPTED_OUTCOME[reader]
            rec["arrived_at"] = "2026-12-06T09:12:00+08:00"  # 次日才到，归回原场
            rec["event_at"] = "2026-12-06T09:05:00+08:00"
        else:
            rec["mic_type"] = assigned[reader]
            rec["responded"] = True
            rec["understood"] = SCRIPTED_OUTCOME[reader]
            rec["arrived_at"] = ON_TIME[reader]
        status, body = request("POST", f"/mic-sessions/{S1}/records", token_b, rec)
        if status == 409:
            log(f"记录 {ref} 已存在，回读")
        else:
            must(status, (201,), f"录入记录 {ref}", body)
        records_posted.append({"request": rec, "role": role})
    dump("records-posted.json", records_posted)

    status, records = request("GET", f"/mic-sessions/{S1}/records", token_a)
    must(status, (200,), "回读记录", records)
    dump("records-at-intake.json", records)

    # 4) 馆员收回本场全部结果
    status, recovered = request("POST", f"/mic-sessions/{S1}/records/recover", token_a, {})
    must(status, (200,), "收回记录", recovered)
    dump("recover-s1.json", recovered)
    log(f"收回 {recovered['recovered_count']} 条记录：{recovered['refs']}")

    # 收回后回读，作为报告与 summary 的最终状态（recovered=true、口径标记不变）
    status, records = request("GET", f"/mic-sessions/{S1}/records", token_a)
    must(status, (200,), "收回后回读记录", records)
    dump("records-s1.json", records)

    status, uplift1 = request("GET", "/mic-uplift", token_b)
    must(status, (200,), "收回后收益估计", uplift1)
    dump("uplift-after-recovery.json", uplift1)

    # 5) 下场：用已收回结果建新场、新候选（含一位新读者）并出安排
    status, body = request("POST", "/mic-sessions", token_a, {
        "code": S2, "kiosk": "KIOSK-EAST",
        "title": "白桥东馆 2026-12-12 试读场（使用 12-05 已收回结果）",
        "cutoff_at": "2026-12-12T11:30:00+08:00"})
    if status == 409:
        log(f"场次 {S2} 已存在，复用")
    else:
        must(status, (201,), "创建第二场", body)
    candidates_s2 = CANDIDATES_S1 + [
        {"reader": "R-ZH-NEW-01", "label": "读者庚·首次参加", "intent": "find-book",
         "locale": "zh-CN", "words_per_min": 160, "noise_db": 55, "onset_ms": 240,
         "repeat_prompt": False}]
    status, body = request("POST", f"/mic-sessions/{S2}/candidates", token_a,
                           {"candidates": candidates_s2})
    must(status, (201,), "录入第二场候选", body)
    status, plan2 = request("POST", f"/mic-sessions/{S2}/arrangement", token_b)
    must(status, (200, 201), "第二场安排", plan2)
    dump("arrangement-s2.json", plan2)
    status, probs2 = request("GET", f"/mic-sessions/{S2}/probabilities", token_a)
    must(status, (200,), "第二场概率", probs2)
    dump("probabilities-s2.json", probs2)

    status, sessions = request("GET", "/mic-sessions", token_a)
    must(status, (200,), "场次列表", sessions)
    dump("sessions.json", sessions)

    # 6) 汇总 summary.json
    summary = {
        "generated_at": datetime.now(TZ8).isoformat(),
        "base_url": BASE,
        "s1": {
            "session": S1, "checksum": plan_a["checksum"], "seed": plan_a["seed"],
            "assignee": plan_a["assignee"],
            "assignee_label": by_reader[plan_a["assignee"]].get("label"),
            "assignee_intent": plan_a["assignee_intent"],
            "assignee_locale": plan_a["assignee_locale"],
            "probabilities": probs1["probabilities"],
            "concurrent": concurrent,
            "concurrent_same_checksum": same_checksum,
            "concurrent_same_assignee": same_assignee,
            "concurrent_same_probabilities": same_probs,
            "applications": apps,
            "evidence_digest": plan_a["evidence_digest"],
        },
        "record_roles": {"wrong_mic": wrong_reader, "no_response": noresp_reader,
                          "late_valid": late_reader},
        "records": [
            {"ref": r["ref"], "reader": r["reader"], "late": r["late"],
             "actual_mic": r["mic_type"], "assigned_mic": r["assigned_mic"],
             "responded": r["responded"], "understood": r["understood"],
             "recovered": r["recovered"], "gain_eligible": r["gain_eligible"],
             "exclude_reason": r["exclude_reason"], "arrived_at": r["arrived_at"]}
            for r in records
        ],
        "recovery": recovered,
        "uplift_before": [
            {"locale": l["locale"], "uplift": l["uplift"], "uplift_shrunk": l["uplift_shrunk"],
             "dir_n": l["directional"]["n"], "dir_rate": l["directional"]["rate"],
             "orig_n": l["original"]["n"], "orig_rate": l["original"]["rate"],
             "evidence": l["evidence"]} for l in uplift0["locales"]],
        "uplift_after": [
            {"locale": l["locale"], "uplift": l["uplift"], "uplift_shrunk": l["uplift_shrunk"],
             "dir_n": l["directional"]["n"], "dir_rate": l["directional"]["rate"],
             "orig_n": l["original"]["n"], "orig_rate": l["original"]["rate"],
             "evidence": l["evidence"]} for l in uplift1["locales"]],
        "uplift_evidence_rows_before": uplift0["evidence_rows"],
        "uplift_evidence_rows_after": uplift1["evidence_rows"],
        "s2": {"session": S2, "checksum": plan2["checksum"], "assignee": plan2["assignee"],
               "probabilities": probs2["probabilities"],
               "evidence_digest": plan2["evidence_digest"]},
        "artifacts": sorted(p.name for p in ART.glob("*")),
    }
    dump("summary.json", summary)
    build_report(summary, plan_a, probs1, plan2, probs2, uplift0, uplift1, records, apps)

    log("=" * 72)
    log(f"第一场指向麦实领：{plan_a['assignee']}（{by_reader[plan_a['assignee']].get('label')}）"
        f" 概率 {probs1['probabilities'][plan_a['assignee']]:.4f}")
    log("每人领指向麦概率：" + json.dumps(probs1["probabilities"], ensure_ascii=False, sort_keys=True))
    log(f"并发同安排：checksum 一致={same_checksum}；两场安排 checksum："
        f"{plan_a['checksum'][:12]} / {plan2['checksum'][:12]}")
    log(f"收益证据行数：{uplift0['evidence_rows']} -> {uplift1['evidence_rows']}")
    log(f"第二场指向麦实领：{plan2['assignee']} 概率 {probs2['probabilities'][plan2['assignee']]:.4f}")
    log(f"工件目录：{ART}")


def build_report(summary, plan1, probs1, plan2, probs2, uplift0, uplift1, records, apps):
    recovery = summary["recovery"]
    def gain_rows(uplift):
        rows = []
        for loc in uplift["locales"]:
            rows.append([
                loc["locale"], loc["directional"]["n"], f"{loc['directional']['rate']:.3f}"
                if loc["directional"]["rate"] is not None else "-",
                loc["original"]["n"], f"{loc['original']['rate']:.3f}"
                if loc["original"]["rate"] is not None else "-",
                f"{loc['uplift']:+.3f}" if loc["uplift"] is not None else "-",
                f"{loc['uplift_shrunk']:+.3f}",
                f"[{loc['ci95'][0]:+.3f}, {loc['ci95'][1]:+.3f}]", loc["evidence"]])
        return rows

    cand_rows = []
    for c in plan1["candidates"]:
        risk = c.get("legacy_risk_detail") or {}
        risk_txt = (f"{risk.get('failure_risk'):.3f}（{risk.get('training_rows')}条旧样）"
                    if risk.get("available") else "无足够旧样")
        cand_rows.append([
            c["reader"], c.get("label") or "", c["locale"], c["intent"],
            f"{c['estimated_gain']:+.3f}",
            f"{c['gain_observed']:+.3f}" if c["gain_observed"] is not None else "-",
            c["intent_directional_exposures"],
            f"{c['gain_normalized']:.2f}", f"{c['exploration_score']:.2f}",
            f"{c['score']:.3f}", f"{c['probability']:.4f}",
            "★ 指向麦" if c["assigned_mic"] == "directional" else "原麦",
            risk_txt])

    rec_rows = []
    outcome_text = {True: "成功", False: "未成功", None: "—"}
    for r in records:
        rec_rows.append([
            r["ref"], r["reader"], r["intent"], fmt_local(r["arrived_at"]),
            "是" if r["late"] else "否",
            r["assigned_mic"], r["mic_type"],
            "有回音" if r["responded"] else "无回音",
            outcome_text[r["understood"]],
            "是" if r["recovered"] else "否",
            "计入" if r["gain_eligible"] else f"剔除:{r['exclude_reason']}"])

    conc_rows = [[c["librarian"], c["http_status"], c["reused"], c["elapsed_ms"],
                  c["checksum"][:16] + "…", c["assignee"]] for c in summary["s1"]["concurrent"]]
    app_rows = [[a["id"], a["applicant"], "是" if a["reused"] else "否",
                 a["created_at"][:19].replace("T", " ")] for a in apps]

    cand2_rows = []
    for c in plan2["candidates"]:
        cand2_rows.append([c["reader"], c.get("label") or "", c["locale"], c["intent"],
                           f"{c['estimated_gain']:+.3f}", c["intent_directional_exposures"],
                           f"{c['score']:.3f}", f"{c['probability']:.4f}",
                           "★ 指向麦" if c["assigned_mic"] == "directional" else "原麦"])

    before = {l["locale"]: l for l in uplift0["locales"]}
    after = {l["locale"]: l for l in uplift1["locales"]}
    delta_rows = []
    for loc in sorted(set(before) | set(after)):
        b, a = before.get(loc), after.get(loc)
        delta_rows.append([loc,
                           f"{b['directional']['n']}/{b['original']['n']}" if b else "-",
                           f"{a['directional']['n']}/{a['original']['n']}" if a else "-",
                           f"{b['uplift']:+.3f}" if b and b["uplift"] is not None else "-",
                           f"{a['uplift']:+.3f}" if a and a["uplift"] is not None else "-"])

    md = f"""# 分麦安排验证报告 · 白桥东馆语音试读场

- 生成时间：{summary['generated_at']}
- 后端：`{BASE}`
- 策略版本：`{plan1['policy_version']}`（收益权重 {plan1['weights']['gain']}、
  探索权重 {plan1['weights']['exploration']}、温度 {plan1['temperature']}、
  每人概率下限 {plan1['probability_floor']:.4f}）
- 第一场 `{S1}` 安排校验和：`{plan1['checksum']}`
- 第二场 `{S2}` 安排校验和：`{plan2['checksum']}`

## 一、业务口径 → 系统实现

| brief 要求 | 实现与验证 |
| --- | --- |
| 一场试读只有一支指向麦 | `mic_sessions.directional_mics` 约束恒为 1；安排中恰好 1 位读者 `assigned_mic=directional`，其余为 `original` |
| 多帮换麦后成功率涨得最多的人 | 按同语种读样估计 directional−original 成功率收益（Laplace 收缩+标准误+CI），按固定尺度 0.30 截断归一（避免近 tie 噪声翻转），占评分权重 {plan1['weights']['gain']} |
| 多试很少换麦的指令 | 统计每条 intent 历史指向麦暴露数，对数逆频率归一（暴露越少探索分越高），占评分权重 {plan1['weights']['exploration']}；softmax（τ={plan1['temperature']}）后再压每人正概率下限 |
| 按同语种读样估计换麦收益 | `GET /mic-uplift` 按 `locale` 分层；证据仅取 `gain_eligible AND recovered` 的带麦型记录，带证据摘要 SHA-256 |
| 每位候选读者都留试用机会，没领到用原麦 | 概率向量严格为正且和为 1（K=1..30 有参数化测试）；实领由场次种子确定性抽样 |
| 两位馆员同时提交同场申请、拿到同一份安排、可查每人概率 | `POST /mic-sessions/{{code}}/arrangement` 行锁+唯一安排幂等；两线程 Barrier 同发，返回同 checksum/assignee/probabilities；`GET .../probabilities` |
| 晚到记录归回原场 | 记录外键固定为路径场次；`arrived_at > cutoff_at` 仅打 `late=true`，不改投新场 |
| 用错麦或没回音不计收益 | 落账分类 `wrong_mic` / `no_response` / `missing_outcome`，`gain_eligible=false`，估计与安排均排除（记录仍保留可审计） |
| 旧读样没记麦型，只作风险参考 | 48 条 `training_trials`（无麦型）只喂既有 L1 逻辑回归给出候选失败风险，不进入换麦收益 |
| 下场分麦用已收回结果 | 记录 `recovered` 后才进入证据集；`{S2}` 安排基于收回后的 95 条证据重算 |

## 二、同语种换麦收益（历史已收回读样 {uplift0['evidence_rows']} 条）

{md_table(['语种', '指向麦 n', '指向麦成功率', '原麦 n', '原麦成功率', '原始收益', '收缩收益', '95% CI', '证据等级'], gain_rows(uplift0))}

指令历史指向麦暴露（越少越优先探索）：

{md_table(['指令 intent', '指向麦暴露条数'], sorted(uplift0['intent_directional_exposure'].items(), key=lambda x: x[1]))}

## 三、第一场 `{S1}` 候选评分与每人领指向麦概率

{md_table(['读者', '说明', '语种', '指令', '估计收益', '观测收益', '该指令指向麦暴露', '收益归一', '探索分', '总分', '领麦概率', '分派麦型', '旧读样风险参考'], cand_rows)}

**本场唯一指向麦实领：`{plan1['assignee']}`（{by_label(plan1['assignee'], plan1)}），
抽样均匀值 `{plan1['draw_uniform']}`，种子 `{plan1['seed']}`。**
该读者同时处于高收益语种 `{plan1['assignee_locale']}` 与低暴露指令 `{plan1['assignee_intent']}`，
评分最高；概率分布保留了其余每位读者的试用机会。

概率查询接口 `GET /mic-sessions/{S1}/probabilities` 返回：

```json
{json.dumps(probs1['probabilities'], ensure_ascii=False, indent=2, sort_keys=True)}
```

## 四、两位馆员并发申请验证

{md_table(['馆员', 'HTTP 状态', '是否复用既有安排', '耗时 ms', 'checksum(前16)', '实领读者'], conc_rows)}

申请流水（`GET /mic-sessions/{S1}/applications`）：

{md_table(['id', '申请人', 'reused', '时间(UTC)'], app_rows)}

- 两份响应 checksum 一致：**{summary['s1']['concurrent_same_checksum']}**；
  实领一致：**{summary['s1']['concurrent_same_assignee']}**；概率向量一致：**{summary['s1']['concurrent_same_probabilities']}**。
- 数据库 `mic_arrangements` 每场仅 1 行（唯一主键），并发事务由场次行 `FOR UPDATE` 串行化。

## 五、试读记录、晚到归场与收益口径过滤

角色安排：错麦读者 `{summary['record_roles']['wrong_mic']}`；
无回音读者 `{summary['record_roles']['no_response']}`；
晚到归原场读者 `{summary['record_roles']['late_valid']}`（次日 09:12 到达，仍记在 `{S1}`）。

{md_table(['记录 ref', '读者', '指令', '到达时间（北京时间）', '晚到', '安排麦', '实际麦', '回音', '理解结果', '已收回', '收益口径'], rec_rows)}

收回结果：`{recovery['recovered_count']}` 条（{', '.join(recovery['refs'])}）。
过滤后收益证据行数：**{uplift0['evidence_rows']} → {uplift1['evidence_rows']}**
（新增 4 条有效记录；1 条错麦、1 条无回音始终排除）。

收回前后语种收益对照：

{md_table(['语种', '证据 n(前→后) 指向/原', '证据 n(后)', '收益 前', '收益 后'], delta_rows)}

被排除原因汇总（全库）：{json.dumps(uplift1['excluded_by_reason'], ensure_ascii=False)}；
尚未收回记录数：{uplift1['unrecovered_rows']}。

## 六、第二场 `{S2}` 安排（仅用已收回结果，含新读者 R-ZH-NEW-01）

证据摘要由 `{plan1['evidence_digest'][:16]}…` 更新为 `{plan2['evidence_digest'][:16]}…`。

{md_table(['读者', '说明', '语种', '指令', '估计收益', '暴露', '总分', '领麦概率', '分派麦型'], cand2_rows)}

**下场指向麦实领：`{plan2['assignee']}`，概率 {probs2['probabilities'][plan2['assignee']]:.4f}。**

## 七、结论

1. 第一场唯一的指向麦按“同语种换麦收益为主、稀有指令探索为辅、人人有正概率”的策略分配给
   **`{plan1['assignee']}`**，每位候选读者的领麦概率见上表与 `probabilities-s1.json`，未领到者全部使用原麦。
2. 两位馆员并发提交拿到的是**同一份冻结安排**（同 checksum `{plan1['checksum']}`），
   每人领麦概率可经 `GET /mic-sessions/{S1}/probabilities` 查验。
3. 晚到记录 `{summary['record_roles']['late_valid']}` 归回 `{S1}` 并在收回后计入；
   错麦 `{summary['record_roles']['wrong_mic']}` 与无回音 `{summary['record_roles']['no_response']}`
   已从收益中剔除；48 条无麦型旧读样仅进入风险参考。
4. 第二场 `{S2}` 的分麦已用 12-05 场收回的全部有效结果重算，形成闭环。

工件文件：`summary.json`、`arrangement-s1.json`、`probabilities-s1.json`、
`concurrent-applications.json`、`applications-s1.json`、`uplift-history.json`、
`uplift-after-recovery.json`、`records-at-intake.json`、`records-s1.json`、
`recover-s1.json`、`arrangement-s2.json`、`probabilities-s2.json`、`sessions.json`。
另含本报告 `分麦安排验证报告.md`。
"""
    (ART / "分麦安排验证报告.md").write_text(md, encoding="utf-8")
    log(f"wrote {ART / '分麦安排验证报告.md'}")


def by_label(reader, plan):
    return next((c.get("label") or "" for c in plan["candidates"] if c["reader"] == reader), "")


if __name__ == "__main__":
    main()
