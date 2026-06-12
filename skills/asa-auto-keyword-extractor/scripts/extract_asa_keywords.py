#!/usr/bin/env python3
"""Extract automated Apple Search Ads keywords into a read-only action plan.

This script is intentionally read-only: it fetches campaigns/ad groups/keywords
and keyword reports, then writes a CSV plan. It does not create ad groups, add
keywords, update bids, or add negative keywords.
"""

from __future__ import annotations

import argparse
import csv
import json
import math
import re
import sys
import urllib.request
from collections import Counter
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any


DEFAULT_ASA_PROJECT = Path("/Users/race-mini/Developer/apple-search-ads-cli")
DEFAULT_FX_API_URL = "https://cdn.jsdelivr.net/npm/@fawazahmed0/currency-api@latest/v1/currencies/usd.json"
DEFAULT_FX_FALLBACK_DIVISOR = 0.68
FALLBACK_DEFAULT_BID_RMB = 3.0
AI_NEGATIVE_CAMPAIGN_ID = 2142930091
AI_NEGATIVE_ADGROUP_ID = 2144406123
AI_NEGATIVE_YES = "是，仅目标精确组操作成功后添加 EXACT negative"
ENABLE_THEN_ADD_ACTION = "先确认启用"
EXECUTABLE_ACTIONS = {"可新增+AI否词", "可新建目标组+关键词+AI否词", ENABLE_THEN_ADD_ACTION}
SKIP_EXISTING_ACTION = "已存在跳过"
IGNORE_ACTION = "忽略不执行"
UNASSIGNED_CATEGORY = "未分配"
IGNORED_TARGET_SOURCES = {
    "ignored_unmanaged_campaign",
    "incomplete_ai_target_override",
    "missing_ai_target_override",
}
MANAGED_CAMPAIGNS = (
    ("中国大陆-品牌词", 2143825896),
    ("中国大陆 - 行业词 - Re", 1569166945),
    ("中国大陆 - 竞品词", 1568672500),
)
MANAGED_CAMPAIGN_IDS = {campaign_id for _name, campaign_id in MANAGED_CAMPAIGNS}
MANAGED_CAMPAIGN_NAMES_BY_ID = {campaign_id: name for name, campaign_id in MANAGED_CAMPAIGNS}
CPI_BENCHMARK_CAMPAIGNS = (
    ("行业词", 1569166945),
    ("竞品词", 1568672500),
)
BID_RULES_DIR = Path("/Users/race-mini/.agents/skills/asa-keyword-bid-planner/scripts")
sys.path.insert(0, str(BID_RULES_DIR))
import bid_rules  # noqa: E402

MIN_VALID_BID_RMB = getattr(bid_rules, "MIN_VALID_BID_RMB", 0.50)
DEFAULT_CPI_THRESHOLDS_RMB = getattr(bid_rules, "DEFAULT_CPI_THRESHOLDS_RMB", (2.00, 3.00, 4.00, 5.00))


@dataclass(frozen=True)
class Target:
    category: str
    campaign_name: str
    campaign_id: int | None
    adgroup_name: str
    adgroup_id: int | None
    default_bid: float | None
    review: bool = False
    source: str = "ai_target_override"
    rationale: str = ""
    confidence: str = ""


def t_missing_ai(keyword: str) -> Target:
    return Target(
        UNASSIGNED_CATEGORY,
        "需要 AI target assignment",
        None,
        "",
        None,
        None,
        review=True,
        source="missing_ai_target_override",
        rationale=f"{keyword} 未出现在 AI target assignment CSV 中，脚本不会自行判断目标广告组",
        confidence="",
    )


def t_ignored_unmanaged_campaign(
    *,
    keyword: str,
    campaign_name: str,
    campaign_id: int,
    adgroup_name: str,
    bid: float | None,
    rationale: str,
    confidence: str,
) -> Target:
    original_target = " / ".join(
        part for part in (campaign_name, str(campaign_id), adgroup_name) if part
    )
    reason = (
        f"{keyword} 的 AI target assignment 指向非三条固定 Campaign，已忽略该关键词；"
        f"原目标：{original_target}；允许 Campaign：{managed_campaign_list()}"
    )
    if rationale:
        reason = f"{reason}；AI原依据：{rationale}"
    return Target(
        UNASSIGNED_CATEGORY,
        "非三条固定 Campaign，已忽略",
        None,
        "",
        None,
        bid,
        review=True,
        source="ignored_unmanaged_campaign",
        rationale=reason,
        confidence=confidence,
    )


def managed_campaign_list() -> str:
    return ", ".join(f"{name}/{campaign_id}" for name, campaign_id in MANAGED_CAMPAIGNS)


def norm(text: Any) -> str:
    return re.sub(r"\s+", " ", str(text or "").strip().lower())


def norm_compact(text: Any) -> str:
    return re.sub(r"[^a-z0-9\u4e00-\u9fff]+", "", norm(text))


def clean_adgroup_candidate(name: str) -> str:
    value = str(name or "").strip()
    for prefix in ("需新建/确认 ", "需确认 "):
        if value.startswith(prefix):
            return value[len(prefix) :].strip()
    return value


def is_intish(value: Any) -> bool:
    return bool(re.fullmatch(r"\d+", str(value or "").strip()))


def to_float(value: Any) -> float | None:
    if value in (None, ""):
        return None
    try:
        return float(str(value).replace(",", "").replace("%", "").strip())
    except ValueError:
        return None


def money_amount(value: Any) -> float | None:
    if isinstance(value, dict):
        return to_float(value.get("amount"))
    return None


def percentile(values: list[float], percent: float) -> float | None:
    clean = sorted(value for value in values if math.isfinite(value) and value > 0)
    if not clean:
        return None
    if len(clean) == 1:
        return clean[0]
    position = (len(clean) - 1) * percent / 100
    lower = math.floor(position)
    upper = math.ceil(position)
    if lower == upper:
        return clean[lower]
    return clean[lower] * (upper - position) + clean[upper] * (position - lower)


def total_cpi_from_report_row(row: dict[str, Any]) -> float | None:
    total = row.get("total") or {}
    cpi = money_amount(total.get("totalAvgCPI"))
    if cpi is not None and cpi > 0:
        return cpi
    spend = money_amount(total.get("localSpend"))
    installs = to_float(total.get("totalInstalls"))
    if spend is not None and installs and installs > 0:
        return spend / installs
    return None


def fmt_money(value: float | None) -> str:
    return "" if value is None else f"{value:.2f}"


def fmt_delta(value: float | None) -> str:
    return "" if value is None else f"{value:+.2f}"


def fmt_pct(value: float | None) -> str:
    return "" if value is None else f"{value * 100:.2f}%"


def has_positive_money(value: Any) -> bool:
    amount = to_float(value)
    return amount is not None and amount > 0


def fetch_usd_cny_rate(url: str, timeout: float) -> tuple[float, str]:
    request = urllib.request.Request(
        url,
        headers={"User-Agent": "asa-auto-keyword-extractor/1.0"},
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            payload = json.loads(response.read().decode("utf-8"))
    except Exception as exc:
        raise ValueError(f"无法从外部汇率源获取 USD/CNY：{url}；错误：{exc}") from exc

    rates = payload.get("usd") or payload.get("rates") or {}
    rate = to_float(rates.get("cny") or rates.get("CNY"))
    if rate is None or rate <= 0:
        raise ValueError(f"外部汇率源未返回有效 USD/CNY：{url}")

    rate_date = payload.get("date", "")
    source = f"fawazahmed0/exchange-api {url}"
    if rate_date:
        source = f"{source} date={rate_date}"
    return rate, source


def resolve_usd_cny_rate(args: argparse.Namespace) -> tuple[float, str]:
    if args.fx_rate is not None:
        if args.fx_rate <= 0:
            raise ValueError("--fx-rate 必须大于 0")
        return args.fx_rate, "manual --fx-rate"
    if args.fx_divisor is not None:
        if args.fx_divisor <= 0:
            raise ValueError("--fx-divisor 必须大于 0")
        return 1 / args.fx_divisor, f"legacy --fx-divisor {args.fx_divisor:g}"
    try:
        return fetch_usd_cny_rate(args.fx_api_url, args.fx_timeout)
    except ValueError as exc:
        rate = 1 / DEFAULT_FX_FALLBACK_DIVISOR
        return (
            rate,
            f"fallback legacy fx_divisor={DEFAULT_FX_FALLBACK_DIVISOR:g} after external FX failure: {exc}",
        )


def bid_direction(current_bid: float | None, final_bid: float | None, action: str) -> str:
    if action == SKIP_EXISTING_ACTION:
        return "已存在"
    if action == IGNORE_ACTION:
        return "忽略"
    if action == "复核不执行":
        return "复核"
    if action == ENABLE_THEN_ADD_ACTION:
        return "待确认启用"
    if action == "可新建目标组+关键词+AI否词":
        return "新增"
    if current_bid is None:
        return "新增"
    if final_bid is None:
        return "待确认"
    delta = final_bid - current_bid
    if abs(delta) < 0.025:
        return "持平"
    return "上调" if delta > 0 else "下调"


def workflow_status(action: str, current_keyword: dict[str, Any] | None) -> tuple[str, str, str]:
    if action == SKIP_EXISTING_ACTION:
        keyword_id = (current_keyword or {}).get("id", "")
        return (
            "target_keyword_already_exists_skipped",
            f"目标广告组已存在同文本 EXACT keyword {keyword_id}，跳过本次提取",
            "无需写入；该词已在目标广告组中",
        )
    if action == "可新增+AI否词":
        return (
            "target_keyword_missing",
            "向目标广告组添加同文本 EXACT keyword；成功后添加 AI Automated EXACT negative",
            "目标广告组新增 EXACT keyword 成功，并且 AI Automated 广告组已存在同文本 EXACT negative",
        )
    if action == "可新建目标组+关键词+AI否词":
        return (
            "target_adgroup_missing_create_planned",
            "执行模式下先回读 Campaign 下 AdGroups；若仍无同名组，则自动新建目标广告组，再添加同文本 EXACT keyword 和 AI Automated EXACT negative",
            "目标广告组已创建并回读到固定 AdGroup_ID；目标 EXACT keyword 新增成功；AI Automated 广告组已存在同文本 EXACT negative",
        )
    if action == ENABLE_THEN_ADD_ACTION:
        return (
            "blocked_target_adgroup_paused",
            "执行模式下自动启用目标广告组；回读成功后重新跑本词并继续目标关键词操作与 AI 否词步骤",
            "目标广告组已启用；随后目标关键词新增成功；最后 AI Automated negative 已添加",
        )
    if action == IGNORE_ACTION:
        return (
            "ignored_unexecutable_target",
            "忽略该关键词；AI 未给出三条固定 Campaign 内的完整可执行目标",
            "无需写入；如后续需要处理，重新生成包含固定 Campaign_ID 和目标 AdGroup 的 AI target assignment",
        )
    if action == "复核不执行":
        return (
            "blocked_review",
            "人工确认分类、拼写和目标组后重新跑 extractor",
            "复核完成后进入可新增流程，或明确不处理",
        )
    return ("unknown", "人工检查该行", "人工确认完成条件")


def verification_requirement(action: str, current_keyword: dict[str, Any] | None) -> str:
    if action == SKIP_EXISTING_ACTION:
        keyword_id = (current_keyword or {}).get("id", "")
        return f"规划阶段已通过 ASA API 回读到目标 Keyword_ID {keyword_id}；执行阶段无需写入"
    if action == "可新增+AI否词":
        return "回读目标 AdGroup 是否已有同文本 EXACT keyword；再回读 AI Automated 是否已有同文本 EXACT negative"
    if action == "可新建目标组+关键词+AI否词":
        return "回读目标 Campaign 下是否已创建同名 AdGroup 并取得固定 ID；再回读该 AdGroup 是否已有同文本 EXACT keyword；最后回读 AI Automated EXACT negative"
    if action == ENABLE_THEN_ADD_ACTION:
        return "自动启用后回读目标 AdGroup status 是否为 ENABLED；然后重新跑 extractor 或回读状态并继续执行"
    if action == IGNORE_ACTION:
        return "忽略不写入，无需 ASA 回读验证"
    if action == "复核不执行":
        return "人工复核后重新跑 extractor"
    return "人工确认"


def get_field(row: dict[str, str], *names: str) -> str:
    for name in names:
        if name in row and row[name] not in ("", None):
            return row[name]
    return ""


def is_review_flag(value: Any) -> bool:
    return norm(value) in {"1", "true", "yes", "y", "是", "复核", "review"}


def target_from_override(row: dict[str, str]) -> Target | None:
    keyword = get_field(row, "Keyword", "keyword", "关键词").strip()
    if not keyword:
        return None

    category_raw = get_field(row, "分类", "Category", "category").strip()
    category = category_raw or UNASSIGNED_CATEGORY
    campaign_name = get_field(row, "目标Campaign", "Campaign", "Campaign_Name", "campaign_name").strip()
    campaign_id_raw = get_field(row, "Campaign_ID", "campaign_id", "目标Campaign_ID")
    adgroup_name = get_field(row, "目标AdGroup", "AdGroup", "AdGroup_Name", "adgroup_name").strip()
    adgroup_id_raw = get_field(row, "AdGroup_ID", "adgroup_id", "目标AdGroup_ID")
    bid = to_float(get_field(row, "默认Bid_RMB", "Default_Bid_RMB", "default_bid", "default_bid_rmb"))
    review = category == "待复核" or is_review_flag(get_field(row, "复核", "Review", "review"))
    rationale = get_field(row, "AI匹配依据", "匹配依据", "Rationale", "rationale")
    confidence = get_field(row, "置信度", "Confidence", "confidence")

    campaign_id = int(campaign_id_raw) if is_intish(campaign_id_raw) else None
    adgroup_id = int(adgroup_id_raw) if is_intish(adgroup_id_raw) else None

    if campaign_id is not None and campaign_id not in MANAGED_CAMPAIGN_IDS:
        return t_ignored_unmanaged_campaign(
            keyword=keyword,
            campaign_name=campaign_name,
            campaign_id=campaign_id,
            adgroup_name=adgroup_name,
            bid=bid,
            rationale=rationale,
            confidence=confidence,
        )
    if not campaign_name and campaign_id in MANAGED_CAMPAIGN_NAMES_BY_ID:
        campaign_name = MANAGED_CAMPAIGN_NAMES_BY_ID[campaign_id]

    source = "ai_target_override"
    if not category_raw:
        source = "incomplete_ai_target_override"
        missing_category_reason = (
            f"{keyword} 的 AI target assignment 未提供分类，脚本不会将其兜底为待复核或自行判断分类"
        )
        rationale = f"{missing_category_reason}；AI原依据：{rationale}" if rationale else missing_category_reason

    return Target(
        category=category,
        campaign_name=campaign_name,
        campaign_id=campaign_id,
        adgroup_name=adgroup_name,
        adgroup_id=adgroup_id,
        default_bid=bid,
        review=review,
        source=source,
        rationale=rationale,
        confidence=confidence,
    )


def load_target_overrides(path: Path | None) -> dict[str, Target]:
    if not path:
        return {}
    rows, _fields = read_csv(path)
    overrides: dict[str, Target] = {}
    for row in rows:
        keyword = get_field(row, "Keyword", "keyword", "关键词").strip()
        target = target_from_override(row)
        if keyword and target:
            overrides[norm(keyword)] = target
    return overrides


def parse_campaign_ids(raw: str | None) -> list[int]:
    if not raw:
        return [campaign_id for _name, campaign_id in MANAGED_CAMPAIGNS]
    ids: list[int] = []
    for item in raw.split(","):
        item = item.strip()
        if is_intish(item):
            campaign_id = int(item)
            if campaign_id not in MANAGED_CAMPAIGN_IDS:
                raise ValueError(
                    f"--inventory-campaign-ids 只能使用三条固定 Campaign：{managed_campaign_list()}"
                )
            ids.append(campaign_id)
    return ids


def export_inventory(args: argparse.Namespace) -> Path:
    client = load_client(args.asa_project)
    campaigns = {
        int(campaign["id"]): campaign
        for campaign in client.get_campaigns()
        if campaign.get("id") is not None
    }
    requested_campaign_ids = parse_campaign_ids(args.inventory_campaign_ids)
    campaign_ids = set(requested_campaign_ids)

    rows: list[dict[str, Any]] = []
    for campaign_id in sorted(campaign_ids):
        campaign = campaigns.get(campaign_id, {"id": campaign_id, "name": "", "status": ""})
        for adgroup in client.get_ad_groups(campaign_id):
            bid = adgroup.get("defaultBidAmount") or {}
            rows.append(
                {
                    "Campaign": campaign.get("name", ""),
                    "Campaign_ID": campaign_id,
                    "Campaign_Status": campaign.get("status", ""),
                    "AdGroup": adgroup.get("name", ""),
                    "AdGroup_ID": adgroup.get("id", ""),
                    "AdGroup_Status": adgroup.get("status", ""),
                    "DefaultBid_Amount": bid.get("amount", ""),
                    "DefaultBid_Currency": bid.get("currency", ""),
                    "SearchMatch": adgroup.get("automatedKeywordsOptIn", ""),
                    "PricingModel": adgroup.get("pricingModel", ""),
                    "Deleted": adgroup.get("deleted", ""),
                }
            )

    output = args.inventory_output or args.output_dir / "asa_campaign_adgroup_inventory.csv"
    output.parent.mkdir(parents=True, exist_ok=True)
    fieldnames = [
        "Campaign",
        "Campaign_ID",
        "Campaign_Status",
        "AdGroup",
        "AdGroup_ID",
        "AdGroup_Status",
        "DefaultBid_Amount",
        "DefaultBid_Currency",
        "SearchMatch",
        "PricingModel",
        "Deleted",
    ]
    with output.open("w", newline="", encoding="utf-8-sig") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(rows)
    return output


def resolve_target_adgroup(
    _keyword: str, target: Target, adgroup_meta: dict[tuple[int, int], dict[str, Any]]
) -> Target:
    if target.review or target.adgroup_id or not target.campaign_id:
        return target

    candidate = clean_adgroup_candidate(target.adgroup_name)
    if not candidate:
        return target

    candidate_key = norm_compact(candidate)
    for (campaign_id, _adgroup_id), adgroup in adgroup_meta.items():
        if int(campaign_id) != int(target.campaign_id):
            continue
        if norm_compact(adgroup.get("name")) == candidate_key:
            return replace(
                target,
                adgroup_name=adgroup.get("name") or target.adgroup_name,
                adgroup_id=int(adgroup["id"]),
                default_bid=money_amount(adgroup.get("defaultBidAmount")) or target.default_bid,
            )

    return replace(target, adgroup_name=candidate)


def load_client(asa_project: Path):
    sys.path.insert(0, str(asa_project))
    from asa_cli.api import SearchAdsClient  # type: ignore

    return SearchAdsClient()


def read_csv(path: Path) -> tuple[list[dict[str, str]], list[str]]:
    with path.open(newline="", encoding="utf-8-sig") as f:
        reader = csv.DictReader(f)
        return list(reader), list(reader.fieldnames or [])


def markdown_table(headers: list[str], rows: list[list[Any]]) -> str:
    lines = [
        "| " + " | ".join(headers) + " |",
        "| " + " | ".join(["---"] * len(headers)) + " |",
    ]
    for row in rows:
        safe = [str(value).replace("\n", " ").replace("|", "/") if value not in (None, "") else "-" for value in row]
        lines.append("| " + " | ".join(safe) + " |")
    return "\n".join(lines)


def build_summary(output_csv: Path, rows: list[dict[str, Any]], summary_output: Path) -> str:
    action_counts = Counter(row["建议动作"] for row in rows)
    category_counts = Counter(row["分类"] for row in rows)
    apple_rows = [row for row in rows if has_positive_money(row.get("AppleRecommendedBid_RMB"))]
    executable_rows = [row for row in rows if row.get("建议动作") in EXECUTABLE_ACTIONS]
    fx_rate = rows[0].get("FX_USD_CNY_Rate", "") if rows else ""
    fx_source = rows[0].get("FX_Source", "") if rows else ""
    cpi_benchmark_source = rows[0].get("CPI_Benchmark_Source", "") if rows else ""
    cpi_benchmark_rows = rows[0].get("CPI_Benchmark_Rows", "") if rows else ""
    cpi_benchmark_bands = " / ".join(
        str(value or "-")
        for value in (
            rows[0].get("CPI_Benchmark_P25_RMB") if rows else "",
            rows[0].get("CPI_Benchmark_P50_RMB") if rows else "",
            rows[0].get("CPI_Benchmark_P75_RMB") if rows else "",
            rows[0].get("CPI_Benchmark_P90_RMB") if rows else "",
        )
    )

    parts = [
        "# ASA Auto Keyword Extractor 调整计划",
        "",
        "说明：本次为只读提取和规划，未执行 ASA 后台写操作。",
        "",
        f"- 输出 CSV: `{output_csv}`",
        f"- 总关键词: {len(rows)}",
        f"- 可执行候选: {len(executable_rows)}",
        f"- Apple Recommended 命中: {len(apple_rows)}",
        f"- USD/CNY 汇率: {fx_rate or '-'}",
        f"- 汇率来源: {fx_source or '-'}",
        f"- CPI 动态分位阈值 P25/P50/P75/P90: {cpi_benchmark_bands}",
        f"- CPI 阈值来源: {cpi_benchmark_source or '-'}；样本行: {cpi_benchmark_rows or '-'}",
        "",
        "## 动作统计",
        "",
        markdown_table(["动作", "数量"], [[key, value] for key, value in action_counts.items()]),
        "",
        "## 分类统计",
        "",
        markdown_table(["分类", "数量"], [[key, value] for key, value in category_counts.items()]),
        "",
        "## Apple Recommended 命中",
        "",
    ]

    if apple_rows:
        parts.append(
            markdown_table(
                ["Keyword", "当前价", "成本控制", "Apple Rec", "最终建议", "策略"],
                [
                    [
                        row.get("Keyword"),
                        row.get("当前MaxCPTBid_RMB"),
                        row.get("成本控制建议_RMB"),
                        row.get("AppleRecommendedBid_RMB"),
                        row.get("最终建议MaxCPTBid_RMB"),
                        row.get("最终策略"),
                    ]
                    for row in apple_rows
                ],
            )
        )
    else:
        parts.append("Apple 未返回 recommended bid。")

    parts.extend(
        [
            "",
            "## 全量关键词结果",
            "",
            markdown_table(
                [
                    "#",
                    "Keyword",
                    "目标Campaign",
                    "Campaign_ID",
                    "目标AdGroup",
                    "AdGroup_ID",
                    "目标来源",
                    "AI匹配依据",
                    "当前 Keyword ID",
                    "当前价",
                    "最终建议",
                    "修改方向",
                    "动作",
                    "下一步",
                    "回读验证要求",
                ],
                [
                    [
                        idx,
                        row.get("Keyword"),
                        row.get("目标Campaign"),
                        row.get("Campaign_ID"),
                        row.get("目标AdGroup"),
                        row.get("AdGroup_ID"),
                        row.get("目标来源"),
                        row.get("AI匹配依据"),
                        row.get("当前Keyword_ID"),
                        row.get("当前MaxCPTBid_RMB"),
                        row.get("最终建议MaxCPTBid_RMB"),
                        row.get("修改方向"),
                        row.get("建议动作"),
                        row.get("下一步"),
                        row.get("回读验证要求"),
                    ]
                    for idx, row in enumerate(rows, start=1)
                ],
            ),
            "",
        ]
    )

    summary = "\n".join(parts)
    summary_output.write_text(summary, encoding="utf-8")
    return summary


def fetch_api_context(
    client: Any, keywords: list[str], targets: list[Target], report_days: int
) -> tuple[
    list[Target],
    dict[int, dict[str, Any]],
    dict[tuple[int, int], dict[str, Any]],
    dict[tuple[int, int], list[dict[str, Any]]],
    dict[tuple[int, int, str], dict[str, Any]],
]:
    campaign_ids = sorted({int(t.campaign_id) for t in targets if t.campaign_id})
    campaign_meta: dict[int, dict[str, Any]] = {}
    for campaign in client.get_campaigns():
        if campaign.get("id") is not None:
            campaign_meta[int(campaign["id"])] = campaign

    adgroup_meta: dict[tuple[int, int], dict[str, Any]] = {}
    for campaign_id in campaign_ids:
        for adgroup in client.get_ad_groups(campaign_id):
            if adgroup.get("id") is not None:
                adgroup_meta[(int(campaign_id), int(adgroup["id"]))] = adgroup

    resolved_targets = [
        resolve_target_adgroup(keyword, target, adgroup_meta)
        for keyword, target in zip(keywords, targets)
    ]

    target_pairs = sorted({(int(t.campaign_id), int(t.adgroup_id)) for t in resolved_targets if t.campaign_id and t.adgroup_id})
    keywords_by_pair: dict[tuple[int, int], list[dict[str, Any]]] = {}
    for campaign_id, adgroup_id in target_pairs:
        keywords_by_pair[(campaign_id, adgroup_id)] = client.get_keywords(campaign_id, adgroup_id, include_deleted=False)

    # Fetch reports for target ad groups; this is read-only and gives Apple Rec when available.
    report_by_key: dict[tuple[int, int, str], dict[str, Any]] = {}
    start = datetime.now() - timedelta(days=report_days)
    end = datetime.now()
    for campaign_id, adgroup_id in target_pairs:
        for row in client.get_keyword_adgroup_report(campaign_id, adgroup_id, start, end):
            meta = row.get("metadata") or {}
            keyword = norm(meta.get("keyword"))
            if keyword:
                report_by_key[(campaign_id, adgroup_id, keyword)] = row

    return resolved_targets, campaign_meta, adgroup_meta, keywords_by_pair, report_by_key


def fetch_dynamic_cpi_thresholds(
    client: Any,
    report_days: int,
) -> tuple[tuple[float, float, float, float], str, int]:
    start = datetime.now() - timedelta(days=report_days)
    end = datetime.now()
    cpi_values: list[float] = []
    source_parts: list[str] = []
    for label, campaign_id in CPI_BENCHMARK_CAMPAIGNS:
        rows = client.get_keyword_report(campaign_id, start, end)
        usable = 0
        for row in rows:
            cpi = total_cpi_from_report_row(row)
            if cpi is not None and cpi > 0:
                cpi_values.append(cpi)
                usable += 1
        source_parts.append(f"{label}/{campaign_id} rows={usable}")

    p25 = percentile(cpi_values, 25)
    p50 = percentile(cpi_values, 50)
    p75 = percentile(cpi_values, 75)
    p90 = percentile(cpi_values, 90)
    if None in (p25, p50, p75, p90):
        return (
            DEFAULT_CPI_THRESHOLDS_RMB,
            f"fallback static CPI bands; ASA benchmark rows unavailable for {report_days}d",
            len(cpi_values),
        )

    thresholds = bid_rules.normalize_cpi_thresholds([p25, p50, p75, p90])
    source = (
        f"ASA keyword reports {report_days}d P25/P50/P75/P90 from "
        f"{'; '.join(source_parts)}"
    )
    return thresholds, source, len(cpi_values)


def build_plan(args: argparse.Namespace) -> tuple[Path, Path, list[dict[str, Any]]]:
    source_rows, _source_fields = read_csv(args.input)
    keywords = [row.get("Keyword", "").strip() for row in source_rows]
    overrides = load_target_overrides(args.target_overrides)
    targets = [overrides.get(norm(keyword)) or t_missing_ai(keyword) for keyword in keywords]
    fx_rate, fx_source = resolve_usd_cny_rate(args)

    client = None
    campaign_meta: dict[int, dict[str, Any]] = {}
    adgroup_meta: dict[tuple[int, int], dict[str, Any]] = {}
    keywords_by_pair: dict[tuple[int, int], list[dict[str, Any]]] = {}
    report_by_key: dict[tuple[int, int, str], dict[str, Any]] = {}
    cpi_thresholds = DEFAULT_CPI_THRESHOLDS_RMB
    cpi_threshold_source = "fallback static CPI bands because --skip-api was used"
    cpi_threshold_rows = 0
    if not args.skip_api:
        client = load_client(args.asa_project)
        targets, campaign_meta, adgroup_meta, keywords_by_pair, report_by_key = fetch_api_context(client, keywords, targets, args.report_days)
        cpi_thresholds, cpi_threshold_source, cpi_threshold_rows = fetch_dynamic_cpi_thresholds(client, args.report_days)

    out_rows: list[dict[str, Any]] = []
    for source, target in zip(source_rows, targets):
        keyword = source.get("Keyword", "").strip()
        cost_usd = to_float(get_field(source, "Cost ($)", "Cost_USD", "Cost"))
        clicks = to_float(get_field(source, "Clicks")) or 0.0
        installs = to_float(get_field(source, "Network Installs", "Network_Installs", "Installs")) or 0.0
        cpi_usd = to_float(get_field(source, "Cost / Network Install ($)", "CPI_USD", "CPI"))
        cpc_usd = to_float(get_field(source, "CPC ($)", "CPC_USD", "CPC"))

        if cpi_usd is None and cost_usd is not None and installs > 0:
            cpi_usd = cost_usd / installs
        if cpc_usd is None and cost_usd is not None and clicks > 0:
            cpc_usd = cost_usd / clicks

        cost_rmb = cost_usd * fx_rate if cost_usd is not None else None
        cpi_rmb = cpi_usd * fx_rate if cpi_usd is not None else None
        cpc_rmb = cpc_usd * fx_rate if cpc_usd is not None else None
        cvr = installs / clicks if clicks else None

        current_keyword: dict[str, Any] | None = None
        ag_meta: dict[str, Any] = {}
        report_row: dict[str, Any] = {}
        if target.campaign_id and target.adgroup_id:
            pair = (int(target.campaign_id), int(target.adgroup_id))
            ag_meta = adgroup_meta.get(pair, {})
            for current in keywords_by_pair.get(pair, []):
                if norm(current.get("text")) == norm(keyword) and str(current.get("matchType", "")).upper() == "EXACT":
                    current_keyword = current
                    break
            report_row = report_by_key.get((pair[0], pair[1], norm(keyword)), {})
        target_adgroup_id_missing_from_api = bool(
            client and target.campaign_id and target.adgroup_id and not ag_meta
        )

        current_bid = money_amount((current_keyword or {}).get("bidAmount"))
        adgroup_default_bid = money_amount(ag_meta.get("defaultBidAmount"))
        current_status = (current_keyword or {}).get("status", "")
        current_display = (current_keyword or {}).get("keywordDisplayStatus") or (current_keyword or {}).get("displayStatus") or ""
        adgroup_status = ag_meta.get("status") or ""
        target_status = adgroup_status or ("待新建" if target.adgroup_id is None and target.campaign_id and not target.review else "待确认" if target.adgroup_id is None else "")
        target_campaign_name = target.campaign_name
        if target.campaign_id and campaign_meta.get(int(target.campaign_id)):
            target_campaign_name = campaign_meta[int(target.campaign_id)].get("name") or target_campaign_name
        target_adgroup_name = target.adgroup_name
        if ag_meta:
            target_adgroup_name = ag_meta.get("name") or target_adgroup_name

        cap = target.default_bid
        cost_bid, cost_bid_raw, cost_note = bid_rules.cost_control_bid(
            cpc_rmb=cpc_rmb,
            cpi_rmb=cpi_rmb,
            installs=installs,
            cvr=cvr,
            category=target.category,
            cap=cap,
            cpi_thresholds=cpi_thresholds,
        )

        total = report_row.get("total") or {}
        insights = report_row.get("insights") or {}
        rec = (insights.get("bidRecommendation") or {}).get("suggestedBidAmount")
        apple_rec = money_amount(rec)
        avg_cpt = money_amount(total.get("avgCPT"))
        cpa_total = money_amount(total.get("totalAvgCPI"))
        cpa_tap = money_amount(total.get("tapInstallCPI"))
        taps_30d = to_float(total.get("taps")) or 0.0
        total_installs_30d = to_float(total.get("totalInstalls")) or 0.0
        tap_installs_30d = to_float(total.get("tapInstalls")) or 0.0

        final_bid, final_strategy, final_note = bid_rules.apple_aware_bid(
            current=current_bid,
            old=cost_bid,
            apple=apple_rec,
            taps=taps_30d,
            total_installs=total_installs_30d,
            tap_installs=tap_installs_30d,
            cpa_total=cpa_total,
            cpa_tap=cpa_tap,
        )

        planned_adgroup_default_bid: float | None = None
        planned_adgroup_default_bid_source = ""
        if target.campaign_id and not target.adgroup_id and clean_adgroup_candidate(target.adgroup_name):
            if target.default_bid is not None and target.default_bid > 0:
                planned_adgroup_default_bid = max(MIN_VALID_BID_RMB, target.default_bid)
                planned_adgroup_default_bid_source = "AI target assignment 默认Bid_RMB"
                if planned_adgroup_default_bid > target.default_bid:
                    planned_adgroup_default_bid_source += f"；最低有效出价 {MIN_VALID_BID_RMB:.2f} RMB 生效"
            elif final_bid is not None and final_bid > 0:
                planned_adgroup_default_bid = max(MIN_VALID_BID_RMB, final_bid)
                planned_adgroup_default_bid_source = "asa-keyword-bid-planner 最终建议"
            else:
                planned_adgroup_default_bid = FALLBACK_DEFAULT_BID_RMB
                planned_adgroup_default_bid_source = "fallback 默认 3.00 RMB"

        skip_reason = ""
        if current_keyword:
            skip_reason = (
                f"目标广告组已存在同文本 EXACT keyword"
                f" Keyword_ID={(current_keyword or {}).get('id', '')}，忽略本次重复提取"
            )
        elif target.source == "ignored_unmanaged_campaign":
            skip_reason = target.rationale
        elif target.source in {"incomplete_ai_target_override", "missing_ai_target_override"}:
            skip_reason = target.rationale
        elif target_adgroup_id_missing_from_api:
            skip_reason = (
                f"AI target assignment 提供 AdGroup_ID={target.adgroup_id}，"
                f"但 ASA API 未在 Campaign_ID={target.campaign_id} 下回读到该广告组，忽略以避免按失效 ID 写入"
            )
        elif target.review:
            skip_reason = target.rationale or "AI target assignment 标记为待复核，需人工确认分类、拼写和目标组后再执行"
        elif not target.campaign_id:
            skip_reason = "AI target assignment 未提供三条固定 Campaign 内的 Campaign_ID，忽略该关键词"
        elif not clean_adgroup_candidate(target.adgroup_name) and not target.adgroup_id:
            skip_reason = "AI target assignment 未提供目标 AdGroup 名称或固定 AdGroup_ID，忽略该关键词"

        if target.source in IGNORED_TARGET_SOURCES:
            action = IGNORE_ACTION
            ai_negative = "否"
        elif target.review:
            action = "复核不执行"
            ai_negative = "否"
        elif target_adgroup_id_missing_from_api:
            action = IGNORE_ACTION
            ai_negative = "否"
        elif not target.adgroup_id:
            if target.campaign_id and clean_adgroup_candidate(target.adgroup_name):
                action = "可新建目标组+关键词+AI否词"
                ai_negative = AI_NEGATIVE_YES
            else:
                action = IGNORE_ACTION
                ai_negative = "否"
        elif current_keyword:
            action = SKIP_EXISTING_ACTION
            ai_negative = "否"
        elif target_status and str(target_status).upper() not in {"ENABLED", "RUNNING"}:
            action = ENABLE_THEN_ADD_ACTION
            ai_negative = AI_NEGATIVE_YES
        else:
            action = "可新增+AI否词"
            ai_negative = AI_NEGATIVE_YES

        delta = final_bid - current_bid if current_bid is not None else None
        delta_pct = delta / current_bid if current_bid and delta is not None else None
        direction = bid_direction(current_bid, final_bid, action)
        workflow_stage, next_step, completion_condition = workflow_status(action, current_keyword)
        verify_requirement = verification_requirement(action, current_keyword)

        out_rows.append(
            {
                "Keyword": keyword,
                "分类": target.category,
                "FX_USD_CNY_Rate": fmt_money(fx_rate),
                "FX_Source": fx_source,
                "Cost_USD": fmt_money(cost_usd),
                "Cost_RMB_按汇率": fmt_money(cost_rmb),
                "Clicks": int(clicks),
                "Network_Installs": int(installs),
                "CVR": fmt_pct(cvr),
                "CPI_USD": fmt_money(cpi_usd),
                "CPI_RMB_按汇率": fmt_money(cpi_rmb),
                "CPI_Benchmark_Source": cpi_threshold_source,
                "CPI_Benchmark_Rows": cpi_threshold_rows,
                "CPI_Benchmark_P25_RMB": fmt_money(cpi_thresholds[0]),
                "CPI_Benchmark_P50_RMB": fmt_money(cpi_thresholds[1]),
                "CPI_Benchmark_P75_RMB": fmt_money(cpi_thresholds[2]),
                "CPI_Benchmark_P90_RMB": fmt_money(cpi_thresholds[3]),
                "CPC_USD": fmt_money(cpc_usd),
                "CPC_RMB_按汇率": fmt_money(cpc_rmb),
                "目标Campaign": target_campaign_name,
                "Campaign_ID": target.campaign_id or "",
                "目标AdGroup": target_adgroup_name,
                "AdGroup_ID": target.adgroup_id or "",
                "映射Campaign标签": target.campaign_name,
                "映射AdGroup标签": target.adgroup_name,
                "目标AdGroup状态": target_status,
                "目标来源": target.source,
                "AI匹配依据": target.rationale,
                "AI匹配置信度": target.confidence,
                "当前Keyword_ID": (current_keyword or {}).get("id", ""),
                "当前Keyword状态": current_status,
                "当前Keyword展示状态": current_display,
                "当前MaxCPTBid_RMB": fmt_money(current_bid),
                "目标AdGroup默认Bid_RMB": fmt_money(adgroup_default_bid),
                "计划AdGroup默认Bid_RMB": fmt_money(planned_adgroup_default_bid),
                "计划AdGroup默认Bid来源": planned_adgroup_default_bid_source,
                "成本控制建议_RMB": fmt_money(cost_bid),
                "成本控制Raw_RMB": fmt_money(cost_bid_raw),
                "AppleRecommendedBid_RMB": fmt_money(apple_rec),
                "Apple30d_AvgCPT_RMB": fmt_money(avg_cpt),
                "Apple30d_AvgCPA_Total_RMB": fmt_money(cpa_total),
                "Apple30d_AvgCPA_Tap_RMB": fmt_money(cpa_tap),
                "Apple30d_Impressions": total.get("impressions", ""),
                "Apple30d_Taps": total.get("taps", ""),
                "Apple30d_TotalInstalls": total.get("totalInstalls", ""),
                "Apple30d_TapInstalls": total.get("tapInstalls", ""),
                "Apple30d_TTR": fmt_pct(total.get("ttr")),
                "Apple30d_CR_Total": fmt_pct(total.get("totalInstallRate")),
                "Apple30d_CR_Tap": fmt_pct(total.get("tapInstallRate")),
                "最终建议MaxCPTBid_RMB": fmt_money(final_bid),
                "最终建议-当前_RMB": fmt_delta(delta),
                "最终建议相对当前_%": fmt_pct(delta_pct),
                "修改方向": direction,
                "工作流阶段": workflow_stage,
                "下一步": next_step,
                "完成条件": completion_condition,
                "回读验证要求": verify_requirement,
                "最终策略": final_strategy,
                "建议动作": action,
                "跳过原因": skip_reason,
                "AI_Negative": ai_negative,
                "AI_Negative_Campaign_ID": AI_NEGATIVE_CAMPAIGN_ID if ai_negative == AI_NEGATIVE_YES else "",
                "AI_Negative_AdGroup_ID": AI_NEGATIVE_ADGROUP_ID if ai_negative == AI_NEGATIVE_YES else "",
                "估算说明": cost_note,
                "最终说明": final_note,
            }
        )

    args.output_dir.mkdir(parents=True, exist_ok=True)
    if args.output:
        output = args.output
    else:
        stem = args.input.stem
        output = args.output_dir / f"{stem}_asa_keyword_plan_apple_aware.csv"

    fieldnames = list(out_rows[0].keys()) if out_rows else []
    with output.open("w", newline="", encoding="utf-8-sig") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(out_rows)

    summary_output = args.summary_output or output.with_name(f"{output.stem}_summary.md")
    build_summary(output, out_rows, summary_output)

    return output, summary_output, out_rows


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Extract automated ASA keywords into a read-only target ad group action plan.")
    parser.add_argument("--input", type=Path, help="Source ASA keyword CSV export.")
    parser.add_argument("--asa-project", type=Path, default=DEFAULT_ASA_PROJECT, help="apple-search-ads-cli project path.")
    parser.add_argument("--output-dir", type=Path, default=DEFAULT_ASA_PROJECT / "tmp" / "asa-process" / "outputs", help="Directory for output CSV.")
    parser.add_argument("--output", type=Path, help="Explicit output CSV path.")
    parser.add_argument("--summary-output", type=Path, help="Explicit Markdown summary output path.")
    parser.add_argument("--target-overrides", type=Path, help="AI-generated target assignment CSV. Columns: Keyword, 分类, Campaign_ID, 目标AdGroup, optional AdGroup_ID/默认Bid_RMB, AI匹配依据.")
    parser.add_argument("--export-inventory", action="store_true", help="Read-only export of current campaign/ad group inventory for AI target analysis.")
    parser.add_argument("--inventory-output", type=Path, help="Explicit campaign/ad group inventory CSV path.")
    parser.add_argument(
        "--inventory-campaign-ids",
        help="Comma-separated campaign IDs to export. Limited to the fixed brand/industry/competitor campaigns.",
    )
    parser.add_argument("--fx-rate", type=float, help="Manual USD to CNY rate override. When set, RMB = USD * fx_rate.")
    parser.add_argument("--fx-api-url", default=DEFAULT_FX_API_URL, help="External open-source USD exchange-rate JSON URL. Falls back to legacy fx_divisor=0.68 if unreadable.")
    parser.add_argument("--fx-timeout", type=float, default=10.0, help="Seconds to wait for the external FX API.")
    parser.add_argument("--fx-divisor", type=float, help="Legacy override. When set, RMB = USD / fx_divisor.")
    parser.add_argument("--report-days", type=int, default=30, help="Lookback window for ASA keyword reports.")
    parser.add_argument("--skip-api", action="store_true", help="Do not read ASA API; build from CSV and AI target assignment only.")
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    if args.export_inventory:
        try:
            output = export_inventory(args)
        except ValueError as exc:
            print(f"ERROR: {exc}", file=sys.stderr)
            return 2
        print(f"INVENTORY: {output}")
        return 0
    if not args.input:
        print("ERROR: --input is required unless --export-inventory is used.", file=sys.stderr)
        return 2
    if not args.target_overrides:
        print(
            "ERROR: --target-overrides is required for normal planning. "
            "Run --export-inventory first, let AI create target assignments, then rerun with --target-overrides. "
            "The script no longer has script-side target routing.",
            file=sys.stderr,
        )
        return 2
    try:
        output, summary_output, rows = build_plan(args)
    except ValueError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    action_counts = Counter(row["建议动作"] for row in rows)
    apple_count = sum(1 for row in rows if has_positive_money(row.get("AppleRecommendedBid_RMB")))
    fx_rate = rows[0].get("FX_USD_CNY_Rate", "") if rows else ""
    fx_source = rows[0].get("FX_Source", "") if rows else ""
    print(f"CSV: {output}")
    print(f"SUMMARY: {summary_output}")
    print(f"TOTAL_KEYWORDS: {len(rows)}")
    print(f"FX_USD_CNY_RATE: {fx_rate}")
    print(f"FX_SOURCE: {fx_source}")
    print(f"APPLE_RECOMMENDED_ROWS: {apple_count}")
    print("ACTIONS:")
    for action, count in action_counts.items():
        print(f"  {action}: {count}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
