---
name: asa-keyword-bid-planner
description: Reusable Apple Search Ads Max CPT bid calculation rules. Use when another ASA workflow needs to estimate RMB Max CPT Bid from keyword CPC, CPI, CVR, installs, current bid, and Apple recommended bid; when explaining bid logic; or when building ASA keyword plans that should reuse the same cost-control and Apple-aware staged bidding algorithm.
---

# ASA Keyword Bid Planner

## Overview

Use this skill as the reusable bid engine for Apple Search Ads keyword workflows. It does not decide which campaign/ad group a keyword belongs to, and it does not read or write ASA data by itself. Other skills can call its bundled `bid_rules.py` module after they have gathered keyword metrics.

The module is intentionally pure and safe: no Apple Search Ads API calls, no keyword adds, no bid updates, and no negative keyword writes.

## Reusable Module

Import the bid rules from:

```text
/Users/race-mini/.agents/skills/asa-keyword-bid-planner/scripts/bid_rules.py
```

Example:

```python
import sys
sys.path.insert(0, "/Users/race-mini/.agents/skills/asa-keyword-bid-planner/scripts")
import bid_rules

cost_bid, raw_bid, note = bid_rules.cost_control_bid(
    cpc_rmb=0.76,
    cpi_rmb=1.24,
    installs=705,
    cvr=0.612,
    category="行业词",
    cap=6.00,
)

final_bid, strategy, final_note = bid_rules.apple_aware_bid(
    current=2.80,
    old=cost_bid,
    apple=4.74,
    taps=1032,
    total_installs=1227,
    tap_installs=633,
    cpa_total=1.68,
    cpa_tap=3.25,
)
```

## Cost-Control Bid

Use this when Apple does not return a recommended bid, or as the cost discipline side of the blended bid:

```text
CVR = installs / clicks
cost_control = CPC_RMB * sample_buffer * CPI_performance_factor * CVR_performance_factor
```

The module applies:

- sample buffers based on install volume
- CPI performance factors using RMB `totalAvgCPI` percentile bands supplied by the caller: `<=P25` excellent, `<=P50` good, `<=P75` healthy, `<=P90` normal, and only `>P90` elevated; when no caller thresholds are provided, fallback bands are `2.00 / 3.00 / 4.00 / 5.00` RMB
- CVR performance factors: poor conversion lowers the bid; strong conversion raises the affordable Max CPT
- no category-specific bid floor; a global minimum bid floor of RMB `0.50` prevents underbidding
- optional cap from a known backend/current reference bid
- rounding to the nearest RMB `0.05`

## Apple-Aware Bid

Use this when a workflow has a current Max CPT Bid and Apple `suggestedBidAmount`.

```text
blend = 65% * AppleRecommendedBid + 35% * cost_control_bid

if Apple Rec exists and current bid exists and Apple Rec > current:
  if recent target keyword volume is meaningful and CPA is healthy:
    final = min(Apple Rec, current * 1.35, max(blend, current * 1.10))
  else:
    final = min(Apple Rec, current * 1.20, max(blend, current * 1.10))
elif Apple Rec exists and current bid exists:
  final = min(current, max(Apple Rec, cost_control_bid))
elif Apple Rec exists:
  final = min(Apple Rec, blend)
else:
  final = cost_control_bid
```

Treat Apple Rec as an opportunity/auction signal, not as an automatic target. Raise toward Apple Rec in stages, then review Avg CPT, CPA, taps, installs, and spend after 3-5 days.

Conversion quality is a gating rule: if recent conversion is weak, do not increase simply because Apple Rec is high. If conversion is strong and CPA is healthy, allow a staged increase.

## Currency

For the user's China ASA account, output bid prices in RMB. If source metrics are USD, convert before calling the module:

```text
RMB = USD * USD_CNY_rate
```

Caller workflows should use a current USD/CNY rate from an external source, or pass an explicit manual override. This pure module expects its monetary inputs to already be in RMB.
