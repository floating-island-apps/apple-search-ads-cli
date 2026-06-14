"""Reusable ASA Max CPT bid rules.

This module is intentionally pure: pass keyword metrics in, receive bid
recommendations out. It performs no Apple Search Ads API calls and no writes.
"""

from __future__ import annotations

import math
import re

MIN_VALID_BID_RMB = 0.50
MIN_POSITIVE_BID = MIN_VALID_BID_RMB
DEFAULT_CPI_THRESHOLDS_RMB = (2.00, 3.00, 4.00, 5.00)
DEFAULT_ROAS_GOAL = 0.80
DEFAULT_ROAS_MIN_COST_USD = 20.0
DEFAULT_ROAS_MIN_INSTALLS = 10.0
DEFAULT_ROAS_MIN_CONFIDENCE = 0.80
DEFAULT_ROAS_DIRECTIONAL_MIN_MAX_AGE_DAYS = 8.0
DEFAULT_ROAS_DIRECTIONAL_CONFIDENCE = 0.80
DEFAULT_ROAS_FULL_MATURITY_DAYS = 30.0
DEFAULT_STAGE_MAX_DOWN_MULT = 0.80


def round05(value: float) -> float:
    """Round a bid to the nearest RMB 0.05."""
    return round(round(value / 0.05) * 0.05, 2)


def round05_up(value: float) -> float:
    """Round a bid up to the next RMB 0.05 increment."""
    return round(math.ceil((value - 1e-9) / 0.05) * 0.05, 2)


def nonnegative_float(value: float | str | None) -> float | None:
    if value in (None, ""):
        return None
    try:
        parsed = float(str(value).replace(",", "").strip())
    except (TypeError, ValueError):
        return None
    if not math.isfinite(parsed) or parsed < 0:
        return None
    return parsed


def parse_age_range_days(value: float | str | None) -> tuple[float | None, float | None]:
    """Parse cohort age fields such as "2-36 天" into min/max days."""
    if value in (None, ""):
        return None, None
    parsed = nonnegative_float(value)
    if parsed is not None:
        return parsed, parsed
    numbers = [
        float(match.group(0).replace(",", ""))
        for match in re.finditer(r"\d+(?:,\d{3})*(?:\.\d+)?|\d+(?:\.\d+)?", str(value))
    ]
    if not numbers:
        return None, None
    return min(numbers), max(numbers)


def roas_maturity_confidence(
    cohort_age_days: float | str | None,
    *,
    directional_min_max_age_days: float = DEFAULT_ROAS_DIRECTIONAL_MIN_MAX_AGE_DAYS,
    directional_confidence: float = DEFAULT_ROAS_DIRECTIONAL_CONFIDENCE,
    full_maturity_days: float = DEFAULT_ROAS_FULL_MATURITY_DAYS,
) -> tuple[float, str]:
    """Estimate how much to trust a D30 ROAS row from its cohort age range."""
    if cohort_age_days in (None, ""):
        return 0.0, "cohort_age_days缺失"

    min_age, max_age = parse_age_range_days(cohort_age_days)
    if min_age is None or max_age is None:
        return 0.0, f"cohort_age_days无效({cohort_age_days})"

    age_label = f"cohort_age_days={cohort_age_days}"
    if min_age >= full_maturity_days:
        return 1.00, f"ROAS成熟度100%({age_label}，min_age>={full_maturity_days:g}天)"
    if max_age >= directional_min_max_age_days:
        confidence = min(max(directional_confidence, 0.0), 1.0)
        return (
            confidence,
            f"ROAS成熟度约{confidence:.0%}({age_label}，max_age>={directional_min_max_age_days:g}天)",
        )
    return 0.0, f"ROAS成熟度不足({age_label}，max_age<{directional_min_max_age_days:g}天)"


def normalize_cpi_thresholds(
    thresholds: tuple[float, float, float, float] | list[float] | None,
) -> tuple[float, float, float, float]:
    if not thresholds or len(thresholds) < 4:
        return DEFAULT_CPI_THRESHOLDS_RMB
    try:
        p25, p50, p75, p90 = tuple(float(value) for value in thresholds[:4])
    except (TypeError, ValueError):
        return DEFAULT_CPI_THRESHOLDS_RMB
    values = (p25, p50, p75, p90)
    if any(value <= 0 for value in values) or values != tuple(sorted(values)):
        return DEFAULT_CPI_THRESHOLDS_RMB
    return values


def cpi_factor(
    cpi_rmb: float | None,
    cpi_thresholds: tuple[float, float, float, float] | list[float] | None = None,
) -> tuple[float, str]:
    if cpi_rmb is None:
        return 0.85, "CPI缺失"
    p25, p50, p75, p90 = normalize_cpi_thresholds(cpi_thresholds)
    if cpi_rmb <= p25:
        return 1.15, "CPI优秀(P25内)"
    if cpi_rmb <= p50:
        return 1.05, "CPI较好(P50内)"
    if cpi_rmb <= p75:
        return 1.00, "CPI健康(P75内)"
    if cpi_rmb <= p90:
        return 1.00, "CPI正常(P90内)"
    return 0.85, "CPI偏高(超过P90)"


def sample_buffer(installs: float, cvr: float | None) -> tuple[float, str]:
    if installs >= 300:
        buffer, label = 3.5, "高样本"
    elif installs >= 100:
        buffer, label = 3.0, "中高样本"
    elif installs >= 50:
        buffer, label = 2.5, "中样本"
    else:
        buffer, label = 2.0, "小样本"

    return buffer, label


def cvr_factor(cvr: float | None) -> tuple[float, str]:
    """Adjust Max CPT by conversion quality.

    ASA Max CPT can be higher when click-to-install conversion is strong,
    because each tap is worth more. Poor conversion reduces the bid even when
    CPC looks cheap.
    """
    if cvr is None:
        return 0.85, "CVR缺失"
    if cvr >= 0.75:
        return 1.20, "CVR优秀"
    if cvr >= 0.60:
        return 1.10, "CVR较好"
    if cvr >= 0.45:
        return 1.00, "CVR正常"
    if cvr >= 0.35:
        return 0.85, "CVR偏低"
    return 0.65, "CVR差"


def roas_factor(
    roas: float | str | None,
    *,
    cost_usd: float | str | None = None,
    installs: float | str | None = None,
    cohort_age_days: float | str | None = None,
    roas_goal: float = DEFAULT_ROAS_GOAL,
    min_cost_usd: float = DEFAULT_ROAS_MIN_COST_USD,
    min_installs: float = DEFAULT_ROAS_MIN_INSTALLS,
    min_confidence: float = DEFAULT_ROAS_MIN_CONFIDENCE,
) -> tuple[float, str, bool]:
    """Return a ROAS multiplier, label, and whether ROAS should gate bids.

    The SearchAds D30 ROAS card uses attributed revenue / cost and a 0.8 goal.
    Small samples are reported but should not force bid cuts by themselves.
    """
    if roas in (None, ""):
        return 1.00, "ROAS缺失", False

    roas_value = nonnegative_float(roas)
    if roas_value is None:
        return 1.00, "ROAS无效", False

    sample_notes: list[str] = []
    cost_value = nonnegative_float(cost_usd)
    installs_value = nonnegative_float(installs)
    if cost_usd in (None, ""):
        sample_notes.append("cost缺失")
    elif cost_value is None:
        sample_notes.append("cost无效")
    elif cost_value < min_cost_usd:
        sample_notes.append(f"cost<{min_cost_usd:g}USD")
    if installs in (None, ""):
        sample_notes.append("installs缺失")
    elif installs_value is None:
        sample_notes.append("installs无效")
    elif installs_value < min_installs:
        sample_notes.append(f"installs<{min_installs:g}")
    if sample_notes:
        return 1.00, f"ROAS样本不足({', '.join(sample_notes)})，仅记录", False

    confidence, confidence_label = roas_maturity_confidence(cohort_age_days)
    if confidence < min_confidence:
        return 1.00, f"{confidence_label}，ROAS仅记录", False

    if roas_value >= 1.50:
        base_factor, base_label = 1.20, "D30 ROAS优秀(>=1.50)"
    elif roas_value >= 1.20:
        base_factor, base_label = 1.15, "D30 ROAS强(>=1.20)"
    elif roas_value >= 1.00:
        base_factor, base_label = 1.10, "D30 ROAS健康(>=1.00)"
    elif roas_value >= roas_goal:
        base_factor, base_label = 1.00, f"D30 ROAS达标(>={roas_goal:.2f})"
    elif roas_value >= 0.60:
        base_factor, base_label = 0.85, f"D30 ROAS低于目标(<{roas_goal:.2f})"
    elif roas_value >= 0.40:
        base_factor, base_label = 0.70, "D30 ROAS偏弱(<0.60)"
    else:
        base_factor, base_label = 0.55, "D30 ROAS差(<0.40)"

    adjusted_factor = round(1.00 + ((base_factor - 1.00) * confidence), 2)
    return (
        adjusted_factor,
        f"{base_label}，{confidence_label}，置信调整后系数{adjusted_factor:.2f}",
        True,
    )


def floor_for_category(_category: str) -> float:
    return MIN_VALID_BID_RMB


def staged_bid_guard(
    *,
    current: float | None,
    target: float | None,
    max_down_mult: float = DEFAULT_STAGE_MAX_DOWN_MULT,
) -> tuple[float | None, str]:
    """Apply first-stage execution guardrails to a target bid.

    This keeps the ROAS/Apple-aware target as the longer-term direction, while
    preventing a single execution step from cutting more than 20% by default.
    """
    if target is None:
        return None, "无目标价"
    if current is None or current <= 0:
        return round05(max(MIN_VALID_BID_RMB, target)), "无当前价，首轮使用目标价"
    if target >= current:
        return round05(max(MIN_VALID_BID_RMB, target)), "目标价不低于当前价，未触发下调保护"

    if max_down_mult <= 0 or max_down_mult >= 1:
        guarded = max(MIN_VALID_BID_RMB, target)
        return round05(guarded), "未配置有效单次下调保护"

    floor = current * max_down_mult
    guarded = max(target, floor, MIN_VALID_BID_RMB)
    rounded = round05_up(guarded)
    if guarded > target:
        return (
            rounded,
            f"首轮下调保护：目标价 {target:.2f} 低于当前价 {current:.2f} 的 {max_down_mult:.0%}，首轮不低于 {floor:.2f}",
        )
    return rounded, "目标价在单次下调保护范围内"


def cost_control_bid(
    *,
    cpc_rmb: float | None,
    cpi_rmb: float | None,
    installs: float,
    cvr: float | None,
    category: str,
    cap: float | None,
    cpi_thresholds: tuple[float, float, float, float] | list[float] | None = None,
    roas: float | str | None = None,
    roas_cost_usd: float | str | None = None,
    roas_installs: float | str | None = None,
    roas_cohort_age_days: float | str | None = None,
    roas_goal: float = DEFAULT_ROAS_GOAL,
) -> tuple[float, float, str]:
    """Estimate a conservative Max CPT bid from CSV performance metrics."""
    if cpc_rmb is None:
        cpc_rmb = 0.30
    buffer, buffer_label = sample_buffer(installs, cvr)
    factor, factor_label = cpi_factor(cpi_rmb, cpi_thresholds)
    conversion_factor, conversion_label = cvr_factor(cvr)
    quality_factor, quality_label, _quality_actionable = roas_factor(
        roas,
        cost_usd=roas_cost_usd,
        installs=roas_installs,
        cohort_age_days=roas_cohort_age_days,
        roas_goal=roas_goal,
    )
    raw = cpc_rmb * buffer * factor * conversion_factor
    note = (
        f"CPC_RMB {cpc_rmb:.2f} × 样本缓冲{buffer:.2f}({buffer_label}) "
        f"× CPI系数{factor:.2f}({factor_label}) "
        f"× CVR系数{conversion_factor:.2f}({conversion_label})"
    )
    if roas not in (None, ""):
        raw *= quality_factor
        note += f" × ROAS系数{quality_factor:.2f}({quality_label})"
    value = max(floor_for_category(category), raw)
    if cap and cap > 0:
        value = min(value, cap)
    value = max(MIN_VALID_BID_RMB, value)
    value = round05(value)
    if cap and cap > 0:
        note += f"，并用参考上限 {cap:.2f} RMB 封顶"
    if value == MIN_VALID_BID_RMB:
        note += f"，最低有效出价 {MIN_VALID_BID_RMB:.2f} RMB 生效"
    return value, raw, note


def apple_aware_bid(
    *,
    current: float | None,
    old: float,
    apple: float | None,
    taps: float,
    total_installs: float,
    tap_installs: float,
    cpa_total: float | None,
    cpa_tap: float | None,
    roas: float | str | None = None,
    roas_cost_usd: float | str | None = None,
    roas_installs: float | str | None = None,
    roas_cohort_age_days: float | str | None = None,
    roas_goal: float = DEFAULT_ROAS_GOAL,
) -> tuple[float, str, str]:
    """Blend cost-control bid with Apple's recommended bid when available."""
    _roas_multiplier, roas_label, roas_actionable = roas_factor(
        roas,
        cost_usd=roas_cost_usd,
        installs=roas_installs,
        cohort_age_days=roas_cohort_age_days,
        roas_goal=roas_goal,
    )
    roas_value = nonnegative_float(roas)
    roas_poor = roas_actionable and roas_value is not None and roas_value < roas_goal
    roas_good = roas_actionable and roas_value is not None and roas_value >= 1.00
    roas_excellent = roas_actionable and roas_value is not None and roas_value >= 1.50
    roas_note = f" {roas_label}。" if roas not in (None, "") else ""

    if apple is None:
        return (
            old,
            "成本控制建议",
            "Apple 未返回 recommended，最终价沿用 CSV 的 CPI/CPC/CVR/ROAS 成本控制建议。"
            + roas_note,
        )

    tap_cr = (tap_installs / taps) if taps else None
    total_cr = (total_installs / taps) if taps else None
    conversion_good = (
        (tap_cr is not None and tap_cr >= 0.50)
        or (total_cr is not None and total_cr >= 0.75)
    )
    conversion_poor = (
        (tap_cr is not None and tap_cr < 0.35)
        and (total_cr is None or total_cr < 0.60)
    )
    blend = 0.65 * apple + 0.35 * old
    if current and current > 0:
        if apple > current:
            has_volume = taps >= 100 and (total_installs > 0 or tap_installs > 0)
            healthy = (cpa_total is not None and 0 < cpa_total <= 2.0) or (
                cpa_tap is not None and 0 < cpa_tap <= 4.0
            )
            if conversion_poor or roas_poor:
                value = min(current, old)
                strategy = "ROAS/转化偏弱，下调/不放量" if roas_poor else "转化偏弱，下调/不放量"
                note = (
                    "Apple Rec 高于当前价，但近 30 天转化或 D30 ROAS 证据偏弱；"
                    "不因推荐价盲目上调，按成本控制价收敛。"
                ) + roas_note
                value = round05(value)
                if value < MIN_VALID_BID_RMB:
                    value = MIN_VALID_BID_RMB
                    note += f" 最低有效出价 {MIN_VALID_BID_RMB:.2f} RMB 生效。"
                return value, strategy, note
            if has_volume and healthy and conversion_good and (not roas_actionable or roas_good):
                step_mult = 1.40 if roas_excellent else 1.35
                strategy = "ROAS+Apple-aware 分阶段上调" if roas_actionable else "Apple-aware 分阶段上调"
                note = (
                    f"Apple Rec {apple:.2f} 高于当前价，且近 30 天有有效量、CPA 和转化率健康；"
                    f"首轮不超过当前价的 {step_mult:.0%}。"
                ) + roas_note
            elif has_volume and (healthy or conversion_good) and not roas_poor:
                step_mult = 1.20
                strategy = "ROAS+Apple-aware 谨慎上调" if roas_actionable else "Apple-aware 谨慎上调"
                note = (
                    f"Apple Rec {apple:.2f} 高于当前价，但 CPA/转化/量级只满足部分条件；"
                    f"首轮不超过当前价的 {step_mult:.0%}。"
                ) + roas_note
            else:
                step_mult = 1.05
                strategy = "Apple-aware 小步测试"
                note = (
                    f"Apple Rec {apple:.2f} 高于当前价，但近 30 天转化/ROAS 证据不足；"
                    f"首轮最多按当前价的 {step_mult:.0%} 小步测试。"
                ) + roas_note
            value = min(apple, current * step_mult, max(blend, current * 1.10))
        else:
            value = min(current, max(apple, old))
            strategy = "Apple-aware 下调/持平"
            note = f"Apple Rec {apple:.2f} 不高于当前价；最终价在 Apple Rec 与成本控制建议之间取较稳水平。" + roas_note
    else:
        value = min(apple, blend)
        strategy = "Apple-aware 新增参考"
        note = f"无当前价；最终价取 65% AppleRec + 35% 成本控制建议，上限不超过 Apple Rec {apple:.2f}。" + roas_note

    value = round05(value)
    if value < MIN_VALID_BID_RMB:
        value = MIN_VALID_BID_RMB
        note += f" 最低有效出价 {MIN_VALID_BID_RMB:.2f} RMB 生效。"
    return value, strategy, note
