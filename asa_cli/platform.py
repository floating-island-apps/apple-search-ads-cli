"""Translate the CLI's public request and result shapes to Apple Ads Platform API v1."""

from datetime import date
from urllib.parse import quote


BASE_URL = "https://api.ads.apple.com/v1"
PAGE_SIZE = 100

STATUS = {"ACTIVE": "ENABLED"}
PLACEMENTS = {
    "APPSTORE_SEARCH_RESULTS": "SEARCH",
    "APPSTORE_SEARCH_TAB": "DISPLAY",
    "APPSTORE_TODAY_TAB": "DISPLAY",
    "APPSTORE_PRODUCT_PAGES": "DISPLAY",
}
TARGETING_FIELDS = {
    "country": "country",
    "adminArea": "adminArea",
    "locality": "locality",
    "postalCode": "postalCode",
    "deviceClass": "deviceClass",
    "age": "minAge",
    "gender": "gender",
    "appCategory": "appCategory",
    "appDownloaders": "appDownloader",
    "daypart": "daypart",
}


def filter_by(field, value, operator="EQUALS"):
    result = {"field": field, "operator": operator}
    if value is not None:
        result["value"] = value
    return result


def _fields(data, *names):
    return {name: data[name] for name in names if name in data}


def _money(amount):
    return {"amount": amount["amount"], "currency": amount["currency"]}


def _active_status(status):
    return "ACTIVE" if status == "ENABLED" else status


def _campaign_payload(payload, account_id=None):
    data = payload.get("campaign", payload)
    result = _fields(data, "name", "status", "startTime", "endTime", "bidStrategy",
                     "targeting", "dailyBudget", "sharedBudgets", "invoiceDetail",
                     "regulationResponses")
    if "budgetAmount" in data:
        raise ValueError("Apple Ads v1 does not support campaign lifetime budgets; use a daily budget")
    if data.get("dailyBudgetAmount") is not None:
        result["dailyBudget"] = {"value": _money(data["dailyBudgetAmount"])}
    targeting = dict(result.get("targeting") or {})
    if "countriesOrRegions" in data:
        targeting["countryOrRegion"] = {"include": data["countriesOrRegions"]}
    if "supplySources" in data:
        targeting["supplyPlacement"] = {"include": data["supplySources"]}
    if account_id is not None:
        promoted_object = data.get("promotedObjectId") or data.get("adamId")
        if not promoted_object:
            raise ValueError("Campaign creation requires a promoted App Store app ID")
        result.update({
            "adAccountId": account_id,
            "billingEvent": data.get("billingEvent", "TAPS"),
            "promotedObjectType": data.get("promotedObjectType", "APPSTORE_APP"),
            "promotedObjectId": str(promoted_object),
        })
        targeting.setdefault("supplySource", {"include": ["APPSTORE"]})
        event = result["billingEvent"]
        if event in ("TAPS", "IMPRESSIONS", "INSTALLS"):
            kind, goal = {"TAPS": ("MANUAL_CPT", "TAP"),
                          "IMPRESSIONS": ("MANUAL_CPM", "IMPRESSION"),
                          "INSTALLS": ("MAX_CONVERSIONS", "INSTALL")}[event]
            result.setdefault("bidStrategy", {"bidStrategyType": kind, "bidStrategyGoal": goal})
    if targeting:
        result["targeting"] = targeting
    return result


def _ad_group_payload(data, campaign_id=None):
    result = _fields(data, "name", "status", "startTime", "endTime", "automatedKeywordsOptIn",
                     "automatedKeywordsRequired", "targeting", "bidStrategy", "cpaCap")
    pricing = data.get("pricingModel", "CPT")
    if pricing == "CPC":
        pricing = "CPT"
    if campaign_id is not None:
        result["campaignId"] = int(campaign_id)
        result["pricingModel"] = pricing
    if "defaultBidAmount" in data:
        result["bidStrategy"] = {
            **result.get("bidStrategy", {}),
            "bid": _money(data["defaultBidAmount"]),
        }
        if campaign_id is not None:
            kind, goal = {"CPT": ("MANUAL_CPT", "TAP"),
                          "CPM": ("MANUAL_CPM", "IMPRESSION"),
                          "CPA": ("MAX_CONVERSIONS", "INSTALL")}[pricing]
            result["bidStrategy"].setdefault("bidStrategyType", kind)
            result["bidStrategy"].setdefault("bidStrategyGoal", goal)
    if "cpaGoal" in data:
        result["cpaCap"] = {"value": _money(data["cpaGoal"])}
    if "targetingDimensions" in data:
        targeting = dict(result.get("targeting") or {})
        for legacy, values in (data["targetingDimensions"] or {}).items():
            if values is None:
                continue
            if legacy == "age":
                for key in ("minAge", "maxAge"):
                    if key in values:
                        targeting[key] = {"include": [str(values[key])]}
                continue
            field = TARGETING_FIELDS.get(legacy)
            if field is None:
                raise ValueError(f"v1 has no ad group targeting mapping for {legacy}")
            targeting[field] = {
                new: [str(value) for value in values[old]]
                for old, new in (("included", "include"), ("excluded", "exclude"))
                if values.get(old) is not None
            }
        result["targeting"] = targeting
    return result


def _budget_payload(data, account_id=None):
    result = _fields(data, "name", "startTime", "endTime", "value", "adAccountIds", "invoiceDetail")
    for date_field, time_field in (("startDate", "startTime"), ("endDate", "endTime")):
        if date_field in data:
            result[time_field] = f"{date.fromisoformat(data[date_field]).isoformat()}T00:00:00Z"
    if "budget" in data:
        result["value"] = _money(data["budget"])
    invoice = dict(result.get("invoiceDetail") or {})
    invoice.update(_fields(data, "orderNumber", "clientName", "primaryBuyerName",
                           "primaryBuyerEmail", "billingEmail"))
    if account_id is not None:
        result.setdefault("adAccountIds", [account_id])
        if any(not invoice.get(key) for key in ("primaryBuyerName", "primaryBuyerEmail", "billingEmail")):
            raise ValueError("Shared budgets require primary buyer name, primary buyer email and billing email")
    if invoice:
        result["invoiceDetail"] = invoice
    return result


def _keyword_update(data, resource):
    result = _fields(data, "status")
    if "status" in result:
        result["status"] = STATUS.get(result["status"], result["status"])
    if resource == "keywords":
        bid = data.get("bidAmount", data.get("bid"))
        if bid is not None:
            result["bid"] = _money(bid)
    return result


def _record(resource, data):
    if not isinstance(data, dict):
        return data
    record = dict(data)
    strategy = data.get("bidStrategy") or {}
    if data.get("systemStatus") is not None:
        record["servingStatus"] = data["systemStatus"]
        if not record.get("displayStatus"):
            record["displayStatus"] = data["systemStatus"]
    if resource == "campaigns":
        targeting = data.get("targeting") or {}
        daily = data.get("dailyBudget") or {}
        if data.get("promotedObjectType", "APPSTORE_APP") == "APPSTORE_APP" and data.get("promotedObjectId"):
            record["adamId"] = int(data["promotedObjectId"])
        record["countriesOrRegions"] = (targeting.get("countryOrRegion") or {}).get("include") or []
        record["supplySources"] = (targeting.get("supplyPlacement") or {}).get("include") or []
        record["dailyBudgetAmount"] = daily.get("value", daily or None)
        record["adChannelType"] = PLACEMENTS.get(next(iter(record["supplySources"]), ""), "SEARCH")
        record["biddingStrategy"] = strategy.get("bidStrategyType")
        record["servingStatusReasons"] = data.get("systemStatusReasons") or []
    elif resource == "adgroups":
        record["defaultBidAmount"] = strategy.get("bid")
        record["cpaGoal"] = (data.get("cpaCap") or {}).get("value")
        reverse = {v: k for k, v in TARGETING_FIELDS.items()}
        record["targetingDimensions"] = {
            reverse[key]: {"included": value.get("include"), "excluded": value.get("exclude")}
            for key, value in (data.get("targeting") or {}).items()
            if key in reverse and isinstance(value, dict)
        }
    elif resource in ("keywords", "negative-keywords"):
        record["status"] = _active_status(data.get("status"))
        if resource == "keywords":
            record["bidAmount"] = data.get("bid")
    elif resource == "shared-budgets":
        record.update(data.get("invoiceDetail") or {})
        record["budget"] = data.get("value")
        record["startDate"] = data.get("startTime")
        record["endDate"] = data.get("endTime")
        if data.get("systemStatus") is not None:
            record["status"] = data["systemStatus"]
    elif resource == "creatives":
        record["type"] = data.get("creativeType")
        destination = (data.get("destination") or {}).get("parameters") or {}
        record["productPageId"] = destination.get("productPageId")
        if destination.get("adamId"):
            record["adamId"] = int(destination["adamId"])
    elif resource == "geo":
        record["id"] = data.get("legacyId") or data.get("id")
    elif resource == "product-pages":
        record["productPageId"] = data.get("id")
        record["status"] = data.get("state")
    return record


def _native_filter(condition):
    field = {"keywordId": "id", "keyword": "text", "adamId": "promotedObjectId",
             "keywordStatus": "status", "type": "creativeType"}.get(condition["field"], condition["field"])
    values = condition.get("values", condition.get("value"))
    if field == "status":
        if isinstance(values, list):
            values = [STATUS.get(value, value) for value in values]
        elif values is not None:
            values = STATUS.get(values, values)
    operator = condition.get("operator", "EQUALS")
    if isinstance(values, list) and operator not in {"IN", "NOT_IN", "CONTAINS_ANY", "CONTAINS_ALL", "BETWEEN"}:
        if len(values) == 1:
            values = values[0]
    return {**filter_by(field, values, operator), **_fields(condition, "ignoreCase")}


def _report_row(resource, row):
    meta = dict(row.get("metadata") or {})
    if resource == "keywords":
        meta.update(keywordId=meta.get("id"), keyword=meta.get("text"),
                    keywordStatus=_active_status(meta.get("status")), bidAmount=meta.get("bid"))
    elif resource in ("campaigns", "adgroups", "ads"):
        entity = {"campaigns": "campaign", "adgroups": "adGroup", "ads": "ad"}[resource]
        for suffix, field in (("Id", "id"), ("Name", "name"), ("Status", "status")):
            if field in meta:
                meta[entity + suffix] = meta[field]
        if resource == "campaigns":
            meta.update(_record("campaigns", meta))
        if resource == "ads":
            creative = meta.get("creative") or {}
            meta.setdefault("creativeId", creative.get("id"))
    elif resource == "searchterms":
        keyword = meta.get("keyword") or {}
        if isinstance(keyword, dict):
            meta.update(keyword=keyword.get("text"), keywordId=keyword.get("id"),
                        matchType=keyword.get("matchType"))
        meta.setdefault("adGroupName", (meta.get("adGroup") or {}).get("name"))

    def metrics(data):
        return {**data, **{target: data[source] for source, target in (
            ("cpt", "avgCPT"), ("cpm", "avgCPM"), ("tapInstallCPI", "avgCPA"),
            ("tapInstallRate", "conversionRate"), ("totalInstallRate", "totalConversionRate")
        ) if source in data}}

    return {
        **row, "metadata": meta,
        "total": metrics(row.get("totalMetrics") or {}),
        "granularity": [metrics(metric) for metric in row.get("granularMetrics") or []],
    }


class PlatformAPI:
    """Keep CLI consumers on a consistent contract while using only v1 on the wire."""

    def __init__(self, send, account_id):
        self.send = send
        self.account_id = account_id

    def _page(self, response, resource):
        rows = response.get("result") or []
        if not isinstance(rows, list):
            raise ValueError(f"Unexpected {resource} query result")
        return [_record(resource, row) for row in rows]

    def _query(self, resource, filters=(), selector=None, params=None, *, path=None, scope="account"):
        selector = selector or {}
        params = params or {}
        paging = selector.get("pagination") or params
        offset = int(paging.get("offset", 0))
        limit = int(paging.get("limit", PAGE_SIZE))
        page_size = min(limit, PAGE_SIZE)
        conditions = selector.get("conditions") or []
        contains = [item for item in conditions if item.get("operator") == "CONTAINS"]
        filters = [*filters, *(_native_filter(item) for item in conditions if item not in contains)]
        matchers = []
        for condition in contains:
            values = condition.get("values") or [condition.get("value")]
            matchers.append((condition["field"], tuple(str(value).casefold() for value in values)))
        sorting = [
            {"field": order["field"], "order": order["sortOrder"]}
            for order in selector.get("orderBy") or []
        ]
        rows = []
        fetched = 0
        total = None
        fetch_offset = 0 if matchers else offset
        remaining = offset + limit if matchers else limit
        while len(rows) < remaining:
            size = page_size if matchers else min(page_size, limit - len(rows))
            body = {"pagination": {"offset": fetch_offset + fetched, "pageSize": size,
                                   "fetchTotalCount": True}}
            if filters:
                body["filters"] = filters
            if sorting:
                body["sorting"] = sorting
            response = self.send("POST", path or f"/{resource}/query", body, scope=scope)
            page = self._page(response, resource)
            fetched += len(page)
            rows.extend(row for row in page if all(
                any(value in str(row.get(field, "")).casefold() for value in values)
                for field, values in matchers
            ))
            total = (response.get("pagination") or {}).get("totalCount")
            if not page or (total is not None and fetch_offset + fetched >= total):
                break
            if total is None and len(page) < size:
                break
        if matchers:
            return {"data": rows[offset:remaining], "pagination": {"totalResults": len(rows)}}
        return {"data": rows, "pagination": {
            "totalResults": total
        }}

    def _one(self, method, resource, item_id, body, *, parents=None, scope="account"):
        path = f"/{resource}" + (f"/{quote(str(item_id), safe='')}" if item_id is not None else "")
        if parents and method in ("PUT", "DELETE"):
            self._one("GET", resource, item_id, None, parents=parents, scope=scope)
        result = self.send(method, path, body, scope=scope).get("result")
        if parents and method == "GET" and (
            not result or any(str(result.get(key)) != str(value) for key, value in parents.items())
        ):
            raise ValueError(f"{resource} ID {item_id} is outside the requested campaign or ad group")
        return {"data": _record(resource, result)}

    def _keyword_request(self, method, resource, tail, data, params, campaign_id, ad_group_id, group_level):
        parents = {}
        if campaign_id:
            parents["campaignId"] = int(campaign_id)
        if ad_group_id:
            parents["adGroupId"] = int(ad_group_id)

        campaign_negative = resource == "negative-keywords" and not group_level
        if tail == ["find"] or not tail:
            filters = [filter_by(key, str(value)) for key, value in parents.items()]
            selector = (data or {}).get("selector")
            if campaign_negative:
                filters.append(filter_by("adGroupId", None, "IS_NULL"))
            elif resource == "negative-keywords" and not ad_group_id:
                groups = self._query("adgroups", [filter_by("campaignId", campaign_id)],
                                     params={"limit": 1000})["data"]
                rows = []
                for group in groups:
                    rows.extend(self._query(resource, [*filters, filter_by("adGroupId", str(group["id"]))],
                                            selector, params)["data"])
                return {"data": rows}
            if params.get("deleted"):
                filters.append(filter_by("deleted", True))
            return self._query(resource, filters, selector, params)

        if campaign_negative:
            parents["adGroupId"] = None
        if tail not in (["bulk"], ["delete", "bulk"]):
            body = _keyword_update(data, resource) if method == "PUT" else None
            return self._one(method, resource, tail[0], body, parents=parents)

        operation = "delete" if tail[0] == "delete" else "update" if method == "PUT" else "create"
        if operation != "create":
            ids = list(dict.fromkeys(int(item if operation == "delete" else item["id"]) for item in data))
            # Account-global IDs must match the requested campaign and ad group before any writes.
            if len(ids) == 1:
                self._one("GET", resource, ids[0], None, parents=parents)
            else:
                for offset in range(0, len(ids), PAGE_SIZE):
                    batch = ids[offset:offset + PAGE_SIZE]
                    response = self._query(resource, [filter_by("id", batch, "IN")],
                                           params={"limit": len(batch)})
                    scoped = {
                        int(current["id"]) for current in response["data"]
                        if all(str(current.get(key)) == str(value) for key, value in parents.items())
                    }
                    if scoped != set(batch):
                        outside = sorted(set(batch) - scoped)
                        raise ValueError(f"{resource} IDs outside the requested scope: {outside}")
        elif ad_group_id:
            self._one("GET", "adgroups", ad_group_id, None, parents={"campaignId": campaign_id})

        if operation == "update" and resource == "keywords" and len(data) == 1:
            item = data[0]
            payload = _keyword_update(item, resource)
            updated = self._one("PUT", resource, item["id"], payload)["data"]
            if not updated or str(updated.get("id")) != str(item["id"]):
                raise ValueError("Apple Ads did not return the updated keyword ID")
            return {"data": [updated]}

        items = []
        for idx, item in enumerate(data):
            if operation == "delete":
                payload = {"id": int(item)}
            else:
                payload = _keyword_update(item, resource)
                if operation == "create":
                    payload.update(_fields(item, "text", "matchType"))
                    if ad_group_id:
                        payload["adGroupId"] = int(ad_group_id)
                    else:
                        payload["campaignId"] = int(campaign_id)
                else:
                    payload["id"] = int(item["id"])
            items.append({"correlationId": idx, "data": payload})

        added, errors = [], []
        for offset in range(0, len(items), 100):
            batch = items[offset:offset + 100]
            response = self.send("POST", f"/{resource}/bulk-{operation}",
                                 {"allowPartialSuccess": operation == "create", "items": batch})
            by_id = {str(entry.get("correlationId")): entry for entry in response.get("result") or []}
            for item in batch:
                correlation_id = item["correlationId"]
                entry = by_id.get(str(correlation_id)) or {}
                if entry.get("success") is True and (operation == "delete" or entry.get("result")):
                    if operation != "delete":
                        added.append(_record(resource, entry["result"]))
                else:
                    error = entry.get("error") or {}
                    errors.append({**error, "messageCode": error.get("code"),
                                   "message": error.get("message") or "Missing successful Apple Ads bulk result",
                                   "correlationId": correlation_id})
        if errors and operation != "create":
            raise ValueError(f"Apple Ads {operation} reported {len(errors)} failed items: {errors[0]['message']}")
        return {"data": added, "error": {"errors": errors} if errors else None}

    def _report(self, parts, data):
        resource = parts[-1]
        filters = []
        if len(parts) >= 3:
            filters.append(filter_by("campaignId", parts[1]))
        if len(parts) == 5:
            filters.append(filter_by("adGroupId", parts[3]))
        selector = data.get("selector") or {}
        filters.extend(map(_native_filter, selector.get("conditions", [])))
        time_range = {"start": data["startTime"], "end": data["endTime"], "timeZone": data.get("timeZone", "UTC")}
        if data["startTime"] != data["endTime"]:
            time_range["granularity"] = data.get("granularity") or "DAILY"
        options = []
        if data.get("returnGrandTotals"):
            options.append("GRAND_TOTAL")
        if data.get("returnRecordsWithNoMetrics") and resource != "searchterms" and not data.get("groupBy"):
            options.append("EMPTY_METRICS")
        body = {"timeRange": time_range}
        if filters:
            body["filters"] = filters
        if data.get("groupBy"):
            body["groupBy"] = data["groupBy"]
        if options:
            body["options"] = {"includeRows": options}

        # Platform v1 reports paginate independently of the former Selector limit.
        rows, summary = [], {}
        while True:
            body["pagination"] = {"offset": len(rows), "pageSize": PAGE_SIZE}
            response = self.send("POST", f"/reports/apps/{resource}/query", body)
            result = response.get("result") or {}
            page = result.get("rows") or []
            rows.extend(_report_row(resource, row) for row in page)
            summary = result.get("summary") or summary
            total = (response.get("pagination") or {}).get("totalCount")
            if not page or (total is not None and len(rows) >= total) or (total is None and len(page) < PAGE_SIZE):
                break
        for sort in reversed(selector.get("orderBy") or []):
            field = sort["field"]
            def metric(row):
                value = row["total"].get(field)
                if isinstance(value, dict):
                    value = value.get("amount")
                return float(value or 0)
            rows.sort(key=metric, reverse=sort["sortOrder"] == "DESCENDING")
        return {"data": {"reportingDataResponse": {"row": rows, **summary}}}

    def request(self, method, endpoint, data=None, params=None):
        parts = endpoint.strip("/").split("/")
        root = parts[0]
        data = data if data is not None else {}
        params = params or {}
        if root == "reports" and parts[1] == "campaigns":
            return self._report(parts[1:], data)
        if root == "campaigns":
            if len(parts) == 1 and method == "GET":
                return self._query(root, params=params)
            if len(parts) <= 2:
                body = _campaign_payload(data, self.account_id() if method == "POST" else None) if method in ("POST", "PUT") else None
                return self._one(method, root, parts[1] if len(parts) == 2 else None, body)

            campaign = parts[1]
            rest = parts[2:]
            ad_group = None
            if rest[0] == "adgroups" and len(rest) >= 2 and rest[1].isdigit():
                ad_group, rest = rest[1], ["adgroups"] + rest[2:]
            if rest[0] == "adgroups" and len(rest) == 1:
                if method == "GET" and not ad_group:
                    return self._query("adgroups", [filter_by("campaignId", campaign)], params=params)
                body = _ad_group_payload(data, campaign if method == "POST" else None) if method in ("POST", "PUT") else None
                return self._one(method, "adgroups", ad_group, body, parents={"campaignId": campaign})
            group_level = rest[0] == "adgroups"
            if group_level:
                rest = rest[1:]
            if rest[0] in ("targetingkeywords", "negativekeywords"):
                resource = "keywords" if rest[0] == "targetingkeywords" else "negative-keywords"
                return self._keyword_request(method, resource, rest[1:], data, params, campaign, ad_group, group_level)
            if rest[0] == "ads":
                return self._ads(method, rest[1:], data, params, campaign, ad_group)
        if root == "ads":
            return self._ads(method, parts[1:], data, params)
        if root == "budgetorders":
            if len(parts) == 1 and method == "GET":
                return self._query("shared-budgets", params=params, scope="org")
            body = _budget_payload(data, self.account_id() if method == "POST" else None) if method in ("POST", "PUT") else None
            return self._one(method, "shared-budgets", parts[1] if len(parts) > 1 else None, body, scope="org")
        if root == "creatives":
            if method == "GET" and len(parts) == 1 or parts[-1] == "find":
                return self._query(root, selector=data.get("selector"), params=params)
            body = None
            if method == "POST":
                body = {"name": data["name"], "creativeType": data["type"], "destination": {
                    "destinationType": "APP_STORE_PRODUCT_PAGE",
                    "parameters": {"adamId": str(data["adamId"]), **_fields(data, "productPageId")},
                }}
            return self._one(method, root, parts[1] if len(parts) > 1 else None, body)
        if root == "apps":
            return self._apps(parts[1:], data, params)
        if root == "product-page-reasons":
            return self._query("rejection-reasons", selector=data.get("selector"),
                               path="/rejection-reasons/apps/query")
        if endpoint == "/search/geo":
            return self._geo(method, data, params)
        if endpoint == "/countries-or-regions":
            codes = params.get("countriesOrRegions")
            if codes:
                rows = self._geo("POST", [{"id": code, "entity": "Country"} for code in codes.split(",")], {})["data"]
            else:
                rows = self._geo("GET", {}, {"entity": "Country", "limit": 300, "eligible": True})["data"]
            return {"data": rows}
        if root == "acls":
            entries = (self.send("GET", "/acls", scope=None).get("result") or {}).get("acls") or []
            return {"data": [
                {**(item["adAccount"]), "adAccountId": item["adAccount"]["id"],
                 "orgName": item["adAccount"].get("name"), "roleNames": item.get("roles") or []}
                for item in entries
            ]}
        if root == "me":
            return self._one("GET", "me", None, None, scope=None)
        if endpoint == "/search/apps":
            return {"data": self.send("GET", endpoint, params=params).get("result") or []}
        raise ValueError(f"No Apple Ads Platform API mapping for {method} {endpoint}")

    def _ads(self, method, tail, data, params, campaign=None, ad_group=None):
        parents = {}
        if campaign:
            parents["campaignId"] = campaign
        if ad_group:
            parents["adGroupId"] = ad_group
        if tail == ["find"] or method == "GET" and not tail:
            return self._query("ads", [filter_by(key, value) for key, value in parents.items()],
                               data.get("selector"), params)
        body = _fields(data, "name", "status") if method in ("POST", "PUT") else None
        if method == "POST":
            self._one("GET", "adgroups", ad_group, None, parents={"campaignId": campaign})
            body.update(adGroupId=int(ad_group), creativeId=data["creativeId"])
        return self._one(method, "ads", tail[0] if tail else None, body, parents=parents)

    def _apps(self, parts, data, params):
        adam_id = parts[0]
        if parts[1] == "eligibilities":
            filters = [filter_by("adamId", adam_id)]
            response = self._query("eligibilities", filters, params={"limit": 1000},
                                   path="/eligibilities/apps/query")
            rows = response["data"]
            conditions = {item.upper() for item in data.get("conditions") or []}
            return {"data": [
                {**row, "condition": " / ".join(row.get(key) or "-" for key in (
                    "countryOrRegion", "supplyPlacement", "deviceClass")), "status": row.get("state")}
                for row in rows if not conditions or conditions.intersection(
                    str(row.get(field, "")).upper() for field in ("state", "countryOrRegion", "supplyPlacement", "deviceClass"))
            ]}
        if parts[1] == "assets":
            return self._query("assets", [filter_by("promotedObjectId", adam_id)], data.get("selector"))
        if parts[1] == "product-pages":
            filters = [filter_by("adamId", adam_id)]
            if len(parts) == 4:
                filters.append(filter_by("productPageId", parts[2]))
                return self._query("product-pages/locale-details", filters, params=params)
            return self._query("product-pages", filters, params=params)
        raise ValueError(f"No Apple Ads Platform API mapping for app resource {parts[1]}")

    def _geo(self, method, data, params):
        if method == "POST":
            if not data:
                return {"data": []}
            requests = []
            for item in data:
                item = dict(item)
                if "id" in item and not str(item["id"]).isdigit():
                    item["legacyId"] = item.pop("id")
                requests.append(item)
            payload = {"geoRequest": requests, "supplySource": "APPSTORE"}
            response = self.send("POST", "/search/geo", payload)
            return {"data": self._page(response, "geo")}
        query = dict(params)
        limit = int(query.pop("limit", PAGE_SIZE))
        offset = int(query.pop("offset", 0))
        results = []
        while len(results) < limit:
            size = min(PAGE_SIZE, limit - len(results))
            response = self.send("GET", "/search/geo", params={
                **query, "offset": offset + len(results), "pageSize": size, "supplySource": "APPSTORE"
            })
            page = self._page(response, "geo")
            results.extend(page)
            if len(page) < size:
                break
        return {"data": results}
