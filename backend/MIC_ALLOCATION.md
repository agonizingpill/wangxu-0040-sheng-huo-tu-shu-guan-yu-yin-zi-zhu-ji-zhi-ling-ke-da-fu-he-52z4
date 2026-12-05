# 分麦（指向麦分配）子系统

“一场试读只有一支指向麦”的决策闭环，实现为既有语音复核服务上的一组表与 API
（迁移 `migrations/040_mic_allocation.sql`，路由 `domain/mic_routes.py`，
纯策略引擎 `domain/mic_policy.py`）。

## 口径（与任务要求逐条对应）

1. **一场一支指向麦**：`mic_sessions.directional_mics` 由 CHECK 约束恒为 1；
   每份安排恰好一位读者 `assigned_mic=directional`，其余为 `original`。
2. **同语种估计换麦收益**：仅使用带麦型的 `mic_reading_samples`，按 `locale`
   分两臂计算成功率差、Laplace 收缩收益、标准误与 95% CI、证据等级；
   `GET /mic-uplift` 返回全部语种与指令暴露数及证据 SHA-256 摘要。
3. **优先帮收益涨得最多的人**：收益分 = 收缩收益 / `0.30` 截断到 [0,1]
   （固定尺度，避免近 tie 被候选间 min-max 做成 0/1 翻转），评分权重 0.75。
4. **多试很少换麦的指令**：按 intent 的历史指向麦有效暴露数做对数逆频率归一，
   探索分权重 0.25。
5. **每位候选都有试用机会**：softmax（τ=0.10）权重之外，给每个概率压正下限
   `min(0.02, 0.10/K)`，再以百万分之一最大余数配平，概率严格为正且和为 1。
6. **确定性实领**：由 `sha256(policy_version|session_code)` 派生 63 位种子，
   对概率向量做确定性类别抽样，安排内记录 `seed/draw_uniform/assignee`；
   同场重复申请与并发申请拿到同一份冻结安排（同 checksum）。
7. **两位馆员并发同申请**：`POST /mic-sessions/{code}/arrangement` 在场次行上
   `SELECT ... FOR UPDATE` 串行化，唯一表 `mic_arrangements` 每场一行；
   首位创建返回 201（`reused=false`），并发/重复返回 200（`reused=true`），
   每次申请在 `mic_applications` 留痕。`GET .../probabilities` 查每人概率。
8. **晚到归回原场**：记录的 `session` 永远是路径上的原场 code；
   `arrived_at > cutoff_at` 仅置 `late=true`，不改变归属。
9. **错麦/无回音不计收益**：落账时用冻结安排推导 `assigned_mic`，
   分类为 `eligible` / `wrong_mic` / `no_response` / `missing_outcome`，
   非有效记录 `gain_eligible=false` 且被所有收益/安排查询排除（记录保留可审计）。
10. **旧读样只作风险参考**：`training_trials`（无麦型，48 条种子）不进入收益；
    安排构建时复用 `domain.sparse_failure` 的 L1 逻辑回归，为带完整特征的候选
    附 `legacy_risk_detail`（失败概率、保留系数、样本数、源摘要）。
11. **下场用已收回结果**：记录需 `recovered=true`（`POST /mic-records/{ref}/recover`
    或 `POST /mic-sessions/{code}/records/recover`）才进入 `decision_evidence`；
    新一场安排的 `evidence_digest` 随之变化，形成闭环。

## HTTP 接口（除登录外均需 Bearer；读接口任意角色，写接口 operator/admin）

| 方法与路径 | 作用 |
| --- | --- |
| `POST /mic-sessions` | 建分麦场次（code/kiosk/title/cutoff_at） |
| `GET /mic-sessions` / `GET /mic-sessions/{code}` | 场次列表/详情（含候选数、记录数、安排校验和） |
| `POST /mic-sessions/{code}/candidates` | 批量录入候选读者（reader/intent/locale/声学特征），同 reader 幂等更新 |
| `GET /mic-sessions/{code}/candidates` | 候选列表 |
| `POST /mic-sessions/{code}/records` | 登记试读记录（服务端按安排判定应使用麦型与收益口径） |
| `GET /mic-sessions/{code}/records?eligible_only=` | 记录列表（含 `late`、分类） |
| `POST /mic-sessions/{code}/records/recover` | 批量收回本场结果（body 可带 `refs`） |
| `POST /mic-records/{ref}/recover` | 收回单条 |
| `GET /mic-uplift?locale=` | 同语种换麦收益、指令暴露、排除原因、未收回数、证据摘要 |
| `POST /mic-sessions/{code}/arrangement` | 提交分麦申请（幂等；201 新建 / 200 复用） |
| `GET /mic-sessions/{code}/arrangement` | 取冻结安排（评分、概率、实领、风险参考、checksum） |
| `GET /mic-sessions/{code}/probabilities` | 每人领指向麦概率的精简查询 |
| `GET /mic-sessions/{code}/applications` | 两位馆员的申请流水 |

完整契约见运行中的 `/openapi.json`。

## 测试

```sh
cd backend
# 纯策略规则（无需数据库）
python -m pytest tests/test_mic_policy.py -q
# 集成 + HTTP（需要 PostgreSQL；DATABASE_URL 等见 tests/conftest.py）
DATABASE_URL=postgresql://user:pass@localhost:5432/wangxu_test \
REDIS_URL=redis://localhost:6379/0 PROJECT_ID=wangxu-0040 \
JWT_SECRET=0123456789abcdef0123456789abcdef \
python -m pytest tests/ -q
```

`tests/test_mic_integration.py` 含 4 线程 Barrier 并发申请同安排、晚到/错麦/无回音
过滤与收回闭环；`tests/test_mic_http.py` 用 FastAPI TestClient 验证鉴权与权限
（缺 `httpx` 时自动跳过）。当前本机验证结果：**43 passed**（全新数据库连续三轮）。

## 演示场景与工件

```sh
# 1) 启动依赖（按 README 的 docker compose，或自备 Postgres/Redis 并设置环境变量）
# 2) 基础演示用户 + 48 条无麦型旧读样（应用 SEED_DEMO=true 启动时也会执行）
python -m scripts.seed_demo
# 3) 分麦场景：5 个账号（含 librarian-a/b）、两个历史场、91 条带麦型读样
python -m scripts.seed_mic_demo
# 4) 启动 API 后跑端到端驱动（标准库，HTTP），工件写入 ../artifacts/mic/
python scripts/run_mic_demo.py
```

本次验证产出（`artifacts/mic/`，该目录在 `.gitignore` 中）：
`分麦安排验证报告.md`（中文完整报告与表格）、`summary.json`、
`arrangement-s1.json` / `arrangement-s2.json`、`probabilities-s1.json` /
`probabilities-s2.json`、`concurrent-applications.json`、`applications-s1.json`、
`uplift-history.json` / `uplift-after-recovery.json`、`records-s1.json`、
`recover-s1.json` 等。

复现要点（2026-12-05 场景）：第一场 `MIC-SES-261205` 两位馆员并发申请得到同一
checksum `9fd8e83a…`，唯一指向麦实领 `R-ZH-PR-01`（zh-CN `print-receipt`，
概率 0.4178；该指令历史仅 1 次指向麦暴露，该读者旧风险模型失败概率 0.995）；
6 条记录中 1 条晚到（归原场）、1 条错麦、1 条无回音被剔除，收回后证据 91→95；
第二场 `MIC-SES-261212` 基于 95 条已收回证据生成 checksum `734c0c88…`。
清空库重跑种子与驱动，两份 checksum 完全一致。
