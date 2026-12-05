"""分麦收益估计与分配策略（纯函数，不依赖数据库或 Web 框架）。

口径（与任务 brief 一一对应）：
- 一场试读只有一支指向麦：候选读者中恰好抽出一人使用 directional，其余用 original。
- 换麦收益按同语种（locale）读样估计：directional 与 original 两臂成功率之差。
- 优先帮助“换麦后成功率涨得最多”的读者（收益分），同时给“很少换麦的指令”
  探索加权（该 intent 历史 directional 暴露越少，探索分越高）。
- 每位候选读者都保留严格为正的领麦概率：softmax 权重之外再压一层概率下限。
- 安排由场次 code + 策略版本派生的种子做确定性抽取，因此两位馆员并发提交、
  重复查询拿到的是同一份安排、同一组概率。
- 用错麦（实际麦型与安排不符）或没有回音的记录不进入收益；旧读样没有麦型，
  不进入本模块，只由 sparse_failure 的 L1 风险模型作风险参考。
"""
from __future__ import annotations

import hashlib
import json
import math
import random
from dataclasses import dataclass
from typing import Any, Iterable, Mapping

POLICY_VERSION = "mic-uplift-explore-v3"

# 收益分 / 探索分权重：首要目标是换麦收益，次要目标是稀有指令探索。
W_GAIN = 0.75
W_EXPLORE = 0.25
# softmax 温度：越小越偏向高分读者，但概率仍由下限保证人人有机会。
TEMPERATURE = 0.10
# 收益归一的固定尺度：30 个百分点的成功率提升视为满分；
# 不用候选间 min-max，避免两个语种估计接近时被抽样噪声做成 0/1 翻转。
GAIN_SCALE = 0.30
# 每人概率下限的两条约束：绝对上限 2%，且全体下限质量不超过 10%。
FLOOR_ABS = 0.02
FLOOR_TOTAL_SHARE = 0.10
# 每个语种两臂最少样本数，低于则标 thin（仍给收缩估计，但不夸大为可靠结论）。
MIN_ARM_FOR_BASIC = 5
MIN_ARM_FOR_STRONG = 10
# Laplace 平滑强度（每臂等效先验成功/失败各 alpha）。
PRIOR_ALPHA = 1.0

DIR = "directional"
ORIG = "original"


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def checksum_of(plan: Mapping[str, Any]) -> str:
    """安排内容的稳定摘要（不含生成时间等易变字段）。"""
    payload = json.dumps(plan, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return sha256_text(payload)


def session_seed(session_code: str, policy_version: str = POLICY_VERSION) -> int:
    """由场次标识派生 63 位正整数种子，保证同场安排可复现。"""
    digest = sha256_text(f"{policy_version}|{session_code}")
    return int(digest[:16], 16) & 0x7FFFFFFFFFFFFFFF


def classify_record(*, responded: bool, understood: bool | None,
                    assigned_mic: str | None, mic_type: str) -> tuple[bool, str]:
    """返回 (是否可计入收益, 排除原因)。晚到不在此过滤——晚到只归回原场并打 late 标记。"""
    if not responded:
        return False, "no_response"
    if understood is None:
        return False, "missing_outcome"
    if assigned_mic is not None and mic_type != assigned_mic:
        return False, "wrong_mic"
    return True, ""


@dataclass(frozen=True)
class ArmStat:
    mic_type: str
    n: int
    successes: int

    @property
    def rate(self) -> float | None:
        return self.successes / self.n if self.n else None

    @property
    def smoothed_rate(self) -> float:
        return (self.successes + PRIOR_ALPHA) / (self.n + 2 * PRIOR_ALPHA)


def _arm(rows: Iterable[Mapping[str, Any]], mic_type: str) -> ArmStat:
    subset = [r for r in rows if r.get("mic_type") == mic_type]
    return ArmStat(
        mic_type=mic_type,
        n=len(subset),
        successes=sum(1 for r in subset if r.get("understood") is True),
    )


def locale_contrasts(rows: Iterable[Mapping[str, Any]]) -> dict[str, dict[str, Any]]:
    """按同语种估计换麦收益：两臂成功率、原始差、Laplace 收缩差、标准误与证据等级。"""
    rows = list(rows)
    locales = sorted({r["locale"] for r in rows})
    report: dict[str, dict[str, Any]] = {}
    for locale in locales:
        group = [r for r in rows if r["locale"] == locale]
        directional = _arm(group, DIR)
        original = _arm(group, ORIG)
        raw_uplift = (
            directional.rate - original.rate
            if directional.rate is not None and original.rate is not None else None
        )
        shrunk_uplift = directional.smoothed_rate - original.smoothed_rate
        se = math.sqrt(
            max(directional.smoothed_rate * (1 - directional.smoothed_rate), 0.0) / max(directional.n, 1)
            + max(original.smoothed_rate * (1 - original.smoothed_rate), 0.0) / max(original.n, 1)
        )
        enough = directional.n >= MIN_ARM_FOR_BASIC and original.n >= MIN_ARM_FOR_BASIC
        strong = directional.n >= MIN_ARM_FOR_STRONG and original.n >= MIN_ARM_FOR_STRONG
        report[locale] = {
            "locale": locale,
            "directional": {"n": directional.n, "successes": directional.successes,
                            "rate": _round(directional.rate), "smoothed_rate": round(directional.smoothed_rate, 6)},
            "original": {"n": original.n, "successes": original.successes,
                          "rate": _round(original.rate), "smoothed_rate": round(original.smoothed_rate, 6)},
            "uplift": _round(raw_uplift),
            "uplift_shrunk": round(shrunk_uplift, 6),
            "se": round(se, 6),
            "ci95": [round(shrunk_uplift - 1.96 * se, 6), round(shrunk_uplift + 1.96 * se, 6)],
            "evidence": "strong" if strong else ("basic" if enough else "thin"),
        }
    return report


def pooled_uplift(rows: Iterable[Mapping[str, Any]]) -> float:
    """全语种合并的收缩收益，用作缺语种证据时的中性回退。"""
    rows = list(rows)
    directional = _arm(rows, DIR)
    original = _arm(rows, ORIG)
    return directional.smoothed_rate - original.smoothed_rate


def intent_directional_exposure(rows: Iterable[Mapping[str, Any]]) -> dict[str, int]:
    """每条指令历史上拿到指向麦的有效读样数——越少越值得探索。"""
    exposure: dict[str, int] = {}
    for row in rows:
        if row.get("mic_type") == DIR:
            intent = row["intent"]
            exposure[intent] = exposure.get(intent, 0) + 1
    return dict(sorted(exposure.items()))


def evidence_digest(rows: Iterable[Mapping[str, Any]]) -> str:
    """把进入估计的证据行固化为摘要，安排与证据版本绑定。"""
    key = [
        [r.get("ref"), r.get("locale"), r.get("intent"), r.get("mic_type"), bool(r.get("understood"))]
        for r in sorted(rows, key=lambda r: str(r.get("ref")))
    ]
    return sha256_text(json.dumps(key, ensure_ascii=False, separators=(",", ":")))


def minmax(values: list[float]) -> list[float]:
    if not values:
        return []
    lo, hi = min(values), max(values)
    if hi - lo < 1e-12:
        return [0.5 for _ in values]
    return [(v - lo) / (hi - lo) for v in values]


def _softmax(scores: list[float], temperature: float) -> list[float]:
    if not scores:
        return []
    scaled = [s / temperature for s in scores]
    peak = max(scaled)
    exps = [math.exp(s - peak) for s in scaled]
    total = sum(exps)
    return [e / total for e in exps]


def _probabilities_with_floor(weights: list[float], k: int) -> list[float]:
    """softmax 权重 + 每人严格正的概率下限，返回和为 1 的概率（微元整数配平）。"""
    floor = min(FLOOR_ABS, FLOOR_TOTAL_SHARE / k)
    rest_mass = 1.0 - k * floor
    raw = [floor + rest_mass * w for w in weights]
    # 以百万分之一为单位做最大余数配平，保证 round 后严格求和为 1。
    units = [int(math.floor(p * 1_000_000)) for p in raw]
    remainder = 1_000_000 - sum(units)
    fractions = sorted(
        range(k), key=lambda i: (raw[i] * 1_000_000 - units[i]), reverse=True
    )
    for idx in fractions[:remainder]:
        units[idx] += 1
    return [u / 1_000_000 for u in units]


def draw_assignee(probabilities: list[float], seed: int) -> tuple[int, float]:
    """用场次种子做确定性类别抽样，返回 (候选下标, 抽样均匀值)。"""
    rng = random.Random(seed)
    draw = rng.random()
    cumulative = 0.0
    for i, p in enumerate(probabilities):
        cumulative += p
        if draw <= cumulative or i == len(probabilities) - 1:
            return i, round(draw, 12)
    return len(probabilities) - 1, round(draw, 12)


def allocate(
    candidates: list[Mapping[str, Any]],
    contrasts: Mapping[str, Mapping[str, Any]],
    exposure: Mapping[str, int],
    *,
    session_code: str,
    evidence_rows: list[Mapping[str, Any]] | None = None,
    policy_version: str = POLICY_VERSION,
    w_gain: float = W_GAIN,
    w_explore: float = W_EXPLORE,
    temperature: float = TEMPERATURE,
    seed: int | None = None,
) -> dict[str, Any]:
    """生成一场的分麦安排：评分、概率向量、确定性实领读者与校验摘要。"""
    k = len(candidates)
    if k == 0:
        raise ValueError("at least one candidate reader is required")
    seed = session_seed(session_code, policy_version) if seed is None else seed
    fallback_gain = pooled_uplift(evidence_rows or [])

    gains: list[float] = []
    raw_gains: list[float | None] = []
    exposure_counts: list[int] = []
    explore_raw: list[float] = []
    max_exposure = max(exposure.values(), default=0)

    for cand in candidates:
        locale_stat = contrasts.get(cand["locale"])
        if locale_stat is not None:
            gain = float(locale_stat["uplift_shrunk"])
            raw_gain = locale_stat.get("uplift")
        else:
            gain = fallback_gain
            raw_gain = None
        n_dir_intent = int(exposure.get(cand["intent"], 0))
        gains.append(gain)
        raw_gains.append(raw_gain)
        exposure_counts.append(n_dir_intent)
        # 稀有指令探索量：暴露越少，值越大；所有指令都没换过麦时达到最大。
        explore_raw.append(math.log1p(max_exposure) - math.log1p(n_dir_intent))

    gain_norm = [max(0.0, min(1.0, g / GAIN_SCALE)) for g in gains]
    explore_norm = minmax(explore_raw)
    scores = [
        round(w_gain * g + w_explore * e, 9)
        for g, e in zip(gain_norm, explore_norm, strict=True)
    ]
    weights = _softmax(scores, temperature)
    probabilities = _probabilities_with_floor(weights, k)
    assignee_index, draw_uniform = draw_assignee(probabilities, seed)

    entries: list[dict[str, Any]] = []
    probability_map: dict[str, float] = {}
    for i, cand in enumerate(candidates):
        reader = cand["reader"]
        p = probabilities[i]
        probability_map[reader] = p
        entry = {
            "reader": reader,
            "label": cand.get("label"),
            "intent": cand["intent"],
            "locale": cand["locale"],
            "estimated_gain": round(gains[i], 6),
            "gain_observed": raw_gains[i],
            "gain_normalized": round(gain_norm[i], 6),
            "intent_directional_exposures": exposure_counts[i],
            "exploration_score": round(explore_norm[i], 6),
            "score": scores[i],
            "probability": p,
            "assigned_mic": DIR if i == assignee_index else ORIG,
        }
        if cand.get("legacy_risk") is not None:
            entry["legacy_risk_reference"] = cand["legacy_risk"]
            entry["legacy_risk_note"] = "旧读样未记麦型，仅作风险参考，未计入换麦收益"
        entries.append(entry)

    assignee = candidates[assignee_index]["reader"]
    plan = {
        "policy_version": policy_version,
        "session": session_code,
        "seed": seed,
        "draw_uniform": draw_uniform,
        "directional_mic_count": 1,
        "assignment_rule": "softmax(uplift + rare-intent exploration) with per-reader positive floor; seeded draw",
        "weights": {"gain": w_gain, "exploration": w_explore},
        "temperature": temperature,
        "probability_floor": min(FLOOR_ABS, FLOOR_TOTAL_SHARE / k),
        "candidate_count": k,
        "candidates": entries,
        "probabilities": probability_map,
        "assignee": assignee,
        "assignee_intent": candidates[assignee_index]["intent"],
        "assignee_locale": candidates[assignee_index]["locale"],
        "evidence_digest": evidence_digest(evidence_rows or []),
        "evidence_locales": sorted({r["locale"] for r in (evidence_rows or [])}),
    }
    plan["checksum"] = checksum_of({k2: v for k2, v in plan.items() if k2 != "checksum"})
    return plan


def _round(value: float | None, digits: int = 6) -> float | None:
    return None if value is None else round(value, digits)
