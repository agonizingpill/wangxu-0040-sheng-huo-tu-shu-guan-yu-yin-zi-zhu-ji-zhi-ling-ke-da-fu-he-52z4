"""分麦策略纯函数规则测试：概率口径、收益/探索排序、过滤分类、确定性摘要。"""
import math

import pytest

from domain import mic_policy as mp


def _row(ref, locale, intent, mic, understood):
    return {"ref": ref, "locale": locale, "intent": intent, "mic_type": mic,
            "understood": understood}


def _evidence():
    rows = []
    # zh-CN ask-hours：高收益、极少换麦（directional 仅 2 条）
    for i, ok in enumerate([True, True]):
        rows.append(_row(f"ZH-AH-D-{i}", "zh-CN", "ask-hours", mp.DIR, ok))
    for i, ok in enumerate([True, True, False, False, True, False]):
        rows.append(_row(f"ZH-AH-O-{i}", "zh-CN", "ask-hours", mp.ORIG, ok))
    # zh-CN find-book：中等收益、频繁换麦（directional 16 条）
    for i in range(16):
        rows.append(_row(f"ZH-FB-D-{i}", "zh-CN", "find-book", mp.DIR, i < 13))
    for i in range(18):
        rows.append(_row(f"ZH-FB-O-{i}", "zh-CN", "find-book", mp.ORIG, i < 11))
    # en-GB ask-hours：薄证据
    rows.append(_row("EN-AH-D-0", "en-GB", "ask-hours", mp.DIR, True))
    for i, ok in enumerate([True, True, False, False]):
        rows.append(_row(f"EN-AH-O-{i}", "en-GB", "ask-hours", mp.ORIG, ok))
    return rows


@pytest.fixture(scope="module")
def world():
    rows = _evidence()
    return {
        "rows": rows,
        "contrasts": mp.locale_contrasts(rows),
        "exposure": mp.intent_directional_exposure(rows),
    }


def test_locale_contrasts_counts_and_uplift(world):
    zh = world["contrasts"]["zh-CN"]
    assert zh["directional"]["n"] == 18 and zh["directional"]["successes"] == 15
    assert zh["original"]["n"] == 24 and zh["original"]["successes"] == 14
    assert zh["uplift"] == pytest.approx(15 / 18 - 14 / 24, abs=1e-6)
    assert zh["evidence"] == "strong"
    en = world["contrasts"]["en-GB"]
    assert en["evidence"] == "thin"  # 两臂都不足 5


def test_exposure_counts_directional_only(world):
    assert world["exposure"]["find-book"] == 16
    assert world["exposure"]["ask-hours"] == 3  # zh 2 + en 1


def test_classify_record_rules():
    assert mp.classify_record(responded=True, understood=True,
                              assigned_mic="directional", mic_type="directional") == (True, "")
    assert mp.classify_record(responded=True, understood=False,
                              assigned_mic="original", mic_type="original") == (True, "")
    assert mp.classify_record(responded=False, understood=None,
                              assigned_mic="original", mic_type="original") == (False, "no_response")
    assert mp.classify_record(responded=True, understood=True,
                              assigned_mic="original", mic_type="directional") == (False, "wrong_mic")
    # 无安排（assigned_mic=None）时不因麦型过滤
    assert mp.classify_record(responded=True, understood=True,
                              assigned_mic=None, mic_type="directional") == (True, "")


@pytest.mark.parametrize("k", list(range(1, 31)))
def test_probabilities_positive_sum_to_one_one_assignee(world, k):
    candidates = [
        {"reader": f"R-{i:02d}", "intent": "find-book" if i % 2 else "ask-hours",
         "locale": "zh-CN"}
        for i in range(k)
    ]
    plan = mp.allocate(candidates, world["contrasts"], world["exposure"],
                       session_code=f"MIC-PARAM-{k}", evidence_rows=world["rows"])
    probs = list(plan["probabilities"].values())
    assert len(probs) == k
    assert all(p > 0 for p in probs)  # 每位候选读者都留试用机会
    assert sum(probs) == pytest.approx(1.0, abs=1e-9)
    assert math.isclose(sum(c["probability"] for c in plan["candidates"]), 1.0, abs_tol=1e-9)
    directional = [c for c in plan["candidates"] if c["assigned_mic"] == mp.DIR]
    assert len(directional) == 1  # 一场只有一支指向麦
    assert plan["assignee"] in plan["probabilities"]
    assert plan["probability_floor"] > 0


def test_arrangement_is_deterministic_and_checksum_stable(world):
    candidates = [
        {"reader": "R-A", "intent": "ask-hours", "locale": "zh-CN"},
        {"reader": "R-B", "intent": "find-book", "locale": "zh-CN"},
    ]
    first = mp.allocate(candidates, world["contrasts"], world["exposure"],
                        session_code="MIC-DET-1", evidence_rows=world["rows"])
    second = mp.allocate(candidates, world["contrasts"], world["exposure"],
                         session_code="MIC-DET-1", evidence_rows=world["rows"])
    assert first["checksum"] == second["checksum"]
    assert first["assignee"] == second["assignee"]
    assert first["probabilities"] == second["probabilities"]
    assert first["seed"] == mp.session_seed("MIC-DET-1")
    # 换场次即换种子/安排
    other = mp.allocate(candidates, world["contrasts"], world["exposure"],
                        session_code="MIC-DET-2", evidence_rows=world["rows"])
    assert other["seed"] != first["seed"]


def test_high_gain_and_rare_intent_ranking(world):
    candidates = [
        {"reader": "H-COMMON", "intent": "find-book", "locale": "zh-CN"},   # 高收益+常换麦
        {"reader": "H-RARE", "intent": "ask-hours", "locale": "zh-CN"},     # 高收益+很少换麦
        {"reader": "L-COMMON", "intent": "find-book", "locale": "en-GB"},  # 低收益+常换麦
        {"reader": "L-RARE", "intent": "ask-hours", "locale": "en-GB"},     # 低收益+稀有
    ]
    plan = mp.allocate(candidates, world["contrasts"], world["exposure"],
                       session_code="MIC-RANK", evidence_rows=world["rows"])
    by_reader = {c["reader"]: c for c in plan["candidates"]}
    # 同收益下，稀有指令的探索分更高
    assert by_reader["H-RARE"]["exploration_score"] > by_reader["H-COMMON"]["exploration_score"]
    assert by_reader["H-RARE"]["score"] > by_reader["H-COMMON"]["score"]
    # 同暴露下，高语种收益者评分更高
    assert by_reader["H-COMMON"]["score"] > by_reader["L-COMMON"]["score"]
    # 概率排序与评分排序一致（softmax + 同下限仿射变换保持序）
    ranked = sorted(plan["candidates"], key=lambda c: c["probability"], reverse=True)
    assert [c["reader"] for c in ranked[:2]] == ["H-RARE", "H-COMMON"] or \
           ranked[0]["reader"] == "H-RARE"


def test_near_tied_gains_do_not_cause_extreme_flip():
    # 两个语种收缩收益只差 0.01（小样本噪声量级），同指令暴露相同：
    # 固定尺度归一不应把微小差距放大成 0/1，概率也不应一边倒。
    contrasts = {
        "zh-CN": {"locale": "zh-CN", "uplift_shrunk": 0.205, "uplift": 0.205},
        "en-GB": {"locale": "en-GB", "uplift_shrunk": 0.218, "uplift": 0.218},
    }
    candidates = [
        {"reader": "ZH-1", "intent": "find-book", "locale": "zh-CN"},
        {"reader": "EN-1", "intent": "find-book", "locale": "en-GB"},
    ]
    plan = mp.allocate(candidates, contrasts, {"find-book": 24},
                       session_code="MIC-TIE", evidence_rows=[])
    p_zh, p_en = plan["probabilities"]["ZH-1"], plan["probabilities"]["EN-1"]
    assert 0.30 < p_zh < 0.70 and 0.30 < p_en < 0.70
    assert abs(p_zh - p_en) < 0.25


def test_evidence_digest_changes_with_evidence(world):
    d1 = mp.evidence_digest(world["rows"])
    changed = world["rows"] + [_row("ZH-NEW-D-0", "zh-CN", "ask-hours", mp.DIR, True)]
    d2 = mp.evidence_digest(changed)
    assert d1 != d2 and len(d1) == 64


def test_empty_candidates_rejected(world):
    with pytest.raises(ValueError):
        mp.allocate([], world["contrasts"], world["exposure"], session_code="MIC-EMPTY")
