"""Verify v1 wire contracts while exercising the existing CLI client methods."""

from datetime import datetime, timezone
from unittest.mock import Mock

import pytest
from typer.testing import CliRunner

from asa_cli.api import SearchAdsClient, report_window
from asa_cli.config import AppConfig, Credentials, MatchType
from asa_cli.main import app


@pytest.fixture
def client():
    creds = Credentials(org_id=10, ad_account_id=20, client_id="fake", team_id="fake",
                        key_id="fake", private_key_path="fake")
    config = AppConfig(app_id=789, app_name="Example")
    return SearchAdsClient(creds, config)


@pytest.fixture
def send(client):
    client.platform.send = Mock()
    return client.platform.send


def test_account_discovery_only_uses_a_matching_acl(client, monkeypatch):
    monkeypatch.delenv("ASA_AD_ACCOUNT_ID", raising=False)
    client.credentials.ad_account_id = None
    response = {"result": {"acls": [
        {"adAccount": {"id": 90, "orgId": 9}},
        {"adAccount": {"id": 85, "orgId": 10}},
    ]}}
    client._platform_request = Mock(return_value=response)
    assert client.ad_account_id == 85
    assert client.ad_account_id == 85
    client._platform_request.assert_called_once_with("GET", "/acls", scope=None)


def test_ambiguous_account_discovery_requires_explicit_selection(client, monkeypatch):
    monkeypatch.delenv("ASA_AD_ACCOUNT_ID", raising=False)
    client.credentials.ad_account_id = None
    client._platform_request = Mock(return_value={"result": {"acls": [
        {"adAccount": {"id": 85, "orgId": 10}},
        {"adAccount": {"id": 86, "orgId": 10}},
    ]}})
    with pytest.raises(ValueError, match="ASA_AD_ACCOUNT_ID"):
        _ = client.ad_account_id


def test_create_campaign_uses_v1_promoted_object_and_daily_budget(client, send):
    send.return_value = {"result": {"id": 3, "promotedObjectId": "789"}}
    assert client.create_campaign("Campaign", countries=["US"], daily_budget=50)["adamId"] == 789
    method, path, body = send.call_args.args
    assert (method, path) == ("POST", "/campaigns")
    assert body["adAccountId"] == 20
    assert body["dailyBudget"] == {"value": {"amount": "50", "currency": "USD"}}
    assert body["targeting"] == {
        "countryOrRegion": {"include": ["US"]},
        "supplyPlacement": {"include": ["APPSTORE_SEARCH_RESULTS"]},
        "supplySource": {"include": ["APPSTORE"]},
    }
    assert body["promotedObjectId"] == "789"


def test_create_ad_group_preserves_rmb_and_search_match(client, send):
    bid = {"amount": "1.6", "currency": "RMB"}
    send.return_value = {"result": {
        "id": 4, "campaignId": 3, "status": "ENABLED",
        "automatedKeywordsOptIn": False, "bidStrategy": {"bid": bid},
    }}
    created = client.create_ad_group(3, "Stress", 1.6, currency="RMB")
    assert created["defaultBidAmount"] == bid
    method, path, body = send.call_args.args
    assert (method, path) == ("POST", "/adgroups")
    assert body["campaignId"] == 3
    assert body["pricingModel"] == "CPT"
    assert body["bidStrategy"]["bid"] == bid
    assert body["automatedKeywordsOptIn"] is False


def test_cli_bid_update_uses_v1_and_verifies_original_parents(client, send, monkeypatch):
    bid = {"amount": "1.5", "currency": "RMB"}
    record = {"id": 5, "campaignId": 3, "adGroupId": 4, "status": "ENABLED", "bid": bid}
    send.side_effect = [{"result": record}, {"result": record}]
    monkeypatch.setattr("asa_cli.commands.keywords.load_credentials", lambda: client.credentials)
    monkeypatch.setattr("asa_cli.commands.keywords.SearchAdsClient", lambda credentials: client)

    result = CliRunner().invoke(app, [
        "keywords", "update-bid", "--campaign", "3", "--ad-group", "4",
        "--keyword", "5", "--bid", "1.5", "--currency", "RMB",
    ])
    assert result.exit_code == 0, result.output
    assert [item.args[:2] for item in send.call_args_list] == [
        ("GET", "/keywords/5"), ("PUT", "/keywords/5"),
    ]
    assert send.call_args.args[2] == {"bid": bid}


def test_wrong_ad_group_prevents_global_keyword_update(client, send):
    send.return_value = {"result": {"id": 5, "campaignId": 3, "adGroupId": 99}}
    assert client.update_keyword_bid(3, 4, 5, 1.5, "RMB") is None
    assert send.call_count == 1
    assert send.call_args.args[:2] == ("GET", "/keywords/5")


def test_bulk_create_maps_partial_results_by_correlation_id_and_preserves_rmb(client, send):
    bid = {"amount": "1.6", "currency": "RMB"}
    send.side_effect = [
        {"result": {"id": 4, "campaignId": 3}},
        {"result": [
            {"correlationId": 1, "success": False, "error": {"code": "DUPLICATE_KEYWORD"}},
            {"correlationId": 0, "success": True, "result": {
                "id": 9, "adGroupId": 4, "text": "health", "status": "ENABLED", "bid": bid,
            }},
        ]},
        {"result": [{"id": 9, "adGroupId": 4, "text": "health", "status": "ENABLED", "bid": bid}]},
    ]
    added, errors = client.add_keywords(3, 4, ["health", "workout"], MatchType.EXACT, 1.6, "RMB")
    assert added[0]["bidAmount"] == bid
    assert added[0]["status"] == "ACTIVE"
    assert errors[0]["messageCode"] == "DUPLICATE_KEYWORD"
    method, path, body = send.call_args.args
    assert (method, path) == ("POST", "/keywords/bulk-create")
    assert body["allowPartialSuccess"] is True
    assert body["items"][0] == {"correlationId": 0, "data": {
        "adGroupId": 4, "text": "health", "matchType": "EXACT", "bid": bid,
    }}
    assert client.get_keywords(3, 4)[0]["id"] == 9


def test_ad_group_negative_keyword_create_and_readback(client, send):
    result = {"id": 7, "adGroupId": 4, "campaignId": 3, "text": "health", "matchType": "EXACT"}
    send.side_effect = [
        {"result": {"id": 4, "campaignId": 3}},
        {"result": [{"correlationId": 0, "success": True, "result": result}]},
        {"result": [result]},
    ]
    assert client.add_ad_group_negative_keywords(3, 4, ["health"])[0]["id"] == 7
    assert send.call_args.args[:2] == ("POST", "/negative-keywords/bulk-create")
    assert send.call_args.args[2]["items"][0]["data"] == {
        "adGroupId": 4, "text": "health", "matchType": "EXACT",
    }
    assert client.get_ad_group_negative_keywords(3, 4)[0]["id"] == 7


def test_missing_bulk_response_item_is_a_failure(client, send):
    send.side_effect = [
        {"result": {"id": 5, "campaignId": 3, "adGroupId": 4}},
        {"result": []},
    ]
    assert client.delete_keywords(3, 4, [5]) is False


def test_keyword_report_paginates_and_normalizes_report_rows(client, send):
    row = {
        "metadata": {"id": 7, "text": "health", "status": "ENABLED", "matchType": "EXACT"},
        "totalMetrics": {"cpt": {"amount": "1.5", "currency": "RMB"}, "totalInstalls": 3},
        "insights": {"bidRecommendation": {"suggestedBidAmount": 1.6}},
    }
    new_row = {**row, "metadata": {**row["metadata"], "id": 8}}
    send.side_effect = [
        {"result": {"rows": [item]}, "pagination": {"totalCount": 2}} for item in (row, new_row)
    ]
    outputs = client.get_keyword_adgroup_report(3, 4, datetime(2026, 11, 1), datetime(2026, 11, 15))
    assert [item["metadata"]["keywordId"] for item in outputs] == [7, 8]
    assert outputs[0]["metadata"]["keywordStatus"] == "ACTIVE"
    assert outputs[0]["total"]["avgCPT"] == row["totalMetrics"]["cpt"]
    assert outputs[0]["insights"] == row["insights"]
    method, path, body = send.call_args.args
    assert (method, path) == ("POST", "/reports/apps/keywords/query")
    assert body["pagination"]["offset"] == 1
    assert body["timeRange"] == {
        "start": "2026-11-01", "end": "2026-11-15", "timeZone": "UTC", "granularity": "DAILY",
    }
    assert body["filters"] == [
        {"field": "campaignId", "operator": "EQUALS", "value": "3"},
        {"field": "adGroupId", "operator": "EQUALS", "value": "4"},
    ]


def test_shared_budget_creation_sets_org_scope_and_billing_details(client, send):
    send.return_value = {"result": {"id": 3}}
    assert client.create_budget_order(
        "Example", 500, "2026-12-01", "2026-12-31", primaryBuyerName="Test",
        primaryBuyerEmail="test@example.com", billingEmail="billing@example.com",
    )["id"] == 3
    method, path, body = send.call_args.args
    assert (method, path) == ("POST", "/shared-budgets")
    assert send.call_args.kwargs["scope"] == "org"
    assert body["startTime"] == "2026-12-01T00:00:00Z"
    assert body["adAccountIds"] == [20]
    assert body["invoiceDetail"]["billingEmail"] == "billing@example.com"


def test_find_keyword_substring_is_case_insensitive_across_pages(client, send):
    send.side_effect = [
        {"result": [{"id": 1, "text": "fitness"}], "pagination": {"totalCount": 2}},
        {"result": [{"id": 2, "text": "Heart Health"}], "pagination": {"totalCount": 2}},
    ]
    result = client.find_targeting_keywords(3, [
        {"field": "text", "operator": "CONTAINS", "values": ["HEALTH"]},
    ])
    assert [row["id"] for row in result] == [2]
    assert [c.args[2]["pagination"]["offset"] for c in send.call_args_list] == [0, 1]
    assert send.call_args.args[2]["filters"] == [
        {"field": "campaignId", "operator": "EQUALS", "value": "3"},
    ]


def test_geo_targeting_updates_v1_campaign_country_filter(client, send):
    send.return_value = {"result": {"id": 3, "targeting": {"countryOrRegion": {"include": ["CN"]}}}}
    assert client.update_campaign_countries(3, ["CN"])["countriesOrRegions"] == ["CN"]
    assert send.call_args.args == (
        "PUT", "/campaigns/3", {"targeting": {"countryOrRegion": {"include": ["CN"]}}},
    )


def test_bulk_bid_updates_preserve_order_and_correlation(client, send):
    send.side_effect = [
        {"result": [{"id": item_id, "campaignId": 3, "adGroupId": 4} for item_id in (5, 6)]},
        {"result": [
            {"correlationId": str(index), "success": True, "result": {"id": item_id}}
            for index, item_id in ((1, 6), (0, 5))
        ]},
    ]
    bids = [
        {"id": 5, "bidAmount": {"amount": "1.0", "currency": "RMB"}},
        {"id": 6, "bidAmount": {"amount": "1.2", "currency": "RMB"}},
    ]
    assert [row["id"] for row in client.update_keywords_bulk(3, 4, bids)] == [5, 6]
    method, path, query = send.call_args_list[0].args
    assert (method, path) == ("POST", "/keywords/query")
    assert query["filters"] == [{"field": "id", "operator": "IN", "value": [5, 6]}]
    assert send.call_args.args == ("POST", "/keywords/bulk-update", {
        "allowPartialSuccess": False,
        "items": [
            {"correlationId": index, "data": {"id": bid["id"], "bid": bid["bidAmount"]}}
            for index, bid in enumerate(bids)
        ],
    })


def test_campaign_negative_delete_blocks_an_ad_group_keyword(client, send):
    send.return_value = {"result": {"id": 7, "campaignId": 3, "adGroupId": 4}}
    assert client.delete_campaign_negative_keywords(3, [7]) is False
    assert send.call_count == 1
    assert send.call_args.args[:2] == ("GET", "/negative-keywords/7")


def test_listing_keywords_continues_past_1000_when_total_count_is_missing(client, send):
    def page(method, path, body, **kwargs):
        offset = body["pagination"]["offset"]
        end = min(offset + body["pagination"]["pageSize"], 1001)
        return {"result": [{"id": item_id, "status": "ENABLED"} for item_id in range(offset, end)]}

    send.side_effect = page
    assert [row["id"] for row in client.get_keywords(3, 4)] == list(range(1001))
    assert send.call_args.args[2]["pagination"]["offset"] == 1000


def test_report_window_excludes_partial_utc_day_and_counts_inclusive_days():
    before = datetime.now(timezone.utc).date()
    start, end = report_window(30)
    after = datetime.now(timezone.utc).date()
    assert (end.date() - before).days == -1 or (end.date() - after).days == -1
    assert (end.date() - start.date()).days == 29


def test_ad_group_update_cli_defaults_to_rmb_account_currency(client, send, monkeypatch):
    client._account_currency = "RMB"
    send.return_value = {"result": {"id": 4, "campaignId": 3}}
    monkeypatch.setattr("asa_cli.commands.adgroups.load_credentials", lambda: client.credentials)
    monkeypatch.setattr("asa_cli.commands.adgroups.SearchAdsClient", lambda _: client)

    result = CliRunner().invoke(app, ["adgroups", "update", "4", "--campaign", "3", "--bid", "1.6"])
    assert result.exit_code == 0, result.output
    assert send.call_args.args == (
        "PUT", "/adgroups/4", {"bidStrategy": {"bid": {"amount": "1.6", "currency": "RMB"}}},
    )


def test_cannot_exclude_discovery_terms_until_the_target_exact_match_is_active(client, send):
    send.return_value = {"result": [
        {"id": 1, "text": "one", "status": "ENABLED", "matchType": "EXACT"},
        {"id": 2, "text": "two", "status": "PAUSED", "matchType": "EXACT"},
        {"id": 3, "text": "three", "status": "ENABLED", "matchType": "BROAD"},
    ]}
    assert client.active_exact_keywords(3, 4, ["One", "two", "three", "missing"]) == ["One"]


def test_extractor_reads_scalar_bid_recommendations(monkeypatch):
    import runpy
    from pathlib import Path

    skills = Path(__file__).resolve().parents[1] / "skills"
    monkeypatch.syspath_prepend(str(skills / "asa-keyword-bid-planner" / "scripts"))
    extractor = runpy.run_path(str(skills / "asa-auto-keyword-extractor" / "scripts" / "extract_asa_keywords.py"))
    money_amount = extractor["money_amount"]
    assert money_amount(1.6) == money_amount({"amount": "1.60", "currency": "RMB"}) == 1.6
    assert money_amount(None) is None
