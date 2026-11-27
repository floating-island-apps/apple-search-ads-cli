"""Tests for custom/impression share reports and additional report types."""

from datetime import datetime, timedelta
from unittest.mock import patch

import pytest

from asa_cli.api import SearchAdsClient
from asa_cli.config import AppConfig, Credentials


@pytest.fixture
def mock_credentials():
    """Create mock credentials for testing."""
    return Credentials(
        org_id=123456,
        ad_account_id=234567,
        client_id="test_client",
        team_id="test_team",
        key_id="test_key",
        private_key_path="/path/to/key.pem",
    )


@pytest.fixture
def mock_app_config():
    """Create mock app config for testing."""
    return AppConfig(
        app_id=999999,
        app_name="TestApp",
        default_countries=["US"],
        default_bid=1.50,
    )


@pytest.fixture
def mock_client(mock_credentials, mock_app_config):
    """Create a mock SearchAdsClient."""
    with patch.object(SearchAdsClient, "_get_access_token", return_value="mock_token"):
        client = SearchAdsClient(mock_credentials, app_config=mock_app_config)
        return client


class TestCustomReport:
    @pytest.mark.parametrize(("granularity", "native"), [
        ("DAILY", "DAILY"), ("WEEKLY", "WEEKLY_SUN_SAT"),
    ])
    def test_v1_query_paginates_and_saves_local_report(
        self, mock_client, tmp_path, monkeypatch, granularity, native
    ):
        monkeypatch.setattr("asa_cli.api.CUSTOM_REPORTS_DIR", tmp_path)
        first = {"searchTerm": "health", "countryOrRegion": "US", "rank": 1}
        second = {"searchTerm": "fitness", "countryOrRegion": "US", "rank": 2}
        responses = [
            {"result": {"rows": [row]}, "pagination": {"totalCount": 2}} for row in (first, second)
        ]
        with patch.object(mock_client, "_platform_request", side_effect=responses) as request:
            report = mock_client.create_custom_report(
                "Test", "2024-01-01", "2024-01-30", granularity=granularity,
                conditions=[{"field": "searchTermText", "operator": "EQUALS", "values": ["health"]}],
            )

        assert report["state"] == "COMPLETED"
        assert report["rows"] == [first, second]
        assert report["rowCount"] == 2
        assert mock_client.get_custom_report(report["id"]) == report
        assert mock_client.get_all_custom_reports() == [report]
        assert mock_client.get_custom_report("../path") is None
        assert [item.args[1] for item in request.call_args_list] == [
            "/insights/apps/impression-share/query", "/insights/apps/impression-share/query"
        ]
        body = request.call_args_list[0].args[2]
        assert body["timeRange"]["granularity"] == native
        assert body["filters"] == [
            {"field": "promotedObjectId", "operator": "IN", "value": ["999999"]},
            {"field": "searchTerm", "operator": "EQUALS", "value": "health"},
            {"field": "countryOrRegion", "operator": "IN", "value": ["US"]},
        ]
        assert request.call_args_list[1].args[2]["pagination"]["offset"] == 1

    def test_failed_request_does_not_save_report(self, mock_client, tmp_path, monkeypatch):
        monkeypatch.setattr("asa_cli.api.CUSTOM_REPORTS_DIR", tmp_path)
        with patch.object(mock_client, "_platform_request", side_effect=ConnectionError("HTTP 429")):
            assert mock_client.create_custom_report("Test", "2024-01-01", "2024-01-30") is None
        assert mock_client.get_all_custom_reports() == []


class TestGetAdReport:
    """Tests for get_ad_report."""

    def test_get_ad_report_has_orderby(self, mock_client):
        """Test that ad report includes required orderBy in selector."""
        mock_response = {
            "data": {
                "reportingDataResponse": {
                    "row": [
                        {
                            "metadata": {"adId": 1, "adName": "Ad 1"},
                            "total": {"impressions": 100, "taps": 10},
                        }
                    ]
                }
            }
        }

        with patch.object(mock_client, "_request", return_value=mock_response) as mock_req:
            result = mock_client.get_ad_report(123)

            call_args = mock_req.call_args
            data = call_args.kwargs.get("data") or call_args[1].get("data")
            # Verify orderBy is present (REQUIRED for ad reports)
            assert "orderBy" in data["selector"]
            assert len(data["selector"]["orderBy"]) > 0
            assert data["selector"]["orderBy"][0]["field"] == "impressions"

        assert len(result) == 1

    def test_get_ad_report_correct_endpoint(self, mock_client):
        """Test that ad report uses the correct endpoint."""
        mock_response = {"data": {"reportingDataResponse": {"row": []}}}

        with patch.object(mock_client, "_request", return_value=mock_response) as mock_req:
            mock_client.get_ad_report(456)

            call_args = mock_req.call_args
            assert call_args[0][1] == "/reports/campaigns/456/ads"

    def test_get_ad_report_empty_results(self, mock_client):
        """Test ad report with no data."""
        mock_response = {"data": {"reportingDataResponse": {"row": []}}}

        with patch.object(mock_client, "_request", return_value=mock_response):
            result = mock_client.get_ad_report(123)

        assert result == []

    def test_get_ad_report_with_granularity(self, mock_client):
        """Test ad report with non-DAILY granularity includes it in payload."""
        mock_response = {"data": {"reportingDataResponse": {"row": []}}}

        with patch.object(mock_client, "_request", return_value=mock_response) as mock_req:
            mock_client.get_ad_report(123, granularity="WEEKLY")

            data = mock_req.call_args.kwargs.get("data") or mock_req.call_args[1].get("data")
            assert data["granularity"] == "WEEKLY"

    def test_get_ad_report_daily_granularity_omitted(self, mock_client):
        """Test ad report with DAILY granularity does not include granularity key."""
        mock_response = {"data": {"reportingDataResponse": {"row": []}}}

        with patch.object(mock_client, "_request", return_value=mock_response) as mock_req:
            mock_client.get_ad_report(123, granularity="DAILY")

            data = mock_req.call_args.kwargs.get("data") or mock_req.call_args[1].get("data")
            assert "granularity" not in data

    def test_get_ad_report_api_error(self, mock_client):
        """Test handling of API error in ad report."""
        with patch.object(mock_client, "_request", side_effect=Exception("Error")):
            result = mock_client.get_ad_report(123)

        assert result == []


class TestKeywordAdGroupReport:
    """Tests for get_keyword_adgroup_report with bid recommendations."""

    def test_keyword_adgroup_report_with_bid_recommendation(self, mock_client):
        """Test keyword report includes bid recommendation in response."""
        mock_response = {
            "data": {
                "reportingDataResponse": {
                    "row": [
                        {
                            "metadata": {
                                "keyword": "test keyword",
                                "keywordId": 111,
                                "bidAmount": {"amount": "1.50", "currency": "USD"},
                            },
                            "total": {
                                "impressions": 500,
                                "taps": 50,
                                "totalInstalls": 5,
                                "localSpend": {"amount": "7.50", "currency": "USD"},
                            },
                            "insights": {
                                "bidRecommendation": {
                                    "suggestedBidAmount": {
                                        "amount": "2.00",
                                        "currency": "USD",
                                    }
                                }
                            },
                        }
                    ]
                }
            }
        }

        with patch.object(mock_client, "_request", return_value=mock_response):
            result = mock_client.get_keyword_adgroup_report(123, 456)

        assert len(result) == 1
        row = result[0]
        assert row["metadata"]["keyword"] == "test keyword"
        assert row["insights"]["bidRecommendation"]["suggestedBidAmount"]["amount"] == "2.00"

    def test_keyword_adgroup_report_correct_endpoint(self, mock_client):
        """Test that keyword adgroup report uses the correct endpoint."""
        mock_response = {"data": {"reportingDataResponse": {"row": []}}}

        with patch.object(mock_client, "_request", return_value=mock_response) as mock_req:
            mock_client.get_keyword_adgroup_report(123, 456)

            call_args = mock_req.call_args
            assert call_args[0][1] == "/reports/campaigns/123/adgroups/456/keywords"

    def test_keyword_adgroup_report_empty_results(self, mock_client):
        """Test keyword adgroup report with no data."""
        mock_response = {"data": {"reportingDataResponse": {"row": []}}}

        with patch.object(mock_client, "_request", return_value=mock_response):
            result = mock_client.get_keyword_adgroup_report(123, 456)

        assert result == []

    def test_keyword_adgroup_report_api_error(self, mock_client):
        """Test handling of API error in keyword adgroup report."""
        with patch.object(mock_client, "_request", side_effect=Exception("Error")):
            result = mock_client.get_keyword_adgroup_report(123, 456)

        assert result == []

    def test_keyword_adgroup_report_multiple_keywords(self, mock_client):
        """Test keyword report with multiple keywords and varying recommendations."""
        mock_response = {
            "data": {
                "reportingDataResponse": {
                    "row": [
                        {
                            "metadata": {
                                "keyword": "keyword one",
                                "keywordId": 111,
                                "bidAmount": {"amount": "1.00", "currency": "USD"},
                            },
                            "total": {"impressions": 1000, "taps": 100},
                            "insights": {
                                "bidRecommendation": {
                                    "suggestedBidAmount": {"amount": "3.00", "currency": "USD"}
                                }
                            },
                        },
                        {
                            "metadata": {
                                "keyword": "keyword two",
                                "keywordId": 222,
                                "bidAmount": {"amount": "5.00", "currency": "USD"},
                            },
                            "total": {"impressions": 500, "taps": 25},
                            "insights": {
                                "bidRecommendation": {
                                    "suggestedBidAmount": {"amount": "2.50", "currency": "USD"}
                                }
                            },
                        },
                    ]
                }
            }
        }

        with patch.object(mock_client, "_request", return_value=mock_response):
            result = mock_client.get_keyword_adgroup_report(123, 456)

        assert len(result) == 2
        # First keyword: bid below suggestion
        assert float(result[0]["metadata"]["bidAmount"]["amount"]) < float(
            result[0]["insights"]["bidRecommendation"]["suggestedBidAmount"]["amount"]
        )
        # Second keyword: bid above suggestion
        assert float(result[1]["metadata"]["bidAmount"]["amount"]) > float(
            result[1]["insights"]["bidRecommendation"]["suggestedBidAmount"]["amount"]
        )


class TestSearchTermsAdGroupReport:
    """Tests for get_search_terms_adgroup_report."""

    def test_search_terms_adgroup_report_uses_ortz(self, mock_client):
        """Test that search terms report uses ORTZ timezone (required)."""
        mock_response = {"data": {"reportingDataResponse": {"row": []}}}

        with patch.object(mock_client, "_request", return_value=mock_response) as mock_req:
            mock_client.get_search_terms_adgroup_report(123, 456)

            data = mock_req.call_args.kwargs.get("data") or mock_req.call_args[1].get("data")
            assert data["timeZone"] == "ORTZ"

    def test_search_terms_adgroup_report_correct_endpoint(self, mock_client):
        """Test that search terms adgroup report uses the correct endpoint."""
        mock_response = {"data": {"reportingDataResponse": {"row": []}}}

        with patch.object(mock_client, "_request", return_value=mock_response) as mock_req:
            mock_client.get_search_terms_adgroup_report(123, 456)

            call_args = mock_req.call_args
            assert call_args[0][1] == "/reports/campaigns/123/adgroups/456/searchterms"

    def test_search_terms_adgroup_report_with_data(self, mock_client):
        """Test search terms report returns row data."""
        mock_response = {
            "data": {
                "reportingDataResponse": {
                    "row": [
                        {
                            "metadata": {
                                "searchTermText": "fax app",
                                "searchTermSource": "TARGETED",
                            },
                            "total": {
                                "impressions": 200,
                                "taps": 20,
                                "totalInstalls": 2,
                            },
                        }
                    ]
                }
            }
        }

        with patch.object(mock_client, "_request", return_value=mock_response):
            result = mock_client.get_search_terms_adgroup_report(123, 456)

        assert len(result) == 1
        assert result[0]["metadata"]["searchTermText"] == "fax app"

    def test_search_terms_adgroup_report_empty(self, mock_client):
        """Test search terms report with no data."""
        mock_response = {"data": {"reportingDataResponse": {"row": []}}}

        with patch.object(mock_client, "_request", return_value=mock_response):
            result = mock_client.get_search_terms_adgroup_report(123, 456)

        assert result == []

    def test_search_terms_adgroup_report_api_error(self, mock_client):
        """Test handling of API error in search terms report."""
        with patch.object(mock_client, "_request", side_effect=Exception("Error")):
            result = mock_client.get_search_terms_adgroup_report(123, 456)

        assert result == []

    def test_search_terms_adgroup_report_no_metrics_false(self, mock_client):
        """Test that returnRecordsWithNoMetrics is False for search terms."""
        mock_response = {"data": {"reportingDataResponse": {"row": []}}}

        with patch.object(mock_client, "_request", return_value=mock_response) as mock_req:
            mock_client.get_search_terms_adgroup_report(123, 456)

            data = mock_req.call_args.kwargs.get("data") or mock_req.call_args[1].get("data")
            assert data["returnRecordsWithNoMetrics"] is False


class TestEdgeCases:
    """Edge case tests."""

    def test_empty_results_in_all_report_types(self, mock_client):
        """Test that all report types handle empty results gracefully."""
        empty_response = {"data": {"reportingDataResponse": {"row": []}}}

        with patch.object(mock_client, "_request", return_value=empty_response):
            assert mock_client.get_ad_report(1) == []
            assert mock_client.get_keyword_adgroup_report(1, 2) == []
            assert mock_client.get_search_terms_adgroup_report(1, 2) == []

    def test_get_ad_report_with_date_range(self, mock_client):
        """Test ad report with explicit date range."""
        mock_response = {"data": {"reportingDataResponse": {"row": []}}}

        start = datetime(2024, 1, 1)
        end = datetime(2024, 1, 31)

        with patch.object(mock_client, "_request", return_value=mock_response) as mock_req:
            mock_client.get_ad_report(123, start_date=start, end_date=end)

            data = mock_req.call_args.kwargs.get("data") or mock_req.call_args[1].get("data")
            assert data["startTime"] == "2024-01-01"
            assert data["endTime"] == "2024-01-31"

    def test_keyword_adgroup_report_with_date_range(self, mock_client):
        """Test keyword adgroup report with explicit date range."""
        mock_response = {"data": {"reportingDataResponse": {"row": []}}}

        start = datetime(2024, 3, 1)
        end = datetime(2024, 3, 15)

        with patch.object(mock_client, "_request", return_value=mock_response) as mock_req:
            mock_client.get_keyword_adgroup_report(123, 456, start_date=start, end_date=end)

            data = mock_req.call_args.kwargs.get("data") or mock_req.call_args[1].get("data")
            assert data["startTime"] == "2024-03-01"
            assert data["endTime"] == "2024-03-15"

    def test_search_terms_adgroup_report_with_date_range(self, mock_client):
        """Test search terms adgroup report with explicit date range."""
        mock_response = {"data": {"reportingDataResponse": {"row": []}}}

        start = datetime(2024, 6, 1)
        end = datetime(2024, 6, 30)

        with patch.object(mock_client, "_request", return_value=mock_response) as mock_req:
            mock_client.get_search_terms_adgroup_report(123, 456, start_date=start, end_date=end)

            data = mock_req.call_args.kwargs.get("data") or mock_req.call_args[1].get("data")
            assert data["startTime"] == "2024-06-01"
            assert data["endTime"] == "2024-06-30"
