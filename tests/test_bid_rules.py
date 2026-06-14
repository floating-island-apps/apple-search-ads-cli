"""Tests for reusable ASA bid rules."""

import sys
from pathlib import Path

BID_RULES_DIR = Path(__file__).resolve().parents[1] / "skills/asa-keyword-bid-planner/scripts"
sys.path.insert(0, str(BID_RULES_DIR))
import bid_rules  # noqa: E402


def test_cost_control_without_roas_matches_existing_behavior():
    bid_without_roas, raw_without_roas, _note = bid_rules.cost_control_bid(
        cpc_rmb=1.00,
        cpi_rmb=2.00,
        installs=100,
        cvr=0.60,
        category="行业词",
        cap=None,
    )
    bid_with_missing_roas, raw_with_missing_roas, _note = bid_rules.cost_control_bid(
        cpc_rmb=1.00,
        cpi_rmb=2.00,
        installs=100,
        cvr=0.60,
        category="行业词",
        cap=None,
        roas=None,
    )

    assert raw_with_missing_roas == raw_without_roas
    assert bid_with_missing_roas == bid_without_roas


def test_cost_control_uses_high_roas_factor_when_sample_is_actionable():
    bid_without_roas, raw_without_roas, _note = bid_rules.cost_control_bid(
        cpc_rmb=1.00,
        cpi_rmb=2.00,
        installs=100,
        cvr=0.60,
        category="行业词",
        cap=None,
    )
    bid_with_roas, raw_with_roas, note = bid_rules.cost_control_bid(
        cpc_rmb=1.00,
        cpi_rmb=2.00,
        installs=100,
        cvr=0.60,
        category="行业词",
        cap=None,
        roas=1.60,
        roas_cost_usd=100,
        roas_installs=100,
        roas_cohort_age_days="8-36 天",
    )

    assert raw_with_roas > raw_without_roas
    assert bid_with_roas > bid_without_roas
    assert "ROAS系数1.16" in note
    assert "成熟度约80%" in note


def test_small_roas_sample_is_recorded_but_not_used_to_cut_bid():
    bid_without_roas, raw_without_roas, _note = bid_rules.cost_control_bid(
        cpc_rmb=1.00,
        cpi_rmb=2.00,
        installs=100,
        cvr=0.60,
        category="行业词",
        cap=None,
    )
    bid_with_small_roas, raw_with_small_roas, note = bid_rules.cost_control_bid(
        cpc_rmb=1.00,
        cpi_rmb=2.00,
        installs=100,
        cvr=0.60,
        category="行业词",
        cap=None,
        roas=0.10,
        roas_cost_usd=5,
        roas_installs=3,
    )

    assert raw_with_small_roas == raw_without_roas
    assert bid_with_small_roas == bid_without_roas
    assert "ROAS样本不足" in note


def test_roas_without_sample_metrics_is_not_actionable():
    factor, label, actionable = bid_rules.roas_factor(1.60)

    assert factor == 1.00
    assert actionable is False
    assert "cost缺失" in label
    assert "installs缺失" in label


def test_roas_without_cohort_age_is_not_actionable():
    factor, label, actionable = bid_rules.roas_factor(0.50, cost_usd=100, installs=100)

    assert factor == 1.00
    assert actionable is False
    assert "cohort_age_days缺失" in label


def test_roas_with_max_age_under_eight_days_is_not_actionable():
    factor, label, actionable = bid_rules.roas_factor(
        0.50,
        cost_usd=100,
        installs=100,
        cohort_age_days="2-7 天",
    )

    assert factor == 1.00
    assert actionable is False
    assert "max_age<8天" in label


def test_blank_roas_matches_missing_roas():
    bid_without_roas, raw_without_roas, _note = bid_rules.cost_control_bid(
        cpc_rmb=1.00,
        cpi_rmb=2.00,
        installs=100,
        cvr=0.60,
        category="行业词",
        cap=None,
    )
    bid_with_blank_roas, raw_with_blank_roas, note = bid_rules.cost_control_bid(
        cpc_rmb=1.00,
        cpi_rmb=2.00,
        installs=100,
        cvr=0.60,
        category="行业词",
        cap=None,
        roas="",
        roas_cost_usd="",
        roas_installs="",
    )

    assert raw_with_blank_roas == raw_without_roas
    assert bid_with_blank_roas == bid_without_roas
    assert "ROAS系数" not in note


def test_staged_bid_guard_limits_first_cut_to_twenty_percent():
    stage_bid, note = bid_rules.staged_bid_guard(current=5.40, target=4.00)

    assert stage_bid == 4.35
    assert "首轮下调保护" in note


def test_staged_bid_guard_does_not_raise_a_low_target():
    stage_bid, note = bid_rules.staged_bid_guard(current=5.40, target=4.40)

    assert stage_bid == 4.40
    assert "保护范围内" in note


def test_low_roas_blocks_apple_recommended_increase():
    final_bid, strategy, note = bid_rules.apple_aware_bid(
        current=4.00,
        old=3.00,
        apple=8.00,
        taps=250,
        total_installs=220,
        tap_installs=160,
        cpa_total=1.50,
        cpa_tap=3.00,
        roas=0.50,
        roas_cost_usd=100,
        roas_installs=100,
        roas_cohort_age_days="8-36 天",
    )

    assert final_bid <= 4.00
    assert strategy == "ROAS/转化偏弱，下调/不放量"
    assert "D30 ROAS偏弱" in note
    assert "成熟度约80%" in note


def test_roas_factor_accepts_csv_string_numbers():
    factor, label, actionable = bid_rules.roas_factor(
        "1.20",
        cost_usd="100",
        installs="100",
        cohort_age_days="8-36 天",
    )

    assert factor == 1.12
    assert actionable is True
    assert "D30 ROAS强" in label
    assert "成熟度约80%" in label


def test_fully_mature_roas_uses_full_factor():
    factor, label, actionable = bid_rules.roas_factor(
        "1.20",
        cost_usd="100",
        installs="100",
        cohort_age_days="31-60 天",
    )

    assert factor == 1.15
    assert actionable is True
    assert "成熟度100%" in label


def test_apple_aware_bid_accepts_csv_string_roas_inputs():
    final_bid, strategy, note = bid_rules.apple_aware_bid(
        current=4.00,
        old=3.00,
        apple=8.00,
        taps=250,
        total_installs=220,
        tap_installs=160,
        cpa_total=1.50,
        cpa_tap=3.00,
        roas="0.50",
        roas_cost_usd="100",
        roas_installs="100",
        roas_cohort_age_days="8-36 天",
    )

    assert final_bid <= 4.00
    assert strategy == "ROAS/转化偏弱，下调/不放量"
    assert "D30 ROAS偏弱" in note


def test_apple_aware_bid_records_but_does_not_gate_immature_roas():
    final_bid, strategy, note = bid_rules.apple_aware_bid(
        current=4.00,
        old=3.00,
        apple=8.00,
        taps=250,
        total_installs=220,
        tap_installs=160,
        cpa_total=1.50,
        cpa_tap=3.00,
        roas="0.50",
        roas_cost_usd="100",
        roas_installs="100",
        roas_cohort_age_days="2-7 天",
    )

    assert final_bid == 5.40
    assert strategy == "Apple-aware 分阶段上调"
    assert "ROAS仅记录" in note
