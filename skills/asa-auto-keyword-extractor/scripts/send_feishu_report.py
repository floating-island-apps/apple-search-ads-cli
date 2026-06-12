#!/usr/bin/env python3
"""Send an ASA keyword execution report to a Feishu custom bot webhook."""

from __future__ import annotations

import argparse
import csv
import json
import os
import sys
import urllib.error
import urllib.request
from collections import Counter
from datetime import datetime
from pathlib import Path
from typing import Any


def read_csv(path: Path) -> list[dict[str, str]]:
    with path.open(newline="", encoding="utf-8-sig") as f:
        return list(csv.DictReader(f))


def first(row: dict[str, str], *names: str) -> str:
    for name in names:
        value = row.get(name)
        if value not in (None, ""):
            return str(value)
    return ""


def ok(value: str) -> bool:
    return str(value or "").strip().lower() in {"ok", "true", "yes", "success", "complete", "completed", "完成", "成功"}


def md_escape(value: Any) -> str:
    return str(value if value is not None else "").replace("|", "/").replace("\n", " ").strip()


def status_text(row: dict[str, str]) -> str:
    return first(row, "Workflow_Status", "工作流状态", "工作流阶段", "Workflow")


def is_skip(row: dict[str, str]) -> bool:
    return (first(row, "Keyword_Action", "实际动作") or "").lower() == "skip"


def is_failed(row: dict[str, str]) -> bool:
    status = status_text(row).lower()
    return "fail" in status or "失败" in status or "未完成" in status


def is_complete(row: dict[str, str]) -> bool:
    if is_skip(row) or is_failed(row):
        return False
    if ok(first(row, "Workflow_Status", "工作流状态")):
        return True
    target_verified = first(row, "Target_Verified", "目标关键词验证")
    negative_verified = first(row, "AI_Negative_Verified", "AI否词验证")
    return ok(target_verified) and (not negative_verified or ok(negative_verified))


def summarize(rows: list[dict[str, str]]) -> dict[str, Any]:
    action_counts = Counter(first(row, "Keyword_Action", "实际动作", "建议动作") or "unknown" for row in rows)
    status_counts = Counter(status_text(row) or "unknown" for row in rows)
    target_ok = sum(1 for row in rows if ok(first(row, "Target_Verified", "目标关键词验证")))
    negative_ok = sum(1 for row in rows if ok(first(row, "AI_Negative_Verified", "AI否词验证")))
    complete = sum(1 for row in rows if is_complete(row))
    failed = sum(1 for row in rows if is_failed(row))
    skipped = sum(1 for row in rows if is_skip(row))

    group_counts = Counter()
    for row in rows:
        campaign = first(row, "Target_Campaign", "目标Campaign") or "-"
        adgroup = first(row, "Target_AdGroup", "目标AdGroup") or "-"
        group_counts[f"{campaign} / {adgroup}"] += 1

    return {
        "total": len(rows),
        "complete": complete,
        "failed": failed,
        "skipped": skipped,
        "target_ok": target_ok,
        "negative_ok": negative_ok,
        "action_counts": action_counts,
        "status_counts": status_counts,
        "group_counts": group_counts,
    }


def field(label: str, value: Any) -> dict[str, Any]:
    return {"is_short": True, "text": {"tag": "lark_md", "content": f"**{label}**\n{value}"}}


def keyword_preview(rows: list[dict[str, str]], limit: int) -> str:
    if not rows:
        return "无关键词行。"

    lines: list[str] = []
    for row in rows[:limit]:
        index = first(row, "序号", "#") or str(len(lines) + 1)
        keyword = md_escape(first(row, "Keyword", "关键词"))
        action = md_escape(first(row, "Keyword_Action", "实际动作", "建议动作"))
        campaign = md_escape(first(row, "Target_Campaign", "目标Campaign"))
        adgroup = md_escape(first(row, "Target_AdGroup", "目标AdGroup"))
        expected = md_escape(first(row, "Expected_Bid_RMB", "最终建议MaxCPTBid_RMB", "最终建议"))
        readback = md_escape(first(row, "Readback_Bid_RMB", "执行后Bid_RMB", "当前价"))
        target_verified = first(row, "Target_Verified", "目标关键词验证")
        negative_verified = first(row, "AI_Negative_Verified", "AI否词验证")
        badge = "[OK]" if ok(target_verified) and (not negative_verified or ok(negative_verified)) else "[CHECK]"
        bid_text = f"¥{expected}" if expected else "-"
        if readback and readback != expected:
            bid_text = f"¥{expected} / 回读 ¥{readback}"
        lines.append(f"{index}. {badge} **{keyword}** · {action} · {campaign} / {adgroup} · {bid_text}")

    if len(rows) > limit:
        lines.append(f"... 其余 {len(rows) - limit} 行见完整报告。")
    return "\n".join(lines)


def group_preview(group_counts: Counter[str], limit: int = 8) -> str:
    if not group_counts:
        return "无目标组分布。"
    lines = [f"- {md_escape(name)}：{count}" for name, count in group_counts.most_common(limit)]
    if len(group_counts) > limit:
        lines.append(f"- 其他目标组：{sum(count for _name, count in group_counts.most_common()[limit:])}")
    return "\n".join(lines)


def build_card(args: argparse.Namespace, rows: list[dict[str, str]]) -> dict[str, Any]:
    summary = summarize(rows)
    status_template = "green" if summary["failed"] == 0 else "red"
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    action_counts = summary["action_counts"]

    fields = [
        field("关键词总数", summary["total"]),
        field("完成", summary["complete"]),
        field("失败", summary["failed"]),
        field("跳过", summary["skipped"]),
        field("新增关键词", action_counts.get("add", 0)),
        field("新建广告组", action_counts.get("create_adgroup", 0) + action_counts.get("create_ad_group", 0)),
        field("启用广告组", action_counts.get("auto_enable", 0) + action_counts.get("enable_adgroup", 0)),
        field("目标关键词验证", summary["target_ok"]),
        field("AI 否词验证", summary["negative_ok"]),
    ]

    source_lines = [f"**时间**：{now}"]
    if args.scope:
        source_lines.append(f"**范围**：{md_escape(args.scope)}")
    source_lines.append(f"**结果 CSV**：`{args.result_csv}`")
    if args.report_md:
        source_lines.append(f"**完整报告**：`{args.report_md}`")

    card = {
        "config": {"wide_screen_mode": True},
        "header": {
            "template": status_template,
            "title": {"tag": "plain_text", "content": args.title},
        },
        "elements": [
            {"tag": "div", "text": {"tag": "lark_md", "content": "\n".join(source_lines)}},
            {"tag": "div", "fields": fields},
            {"tag": "hr"},
            {"tag": "div", "text": {"tag": "lark_md", "content": "**目标组分布**\n" + group_preview(summary["group_counts"])}},
            {"tag": "div", "text": {"tag": "lark_md", "content": "**关键词明细预览**\n" + keyword_preview(rows, args.preview_limit)}},
            {"tag": "note", "elements": [{"tag": "plain_text", "content": "飞书仅展示摘要和预览；完整关键词级结果以本地 CSV/Markdown 为准。"}]},
        ],
    }
    return {"msg_type": "interactive", "card": card}


def post_json(url: str, payload: dict[str, Any]) -> tuple[int, str]:
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    request = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json"}, method="POST")
    with urllib.request.urlopen(request, timeout=20) as response:
        body = response.read().decode("utf-8", errors="replace")
        return response.status, body


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Send ASA keyword adjustment result as a Feishu interactive card.")
    parser.add_argument("--result-csv", required=True, type=Path, help="Execution result CSV or plan CSV.")
    parser.add_argument("--report-md", type=Path, help="Full Markdown report path to show in the card.")
    parser.add_argument("--webhook-url", default=os.environ.get("FEISHU_ASA_WEBHOOK_URL"), help="Feishu custom bot webhook URL. Defaults to FEISHU_ASA_WEBHOOK_URL.")
    parser.add_argument("--title", default="ASA 关键词调整结果", help="Card title.")
    parser.add_argument("--scope", default="", help="Human-readable execution scope, e.g. AI Maximize Conversions remaining keywords.")
    parser.add_argument("--preview-limit", type=int, default=20, help="Max keyword rows shown in the card preview.")
    parser.add_argument("--dry-run", action="store_true", help="Print card JSON without sending.")
    parser.add_argument("--output-json", type=Path, help="Save generated Feishu payload JSON.")
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    rows = read_csv(args.result_csv)
    payload = build_card(args, rows)

    if args.output_json:
        args.output_json.parent.mkdir(parents=True, exist_ok=True)
        args.output_json.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")

    if args.dry_run:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0

    if not args.webhook_url:
        print("ERROR: --webhook-url or FEISHU_ASA_WEBHOOK_URL is required.", file=sys.stderr)
        return 2

    try:
        status, body = post_json(args.webhook_url, payload)
    except urllib.error.HTTPError as exc:
        print(f"ERROR: Feishu webhook HTTP {exc.code}: {exc.read().decode('utf-8', errors='replace')}", file=sys.stderr)
        return 1
    except urllib.error.URLError as exc:
        print(f"ERROR: Feishu webhook request failed: {exc}", file=sys.stderr)
        return 1

    print(f"FEISHU_STATUS: {status}")
    print(f"FEISHU_RESPONSE: {body}")
    try:
        parsed = json.loads(body)
    except json.JSONDecodeError:
        parsed = {}
    response_code = parsed.get("code", parsed.get("StatusCode")) if isinstance(parsed, dict) else None
    if response_code not in (None, 0):
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
