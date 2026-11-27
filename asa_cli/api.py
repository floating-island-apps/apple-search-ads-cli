"""Apple Ads Platform API v1 client using JWT OAuth authentication."""

from __future__ import annotations

import json
import os
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional
from uuid import UUID, uuid4

import jwt
import requests
from rich.console import Console

from .config import CONFIG_DIR, AppConfig, Credentials, MatchType, get_current_app_config, load_credentials
from .platform import BASE_URL as API_BASE_URL, PlatformAPI, filter_by

console = Console()

# Apple OAuth endpoints
TOKEN_URL = "https://appleid.apple.com/auth/oauth2/token"
DEFAULT_REQUEST_TIMEOUT_SECONDS = (15.0, 60.0)
CUSTOM_REPORTS_DIR = CONFIG_DIR / "reports"


def report_window(days: int, end: Optional[datetime] = None) -> tuple[datetime, datetime]:
    """Return an inclusive range ending on the last complete UTC day by default."""
    end = end or datetime.now(timezone.utc) - timedelta(days=1)
    return end - timedelta(days=max(days, 1) - 1), end


class SearchAdsClient:
    """Direct Apple Search Ads API client with JWT authentication."""

    def __init__(self, credentials: Optional[Credentials] = None, app_config: Optional[AppConfig] = None):
        """Initialize the API client.

        Args:
            credentials: API credentials (loaded from config if not provided)
            app_config: App configuration (resolved from current app if not provided)
        """
        self.credentials = credentials or load_credentials()
        self.app_config = app_config or get_current_app_config()
        self._access_token: Optional[str] = None
        self._token_expiry: Optional[float] = None
        self._ad_account_id: Optional[int] = None
        self._account_currency: Optional[str] = None
        self.platform = PlatformAPI(self._platform_request, lambda: self.ad_account_id)

    def _create_client_secret(self) -> str:
        """Create a JWT client secret for Apple OAuth.

        The client secret is a JWT signed with ES256 algorithm.
        """
        if self.credentials is None:
            raise ValueError("No credentials configured. Run 'asa config setup' first.")

        # Read private key
        with open(self.credentials.private_key_path) as f:
            private_key = f.read()

        # JWT payload
        now = int(time.time())
        payload = {
            "sub": self.credentials.client_id,
            "aud": "https://appleid.apple.com",
            "iat": now,
            "exp": now + 86400 * 180,  # 180 days max
            "iss": self.credentials.team_id,
        }

        # JWT headers
        headers = {
            "alg": "ES256",
            "kid": self.credentials.key_id,
        }

        # Create and sign the JWT
        return jwt.encode(payload, private_key, algorithm="ES256", headers=headers)

    def _get_access_token(self) -> str:
        """Get or refresh the OAuth access token."""
        # Return cached token if still valid
        if self._access_token and self._token_expiry and time.time() < self._token_expiry:
            return self._access_token

        if self.credentials is None:
            raise ValueError("No credentials configured. Run 'asa config setup' first.")

        client_secret = self._create_client_secret()

        data = {
            "grant_type": "client_credentials",
            "client_id": self.credentials.client_id,
            "client_secret": client_secret,
            "scope": "searchadsorg",
        }

        response = requests.post(
            TOKEN_URL,
            data=data,
            timeout=DEFAULT_REQUEST_TIMEOUT_SECONDS,
        )

        if response.status_code != 200:
            raise ConnectionError(
                f"Failed to get access token: {response.status_code} - {response.text}"
            )

        token_data = response.json()
        self._access_token = token_data["access_token"]
        # Token typically valid for 1 hour, refresh 5 min early
        self._token_expiry = time.time() + token_data.get("expires_in", 3600) - 300

        return self._access_token

    @property
    def ad_account_id(self) -> int:
        """Resolve the v1 account from configuration or positively matched ACLs."""
        if self.credentials is None:
            raise ValueError("No credentials configured.")
        if self._ad_account_id is None:
            selected = os.environ.get("ASA_AD_ACCOUNT_ID") or self.credentials.ad_account_id
            if selected:
                self._ad_account_id = int(selected)
                if self._ad_account_id <= 0:
                    self._ad_account_id = None
                    raise ValueError("ASA_AD_ACCOUNT_ID must be a positive integer")
            else:
                acl = self._platform_request("GET", "/acls", scope=None)
                matches = {
                    account["id"] for entry in (acl.get("result") or {}).get("acls", [])
                    if (account := entry.get("adAccount"))
                    and account.get("orgId") == self.org_id and account.get("id")
                }
                if self.org_id in matches:
                    self._ad_account_id = self.org_id
                elif len(matches) == 1:
                    self._ad_account_id = matches.pop()
                else:
                    raise ValueError(
                        "Select an Apple Ads ad account from 'asa acl list' and set ASA_AD_ACCOUNT_ID."
                    )
        return self._ad_account_id

    @property
    def account_currency(self) -> str:
        """Read the billing currency of the selected ad account."""
        if self._account_currency is None:
            response = self._platform_request("GET", f"/ad-accounts/{self.ad_account_id}")
            currency = (response.get("result") or {}).get("currency")
            if not currency:
                raise ValueError("The selected Apple Ads account did not return a billing currency")
            self._account_currency = currency
        return self._account_currency

    def _request(
        self, method: str, endpoint: str, data=None, params=None, skip_org_context: bool = False
    ) -> dict[str, Any]:
        return self.platform.request(method, endpoint, data, params)

    def _platform_request(self, method, endpoint, data=None, params=None, *, scope="account"):
        """Send only v1 requests. Retry reads and explicitly rejected authentication."""
        if self.credentials is None:
            raise ValueError("No credentials configured. Run 'asa config setup' first.")
        context = None
        if scope == "account":
            context = f"adAccountId={self.ad_account_id}"
        elif scope == "org":
            context = f"orgId={self.org_id}"
        retryable = method == "GET" or endpoint.endswith("/query") or endpoint == "/search/geo"
        for attempt in range(3):
            try:
                headers = {"Authorization": f"Bearer {self._get_access_token()}",
                           "Content-Type": "application/json"}
                if context:
                    headers["X-AP-Context"] = context
                response = requests.request(
                    method=method, url=f"{API_BASE_URL}{endpoint}", headers=headers,
                    json=data, params=params, timeout=DEFAULT_REQUEST_TIMEOUT_SECONDS,
                    allow_redirects=False,
                )
            except requests.RequestException as exc:
                if retryable and attempt < 2:
                    time.sleep(attempt + 1)
                    continue
                raise ConnectionError(
                    f"API transient network failure for {method} {endpoint}: {type(exc).__name__}"
                ) from exc
            if response.status_code == 401 and attempt < 2:
                self._access_token = None
                self._token_expiry = None
                continue
            if retryable and response.status_code in (429, 502, 503, 504) and attempt < 2:
                time.sleep(attempt + 1)
                continue
            if not 200 <= response.status_code < 300:
                raise ConnectionError(f"API error {response.status_code} for {method} {endpoint}: {response.text}")
            if response.status_code == 204 or response.content == b"":
                return {}
            result = response.json()
            if result.get("error") and result.get("result") is None:
                raise ConnectionError(f"Apple Ads error for {method} {endpoint}: {result['error']}")
            return result

    def _get_all_paginated(
        self, endpoint: str, params: Optional[dict] = None, limit: int = 1000
    ) -> list[dict[str, Any]]:
        """Fetch all results from a paginated endpoint.

        Apple Search Ads API defaults to 20 items per page. This method fetches
        all pages and returns the combined results.

        Args:
            endpoint: API endpoint path
            params: Optional query parameters
            limit: Items per page (max 1000)

        Returns:
            Combined list of all results across all pages
        """
        all_results: list[dict[str, Any]] = []
        offset = 0
        request_params = params.copy() if params else {}

        while True:
            request_params["limit"] = limit
            request_params["offset"] = offset

            response = self._request("GET", endpoint, params=request_params)

            data = response.get("data", []) if isinstance(response, dict) else []
            all_results.extend(data)

            pagination = response.get("pagination", {})
            total = pagination.get("totalResults")
            fetched = offset + len(data)

            if not data or (total is not None and fetched >= total) or (
                total is None and len(data) < limit
            ):
                break

            offset = fetched

        return all_results

    @property
    def org_id(self) -> int:
        """Get organization ID."""
        if self.credentials is None:
            raise ValueError("No credentials configured.")
        return self.credentials.org_id

    # =========================================================================
    # Campaign Operations
    # =========================================================================

    def get_campaigns(self) -> list[dict[str, Any]]:
        """Get all campaigns for the organization (handles pagination)."""
        try:
            return self._get_all_paginated("/campaigns")
        except Exception as e:
            console.print(f"[red]Error fetching campaigns: {e}[/red]")
            return []

    def get_campaign(self, campaign_id: int) -> Optional[dict[str, Any]]:
        """Get a specific campaign by ID."""
        try:
            response = self._request("GET", f"/campaigns/{campaign_id}")
            return response.get("data") if isinstance(response, dict) else None
        except Exception as e:
            console.print(f"[red]Error fetching campaign {campaign_id}: {e}[/red]")
            return None

    def create_campaign(
        self,
        name: str,
        budget: Optional[float] = None,
        countries: Optional[list[str]] = None,
        daily_budget: Optional[float] = None,
        status: str = "ENABLED",
        supply_sources: Optional[list[str]] = None,
        ad_channel_type: str = "SEARCH",
        billing_event: str = "TAPS",
        currency: str = "USD",
    ) -> Optional[dict[str, Any]]:
        """Create an App Store campaign with a daily budget."""
        if self.app_config is None:
            raise ValueError("No app config. Run 'asa config setup' first.")
        if daily_budget is None:
            raise ValueError("Apple Ads v1 requires a daily budget.")
        if budget is not None:
            raise ValueError("Apple Ads v1 no longer accepts campaign lifetime budgets.")

        try:
            campaign_data: dict[str, Any] = {
                "name": name,
                "adamId": self.app_config.app_id,
                "dailyBudgetAmount": {"amount": str(daily_budget), "currency": currency.upper()},
                "countriesOrRegions": countries or ["US"],
                "status": status,
                "supplySources": supply_sources or ["APPSTORE_SEARCH_RESULTS"],
                "adChannelType": ad_channel_type,
                "billingEvent": billing_event,
            }
            response = self._request("POST", "/campaigns", data=campaign_data)
            return response.get("data") if isinstance(response, dict) else None
        except Exception as e:
            console.print(f"[red]Error creating campaign: {e}[/red]")
            return None

    def clone_campaign(
        self,
        source_campaign_id: int,
        new_name: Optional[str] = None,
        *,
        drop_lifetime_budget: bool = True,
        pause_source: bool = False,
    ) -> Optional[dict[str, Any]]:
        """Duplicate a campaign (with ad groups, keywords, negatives).

        Useful when a campaign is stuck in ``TOTAL_BUDGET_EXHAUSTED``
        because clearing the lifetime budget via PUT doesn't reset
        Apple's serving evaluator. Cloning produces a fresh campaign
        with no exhaustion history.

        Args:
            source_campaign_id: The campaign to duplicate.
            new_name: Defaults to "<source name> v2".
            drop_lifetime_budget: If True (default), the clone is
                created with dailyBudgetAmount only — the recommended
                state ahead of Apple's 2026-06-16 lifetime-budget
                removal.
            pause_source: If True, pauses the source campaign after a
                successful clone.

        Returns:
            A dict summarising the created campaign, ad groups, keyword
            counts, and negative counts.
        """
        src = self._request("GET", f"/campaigns/{source_campaign_id}").get("data")
        if not src:
            console.print(f"[red]Source campaign {source_campaign_id} not found[/red]")
            return None
        src_ags = self._get_all_paginated(f"/campaigns/{source_campaign_id}/adgroups")
        src_negs = self._get_all_paginated(f"/campaigns/{source_campaign_id}/negativekeywords")

        new_payload: dict[str, Any] = {
            "name": new_name or f"{src['name']} v2",
            "adamId": src["adamId"],
            "countriesOrRegions": src["countriesOrRegions"],
            "status": "ENABLED",
            "supplySources": src["supplySources"],
            "adChannelType": src["adChannelType"],
            "billingEvent": src["billingEvent"],
        }
        if not drop_lifetime_budget and src.get("budgetAmount"):
            raise ValueError("Apple Ads v1 cannot copy a campaign lifetime budget")
        if src.get("dailyBudgetAmount"):
            new_payload["dailyBudgetAmount"] = src["dailyBudgetAmount"]
        elif src.get("dailyBudget"):
            new_payload["dailyBudget"] = src["dailyBudget"]
        else:
            raise ValueError("Apple Ads v1 requires a daily budget to clone a campaign")
        if src.get("bidStrategy"):
            new_payload["bidStrategy"] = src["bidStrategy"]
        if src.get("targeting"):
            new_payload["targeting"] = src["targeting"]

        new_camp = self._request("POST", "/campaigns", data=new_payload).get("data")
        if not new_camp:
            return None
        new_id = new_camp["id"]

        # Ad groups + keywords
        start = (datetime.now(timezone.utc) + timedelta(minutes=5)).strftime("%Y-%m-%dT%H:%M:%SZ")
        ag_reports = []
        for src_ag in src_ags:
            ag_payload = {
                "name": src_ag["name"],
                "startTime": start,
                "defaultBidAmount": src_ag.get("defaultBidAmount"),
                "automatedKeywordsOptIn": src_ag.get("automatedKeywordsOptIn", False),
                "targeting": src_ag.get("targeting"),
                "bidStrategy": src_ag.get("bidStrategy"),
                "cpaCap": src_ag.get("cpaCap"),
                "pricingModel": src_ag.get("pricingModel") or "CPT",
                "status": "ENABLED",
            }
            ag_payload = {k: v for k, v in ag_payload.items() if v is not None}
            new_ag = self._request("POST", f"/campaigns/{new_id}/adgroups", data=ag_payload).get("data")
            if not new_ag:
                continue

            src_kws = self._get_all_paginated(f"/campaigns/{source_campaign_id}/adgroups/{src_ag['id']}/targetingkeywords")
            active_kws = [k for k in src_kws if k.get("status") == "ACTIVE"]
            kw_payload = [
                {"text": k["text"], "matchType": k["matchType"],
                 **({"bidAmount": k["bidAmount"]} if k.get("bidAmount") else {})}
                for k in active_kws
            ]
            if kw_payload:
                resp = self._request("POST", f"/campaigns/{new_id}/adgroups/{new_ag['id']}/targetingkeywords/bulk", data=kw_payload)
                created = len(resp.get("data") or [])
                errors = (resp.get("error") or {}).get("errors") or []
            else:
                created, errors = 0, []
            ag_reports.append({
                "old_id": src_ag["id"], "new_id": new_ag["id"], "name": src_ag["name"],
                "keywords_copied": created, "keywords_attempted": len(active_kws),
                "keyword_errors": errors,
            })

        # Campaign-level negatives
        neg_report = {"copied": 0, "attempted": 0, "errors": []}
        if src_negs:
            neg_payload = [{"text": n["text"], "matchType": n["matchType"]} for n in src_negs]
            resp = self._request("POST", f"/campaigns/{new_id}/negativekeywords/bulk", data=neg_payload)
            neg_report["copied"] = len(resp.get("data") or [])
            neg_report["attempted"] = len(src_negs)
            neg_report["errors"] = (resp.get("error") or {}).get("errors") or []

        complete = len(ag_reports) == len(src_ags) and all(
            group["keywords_copied"] == group["keywords_attempted"] for group in ag_reports
        ) and neg_report["copied"] == neg_report["attempted"]
        source_paused = bool(pause_source and complete and self.pause_campaign(source_campaign_id))

        return {
            "source_id": source_campaign_id,
            "new_id": new_id,
            "new_name": new_camp["name"],
            "ad_groups": ag_reports,
            "negatives": neg_report,
            "source_paused": source_paused,
        }

    def update_campaign(self, campaign_id: int, updates: dict[str, Any]) -> Optional[dict[str, Any]]:
        """Update a campaign."""
        try:
            # Apple API requires updates wrapped in 'campaign' object
            payload = {"campaign": updates}
            response = self._request("PUT", f"/campaigns/{campaign_id}", data=payload)
            return response.get("data") if isinstance(response, dict) else None
        except Exception as e:
            console.print(f"[red]Error updating campaign {campaign_id}: {e}[/red]")
            return None

    def pause_campaign(self, campaign_id: int) -> bool:
        """Pause a campaign."""
        result = self.update_campaign(campaign_id, {"status": "PAUSED"})
        return result is not None

    def enable_campaign(self, campaign_id: int) -> bool:
        """Enable a campaign."""
        result = self.update_campaign(campaign_id, {"status": "ENABLED"})
        return result is not None

    def delete_campaign(self, campaign_id: int) -> bool:
        """Delete a campaign."""
        try:
            # Note: Apple API requires campaign to be paused before deletion
            self.pause_campaign(campaign_id)
            self._request("DELETE", f"/campaigns/{campaign_id}")
            return True
        except Exception as e:
            console.print(f"[red]Error deleting campaign {campaign_id}: {e}[/red]")
            return False

    # =========================================================================
    # Ad Group Operations
    # =========================================================================

    def get_ad_groups(self, campaign_id: int) -> list[dict[str, Any]]:
        """Get all ad groups for a campaign (handles pagination)."""
        try:
            return self._get_all_paginated(f"/campaigns/{campaign_id}/adgroups")
        except Exception as e:
            console.print(f"[red]Error fetching ad groups for campaign {campaign_id}: {e}[/red]")
            return []

    def create_ad_group(
        self,
        campaign_id: int,
        name: str,
        default_bid: float,
        search_match_enabled: bool = False,
        status: str = "ENABLED",
        cpa_goal: Optional[float] = None,
        currency: str = "USD",
    ) -> Optional[dict[str, Any]]:
        """Create an ad group in a campaign."""
        try:
            # startTime must be ISO 8601 format
            start_time = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

            ad_group_data = {
                "name": name,
                "defaultBidAmount": {"amount": str(default_bid), "currency": currency.upper()},
                "automatedKeywordsOptIn": search_match_enabled,
                "pricingModel": "CPC",
                "startTime": start_time,
                "status": status,
            }

            # Exclude users who already have the app
            if self.app_config:
                ad_group_data["targetingDimensions"] = {
                    "appDownloaders": {
                        "excluded": [str(self.app_config.app_id)],
                    },
                    "deviceClass": {
                        "included": ["IPHONE", "IPAD"],
                    },
                }

            if cpa_goal:
                ad_group_data["cpaGoal"] = {"amount": str(cpa_goal), "currency": currency.upper()}

            response = self._request(
                "POST", f"/campaigns/{campaign_id}/adgroups", data=ad_group_data
            )
            return response.get("data") if isinstance(response, dict) else None
        except Exception as e:
            console.print(f"[red]Error creating ad group: {e}[/red]")
            return None

    def update_ad_group(
        self, campaign_id: int, ad_group_id: int, updates: dict[str, Any]
    ) -> Optional[dict[str, Any]]:
        """Update an ad group."""
        try:
            response = self._request(
                "PUT", f"/campaigns/{campaign_id}/adgroups/{ad_group_id}", data=updates
            )
            return response.get("data") if isinstance(response, dict) else None
        except Exception as e:
            console.print(f"[red]Error updating ad group {ad_group_id}: {e}[/red]")
            return None

    def delete_ad_group(self, campaign_id: int, ad_group_id: int) -> bool:
        """Delete an ad group."""
        try:
            self._request("DELETE", f"/campaigns/{campaign_id}/adgroups/{ad_group_id}")
            return True
        except Exception as e:
            console.print(f"[red]Error deleting ad group {ad_group_id}: {e}[/red]")
            return False

    # =========================================================================
    # Keyword Operations
    # =========================================================================

    def get_keywords(
        self, campaign_id: int, ad_group_id: int, include_deleted: bool = False
    ) -> list[dict[str, Any]]:
        """Get targeting keywords for an ad group (handles pagination).

        Args:
            campaign_id: Campaign ID
            ad_group_id: Ad group ID
            include_deleted: If False (default), filters out deleted keywords
        """
        try:
            keywords = self._get_all_paginated(
                f"/campaigns/{campaign_id}/adgroups/{ad_group_id}/targetingkeywords"
            )
            if include_deleted:
                if not any(kw.get("deleted") for kw in keywords):
                    keywords.extend(self._get_all_paginated(
                        f"/campaigns/{campaign_id}/adgroups/{ad_group_id}/targetingkeywords",
                        params={"deleted": True},
                    ))
                return keywords
            return [kw for kw in keywords if not kw.get("deleted", False)]
        except Exception as e:
            console.print(f"[red]Error fetching keywords: {e}[/red]")
            return []

    def active_exact_keywords(self, campaign_id: int, ad_group_id: int, requested: list[str]) -> list[str]:
        """Read back active exact matches before excluding their discovery traffic."""
        available = {
            item["text"].strip().casefold()
            for item in self.get_keywords(campaign_id, ad_group_id)
            if item.get("status") == "ACTIVE" and item.get("matchType") == "EXACT" and item.get("text")
        }
        return [text for text in requested if text.strip().casefold() in available]

    def add_keywords(
        self,
        campaign_id: int,
        ad_group_id: int,
        keywords: list[str],
        match_type: MatchType,
        bid_amount: Optional[float] = None,
        currency: str = "USD",
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        """Add targeting keywords to an ad group.

        Returns:
            Tuple of (added_keywords, errors) where errors contains any API error details.
        """
        if not keywords:
            return [], []

        default_bid = bid_amount or (self.app_config.default_bid if self.app_config else 1.50)

        keyword_objects = [
            {
                "text": kw.strip().lower(),
                "matchType": match_type.value,
                "bidAmount": {"amount": str(default_bid), "currency": currency.upper()},
            }
            for kw in keywords
            if kw.strip()
        ]

        try:
            response = self._request(
                "POST",
                f"/campaigns/{campaign_id}/adgroups/{ad_group_id}/targetingkeywords/bulk",
                data=keyword_objects,
            )
            added: list[dict[str, Any]] = []
            errors: list[dict[str, Any]] = []

            if isinstance(response, dict):
                data_obj = response.get("data")
                if isinstance(data_obj, list):
                    added = data_obj

                error_obj = response.get("error")
                if isinstance(error_obj, dict):
                    errors_obj = error_obj.get("errors")
                    if isinstance(errors_obj, list):
                        errors = errors_obj
            return added, errors
        except Exception as e:
            console.print(f"[red]Error adding keywords: {e}[/red]")
            return [], []

    def get_negative_keywords(self, campaign_id: int) -> list[dict[str, Any]]:
        """Get campaign-level negative keywords (handles pagination)."""
        try:
            return self._get_all_paginated(f"/campaigns/{campaign_id}/negativekeywords")
        except Exception as e:
            console.print(f"[red]Error fetching negative keywords: {e}[/red]")
            return []

    def add_negative_keywords(
        self, campaign_id: int, keywords: list[str], match_type: MatchType = MatchType.EXACT
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        """Add campaign-level negative keywords.

        Returns:
            Tuple of (added_keywords, errors) where errors contains any API error details.
        """
        if not keywords:
            return [], []

        keyword_objects = [
            {"text": kw.strip().lower(), "matchType": match_type.value}
            for kw in keywords
            if kw.strip()
        ]

        try:
            response = self._request(
                "POST",
                f"/campaigns/{campaign_id}/negativekeywords/bulk",
                data=keyword_objects,
            )
            added: list[dict[str, Any]] = []
            errors: list[dict[str, Any]] = []

            if isinstance(response, dict):
                data_obj = response.get("data")
                if isinstance(data_obj, list):
                    added = data_obj

                error_obj = response.get("error")
                if isinstance(error_obj, dict):
                    errors_obj = error_obj.get("errors")
                    if isinstance(errors_obj, list):
                        errors = errors_obj
            return added, errors
        except Exception as e:
            console.print(f"[red]Error adding negative keywords: {e}[/red]")
            return [], []

    def add_ad_group_negative_keywords(
        self, campaign_id: int, ad_group_id: int, keywords: list[str]
    ) -> list[dict[str, Any]]:
        """Add ad group-level negative keywords."""
        if not keywords:
            return []

        keyword_objects = [
            {"text": kw.strip().lower(), "matchType": "EXACT"} for kw in keywords if kw.strip()
        ]

        try:
            response = self._request(
                "POST",
                f"/campaigns/{campaign_id}/adgroups/{ad_group_id}/negativekeywords/bulk",
                data=keyword_objects,
            )
            return response.get("data", []) if isinstance(response, dict) else []
        except Exception as e:
            console.print(f"[red]Error adding ad group negative keywords: {e}[/red]")
            return []

    def delete_keywords(
        self, campaign_id: int, ad_group_id: int, keyword_ids: list[int]
    ) -> bool:
        """Delete targeting keywords from an ad group."""
        if not keyword_ids:
            return True

        try:
            # Use bulk delete endpoint - expects just a list of keyword IDs
            self._request(
                "POST",
                f"/campaigns/{campaign_id}/adgroups/{ad_group_id}/targetingkeywords/delete/bulk",
                data=keyword_ids,
            )
            return True
        except Exception as e:
            console.print(f"[red]Error deleting keywords: {e}[/red]")
            return False

    def update_keyword_bid(
        self,
        campaign_id: int,
        ad_group_id: int,
        keyword_id: int,
        bid_amount: float,
        currency: str = "USD",
    ) -> Optional[list[dict[str, Any]]]:
        """Update the bid for a keyword and return the updated record."""
        try:
            # Use bulk update endpoint with keyword object including ID
            update_data = [
                {"id": keyword_id, "bidAmount": {"amount": str(bid_amount), "currency": currency.upper()}}
            ]
            response = self._request(
                "PUT",
                f"/campaigns/{campaign_id}/adgroups/{ad_group_id}/targetingkeywords/bulk",
                data=update_data,
            )
            return response.get("data") if isinstance(response, dict) else None
        except Exception as e:
            console.print(f"[red]Error updating keyword bid: {e}[/red]")
            return None

    def pause_keyword(self, campaign_id: int, ad_group_id: int, keyword_id: int) -> bool:
        """Pause a keyword."""
        try:
            # Use bulk update endpoint with keyword object including ID
            update_data = [{"id": keyword_id, "status": "PAUSED"}]
            response = self._request(
                "PUT",
                f"/campaigns/{campaign_id}/adgroups/{ad_group_id}/targetingkeywords/bulk",
                data=update_data,
            )
            return response is not None
        except Exception as e:
            console.print(f"[red]Error pausing keyword: {e}[/red]")
            return False

    def enable_keyword(self, campaign_id: int, ad_group_id: int, keyword_id: int) -> bool:
        """Enable a keyword."""
        try:
            # Use bulk update endpoint with keyword object including ID
            update_data = [{"id": keyword_id, "status": "ACTIVE"}]
            response = self._request(
                "PUT",
                f"/campaigns/{campaign_id}/adgroups/{ad_group_id}/targetingkeywords/bulk",
                data=update_data,
            )
            return response is not None
        except Exception as e:
            console.print(f"[red]Error enabling keyword: {e}[/red]")
            return False

    # =========================================================================
    # Campaign Negative Keyword CRUD Operations
    # =========================================================================

    def find_campaign_negative_keywords(
        self, campaign_id: int, conditions: Optional[list[dict[str, Any]]] = None
    ) -> list[dict[str, Any]]:
        """Find campaign-level negative keywords using selector conditions.

        Args:
            campaign_id: Campaign ID
            conditions: Optional selector conditions for filtering

        Returns:
            List of matching negative keywords
        """
        try:
            selector: dict[str, Any] = {
                "pagination": {"offset": 0, "limit": 1000},
            }
            if conditions:
                selector["conditions"] = conditions

            data = {"selector": selector}
            response = self._request(
                "POST",
                f"/campaigns/{campaign_id}/negativekeywords/find",
                data=data,
            )
            return response.get("data", []) if isinstance(response, dict) else []
        except Exception as e:
            console.print(f"[red]Error finding campaign negative keywords: {e}[/red]")
            return []

    def update_campaign_negative_keywords(
        self, campaign_id: int, updates: list[dict[str, Any]]
    ) -> Optional[list[dict[str, Any]]]:
        """Update campaign-level negative keywords in bulk.

        Args:
            campaign_id: Campaign ID
            updates: List of update dicts, e.g. [{"id": 123, "status": "PAUSED"}, ...]

        Returns:
            List of updated keyword data, or None on failure
        """
        if not updates:
            return []

        try:
            response = self._request(
                "PUT",
                f"/campaigns/{campaign_id}/negativekeywords/bulk",
                data=updates,
            )
            return response.get("data") if isinstance(response, dict) else None
        except Exception as e:
            console.print(f"[red]Error updating campaign negative keywords: {e}[/red]")
            return None

    def delete_campaign_negative_keywords(
        self, campaign_id: int, keyword_ids: list[int]
    ) -> bool:
        """Delete campaign-level negative keywords in bulk.

        Args:
            campaign_id: Campaign ID
            keyword_ids: List of negative keyword IDs to delete

        Returns:
            True on success, False on failure
        """
        if not keyword_ids:
            return True

        try:
            self._request(
                "POST",
                f"/campaigns/{campaign_id}/negativekeywords/delete/bulk",
                data=keyword_ids,
            )
            return True
        except Exception as e:
            console.print(f"[red]Error deleting campaign negative keywords: {e}[/red]")
            return False

    # =========================================================================
    # Ad Group Negative Keyword CRUD Operations
    # =========================================================================

    def get_ad_group_negative_keywords(
        self, campaign_id: int, ad_group_id: int
    ) -> list[dict[str, Any]]:
        """Get ad group-level negative keywords (handles pagination).

        Args:
            campaign_id: Campaign ID
            ad_group_id: Ad group ID

        Returns:
            List of negative keywords
        """
        try:
            return self._get_all_paginated(
                f"/campaigns/{campaign_id}/adgroups/{ad_group_id}/negativekeywords"
            )
        except Exception as e:
            console.print(f"[red]Error fetching ad group negative keywords: {e}[/red]")
            return []

    def find_ad_group_negative_keywords(
        self, campaign_id: int, conditions: Optional[list[dict[str, Any]]] = None
    ) -> list[dict[str, Any]]:
        """Find ad group-level negative keywords across all ad groups using selector conditions.

        Args:
            campaign_id: Campaign ID
            conditions: Optional selector conditions for filtering

        Returns:
            List of matching negative keywords
        """
        try:
            selector: dict[str, Any] = {
                "pagination": {"offset": 0, "limit": 1000},
            }
            if conditions:
                selector["conditions"] = conditions

            data = {"selector": selector}
            response = self._request(
                "POST",
                f"/campaigns/{campaign_id}/adgroups/negativekeywords/find",
                data=data,
            )
            return response.get("data", []) if isinstance(response, dict) else []
        except Exception as e:
            console.print(f"[red]Error finding ad group negative keywords: {e}[/red]")
            return []

    def update_ad_group_negative_keywords(
        self, campaign_id: int, ad_group_id: int, updates: list[dict[str, Any]]
    ) -> Optional[list[dict[str, Any]]]:
        """Update ad group-level negative keywords in bulk.

        Args:
            campaign_id: Campaign ID
            ad_group_id: Ad group ID
            updates: List of update dicts, e.g. [{"id": 123, "status": "PAUSED"}, ...]

        Returns:
            List of updated keyword data, or None on failure
        """
        if not updates:
            return []

        try:
            response = self._request(
                "PUT",
                f"/campaigns/{campaign_id}/adgroups/{ad_group_id}/negativekeywords/bulk",
                data=updates,
            )
            return response.get("data") if isinstance(response, dict) else None
        except Exception as e:
            console.print(f"[red]Error updating ad group negative keywords: {e}[/red]")
            return None

    def delete_ad_group_negative_keywords(
        self, campaign_id: int, ad_group_id: int, keyword_ids: list[int]
    ) -> bool:
        """Delete ad group-level negative keywords in bulk.

        Args:
            campaign_id: Campaign ID
            ad_group_id: Ad group ID
            keyword_ids: List of negative keyword IDs to delete

        Returns:
            True on success, False on failure
        """
        if not keyword_ids:
            return True

        try:
            self._request(
                "POST",
                f"/campaigns/{campaign_id}/adgroups/{ad_group_id}/negativekeywords/delete/bulk",
                data=keyword_ids,
            )
            return True
        except Exception as e:
            console.print(f"[red]Error deleting ad group negative keywords: {e}[/red]")
            return False

    # =========================================================================
    # Bulk Targeting Keyword Operations
    # =========================================================================

    def update_keywords_bulk(
        self, campaign_id: int, ad_group_id: int, updates: list[dict[str, Any]]
    ) -> Optional[list[dict[str, Any]]]:
        """Update targeting keywords in bulk.

        Args:
            campaign_id: Campaign ID
            ad_group_id: Ad group ID
            updates: List of update dicts, e.g.
                [{"id": 123, "bidAmount": {"amount": "2.5", "currency": "USD"}}, ...]

        Returns:
            List of updated keyword data, or None on failure
        """
        if not updates:
            return []

        try:
            response = self._request(
                "PUT",
                f"/campaigns/{campaign_id}/adgroups/{ad_group_id}/targetingkeywords/bulk",
                data=updates,
            )
            return response.get("data") if isinstance(response, dict) else None
        except Exception as e:
            console.print(f"[red]Error updating keywords in bulk: {e}[/red]")
            return None

    def find_targeting_keywords(
        self, campaign_id: int, conditions: Optional[list[dict[str, Any]]] = None
    ) -> list[dict[str, Any]]:
        """Find targeting keywords across all ad groups using selector conditions.

        Args:
            campaign_id: Campaign ID
            conditions: Optional selector conditions for filtering

        Returns:
            List of matching targeting keywords
        """
        try:
            selector: dict[str, Any] = {
                "pagination": {"offset": 0, "limit": 1000},
            }
            if conditions:
                selector["conditions"] = conditions

            data = {"selector": selector}
            response = self._request(
                "POST",
                f"/campaigns/{campaign_id}/adgroups/targetingkeywords/find",
                data=data,
            )
            return response.get("data", []) if isinstance(response, dict) else []
        except Exception as e:
            console.print(f"[red]Error finding targeting keywords: {e}[/red]")
            return []

    # =========================================================================
    # Reporting Operations
    # =========================================================================

    def get_campaign_report(
        self,
        campaign_id: Optional[int] = None,
        start_date: Optional[datetime] = None,
        end_date: Optional[datetime] = None,
        granularity: str = "DAILY",
    ) -> list[dict[str, Any]]:
        """Get campaign performance report.

        Reports are scoped to the configured ad account. Filter by campaign ID
        locally because the campaign report doesn't accept a campaignId filter.
        """
        default_start, end = report_window(30, end_date)
        start = start_date or default_start

        try:
            report_request = {
                "startTime": start.strftime("%Y-%m-%d"),
                "endTime": end.strftime("%Y-%m-%d"),
                "selector": {
                    "orderBy": [{"field": "localSpend", "sortOrder": "DESCENDING"}],
                    "pagination": {"offset": 0, "limit": 1000},
                },
                "timeZone": "UTC",
                "returnRecordsWithNoMetrics": True,
                "returnRowTotals": True,
                "returnGrandTotals": True,
            }
            if granularity != "DAILY":
                report_request["granularity"] = granularity

            response = self._request("POST", "/reports/campaigns", data=report_request)
            rows = response.get("data", {}).get("reportingDataResponse", {}).get("row", [])

            # Filter by campaign_id if provided
            if campaign_id and rows:
                rows = [r for r in rows if r.get("metadata", {}).get("campaignId") == campaign_id]

            return rows
        except Exception as e:
            console.print(f"[red]Error fetching campaign report: {e}[/red]")
            return []

    def get_keyword_report(
        self,
        campaign_id: int,
        start_date: Optional[datetime] = None,
        end_date: Optional[datetime] = None,
    ) -> list[dict[str, Any]]:
        """Get keyword performance report."""
        default_start, end = report_window(30, end_date)
        start = start_date or default_start

        try:
            report_request = {
                "startTime": start.strftime("%Y-%m-%d"),
                "endTime": end.strftime("%Y-%m-%d"),
                "selector": {
                    "orderBy": [{"field": "localSpend", "sortOrder": "DESCENDING"}],
                    "pagination": {"offset": 0, "limit": 1000},
                },
                "timeZone": "UTC",
                "returnRecordsWithNoMetrics": False,
                "returnRowTotals": True,
            }

            response = self._request(
                "POST",
                f"/reports/campaigns/{campaign_id}/keywords",
                data=report_request,
            )
            return response.get("data", {}).get("reportingDataResponse", {}).get("row", [])
        except Exception as e:
            console.print(f"[red]Error fetching keyword report: {e}[/red]")
            return []

    def get_ad_group_report(
        self,
        campaign_id: int,
        start_date: Optional[datetime] = None,
        end_date: Optional[datetime] = None,
    ) -> list[dict[str, Any]]:
        """Get ad group performance report."""
        default_start, end = report_window(30, end_date)
        start = start_date or default_start

        try:
            report_request = {
                "startTime": start.strftime("%Y-%m-%d"),
                "endTime": end.strftime("%Y-%m-%d"),
                "selector": {
                    "orderBy": [{"field": "localSpend", "sortOrder": "DESCENDING"}],
                    "pagination": {"offset": 0, "limit": 1000},
                },
                "timeZone": "UTC",
                "returnRecordsWithNoMetrics": True,
                "returnRowTotals": True,
            }

            response = self._request(
                "POST",
                f"/reports/campaigns/{campaign_id}/adgroups",
                data=report_request,
            )
            return response.get("data", {}).get("reportingDataResponse", {}).get("row", [])
        except Exception as e:
            console.print(f"[red]Error fetching ad group report: {e}[/red]")
            return []

    def get_search_terms_report(
        self,
        campaign_id: int,
        start_date: Optional[datetime] = None,
        end_date: Optional[datetime] = None,
    ) -> list[dict[str, Any]]:
        """Get search terms report.

        Note: Search terms reports require:
        - returnRecordsWithNoMetrics=false
        - timeZone="ORTZ" (Organization Relative Time Zone)
        """
        default_start, end = report_window(30, end_date)
        start = start_date or default_start

        try:
            report_request = {
                "startTime": start.strftime("%Y-%m-%d"),
                "endTime": end.strftime("%Y-%m-%d"),
                "selector": {
                    "orderBy": [{"field": "localSpend", "sortOrder": "DESCENDING"}],
                    "pagination": {"offset": 0, "limit": 1000},
                },
                "timeZone": "ORTZ",  # Required for search terms
                "returnRecordsWithNoMetrics": False,  # Required for search terms
                "returnRowTotals": True,
            }

            response = self._request(
                "POST",
                f"/reports/campaigns/{campaign_id}/searchterms",
                data=report_request,
            )
            return response.get("data", {}).get("reportingDataResponse", {}).get("row", [])
        except Exception as e:
            console.print(f"[red]Error fetching search terms report: {e}[/red]")
            return []

    def get_impression_share_report(
        self,
        campaign_id: int,
        start_date: Optional[datetime] = None,
        end_date: Optional[datetime] = None,
    ) -> list[dict[str, Any]]:
        """Get App Store impression-share ranges for a campaign's app and countries."""
        campaign = self.get_campaign(campaign_id)
        if not campaign or not campaign.get("adamId"):
            return []
        default_start, end = report_window(30, end_date)
        start = start_date or default_start
        filters = [filter_by("promotedObjectId", [str(campaign["adamId"])], "IN")]
        if campaign.get("countriesOrRegions"):
            filters.append(filter_by("countryOrRegion", campaign["countriesOrRegions"], "IN"))
        return self._impression_share(filters, start.date().isoformat(), end.date().isoformat(), "DAILY")

    def _impression_share(self, filters, start, end, granularity):
        rows = []
        while True:
            response = self._platform_request("POST", "/insights/apps/impression-share/query", {
                "filters": filters,
                "timeRange": {"start": start, "end": end, "granularity": granularity},
                "options": {"impressionShareReportType": "ALL_SLOTS"},
                "pagination": {"offset": len(rows), "pageSize": 100},
            })
            page = (response.get("result") or {}).get("rows") or []
            rows.extend(page)
            total = (response.get("pagination") or {}).get("totalCount")
            if not page or (total is not None and len(rows) >= total) or (total is None and len(page) < 100):
                return rows

    def get_keyword_recommendations(
        self,
        app_id: str,
        campaign_id: int | None = None,
        ad_group_id: int | None = None,
        keywords: list[str] | None = None,
    ) -> list[dict[str, Any]]:
        """Query keyword suggestions and their App Store popularity."""
        filters = [
            filter_by("promotedObjectId", [str(app_id)]),
            filter_by("promotedObjectType", ["APPSTORE_APP"]),
        ]
        if keywords:
            filters.append(filter_by("terms", keywords, "IN"))
        if campaign_id:
            countries = self.get_campaign_geo_targeting(campaign_id)
            if countries:
                filters.append(filter_by("countriesOrRegions", countries, "IN"))
        try:
            result = self._platform_request("POST", "/suggestions/keywords/query", {
                "filters": filters,
                "pagination": {"offset": 0, "pageSize": 100},
            })
            return sorted(result.get("result") or [], key=lambda item: item.get("popularity") or 0, reverse=True)
        except Exception as exc:
            console.print(f"[red]Error fetching keyword suggestions: {exc}[/red]")
            return []

    # =========================================================================
    # Geo Targeting Operations
    # =========================================================================

    def geo_search(
        self,
        query: str,
        entity: Optional[str] = None,
        country_code: str = "US",
        limit: int = 20,
        offset: int = 0,
    ) -> list[dict[str, Any]]:
        """Search for geo locations.

        Args:
            query: Search query string
            entity: Entity type filter (Country, AdminArea, Locality)
            country_code: Country code to search within
            limit: Maximum results to return
            offset: Pagination offset

        Returns:
            List of matching geo locations
        """
        params: dict[str, Any] = {
            "query": query,
            "countrycode": country_code,
            "limit": limit,
            "offset": offset,
        }
        if entity:
            params["entity"] = entity

        try:
            response = self._request("GET", "/search/geo", params=params)
            return response.get("data", []) if isinstance(response, dict) else []
        except Exception as e:
            console.print(f"[red]Error searching geo locations: {e}[/red]")
            return []

    def get_geo_locations(self, geo_requests: list[dict[str, str]]) -> list[dict[str, Any]]:
        """Look up specific geo locations by ID and entity.

        Args:
            geo_requests: List of dicts with 'id' and 'entity' keys,
                          e.g. [{"id": "US", "entity": "Country"}, ...]

        Returns:
            List of geo location details
        """
        try:
            response = self._request("POST", "/search/geo", data=geo_requests)
            return response.get("data", []) if isinstance(response, dict) else []
        except Exception as e:
            console.print(f"[red]Error fetching geo locations: {e}[/red]")
            return []

    def get_campaign_geo_targeting(self, campaign_id: int) -> list[str]:
        """Get geo targeting (countriesOrRegions) for a campaign.

        Args:
            campaign_id: Campaign ID

        Returns:
            List of country/region codes
        """
        campaign = self.get_campaign(campaign_id)
        if campaign:
            return campaign.get("countriesOrRegions", [])
        return []

    def update_campaign_countries(
        self, campaign_id: int, countries: list[str]
    ) -> Optional[dict[str, Any]]:
        """Update a campaign's country targeting.

        Sets countriesOrRegions and clearGeoTargetingOnCountryOrRegionChange
        to reset any sub-country geo targeting when countries change.

        Args:
            campaign_id: Campaign ID
            countries: List of country/region codes (e.g. ["US", "CA"])

        Returns:
            Updated campaign data or None on failure
        """
        updates = {
            "countriesOrRegions": countries,
            "clearGeoTargetingOnCountryOrRegionChange": True,
        }
        return self.update_campaign(campaign_id, updates)

    # =========================================================================
    # Budget Order Operations
    # =========================================================================

    def get_budget_orders(self) -> list[dict[str, Any]]:
        """Get all budget orders for the organization (handles pagination)."""
        try:
            return self._get_all_paginated("/budgetorders")
        except Exception as e:
            console.print(f"[red]Error fetching budget orders: {e}[/red]")
            return []

    def get_budget_order(self, bo_id: int) -> Optional[dict[str, Any]]:
        """Get a specific budget order by ID."""
        try:
            response = self._request("GET", f"/budgetorders/{bo_id}")
            return response.get("data") if isinstance(response, dict) else None
        except Exception as e:
            console.print(f"[red]Error fetching budget order {bo_id}: {e}[/red]")
            return None

    def create_budget_order(
        self,
        name: str,
        budget: float,
        start_date: str,
        end_date: str,
        currency: str = "USD",
        **kwargs: Any,
    ) -> Optional[dict[str, Any]]:
        """Create a new budget order.

        Args:
            name: Budget order name
            budget: Budget amount in USD
            start_date: Start date (YYYY-MM-DD)
            end_date: End date (YYYY-MM-DD)
            **kwargs: Additional fields (e.g. clientName, primaryBuyerEmail)

        Returns:
            Created budget order data or None on failure
        """
        try:
            bo_data: dict[str, Any] = {
                "name": name,
                "budget": {"amount": str(budget), "currency": currency.upper()},
                "startDate": start_date,
                "endDate": end_date,
            }
            bo_data.update(kwargs)

            response = self._request("POST", "/budgetorders", data=bo_data)
            return response.get("data") if isinstance(response, dict) else None
        except Exception as e:
            console.print(f"[red]Error creating budget order: {e}[/red]")
            return None

    def update_budget_order(self, bo_id: int, updates: dict[str, Any]) -> Optional[dict[str, Any]]:
        """Update a budget order.

        Args:
            bo_id: Budget order ID
            updates: Fields to update

        Returns:
            Updated budget order data or None on failure
        """
        try:
            response = self._request("PUT", f"/budgetorders/{bo_id}", data=updates)
            return response.get("data") if isinstance(response, dict) else None
        except Exception as e:
            console.print(f"[red]Error updating budget order {bo_id}: {e}[/red]")
            return None

    def get_campaign_budget_status(self) -> list[dict[str, Any]]:
        """Get budget status for all campaigns, including spend data.

        Returns a list of dicts with campaign info and budget fields:
            id, name, budgetAmount, dailyBudgetAmount, status, displayStatus,
            totalSpend (from report data).
        """
        campaigns = self.get_campaigns()
        if not campaigns:
            return []

        # Fetch campaign reports for spend data
        report_rows = self.get_campaign_report()
        spend_by_campaign: dict[int, float] = {}
        for row in report_rows:
            cid = row.get("metadata", {}).get("campaignId")
            totals = row.get("total", {})
            spend = float(totals.get("localSpend", {}).get("amount", 0))
            if cid:
                spend_by_campaign[cid] = spend

        results: list[dict[str, Any]] = []
        for campaign in campaigns:
            cid = campaign.get("id")
            results.append({
                "id": cid,
                "name": campaign.get("name", ""),
                "budgetAmount": campaign.get("budgetAmount"),
                "dailyBudgetAmount": campaign.get("dailyBudgetAmount"),
                "status": campaign.get("status", "UNKNOWN"),
                "displayStatus": campaign.get("displayStatus", "UNKNOWN"),
                "servingStatus": campaign.get("servingStatus", "UNKNOWN"),
                "totalSpend": spend_by_campaign.get(cid, 0.0),
            })

        return results

    # =========================================================================
    # ACL / User / App Search Operations
    # =========================================================================

    def get_acls(self) -> list[dict[str, Any]]:
        """Get access control list (organizations and roles).

        This endpoint does NOT require the X-AP-Context header.
        """
        try:
            response = self._request("GET", "/acls", skip_org_context=True)
            return response.get("data", []) if isinstance(response, dict) else []
        except Exception as e:
            console.print(f"[red]Error fetching ACLs: {e}[/red]")
            return []

    def get_me(self) -> Optional[dict[str, Any]]:
        """Get current user info.

        This endpoint does NOT require the X-AP-Context header.
        """
        try:
            response = self._request("GET", "/me", skip_org_context=True)
            return response.get("data") if isinstance(response, dict) else None
        except Exception as e:
            console.print(f"[red]Error fetching user info: {e}[/red]")
            return None

    def search_apps(
        self, query: str, return_owned: bool = True, limit: int = 50
    ) -> list[dict[str, Any]]:
        """Search for iOS apps on the App Store.

        Args:
            query: Search query string
            return_owned: If True, only return apps owned by the org
            limit: Maximum results to return

        Returns:
            List of matching app records
        """
        params = {
            "query": query,
            "returnOwnedApps": str(return_owned).lower(),
            "limit": limit,
        }
        try:
            response = self._request("GET", "/search/apps", params=params)
            return response.get("data", []) if isinstance(response, dict) else []
        except Exception as e:
            console.print(f"[red]Error searching apps: {e}[/red]")
            return []

    def get_app_eligibility(
        self, adam_id: int, conditions: Optional[list[str]] = None
    ) -> Optional[dict[str, Any]]:
        """Get advertising eligibility for an app.

        Args:
            adam_id: Apple App ID
            conditions: Optional list of eligibility conditions to check

        Returns:
            Eligibility data or None on failure
        """
        try:
            data = {}
            if conditions:
                data["conditions"] = conditions
            response = self._request(
                "POST", f"/apps/{adam_id}/eligibilities/find", data=data
            )
            return response.get("data") if isinstance(response, dict) else None
        except Exception as e:
            console.print(f"[red]Error fetching app eligibility for {adam_id}: {e}[/red]")
            return None

    def get_supported_countries(
        self, countries: Optional[list[str]] = None
    ) -> list[dict[str, Any]]:
        """Get supported countries/regions for advertising.

        Args:
            countries: Optional list of country codes to filter

        Returns:
            List of supported country/region records
        """
        params: dict[str, Any] = {}
        if countries:
            params["countriesOrRegions"] = ",".join(countries)
        try:
            response = self._request("GET", "/countries-or-regions", params=params)
            return response.get("data", []) if isinstance(response, dict) else []
        except Exception as e:
            console.print(f"[red]Error fetching supported countries: {e}[/red]")
            return []

    def get_app_preview_device_sizes(self) -> list[dict[str, Any]]:
        """Get available asset dimensions by device for the active app."""
        if self.app_config is None:
            return []
        devices = {}
        assets = {}
        for page in self.get_product_pages(self.app_config.app_id):
            for locale in self.get_product_page_locales(self.app_config.app_id, page["id"]):
                for device, group in (locale.get("assetsByDevice") or {}).items():
                    for reference in group.get("assets") or []:
                        asset_id = reference.get("assetId")
                        if not asset_id:
                            continue
                        if asset_id not in assets:
                            try:
                                response = self._platform_request("GET", f"/assets/{UUID(asset_id)}")
                            except (ConnectionError, ValueError) as exc:
                                console.print(f"[red]Error fetching an app asset's dimensions: {exc}[/red]")
                                assets[asset_id] = {}
                            else:
                                assets[asset_id] = (response.get("result") or {}).get("assetDetails") or {}
                        dimensions = assets[asset_id]
                        if dimensions.get("width") and dimensions.get("height"):
                            key = device, dimensions["width"], dimensions["height"]
                            devices[key] = {"deviceClass": device, "width": key[1], "height": key[2]}
        return list(devices.values())

    # =========================================================================
    # Ad Operations
    # =========================================================================

    def get_ads(self, campaign_id: int, ad_group_id: int) -> list[dict[str, Any]]:
        """Get all ads for an ad group (handles pagination).

        Args:
            campaign_id: Campaign ID
            ad_group_id: Ad group ID

        Returns:
            List of ads
        """
        try:
            return self._get_all_paginated(
                f"/campaigns/{campaign_id}/adgroups/{ad_group_id}/ads"
            )
        except Exception as e:
            console.print(f"[red]Error fetching ads: {e}[/red]")
            return []

    def get_ad(
        self, campaign_id: int, ad_group_id: int, ad_id: int
    ) -> Optional[dict[str, Any]]:
        """Get a specific ad by ID.

        Args:
            campaign_id: Campaign ID
            ad_group_id: Ad group ID
            ad_id: Ad ID

        Returns:
            Ad data or None on failure
        """
        try:
            response = self._request(
                "GET",
                f"/campaigns/{campaign_id}/adgroups/{ad_group_id}/ads/{ad_id}",
            )
            return response.get("data") if isinstance(response, dict) else None
        except Exception as e:
            console.print(f"[red]Error fetching ad {ad_id}: {e}[/red]")
            return None

    def create_ad(
        self,
        campaign_id: int,
        ad_group_id: int,
        creative_id: int,
        name: str,
        status: str = "ENABLED",
    ) -> Optional[dict[str, Any]]:
        """Create an ad in an ad group.

        Args:
            campaign_id: Campaign ID
            ad_group_id: Ad group ID
            creative_id: Creative ID to associate with the ad
            name: Ad name
            status: Initial status (ENABLED or PAUSED)

        Returns:
            Created ad data or None on failure
        """
        try:
            ad_data = {
                "name": name,
                "creativeId": creative_id,
                "status": status,
            }
            response = self._request(
                "POST",
                f"/campaigns/{campaign_id}/adgroups/{ad_group_id}/ads",
                data=ad_data,
            )
            return response.get("data") if isinstance(response, dict) else None
        except Exception as e:
            console.print(f"[red]Error creating ad: {e}[/red]")
            return None

    def update_ad(
        self, campaign_id: int, ad_group_id: int, ad_id: int, updates: dict[str, Any]
    ) -> Optional[dict[str, Any]]:
        """Update an ad.

        Args:
            campaign_id: Campaign ID
            ad_group_id: Ad group ID
            ad_id: Ad ID
            updates: Fields to update

        Returns:
            Updated ad data or None on failure
        """
        try:
            response = self._request(
                "PUT",
                f"/campaigns/{campaign_id}/adgroups/{ad_group_id}/ads/{ad_id}",
                data=updates,
            )
            return response.get("data") if isinstance(response, dict) else None
        except Exception as e:
            console.print(f"[red]Error updating ad {ad_id}: {e}[/red]")
            return None

    def delete_ad(self, campaign_id: int, ad_group_id: int, ad_id: int) -> bool:
        """Delete an ad.

        Args:
            campaign_id: Campaign ID
            ad_group_id: Ad group ID
            ad_id: Ad ID

        Returns:
            True on success, False on failure
        """
        try:
            self._request(
                "DELETE",
                f"/campaigns/{campaign_id}/adgroups/{ad_group_id}/ads/{ad_id}",
            )
            return True
        except Exception as e:
            console.print(f"[red]Error deleting ad {ad_id}: {e}[/red]")
            return False

    def find_ads(
        self, campaign_id: Optional[int] = None, conditions: Optional[list[dict[str, Any]]] = None
    ) -> list[dict[str, Any]]:
        """Find ads using selector conditions.

        Args:
            campaign_id: Optional campaign ID to scope the search
            conditions: Optional selector conditions for filtering

        Returns:
            List of matching ads
        """
        try:
            selector: dict[str, Any] = {
                "pagination": {"offset": 0, "limit": 1000},
            }
            if conditions:
                selector["conditions"] = conditions

            data = {"selector": selector}

            if campaign_id:
                endpoint = f"/campaigns/{campaign_id}/ads/find"
            else:
                endpoint = "/ads/find"

            response = self._request("POST", endpoint, data=data)
            return response.get("data", []) if isinstance(response, dict) else []
        except Exception as e:
            console.print(f"[red]Error finding ads: {e}[/red]")
            return []

    # =========================================================================
    # Creative Operations
    # =========================================================================

    def get_creatives(self) -> list[dict[str, Any]]:
        """Get all creatives (handles pagination).

        Returns:
            List of creatives
        """
        try:
            return self._get_all_paginated("/creatives")
        except Exception as e:
            console.print(f"[red]Error fetching creatives: {e}[/red]")
            return []

    def get_creative(self, creative_id: int) -> Optional[dict[str, Any]]:
        """Get a specific creative by ID.

        Args:
            creative_id: Creative ID

        Returns:
            Creative data or None on failure
        """
        try:
            response = self._request("GET", f"/creatives/{creative_id}")
            return response.get("data") if isinstance(response, dict) else None
        except Exception as e:
            console.print(f"[red]Error fetching creative {creative_id}: {e}[/red]")
            return None

    def create_creative(
        self,
        adam_id: int,
        name: str,
        creative_type: str,
        product_page_id: Optional[str] = None,
    ) -> Optional[dict[str, Any]]:
        """Create a creative.

        Args:
            adam_id: App Adam ID
            name: Creative name
            creative_type: Type of creative (e.g., CUSTOM_PRODUCT_PAGE)
            product_page_id: Optional product page ID for custom product page creatives

        Returns:
            Created creative data or None on failure
        """
        try:
            creative_data: dict[str, Any] = {
                "adamId": adam_id,
                "name": name,
                "type": creative_type,
            }
            if product_page_id:
                creative_data["productPageId"] = product_page_id

            response = self._request("POST", "/creatives", data=creative_data)
            return response.get("data") if isinstance(response, dict) else None
        except Exception as e:
            console.print(f"[red]Error creating creative: {e}[/red]")
            return None

    def find_creatives(
        self, conditions: Optional[list[dict[str, Any]]] = None
    ) -> list[dict[str, Any]]:
        """Find creatives using selector conditions.

        Args:
            conditions: Optional selector conditions for filtering

        Returns:
            List of matching creatives
        """
        try:
            selector: dict[str, Any] = {
                "pagination": {"offset": 0, "limit": 1000},
            }
            if conditions:
                selector["conditions"] = conditions

            data = {"selector": selector}
            response = self._request("POST", "/creatives/find", data=data)
            return response.get("data", []) if isinstance(response, dict) else []
        except Exception as e:
            console.print(f"[red]Error finding creatives: {e}[/red]")
            return []

    # =========================================================================
    # Product Page Operations
    # =========================================================================

    def get_product_pages(self, adam_id: int) -> list[dict[str, Any]]:
        """Get custom product pages for an app.

        Args:
            adam_id: App Adam ID

        Returns:
            List of product pages
        """
        try:
            return self._get_all_paginated(f"/apps/{adam_id}/product-pages")
        except Exception as e:
            console.print(f"[red]Error fetching product pages: {e}[/red]")
            return []

    def get_product_page_locales(
        self, adam_id: int, product_page_id: str
    ) -> list[dict[str, Any]]:
        """Get locale details for a product page.

        Args:
            adam_id: App Adam ID
            product_page_id: Product page ID

        Returns:
            List of locale details
        """
        try:
            return self._get_all_paginated(
                f"/apps/{adam_id}/product-pages/{product_page_id}/locale-details"
            )
        except Exception as e:
            console.print(f"[red]Error fetching product page locales: {e}[/red]")
            return []

    # =========================================================================
    # Rejection Reasons & App Assets
    # =========================================================================

    def find_rejection_reasons(
        self, conditions: Optional[list[dict[str, Any]]] = None
    ) -> list[dict[str, Any]]:
        """Find product page rejection reasons.

        Args:
            conditions: Optional selector conditions for filtering

        Returns:
            List of rejection reasons
        """
        try:
            selector: dict[str, Any] = {
                "pagination": {"offset": 0, "limit": 1000},
            }
            if conditions:
                selector["conditions"] = conditions

            data = {"selector": selector}
            response = self._request("POST", "/product-page-reasons/find", data=data)
            return response.get("data", []) if isinstance(response, dict) else []
        except Exception as e:
            console.print(f"[red]Error finding rejection reasons: {e}[/red]")
            return []

    def find_app_assets(
        self, adam_id: int, conditions: Optional[list[dict[str, Any]]] = None
    ) -> list[dict[str, Any]]:
        """Find app assets (screenshots, previews, etc.).

        Args:
            adam_id: App Adam ID
            conditions: Optional selector conditions for filtering

        Returns:
            List of app assets
        """
        try:
            selector: dict[str, Any] = {
                "pagination": {"offset": 0, "limit": 1000},
            }
            if conditions:
                selector["conditions"] = conditions

            data = {"selector": selector}
            response = self._request(
                "POST", f"/apps/{adam_id}/assets/find", data=data
            )
            return response.get("data", []) if isinstance(response, dict) else []
        except Exception as e:
            console.print(f"[red]Error finding app assets: {e}[/red]")
            return []

    # =========================================================================
    # Custom / Impression Share Reports (Async)
    # =========================================================================

    def create_custom_report(
        self,
        name: str,
        start_time: str,
        end_time: str,
        granularity: str = "DAILY",
        conditions: Optional[list[dict[str, Any]]] = None,
    ) -> Optional[dict[str, Any]]:
        """Run v1 impression share synchronously and save the result for list/get."""
        if not self.app_config or not self.app_config.app_id:
            raise ValueError("Select an app before querying impression share")
        period = {"DAILY": "DAILY", "WEEKLY": "WEEKLY_SUN_SAT"}.get(granularity)
        if not period:
            raise ValueError("Apple Ads v1 impression share supports daily or Sunday–Saturday weekly reports")
        filters = [filter_by("promotedObjectId", [str(self.app_config.app_id)], "IN")]
        for condition in conditions or []:
            field = {"adamId": "promotedObjectId", "countryOrRegion": "countryOrRegion",
                     "countryOrRegionCode": "countryOrRegion", "searchTermText": "searchTerm"}.get(
                condition["field"], condition["field"]
            )
            if field == "promotedObjectId":
                raise ValueError("Select a different app to change the impression share scope")
            operator = condition.get("operator", "EQUALS")
            values = condition.get("values", condition.get("value"))
            if isinstance(values, list) and len(values) == 1 and operator == "EQUALS":
                values = values[0]
            filters.append(filter_by(field, values, operator))
        if not any(item["field"] == "countryOrRegion" for item in filters):
            if self.app_config.default_countries:
                filters.append(filter_by("countryOrRegion", self.app_config.default_countries, "IN"))
        try:
            rows = self._impression_share(filters, start_time, end_time, period)
            report_id = str(uuid4())
            report_dir = CUSTOM_REPORTS_DIR / str(self.ad_account_id)
            report_path = report_dir / f"{report_id}.json"
            report = {"id": report_id, "name": name, "startTime": start_time, "endTime": end_time,
                      "state": "COMPLETED", "granularity": granularity, "rows": rows,
                      "rowCount": len(rows), "localPath": str(report_path)}
            report_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(mode="w", dir=report_dir, delete=False) as handle:
                temp_path = Path(handle.name)
                try:
                    json.dump(report, handle, ensure_ascii=False)
                    handle.flush()
                    temp_path.replace(report_path)
                finally:
                    temp_path.unlink(missing_ok=True)
            return report
        except (ConnectionError, OSError, ValueError) as exc:
            console.print(f"[red]Error creating impression share report: {exc}[/red]")
            return None

    def get_custom_report(self, report_id: str) -> Optional[dict[str, Any]]:
        """Load a saved v1 impression share report."""
        try:
            filename = f"{UUID(report_id)}.json"
            return json.loads((CUSTOM_REPORTS_DIR / str(self.ad_account_id) / filename).read_text())
        except (OSError, ValueError):
            return None

    def get_all_custom_reports(self, limit: int = 50) -> list[dict[str, Any]]:
        """List the most recent local reports."""
        report_dir = CUSTOM_REPORTS_DIR / str(self.ad_account_id)
        reports = sorted(report_dir.glob("*.json"), key=lambda path: path.stat().st_mtime, reverse=True)
        return [report for path in reports[:max(0, min(limit, 50))]
                if (report := self.get_custom_report(path.stem))]

    # =========================================================================
    # Ad-Level Reports
    # =========================================================================

    def get_ad_report(
        self,
        campaign_id: int,
        start_date: Optional[datetime] = None,
        end_date: Optional[datetime] = None,
        granularity: str = "DAILY",
    ) -> list[dict[str, Any]]:
        """Get ad-level performance report.

        NOTE: orderBy is REQUIRED in the selector for ad reports.

        Args:
            campaign_id: Campaign ID
            start_date: Report start date
            end_date: Report end date
            granularity: DAILY, WEEKLY, or MONTHLY

        Returns:
            List of report rows
        """
        default_start, end = report_window(30, end_date)
        start = start_date or default_start

        try:
            report_request = {
                "startTime": start.strftime("%Y-%m-%d"),
                "endTime": end.strftime("%Y-%m-%d"),
                "selector": {
                    "orderBy": [{"field": "impressions", "sortOrder": "DESCENDING"}],
                    "pagination": {"offset": 0, "limit": 1000},
                },
                "timeZone": "UTC",
                "returnRecordsWithNoMetrics": False,
                "returnRowTotals": True,
            }
            if granularity != "DAILY":
                report_request["granularity"] = granularity

            response = self._request(
                "POST",
                f"/reports/campaigns/{campaign_id}/ads",
                data=report_request,
            )
            return response.get("data", {}).get("reportingDataResponse", {}).get("row", [])
        except Exception as e:
            console.print(f"[red]Error fetching ad report for campaign {campaign_id}: {e}[/red]")
            return []

    # =========================================================================
    # Keyword within Ad Group Reports
    # =========================================================================

    def get_keyword_adgroup_report(
        self,
        campaign_id: int,
        ad_group_id: int,
        start_date: Optional[datetime] = None,
        end_date: Optional[datetime] = None,
    ) -> list[dict[str, Any]]:
        """Get keyword performance report within a specific ad group.

        Response includes insights.bidRecommendation.suggestedBidAmount for
        each keyword row.

        Args:
            campaign_id: Campaign ID
            ad_group_id: Ad group ID
            start_date: Report start date
            end_date: Report end date

        Returns:
            List of report rows (with insights containing bid recommendations)
        """
        default_start, end = report_window(30, end_date)
        start = start_date or default_start

        try:
            report_request = {
                "startTime": start.strftime("%Y-%m-%d"),
                "endTime": end.strftime("%Y-%m-%d"),
                "selector": {
                    "orderBy": [{"field": "impressions", "sortOrder": "DESCENDING"}],
                    "pagination": {"offset": 0, "limit": 1000},
                },
                "timeZone": "UTC",
                "returnRecordsWithNoMetrics": False,
                "returnRowTotals": True,
            }

            response = self._request(
                "POST",
                f"/reports/campaigns/{campaign_id}/adgroups/{ad_group_id}/keywords",
                data=report_request,
            )
            return response.get("data", {}).get("reportingDataResponse", {}).get("row", [])
        except Exception as e:
            console.print(
                f"[red]Error fetching keyword report for campaign {campaign_id} "
                f"ad group {ad_group_id}: {e}[/red]"
            )
            return []

    # =========================================================================
    # Search Term within Ad Group Reports
    # =========================================================================

    def get_search_terms_adgroup_report(
        self,
        campaign_id: int,
        ad_group_id: int,
        start_date: Optional[datetime] = None,
        end_date: Optional[datetime] = None,
    ) -> list[dict[str, Any]]:
        """Get search terms report within a specific ad group.

        NOTE: timeZone must be "ORTZ" for search term reports.

        Args:
            campaign_id: Campaign ID
            ad_group_id: Ad group ID
            start_date: Report start date
            end_date: Report end date

        Returns:
            List of search term report rows
        """
        default_start, end = report_window(30, end_date)
        start = start_date or default_start

        try:
            report_request = {
                "startTime": start.strftime("%Y-%m-%d"),
                "endTime": end.strftime("%Y-%m-%d"),
                "selector": {
                    "orderBy": [{"field": "impressions", "sortOrder": "DESCENDING"}],
                    "pagination": {"offset": 0, "limit": 1000},
                },
                "timeZone": "ORTZ",
                "returnRecordsWithNoMetrics": False,
                "returnRowTotals": True,
            }

            response = self._request(
                "POST",
                f"/reports/campaigns/{campaign_id}/adgroups/{ad_group_id}/searchterms",
                data=report_request,
            )
            return response.get("data", {}).get("reportingDataResponse", {}).get("row", [])
        except Exception as e:
            console.print(
                f"[red]Error fetching search terms for campaign {campaign_id} "
                f"ad group {ad_group_id}: {e}[/red]"
            )
            return []
