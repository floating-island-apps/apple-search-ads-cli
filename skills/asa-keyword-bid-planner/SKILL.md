---
name: asa-keyword-bid-planner
description: Reusable Apple Search Ads Max CPT bid calculation rules. Use when another ASA workflow needs to estimate RMB Max CPT Bid from keyword CPC, CPI, CVR, installs, D30 ROAS, current bid, and Apple recommended bid; when explaining bid logic; or when building ASA keyword plans that should reuse the same cost-control, ROAS-aware, and Apple-aware staged bidding algorithm.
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
    roas=1.69,
    roas_cost_usd=728.07,
    roas_installs=758,
    roas_cohort_age_days="8-36 天",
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
    roas=1.69,
    roas_cost_usd=728.07,
    roas_installs=758,
    roas_cohort_age_days="8-36 天",
)

stage_bid, stage_note = bid_rules.staged_bid_guard(
    current=2.80,
    target=final_bid,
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
- optional D30 ROAS quality factor from Metabase card `63`; when keyword-level ROAS is available and sample is large enough, high ROAS raises the affordable Max CPT and ROAS below `0.8` lowers it
- no category-specific bid floor; a global minimum bid floor of RMB `0.50` prevents underbidding
- optional cap from a known backend/current reference bid
- rounding to the nearest RMB `0.05`

## D30 ROAS Input

Use D30 ROAS when another workflow can match the keyword to Metabase card `63`:

- Metabase URL: `https://bi.trygrowapp.com/question/63-searchads-d30-roas?cost_min=`
- Card: `SearchAds 关键词 D30 ROAS 与成本关系`
- Source SQL: `adjust.daily_keyword_performance_report`, `channel = 'Apple'`, `cohort_period = 'd30'`, `source_network = 'APPSTORE_SEARCH_RESULTS'`, excluding AI campaign `2142930091`
- ROAS metric: `attributed_revenue / cost`
- Maturity field: `cohort_age_days`, a range such as `2-36 天`
- Goal threshold: `0.8`
- Default card behavior: if `cost_min` is blank/omitted, the SQL fallback keeps keywords with cost `> 20`

Fetch rows with the bundled helper when needed:

```bash
python3 /Users/race-mini/.agents/skills/asa-keyword-bid-planner/scripts/fetch_roas.py
```

Common examples:

```bash
# Card default: all dates in the card SQL, cost > 20
python3 /Users/race-mini/.agents/skills/asa-keyword-bid-planner/scripts/fetch_roas.py

# Wider dry-run coverage; useful for "if ROAS exists" matching tests
python3 /Users/race-mini/.agents/skills/asa-keyword-bid-planner/scripts/fetch_roas.py --cost-min 0

# Match a Metabase date filter when the caller wants a bounded date window
python3 /Users/race-mini/.agents/skills/asa-keyword-bid-planner/scripts/fetch_roas.py --date-filter 'past30days~'
```

Pass `roas`, `roas_cost_usd`, `roas_installs`, and `roas_cohort_age_days` into `cost_control_bid` and `apple_aware_bid` only after exact keyword normalization/matching. If no card `63` row exists for a keyword, omit ROAS inputs and the planner keeps the existing CPC/CPI/CVR/Apple-aware behavior.

Maturity/confidence rules:

- parse `cohort_age_days` as a min/max day range; for `2-36 天`, min age is `2`, max age is `36`
- `min_age >= 30`: treat the row as fully D30-mature, confidence `100%`
- `max_age >= 8`: treat the row as directionally mature, confidence `80%`; day 7 can still sit on the trial-boundary, while day 8 is a safer directional signal
- `max_age < 8`, missing age, or invalid age: record ROAS in notes only; do not let ROAS lower bids or block Apple-aware increases
- when confidence is `80%`, pull the ROAS factor toward neutral `1.00`; for example base factor `0.70` becomes `0.76`, and base factor `1.20` becomes `1.16`

ROAS factor rules:

- sample is actionable only when card `63` cost is at least USD `20`, installs are at least `10`, and the maturity/confidence rules above mark the row as actionable; smaller or immature samples are recorded but do not gate bids
- `ROAS >= 1.50`: factor `1.20`
- `ROAS >= 1.20`: factor `1.15`
- `ROAS >= 1.00`: factor `1.10`
- `ROAS >= 0.80`: factor `1.00`
- `ROAS >= 0.60`: factor `0.85`
- `ROAS >= 0.40`: factor `0.70`
- `ROAS < 0.40`: factor `0.55`

When Apple recommended bid is higher than the current bid, actionable ROAS below `0.8` blocks staged increases and forces the result to converge toward the ROAS-adjusted cost-control bid. Strong ROAS can support a larger first-stage increase only when volume, CPA, and conversion are also healthy.

## Staged Execution Guard

`cost_control_bid` and `apple_aware_bid` produce a target or longer-term Max CPT direction. Caller workflows should separately calculate the first execution step. Use `staged_bid_guard` before writing any bid:

```python
stage_bid, stage_note = bid_rules.staged_bid_guard(
    current=current_bid,
    target=final_target_bid,
)
```

Default guardrail:

- if the target is below the current bid, first-stage execution may not go below `current * 0.80`
- if the target is above or equal to the current bid, the guard does not cap the increase; caller workflows may still apply their own staged up-bid limits based on volume, CPA, CVR, and ROAS
- this keeps ROAS responsible for direction and target while avoiding a single-step cut deeper than `20%`

Example: current bid `5.40`, ROAS-adjusted target `4.00`:

```text
first_stage = max(4.00, 5.40 * 0.80) = 4.32 -> rounded up to 4.35
```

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

D30 ROAS is also a gating rule when available: if ROAS is below `0.8`, do not increase simply because Apple Rec, CPI, or CVR looks attractive. If ROAS is strong and sample-backed, it can support staged expansion together with CPA and conversion evidence.

## Currency

For the user's China ASA account, output bid prices in RMB. If source metrics are USD, convert before calling the module:

```text
RMB = USD * USD_CNY_rate
```

Caller workflows should use a current USD/CNY rate from an external source, or pass an explicit manual override. This pure module expects its monetary inputs to already be in RMB.
