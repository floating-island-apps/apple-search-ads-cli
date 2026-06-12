"""Reusable ASA Max CPT bid rules.

This module is intentionally pure: pass keyword metrics in, receive bid
recommendations out. It performs no Apple Search Ads API calls and no writes.
"""

from __future__ import annotations


MIN_VALID_BID_RMB = 0.50
MIN_POSITIVE_BID = MIN_VALID_BID_RMB
DEFAULT_CPI_THRESHOLDS_RMB = (2.00, 3.00, 4.00, 5.00)


def round05(value: float) -> float:
    """Round a bid to the nearest RMB 0.05."""
    return round(round(value / 0.05) * 0.05, 2)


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


def floor_for_category(_category: str) -> float:
    return MIN_VALID_BID_RMB


def cost_control_bid(
    *,
    cpc_rmb: float | None,
    cpi_rmb: float | None,
    installs: float,
    cvr: float | None,
    category: str,
    cap: float | None,
    cpi_thresholds: tuple[float, float, float, float] | list[float] | None = None,
) -> tuple[float, float, str]:
    """Estimate a conservative Max CPT bid from CSV performance metrics."""
    if cpc_rmb is None:
        cpc_rmb = 0.30
    buffer, buffer_label = sample_buffer(installs, cvr)
    factor, factor_label = cpi_factor(cpi_rmb, cpi_thresholds)
    conversion_factor, conversion_label = cvr_factor(cvr)
    raw = cpc_rmb * buffer * factor * conversion_factor
    note = (
        f"CPC_RMB {cpc_rmb:.2f} × 样本缓冲{buffer:.2f}({buffer_label}) "
        f"× CPI系数{factor:.2f}({factor_label}) "
        f"× CVR系数{conversion_factor:.2f}({conversion_label})"
    )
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
) -> tuple[float, str, str]:
    """Blend cost-control bid with Apple's recommended bid when available."""
    if apple is None:
        return old, "成本控制建议", "Apple 未返回 recommended，最终价沿用 CSV 的 CPI/CPC/CVR 成本控制建议。"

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
            if conversion_poor:
                value = min(current, old)
                strategy = "转化偏弱，下调/不放量"
                note = "Apple Rec 高于当前价，但近 30 天转化率偏弱；不因推荐价盲目上调，按成本控制价收敛。"
                value = round05(value)
                if value < MIN_VALID_BID_RMB:
                    value = MIN_VALID_BID_RMB
                    note += f" 最低有效出价 {MIN_VALID_BID_RMB:.2f} RMB 生效。"
                return value, strategy, note
            if has_volume and healthy and conversion_good:
                step_mult = 1.35
                strategy = "Apple-aware 分阶段上调"
                note = (
                    f"Apple Rec {apple:.2f} 高于当前价，且近 30 天有有效量、CPA 和转化率健康；"
                    f"首轮不超过当前价的 {step_mult:.0%}。"
                )
            elif has_volume and (healthy or conversion_good):
                step_mult = 1.20
                strategy = "Apple-aware 谨慎上调"
                note = f"Apple Rec {apple:.2f} 高于当前价，但 CPA/转化/量级只满足部分条件；首轮不超过当前价的 {step_mult:.0%}。"
            else:
                step_mult = 1.05
                strategy = "Apple-aware 小步测试"
                note = f"Apple Rec {apple:.2f} 高于当前价，但近 30 天转化证据不足；首轮最多按当前价的 {step_mult:.0%} 小步测试。"
            value = min(apple, current * step_mult, max(blend, current * 1.10))
        else:
            value = min(current, max(apple, old))
            strategy = "Apple-aware 下调/持平"
            note = f"Apple Rec {apple:.2f} 不高于当前价；最终价在 Apple Rec 与成本控制建议之间取较稳水平。"
    else:
        value = min(apple, blend)
        strategy = "Apple-aware 新增参考"
        note = f"无当前价；最终价取 65% AppleRec + 35% 成本控制建议，上限不超过 Apple Rec {apple:.2f}。"

    value = round05(value)
    if value < MIN_VALID_BID_RMB:
        value = MIN_VALID_BID_RMB
        note += f" 最低有效出价 {MIN_VALID_BID_RMB:.2f} RMB 生效。"
    return value, strategy, note
