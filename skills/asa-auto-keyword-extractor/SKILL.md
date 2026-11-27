---
name: asa-auto-keyword-extractor
description: Extract candidate keywords from Apple Search Ads automated/max-bid/auto-bidding CSV exports, produce a read-only adjustment plan first, and when the user asks to execute/process/continue, autonomously add missing exact keywords, skip exact keywords that already exist in the target ad group, auto-enable target ad groups when needed, add AI automated negative keywords, read-back verify every write, and produce a detailed keyword-level adjustment report. Use when the user wants to mine terms from an ASA Automated or AI Maximize Conversions ad group, classify them with AI and App Store evidence when useful, pull current ASA keyword performance and Apple recommended bids, reuse the asa-keyword-bid-planner bid rules, and execute the planned migration safely by fixed campaign/ad group IDs.
---

# ASA Auto Keyword Extractor

## Overview

Use this skill to turn keywords discovered by ASA automated/max-bid/auto-bidding campaigns into a read-only extraction plan first. The plan says which missing terms should be added as exact keywords in the appropriate target ad group, which terms already exist and should be skipped, which terms need review, and which successful target actions should later be protected with AI automated negative keywords.

This skill is an extractor, planner, agent-executed workflow, reporter, and Feishu notifier. The extractor script itself is read-only: it exports inventory, reads ASA state, and writes the plan CSV/Markdown. It does not write to ASA. Once the user explicitly asks to execute/process/continue the plan, the agent executes the approved plan by calling ASA CLI/API operations directly, then writes execution artifacts and sends Feishu notification without asking for per-step confirmations.

## Relationship To Bid Planner

This skill owns:

- reading automated ASA keyword/search-term CSV exports
- pulling current ASA campaign/ad group inventory for AI target analysis
- using AI analysis, not hard-coded keyword marker logic, to classify keywords into `品牌词 Grow`, `行业词`, `竞品词`, or `待复核`
- using App Store/web evidence for unclear keywords before marking them `待复核`
- using AI analysis to assign target campaign/ad group IDs, or to mark that a new ad group should be created in execution mode
- pulling all ad groups under the AI-selected target campaign before deciding that a target ad group is missing
- pulling current target ad group keyword state and keyword report data from ASA, and skipping same-text `EXACT` keywords that already exist in the selected target ad group
- producing the action plan CSV
- executing approved plans by having the agent call ASA CLI/API operations directly; there is no separate write-enabled extractor script
- sending the final execution result to Feishu as a compact interactive card after all ASA read-back verification completes

It reuses bid logic from:

```text
/Users/race-mini/.agents/skills/asa-keyword-bid-planner/scripts/bid_rules.py
```

Do not duplicate bid formulas in this skill. If bid logic changes, update `asa-keyword-bid-planner`.

## Workflow

1. Work from the ASA CLI project unless the user specifies another path:
   `/Users/race-mini/Developer/apple-search-ads-cli`
2. Prefer the project virtualenv Python:
   `/Users/race-mini/Developer/apple-search-ads-cli/.venv/bin/python`
3. Always start with read-only inventory discovery. The script's role here is only to pull current ASA campaigns/ad groups for AI to read; it must not decide category or target group:

```bash
/Users/race-mini/Developer/apple-search-ads-cli/.venv/bin/python \
  /Users/race-mini/.agents/skills/asa-auto-keyword-extractor/scripts/extract_asa_keywords.py \
  --export-inventory \
  --inventory-output "/Users/race-mini/Developer/apple-search-ads-cli/tmp/asa-process/outputs/asa_campaign_adgroup_inventory.csv"
```

Inventory and target assignment are intentionally limited to these three fixed target campaigns:

```text
中国大陆-品牌词 / 2143825896
中国大陆 - 行业词 - Re / 1569166945
中国大陆 - 竞品词 / 1568672500
```

Do not target other campaigns from this extractor workflow. The separate AI automated negative destination remains `AI Maximize Conversions / 2142930091` and `Automated / 2144406123`.

4. As the AI agent, read the inventory CSV and the user's keyword/source CSV. Use the current grouping structure to decide semantically whether each clear keyword is brand, industry, or competitor, and whether it belongs in an existing group or a new group. Only mark `待复核` after checking unclear terms with App Store/web evidence and confirming they remain ambiguous, risky, irrelevant, or impossible to place. The script must not generate this decision.
5. Write an AI-generated target assignment CSV under the ASA CLI project's ignored temporary output directory, `/Users/race-mini/Developer/apple-search-ads-cli/tmp/asa-process/outputs/`. This file is the source of truth for target matching and must be created before the extractor plan:

```csv
Keyword,分类,目标Campaign,Campaign_ID,目标AdGroup,AdGroup_ID,默认Bid_RMB,AI匹配依据,置信度
海懒健康,竞品词,中国大陆 - 竞品词,1568672500,海獭健康,1574043962,2.50,同音/同品牌竞品词，已有海獭健康竞品组,高
联想健康生活,竞品词,中国大陆 - 竞品词,1568672500,联想健康生活,,3.00,明确第三方应用/竞品名称，竞品 Campaign 下无同名组,高
```

`默认Bid_RMB` is optional. If it is present, the extractor uses it as the planned new ad group's default bid and as the cost-control cap, with a minimum effective bid of RMB `0.50`. If it is missing, the extractor must use `asa-keyword-bid-planner` with the source CSV metrics to calculate `计划AdGroup默认Bid_RMB`; only if the bid planner cannot be called may it fall back to `3.00` RMB. The plan CSV records both `计划AdGroup默认Bid_RMB` and `计划AdGroup默认Bid来源`.

6. Run the extractor script with both the user's automated ASA CSV and the AI target assignment CSV:

```bash
/Users/race-mini/Developer/apple-search-ads-cli/.venv/bin/python \
  /Users/race-mini/.agents/skills/asa-auto-keyword-extractor/scripts/extract_asa_keywords.py \
  --input "/absolute/path/to/searchads_automated_export.csv" \
  --target-overrides "/absolute/path/to/ai_target_assignments.csv"
```

7. Review the generated CSV and Markdown summary under the ASA CLI project's ignored temporary output directory.
8. Present the plan before any writes. In the planning answer, include:
   - the output CSV link
   - the Markdown summary link
   - the AI target assignment CSV link
   - total keyword count
   - action counts
   - Apple Recommended hit count
   - the key executable rows or a compact preview with `Keyword`, `分类`, `目标Campaign`, `Campaign_ID`, `目标AdGroup`, `AdGroup_ID`, `当前 Keyword ID`, `当前价`, `最终建议`, `修改方向`, `动作`, `AI匹配依据`, and `下一步`
   - a clear note that no ASA write operations were performed
9. If the user then asks to execute/process/continue/下一步/一次性处理, treat that as execution authorization for every executable row in scope. Do not ask for additional per-step confirmations. The agent must execute by calling ASA CLI/API operations with fixed IDs only for existing ad groups; for rows where the AI assignment has a fixed `Campaign_ID`, a proposed `目标AdGroup`, and no existing `AdGroup_ID`, the agent creates the ad group under the fixed Campaign ID, verifies the new AdGroup ID, then continues.
10. After execution and read-back verification finish, send the final adjustment result to Feishu using the Feishu notification script. This is the last workflow step.

## Data Sources

The extractor uses:

- the CSV for automated keyword/source performance: cost, installs, clicks, CPI, CPC
- the AI target assignment CSV for category and destination decisions
- ASA target ad group metadata for status/default bid
- ASA target ad group targeting keywords for current same-text `EXACT` keyword bid/status; if the same-text `EXACT` keyword already exists in the selected target ad group, mark the row as skipped instead of planning any write
- ASA keyword report rows for matched current keywords, including Apple `insights.bidRecommendation.suggestedBidAmount` when returned
- ASA keyword report rows from the fixed industry and competitor target campaigns (`1569166945`, `1568672500`) to calculate dynamic RMB `totalAvgCPI` P25/P50/P75/P90 thresholds for `asa-keyword-bid-planner`; this intentionally excludes brand terms because brand CPI is structurally lower and should not pull expansion benchmarks down
- a live USD/CNY exchange-rate source when converting source CSV USD metrics into RMB

API reads are optimized per target campaign/ad group, then matched back to each keyword. The output is still one row per keyword.

The source CSV performance window is whatever the upstream export used. Columns prefixed `Apple30d_` come from the extractor's ASA keyword report lookback, controlled by `--report-days` and defaulting to 30 days.

The bid planner's CPI factor must use dynamic ASA CLI/API benchmarks when API mode is enabled: pull keyword reports only from `中国大陆 - 行业词 - Re / 1569166945` and `中国大陆 - 竞品词 / 1568672500` over the same `--report-days` lookback, take positive RMB `totalAvgCPI` values, and set CPI bands from P25/P50/P75/P90. Do not include brand campaign data in this benchmark. In `--skip-api` mode or when benchmark rows are unavailable, fall back to static RMB bands `2.00 / 3.00 / 4.00 / 5.00`. The plan records `CPI_Benchmark_Source`, `CPI_Benchmark_Rows`, and `CPI_Benchmark_P25/P50/P75/P90_RMB`.

Campaign and ad group IDs are the source of truth. Names are only display labels for writes. The extractor must use `campaign_id` and `adgroup_id` for existing keyword matching and action planning.

Target campaign/ad group matching is an AI analysis step, not a script heuristic. The agent must inspect the current ad group inventory and the keyword text, then write the target assignment CSV. The script may only perform normalized exact-name lookup inside the AI-selected Campaign ID to discover an existing fixed `AdGroup_ID`; it must not infer competitor/industry/brand placement from hard-coded keyword markers. Normal planning requires `--target-overrides`; the script has no script-side target routing. `Campaign_ID` values in the AI target assignment should be one of the three fixed target campaigns listed above. If an AI assignment points to any other Campaign ID, ignore that keyword as non-executable, keep the rest of the batch running, and report the exact ignored Campaign ID in `跳过原因`.

If the ASA API returns a current name for an ID, use that current API name in `目标Campaign` / `目标AdGroup`; keep the AI label as `映射Campaign标签` / `映射AdGroup标签`. If an `AdGroup_ID` is still missing after campaign ad group lookup and the AI assignment has a fixed `Campaign_ID` plus proposed `目标AdGroup`, mark the row `可新建目标组+关键词+AI否词`. If `Campaign_ID` or `目标AdGroup` is missing, mark the row `忽略不执行`. If the AI assignment provides an `AdGroup_ID` but the ASA API cannot read that ID back under the fixed `Campaign_ID`, mark the row `忽略不执行` with the exact missing ID reason.

## AI Target Analysis

Before running the extractor, use AI judgment over the current ASA structure. For keywords that are clear from text and current inventory:

- Brand terms: Grow spellings, close misspellings, and direct brand intent go to `品牌词 Grow`.
- Competitor terms: third-party app/product names, competitor brand names, and close misspellings go to `竞品词`; use existing competitor ad groups when semantically the same brand/app, even if spelling differs, such as `海懒健康` -> `海獭健康`.
- Industry terms: generic user intents, feature/category words, device/category terms, and non-brand generic needs go to `行业词`.

When the keyword is not clear from text alone, including unclear spelling, ambiguous brand-vs-generic intent, or risky matches, gather live App Store/web evidence before choosing `待复核`:

- Search the exact keyword plus App Store/App Store China, or use the Apple iTunes Search API when convenient.
- Inspect exact or near-exact app listings, including title, subtitle, category, developer/product naming, and feature wording.
- Use the evidence to decide whether the keyword is primarily a distinctive third-party app/product name, a broad functional/user-intent term, a Grow/brand variant, or still genuinely ambiguous.
- Record the evidence in `AI匹配依据` in one short sentence, such as `App Store results show an exact third-party app title, so this is a competitor term`.
- Choose `待复核` only after this evidence check still leaves the term ambiguous, risky, likely irrelevant, or impossible to place by fixed `Campaign_ID`.

Be confident, not overly conservative:

- Do not mark a keyword `待复核` merely because no matching target ad group already exists.
- If App Store/web evidence shows a clear functional category in the Apple Watch health, habit, stress, mood, HRV, watch face, reminder, hydration, sleep, fitness, or wellness utility space, classify it as `行业词`, use `中国大陆 - 行业词` / `1569166945`, and choose a concise canonical ad group name.
- Classify a searched term as `竞品词` only when it is primarily a distinctive third-party app/product name rather than a broad functional phrase, or when a matching competitor ad group already exists.
- Use `待复核` only when the term remains genuinely ambiguous, likely irrelevant, risky for the account, or impossible to place by fixed `Campaign_ID` after text and App Store evidence analysis.

For each keyword, compare against existing ad groups under the likely campaign:

- If an existing group is semantically the same target, use its fixed `AdGroup_ID`.
- If no suitable existing group exists and the classification confidence is high, choose a concise ad group name from the keyword or canonical competitor/product name.
- If confidence remains low after App Store/web evidence analysis, set `分类=待复核`.
- Do not use code-only marker lists to decide the destination. The rationale column must explain the AI decision in one short sentence.

## Currency

For this user's China ASA account, output bid prices in RMB. If the source CSV is USD, convert before bid calculation:

```text
RMB = USD * USD_CNY_rate
```

By default the extractor fetches `USD_CNY_rate` from the open-source `fawazahmed0/exchange-api` JSON feed:

```text
https://cdn.jsdelivr.net/npm/@fawazahmed0/currency-api@latest/v1/currencies/usd.json
```

Use `--fx-rate` for a manual USD/CNY override when needed. The legacy `--fx-divisor` override has been removed; use `--fx-rate` for real USD/CNY conversion. If the external exchange-rate source cannot be read, the extractor automatically falls back to a realistic USD/CNY rate of `6.8` (`RMB = USD * 6.8`) and records that fallback in `FX_Source`. The plan records `FX_USD_CNY_Rate` and `FX_Source`.

## Output Actions

Use these action labels:

- `可新增+AI否词`: same-text `EXACT` keyword does not exist in a running target ad group; plan an exact keyword add. Add the same term as an EXACT negative in the AI automated ad group only after the target add succeeds.
- `可新建目标组+关键词+AI否词`: the AI target assignment selected a fixed Campaign ID and proposed a target ad group name because no suitable existing ad group was found. In read-only planning, do not write. In execution mode, re-fetch campaign ad groups, create the ad group only if still absent, verify the new ID, then add the exact keyword and AI negative.
- `已存在跳过`: same-text `EXACT` keyword already exists in the selected target ad group; treat this as a duplicate extraction and do not add, update, auto-enable, or add an AI negative for this row.
- `先确认启用`: target ad group exists with fixed `Campaign_ID / AdGroup_ID` but is `PAUSED`, on hold, or otherwise not clearly running. In read-only planning, do not write, but still include the AI negative destination in the plan because this row remains executable after enabling. In explicit execution mode, this is not a manual confirmation point: auto-enable the target ad group as a prerequisite, verify by read-back, then continue the target keyword operation and AI negative workflow.
- `忽略不执行`: the keyword is outside the three fixed target campaigns, missing from AI target assignment, lacks a fixed `Campaign_ID` / proposed `目标AdGroup`, or points to an `AdGroup_ID` that the ASA API cannot read back; do not execute.
- `复核不执行`: classification is ambiguous; do not execute.

For ignored rows caused by missing AI assignment, an out-of-scope Campaign ID, or incomplete target fields, set `分类=未分配` rather than `待复核`. Reserve `待复核` for terms that AI investigated with App Store/web evidence and still found genuinely ambiguous, risky, irrelevant, or impossible to place.

Current examples for AI target analysis, not hard-coded script routing:

- `海懒健康` / `海獭健康`: `竞品词`, target existing competitor ad group `海獭健康`.
- `feelflow情绪监测`: `竞品词`, target existing competitor ad group `feel flow`.
- `联想健康生活`: `竞品词`; if no suitable existing competitor ad group exists, AI may propose a new `联想健康生活` ad group.
- `calmwatch` / `calmwatch情绪监测`: `竞品词`; if no suitable existing competitor ad group exists, AI may propose a new `calmwatch` ad group.

AI automated negative target for this account:

- Campaign: `AI Maximize Conversions`
- Campaign ID: `2142930091`
- Ad group: `Automated`
- Ad group ID: `2144406123`

## Final Result Reporting

The extractor script prints a machine-readable summary after it finishes:

```text
CSV: /path/to/output.csv
SUMMARY: /path/to/output_summary.md
TOTAL_KEYWORDS: 53
APPLE_RECOMMENDED_ROWS: 2
ACTIONS:
  可新增+AI否词: 12
```

Use this output in the user-facing final response. The Markdown summary contains the full per-keyword extraction result, so link it when the full table is too long for chat.

The per-keyword result table must include direction, not only price:

- `修改方向`: `新增`, `已存在`, `待确认启用`, `忽略`, or `复核`

The per-keyword result table and any user confirmation message must include destination, not only action:

- Target keyword destination: `目标Campaign`, `Campaign_ID`, `目标AdGroup`, `AdGroup_ID`
- AI destination rationale: `AI匹配依据`, `AI匹配置信度`
- AI negative destination for rows that will add a target exact keyword after prerequisites succeed, including `可新增+AI否词`, `可新建目标组+关键词+AI否词`, and `先确认启用`: `AI Maximize Conversions` / `2142930091` and `Automated` / `2144406123`

The per-keyword result table must also include workflow state:

- `工作流阶段`: machine-readable stage such as `blocked_target_adgroup_paused`, `target_keyword_already_exists_skipped`, or `target_keyword_missing`
- `下一步`: the immediate next required step
- `完成条件`: the complete workflow condition for that keyword

After agent-executed ASA CLI/API writes finish, produce a detailed keyword-level adjustment report, not only a high-level summary. The report must include one row per keyword in scope, including skipped rows, with these fields when available:

- `序号`, `Keyword`, `分类`
- source performance: `FX_USD_CNY_Rate`, `FX_Source`, `Cost_RMB_按汇率`, `Clicks`, `Network_Installs`, `CVR`, `CPI_RMB_按汇率`, `CPC_RMB_按汇率`
- destination: `目标Campaign`, `Campaign_ID`, `目标AdGroup`, `AdGroup_ID`
- action: `建议动作`, `实际动作` (`add`, `create_adgroup`, `auto_enable`, `skip`), and `跳过原因`
- bid: `当前Keyword_ID`, `执行前Bid_RMB`, `最终建议MaxCPTBid_RMB`, `计划AdGroup默认Bid_RMB`, `计划AdGroup默认Bid来源`, `执行后Bid_RMB`, `修改方向`
- verification: `目标关键词验证`, `AI_Negative_Campaign_ID`, `AI_Negative_AdGroup_ID`, `AI_Negative_ID`, `AI否词验证`, `Workflow_Status`

Column naming and completion signal for Feishu compatibility:

- Reuse the planning `工作流阶段` machine stage if helpful, but the execution result CSV must also carry a final `Workflow_Status` whose value marks outcome, not planning stage: use `完成` / `success` for fully verified rows, `失败` / `fail` for failed writes, and `未完成` for partially done rows. `send_feishu_report.py` reads `Workflow_Status` / `工作流状态` / `工作流阶段` for status, treats `失败` / `fail` / `未完成` as failed, and counts a row as completed when it is neither skipped nor failed and either `Workflow_Status` is a success marker or `目标关键词验证` (and `AI否词验证` when present) read back OK.
- Use `实际动作` value `create_adgroup` for rows where a new target ad group was created, `add` for keyword adds, `auto_enable` for ad group enables, and `skip` for skipped rows. These are the values the Feishu card counts for 新增关键词 / 新建广告组 / 启用广告组.

The agent, not `extract_asa_keywords.py`, saves the execution artifacts under the ASA CLI project's ignored temporary output directory:

```text
/Users/race-mini/Developer/apple-search-ads-cli/tmp/asa-process/outputs/
```

- AI target assignment CSV before writes
- destination/plan CSV before writes
- execution result CSV with one row per keyword
- execution steps CSV with one row per write/read-back step
- skipped CSV for `忽略不执行` and `复核不执行`
- Markdown keyword-level adjustment report for the user-facing final handoff
- Feishu card payload JSON if `--output-json` is used

## Feishu Notification

After the execution result CSV and Markdown report are complete, send a Feishu interactive card. Use the bundled script:

```bash
/Users/race-mini/Developer/apple-search-ads-cli/.venv/bin/python \
  /Users/race-mini/.agents/skills/asa-auto-keyword-extractor/scripts/send_feishu_report.py \
  --result-csv "/absolute/path/to/execution_result.csv" \
  --report-md "/absolute/path/to/execution_report.md" \
  --scope "AI Maximize Conversions keyword extraction" \
  --webhook-url "$FEISHU_ASA_WEBHOOK_URL" \
  --output-json "/Users/race-mini/Developer/apple-search-ads-cli/tmp/asa-process/outputs/feishu_asa_adjustment_payload.json"
```

The webhook can be passed by `--webhook-url` or environment variable `FEISHU_ASA_WEBHOOK_URL`. For this account, use the Feishu custom bot webhook the user provided in the conversation if the environment variable is not configured. Do not print the full webhook URL in final answers or logs.

The card must use `msg_type: interactive` and include:

- title: `ASA 关键词调整结果`
- execution scope and local result/report paths
- totals: keywords, completed, failed, skipped
- action counts: added keywords, created ad groups when present
- read-back verification counts: target keyword verified and AI negative verified
- target ad group distribution
- a keyword-level preview, capped to a reasonable number of rows
- a note that the full keyword-level report remains in the local CSV/Markdown

If any ASA write or read-back verification failed, still send the Feishu card, but the card must show failure/unfinished status rather than success. The final user-facing response must include the Feishu send status and the response body summary, without exposing the webhook URL.

## Execution Guardrail

When the user explicitly asks to execute any step from a plan, do not treat that step as isolated. Locate every keyword row in scope and follow the workflow state autonomously:

1. If the row is `先确认启用`, auto-enable the target ad group without asking for a separate confirmation, then verify by read-back that the same `Campaign_ID / AdGroup_ID` status is `ENABLED`. After enabling, continue the target keyword operation and AI negative keyword step in the same execution run.
2. If the row is `可新增+AI否词`, add the exact keyword automatically, then add or verify the same text as an EXACT negative in `AI Maximize Conversions / Automated` after the add succeeds.
3. If the row is `可新建目标组+关键词+AI否词`, re-fetch the fixed Campaign ID's ad groups. If normalized exact name now exists, use that ID. If absent, create the ad group with Search Match off, status `ENABLED`, and RMB `defaultBidAmount` equal to `计划AdGroup默认Bid_RMB`. Read-back verify the new ad group ID before adding the target exact keyword. Then add or verify the same text as an EXACT negative in `AI Maximize Conversions / Automated`.
4. If the row is `已存在跳过`, `忽略不执行`, `复核不执行`, points outside the three fixed target campaigns, or lacks fixed `Campaign_ID` after campaign-level ad group lookup, skip it without writing, include it in the skipped CSV/report, and state the exact reason.
5. If the user asks for a partial range, execute all executable rows in that range autonomously and report skipped rows. Do not imply the whole workflow is complete unless every row in the requested scope is either `complete` or explicitly skipped with reason.

Before execution or "next step" summary, show the destination table for the affected rows. This is an informational checkpoint, not a request for manual confirmation once the user has asked to execute:

```text
Keyword / 目标Campaign / Campaign_ID / 目标AdGroup / AdGroup_ID / 关键词动作 / AI否词Campaign / AI否词AdGroup
```

For `先确认启用`, the same destination table must identify which ad group will be enabled. For `可新建目标组+关键词+AI否词`, show the fixed Campaign ID and the planned new ad group name. If `Campaign_ID` is missing, mark the keyword `忽略不执行` instead of writing by name.

The user should not need to manually audit every workflow step. The agent using this skill is responsible for carrying the workflow state forward, auto-confirming each executable step in execution mode, and naming skipped rows. The auto-enable/autonomous execution rules apply only after the user has explicitly entered execution mode; normal extractor/planning runs remain read-only.

## Read-Back Verification

Every ASA write operation must be verified by a fresh ASA read before final response:

- After enabling a `先确认启用` ad group, call ASA again and confirm the same `Campaign_ID / AdGroup_ID` status is `ENABLED`; only then continue keyword add/update and AI negative steps for rows targeting that ad group.
- After creating an ad group, call ASA again and confirm the fixed `Campaign_ID` contains the planned ad group name with a new `AdGroup_ID`, status `ENABLED`, Search Match off, and currency `RMB`.
- After adding a target exact keyword, call ASA again and confirm the target `Campaign_ID / AdGroup_ID` contains same-text `EXACT` keyword.
- After adding an AI automated negative keyword, call ASA again and confirm `AI Maximize Conversions / Automated` contains same-text `EXACT` negative.

The final response for execution must include a verification table with:

```text
步骤 / 目标ID / 期望 / ASA回读结果 / 验证状态
```

Execution final responses must also include:

- totals: planned, executed, completed, failed, skipped, auto-enabled ad groups, added keywords, AI negatives verified
- created ad groups with `Campaign_ID`, new `AdGroup_ID`, name, `计划AdGroup默认Bid_RMB`, `计划AdGroup默认Bid来源`, and read-back status
- a compact destination recap for each affected keyword, with target campaign/ad group IDs and AI negative campaign/ad group IDs where applicable
- a keyword-level adjustment report table or link to the Markdown/CSV report if the table is too long
- skipped rows with `Keyword`, planned destination, and exact skip reason
- Feishu notification status: sent/failed/skipped, HTTP status, and response summary

If a write returns success but read-back does not confirm it, mark the workflow `未完成` and state the next diagnostic step. Do not claim success from write response alone.

## Safety

Default to read-only during planning. Do not add keywords, update bids, pause/enable keywords, create ad groups, or add negative keywords during plan generation.

After the user says execute/process/continue/下一步/一次性处理 for a plan or range, treat that as execution authorization for all executable rows in scope. Do not ask for per-keyword or per-step confirmation. Still enforce these hard stops:

- Never write by campaign/ad group name alone. Existing ad group writes require fixed `Campaign_ID` and `AdGroup_ID`; ad group creation requires fixed `Campaign_ID` and an AI-proposed `目标AdGroup`.
- Before declaring a target ad group missing, pull the AI-selected campaign's ad groups and try normalized exact name matching.
- Never create missing ad groups without an AI target assignment. Only create when the AI target assignment has one of the three fixed target `Campaign_ID` values and a proposed `目标AdGroup`, and the execution-mode re-fetch still finds no existing exact-name group.
- Use the workspace's v1-backed `SearchAdsClient`. For ad group creation and exact keyword additions, pass `currency="RMB"` to `create_ad_group` and `add_keywords`. Use `update_ad_group` for status changes and `add_ad_group_negative_keywords` for the AI destination. Verify each write with fresh reads using the same client.
- Never execute `复核不执行`; report it as skipped.
- Never execute `已存在跳过`; report it as skipped because the target ad group already contains the same-text `EXACT` keyword.
- Never add AI negative keywords until the target exact keyword add has been read-back verified.
- Never send the Feishu success card before ASA write/read-back verification is complete. If Feishu sending fails, keep the ASA result as complete but report the notification failure separately.

When explaining results, distinguish:

- extracted keyword/source performance from the automated CSV
- current same-text exact keyword bid in the target ad group
- target ad group default bid
- cost-control bid from `asa-keyword-bid-planner`
- Apple recommended bid from ASA keyword insights
- final Apple-aware staged bid
