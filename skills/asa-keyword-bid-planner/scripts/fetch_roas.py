#!/usr/bin/env python3
"""Fetch SearchAds keyword D30 ROAS rows from Metabase card 63."""

from __future__ import annotations

import argparse
import csv
import json
import os
import sys
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

DEFAULT_BASE_URL = "https://bi.trygrowapp.com"
DEFAULT_CARD_ID = 63
DEFAULT_OUT_DIR = "outputs"
DEFAULT_ROAS_GOAL = 0.80

SCRIPT_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPT_DIR))
import bid_rules  # noqa: E402


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=(
            "Fetch SearchAds keyword D30 ROAS rows from Metabase card 63. "
            "When --cost-min is omitted, the card SQL uses its default cost > 20 filter."
        )
    )
    parser.add_argument("--base-url", default=DEFAULT_BASE_URL)
    parser.add_argument("--card-id", type=int, default=DEFAULT_CARD_ID)
    parser.add_argument("--key-file", default=".metabase")
    parser.add_argument("--cost-min", type=float)
    parser.add_argument(
        "--date-filter",
        help="Optional Metabase date filter for search_ads_date, e.g. past30days~.",
    )
    parser.add_argument("--out-dir", default=DEFAULT_OUT_DIR)
    parser.add_argument("--csv", dest="csv_name")
    parser.add_argument("--json", dest="json_name")
    parser.add_argument("--limit", type=int, default=20)
    return parser.parse_args()


def load_api_key(key_file: str) -> str:
    env_key = os.environ.get("METABASE_API_KEY", "").strip()
    if env_key:
        return env_key

    path = Path(key_file)
    if not path.exists():
        raise SystemExit(
            f"Missing Metabase API key. Set METABASE_API_KEY or create {path.resolve()}."
        )

    key = path.read_text(encoding="utf-8").strip()
    if not key:
        raise SystemExit(f"Metabase API key file is empty: {path.resolve()}")
    return key


def request_json(
    method: str,
    url: str,
    api_key: str,
    payload: dict[str, Any] | None = None,
    timeout: int = 60,
) -> Any:
    headers = {"X-API-Key": api_key}
    body: bytes | None = None
    if payload is not None:
        headers["Content-Type"] = "application/json"
        body = json.dumps(payload).encode("utf-8")

    request = urllib.request.Request(url, data=body, headers=headers, method=method)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return json.loads(response.read())
    except urllib.error.HTTPError as exc:
        message = exc.read().decode("utf-8", "replace")
        raise SystemExit(f"Metabase request failed: HTTP {exc.code}: {message}") from exc


def parameter_payload(args: argparse.Namespace) -> dict[str, Any]:
    parameters: list[dict[str, Any]] = []
    if args.date_filter:
        parameters.append(
            {
                "type": "date/range",
                "target": ["dimension", ["template-tag", "search_ads_date"]],
                "value": args.date_filter,
            }
        )
    if args.cost_min is not None:
        parameters.append(
            {
                "type": "number/=",
                "target": ["variable", ["template-tag", "cost_min"]],
                "value": args.cost_min,
            }
        )
    return {"parameters": parameters} if parameters else {}


def to_float(value: Any) -> float | None:
    if value in (None, ""):
        return None
    try:
        return float(str(value).replace(",", "").strip())
    except ValueError:
        return None


def summarize(rows: list[dict[str, Any]]) -> dict[str, Any]:
    total_cost = sum(to_float(row.get("cost ($)")) or 0 for row in rows)
    total_revenue = sum(to_float(row.get("attributed_revenue ($)")) or 0 for row in rows)
    roas_values = [to_float(row.get("roas")) for row in rows]
    usable_roas = [value for value in roas_values if value is not None]
    maturity_confidences = [
        bid_rules.roas_maturity_confidence(row.get("cohort_age_days"))[0] for row in rows
    ]
    return {
        "row_count": len(rows),
        "total_cost": total_cost,
        "total_attributed_revenue": total_revenue,
        "weighted_roas": total_revenue / total_cost if total_cost else None,
        "roas_below_goal_rows": sum(1 for value in usable_roas if value < DEFAULT_ROAS_GOAL),
        "roas_at_or_above_goal_rows": sum(
            1 for value in usable_roas if value >= DEFAULT_ROAS_GOAL
        ),
        "roas_full_maturity_rows": sum(1 for value in maturity_confidences if value >= 1.0),
        "roas_directional_maturity_rows": sum(
            1 for value in maturity_confidences if 0.8 <= value < 1.0
        ),
        "roas_immature_or_missing_rows": sum(
            1 for value in maturity_confidences if value < 0.8
        ),
    }


def default_csv_name(args: argparse.Namespace) -> str:
    cost_part = "card_default_cost_gt20" if args.cost_min is None else f"cost_min{args.cost_min:g}"
    cost_part = cost_part.replace(".", "_")
    date_part = args.date_filter.replace("~", "").replace("/", "-") if args.date_filter else "all_dates"
    return f"metabase_card{args.card_id}_searchads_d30_roas_{date_part}_{cost_part}.csv"


def write_outputs(
    rows: list[dict[str, Any]],
    args: argparse.Namespace,
    summary: dict[str, Any],
) -> tuple[Path | None, Path | None]:
    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    csv_path: Path | None = out_dir / (args.csv_name or default_csv_name(args))
    json_path: Path | None = out_dir / args.json_name if args.json_name else None

    if rows and csv_path:
        with csv_path.open("w", newline="", encoding="utf-8") as handle:
            writer = csv.DictWriter(handle, fieldnames=list(rows[0].keys()))
            writer.writeheader()
            writer.writerows(rows)
    elif csv_path:
        csv_path.write_text("", encoding="utf-8")

    if json_path:
        json_path.write_text(
            json.dumps({"summary": summary, "rows": rows}, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )

    return csv_path.resolve() if csv_path else None, json_path.resolve() if json_path else None


def print_preview(rows: list[dict[str, Any]], limit: int) -> None:
    columns = [
        "keyword",
        "cohort_age_days",
        "cost ($)",
        "attributed_revenue ($)",
        "roas",
        "gross_roas",
        "installs",
        "trial_events",
        "trial_rate",
    ]
    print("\t".join(columns))
    for row in rows[: max(limit, 0)]:
        print("\t".join(str(row.get(column, "")) for column in columns))


def main() -> int:
    args = parse_args()
    base_url = args.base_url.rstrip("/")
    api_key = load_api_key(args.key_file)

    card = request_json("GET", f"{base_url}/api/card/{args.card_id}", api_key, timeout=30)
    card_name = card.get("name", f"card {args.card_id}")
    payload = parameter_payload(args)
    rows = request_json(
        "POST",
        f"{base_url}/api/card/{args.card_id}/query/json",
        api_key,
        payload=payload,
        timeout=90,
    )
    if not isinstance(rows, list):
        raise SystemExit(f"Expected a list of rows, got {type(rows).__name__}")

    summary = summarize(rows)
    csv_path, json_path = write_outputs(rows, args, summary)

    print(f"card_name: {card_name}")
    print(f"card_id: {args.card_id}")
    print(f"date_filter: {args.date_filter or 'card_default_all_dates'}")
    print(
        "cost_min: "
        + ("card_default_cost_gt20" if args.cost_min is None else f"{args.cost_min:g}")
    )
    print(f"roas_goal: {DEFAULT_ROAS_GOAL:.2f}")
    print(f"row_count: {summary['row_count']}")
    print(f"total_cost: {summary['total_cost']:.4f}")
    print(f"total_attributed_revenue: {summary['total_attributed_revenue']:.4f}")
    weighted = summary["weighted_roas"]
    print("weighted_roas: " + (f"{weighted:.6f}" if weighted is not None else "null"))
    print(f"roas_below_goal_rows: {summary['roas_below_goal_rows']}")
    print(f"roas_at_or_above_goal_rows: {summary['roas_at_or_above_goal_rows']}")
    print(f"roas_full_maturity_rows: {summary['roas_full_maturity_rows']}")
    print(f"roas_directional_maturity_rows: {summary['roas_directional_maturity_rows']}")
    print(f"roas_immature_or_missing_rows: {summary['roas_immature_or_missing_rows']}")
    if csv_path:
        print(f"csv_path: {csv_path}")
    if json_path:
        print(f"json_path: {json_path}")
    if rows and args.limit:
        print_preview(rows, args.limit)
    return 0


if __name__ == "__main__":
    sys.exit(main())
