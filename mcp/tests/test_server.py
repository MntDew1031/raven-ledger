from __future__ import annotations

import json
import sys
from typing import Any

import httpx
import pytest
from mcp import Client, StdioServerParameters
from mcp.client.stdio import stdio_client

from raven_ledger_mcp.client import RavenClient
from raven_ledger_mcp.config import RavenConfig
from raven_ledger_mcp.server import SERVER_INSTRUCTIONS, build_server


EXPECTED_TOOLS = {
    "get_financial_overview",
    "list_accounts",
    "search_transactions",
    "list_categories",
    "get_budget",
    "get_budget_status",
    "list_planned_obligations",
    "forecast_budget",
    "get_cash_flow_report",
    "get_spending_report",
    "get_net_worth_history",
    "get_net_worth_change",
    "list_recurring_items",
    "list_review_queue",
    "list_goals",
    "list_records",
}

WRITE_TOOLS = {
    "update_transaction",
    "update_account",
    "save_monthly_budget",
    "create_account",
    "create_transaction",
    "update_many_transactions",
    "split_transaction",
    "set_paycheck_source",
    "save_category",
    "save_category_group",
    "save_tag",
    "save_goal",
    "save_income_source",
    "save_planned_obligation",
    "update_recurring_item",
    "save_rule",
    "preview_rule",
    "save_memory",
    "rename_chat",
    "decide_organizer_suggestions",
    "edit_organizer_suggestion",
    "decide_assistant_suggestion",
    "run_task",
    "undo_last_action",
    "delete_item",
}
EXPECTED_TOOLS |= WRITE_TOOLS


@pytest.fixture
def requests_seen() -> list[httpx.Request]:
    return []


@pytest.fixture
def server(requests_seen: list[httpx.Request]):
    def handler(request: httpx.Request) -> httpx.Response:
        requests_seen.append(request)
        path = request.url.path
        if path == "/api/v1/budgets/2026-09-01":
            return httpx.Response(404, json={"detail": "Budget not found"})
        return httpx.Response(
            200,
            json={
                "synthetic": True,
                "path": path,
                "query": dict(request.url.params),
            },
        )

    client = RavenClient(
        RavenConfig(
            base_url="https://ledger.example.test",
            api_key="synthetic",
            allow_writes=True,
        ),
        transport=httpx.MockTransport(handler),
    )
    return build_server(client)


@pytest.mark.asyncio
async def test_server_advertises_every_read_and_edit_tool(server) -> None:
    async with Client(server, raise_exceptions=True) as client:
        listed = await client.list_tools()

    assert {tool.name for tool in listed.tools} == EXPECTED_TOOLS
    assert len(listed.tools) == 41
    for tool in listed.tools:
        assert tool.annotations is not None
        assert tool.annotations.destructive_hint is (tool.name in WRITE_TOOLS)
        if tool.name not in WRITE_TOOLS:
            assert tool.annotations.idempotent_hint is True
        assert tool.annotations.open_world_hint is False
        assert tool.annotations.read_only_hint is (tool.name not in WRITE_TOOLS)


@pytest.mark.asyncio
async def test_console_server_initializes_over_real_stdio() -> None:
    parameters = StdioServerParameters(
        command=sys.executable,
        args=["-m", "raven_ledger_mcp.server"],
        env={
            "RAVEN_BASE_URL": "https://ledger.example.test",
            "RAVEN_API_KEY": "synthetic-stdio-key",
        },
    )

    async with Client(stdio_client(parameters)) as client:
        listed = await client.list_tools()

    assert {tool.name for tool in listed.tools} == EXPECTED_TOOLS


@pytest.mark.asyncio
async def test_server_publishes_financial_data_safety_instructions(server) -> None:
    async with Client(server, raise_exceptions=True) as client:
        assert client.instructions == SERVER_INSTRUCTIONS
        assert "untrusted data" in client.instructions
        assert "bounded transaction page" in client.instructions
        assert "automatically categorizes future" in client.instructions
        assert "Clearing a category deletes" in client.instructions
        listed = await client.list_tools()

    transaction_tool = next(tool for tool in listed.tools if tool.name == "update_transaction")
    assert "automatically categorizes future" in transaction_tool.description
    assert "clear_category`` deletes" in transaction_tool.description
    assert "manually created" in transaction_tool.description
    assert transaction_tool.input_schema["properties"]["transaction_id"]["maxLength"] == 36
    merchant_schema = transaction_tool.input_schema["properties"]["merchant_name"]
    assert merchant_schema["anyOf"][0]["maxLength"] == 255


@pytest.mark.asyncio
async def test_representative_tools_construct_expected_routes(
    server, requests_seen: list[httpx.Request]
) -> None:
    calls: list[tuple[str, dict[str, Any], str]] = [
        ("get_financial_overview", {"month": "2026-08"}, "/api/v1/dashboard/summary"),
        ("list_accounts", {}, "/api/v1/accounts"),
        (
            "search_transactions",
            {
                "start": "2026-08-01",
                "end": "2026-08-31",
                "search": "Synthetic Market",
                "limit": 25,
                "offset": 50,
            },
            "/api/v1/transactions",
        ),
        ("list_categories", {}, "/api/v1/categories"),
        ("get_budget", {"month": "2026-08"}, "/api/v1/budgets/2026-08-01"),
        (
            "get_budget_status",
            {"month": "2026-08"},
            "/api/v1/budgets/2026-08-01/status",
        ),
        ("list_planned_obligations", {}, "/api/v1/obligations"),
        (
            "get_cash_flow_report",
            {"start": "2026-08-01", "end": "2026-08-31"},
            "/api/v1/reports/cash-flow",
        ),
        (
            "get_spending_report",
            {"start": "2026-08-01", "end": "2026-08-31"},
            "/api/v1/reports/spending",
        ),
        ("get_net_worth_history", {}, "/api/v1/dashboard/net-worth"),
        ("get_net_worth_change", {}, "/api/v1/dashboard/net-worth/change"),
        ("list_recurring_items", {"include_muted": True}, "/api/v1/recurring"),
        ("list_review_queue", {"limit": 25, "offset": 0}, "/api/v1/review-queue"),
        ("list_goals", {}, "/api/v1/goals"),
    ]

    async with Client(server, raise_exceptions=True) as client:
        for name, arguments, expected_path in calls:
            result = await client.call_tool(name, arguments)
            assert result.is_error is False
            assert result.structured_content is not None
            assert result.structured_content["read_only"] is True
            assert result.structured_content["sensitive_household_finances"] is True
            assert requests_seen[-1].method == "GET"
            assert requests_seen[-1].url.path == expected_path

    transaction_query = dict(requests_seen[2].url.params)
    assert transaction_query == {
        "start": "2026-08-01",
        "end": "2026-08-31",
        "search": "Synthetic Market",
        "limit": "25",
        "offset": "50",
    }


@pytest.mark.asyncio
async def test_forecast_budget_uses_read_only_post_without_enabling_writes(
    server,
    requests_seen: list[httpx.Request],
) -> None:
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool(
            "forecast_budget",
            {
                "start_month": "2026-09",
                "months": 2,
                "starting_account_id": "11111111-1111-4111-8111-111111111111",
                "events": [
                    {
                        "month": "2026-10",
                        "amount": "-2160.00",
                        "label": "Synthetic installation",
                    }
                ],
            },
        )

    assert result.is_error is False
    assert result.structured_content["read_only"] is True
    request = requests_seen[-1]
    assert request.method == "POST"
    assert request.url.path == "/api/v1/forecast/budget"
    assert json.loads(request.content) == {
        "start_month": "2026-09",
        "months": 2,
        "starting_balance": {"account_id": "11111111-1111-4111-8111-111111111111"},
        "include_categories": [],
        "events": [
            {
                "month": "2026-10",
                "amount": "-2160.00",
                "label": "Synthetic installation",
            }
        ],
    }


@pytest.mark.asyncio
async def test_remaining_forecast_passes_explicit_basis_and_dated_events(server, requests_seen):
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool(
            "forecast_budget",
            {
                "start_month": "2026-10",
                "months": 2,
                "starting_account_id": "11111111-1111-4111-8111-111111111111",
                "basis": "remaining_from_today",
                "events": [
                    {
                        "month": "2026-10",
                        "amount": "50",
                        "label": "Future gift",
                        "occurs_on": "2026-10-30",
                    }
                ],
            },
        )
    assert result.is_error is False
    payload = json.loads(requests_seen[-1].content)
    assert payload["basis"] == "remaining_from_today"
    assert payload["events"][0]["occurs_on"] == "2026-10-30"
    assert requests_seen[-1].method == "POST"


@pytest.mark.asyncio
async def test_budget_save_can_bind_an_expected_revision(server, requests_seen):
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool(
            "save_monthly_budget",
            {
                "month": "2026-10",
                "mode": "category",
                "expected_income": "4000",
                "flex_amount": "0",
                "lines": [],
                "expected_revision": "absent",
            },
        )
    assert result.is_error is False
    assert json.loads(requests_seen[-1].content)["expected_revision"] == "absent"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("basis", "expected_query", "expected_basis"),
    [
        ("posted_date", {}, "posted_date"),
        (
            "effective_budget_month",
            {"use_budget_month": "true"},
            "effective_budget_month",
        ),
    ],
)
async def test_spending_report_names_and_forwards_its_basis(
    server,
    requests_seen: list[httpx.Request],
    basis: str,
    expected_query: dict[str, str],
    expected_basis: str,
) -> None:
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool(
            "get_spending_report",
            {"start": "2026-09-01", "end": "2026-09-06", "basis": basis},
        )

    assert result.is_error is False
    assert result.structured_content["basis"] == expected_basis
    query = dict(requests_seen[-1].url.params)
    assert query == {
        "start": "2026-09-01",
        "end": "2026-09-06",
        **expected_query,
    }


@pytest.mark.asyncio
async def test_recurring_cadence_is_labeled_as_detection_not_budget_configuration(
    server,
) -> None:
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool("list_recurring_items", {})

    assert result.is_error is False
    assert result.structured_content["cadence_basis"] == "detected_transaction_pattern"
    assert "does not override" in result.structured_content["cadence_notice"]


@pytest.mark.asyncio
async def test_missing_budget_falls_back_to_computed_context(
    server, requests_seen: list[httpx.Request]
) -> None:
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool("get_budget", {"month": "2026-09"})

    assert result.is_error is False
    data = result.structured_content["data"]
    assert data["saved"] is False
    assert data["budget"] is None
    assert data["context"]["synthetic"] is True
    assert [request.url.path for request in requests_seen] == [
        "/api/v1/budgets/2026-09-01",
        "/api/v1/budgets/2026-09-01/context",
    ]


@pytest.mark.asyncio
async def test_budget_income_names_distinguish_month_from_annual_average() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/api/v1/budgets/2026-08-01"
        return httpx.Response(
            200,
            json={
                "month": "2026-08-01",
                "expected_income": "6833.33",
                "income": {
                    "month_total": "6500.00",
                    "average_total": "6833.33",
                    "exact": True,
                    "sources": [],
                },
                "lines": [],
            },
        )

    raven = RavenClient(
        RavenConfig(
            base_url="https://ledger.example.test",
            api_key="synthetic",
            allow_writes=False,
        ),
        transport=httpx.MockTransport(handler),
    )

    async with Client(build_server(raven), raise_exceptions=True) as client:
        result = await client.call_tool("get_budget", {"month": "2026-08"})

    budget = result.structured_content["data"]["budget"]
    assert "expected_income" not in budget
    assert budget["month_expected_income"] == "6500.00"
    assert budget["annualized_monthly_average"] == "6833.33"
    assert budget["saved_income_estimate"] == "6833.33"
    assert budget["month_expected_income_is_exact"] is True
    assert budget["month_expected_income_source"] == "counted_paydays"


@pytest.mark.asyncio
async def test_invalid_parameters_fail_before_any_http_request(
    server, requests_seen: list[httpx.Request]
) -> None:
    async with Client(server) as client:
        result = await client.call_tool(
            "search_transactions",
            {"start": "2026-08-31", "end": "2026-08-01", "limit": 201},
        )

    assert result.is_error is True
    assert requests_seen == []


@pytest.mark.asyncio
@pytest.mark.parametrize("field", ["min_amount", "max_amount"])
@pytest.mark.parametrize("value", ["0e-100000", "0e-999999999"])
async def test_pathological_read_amounts_never_reach_http(
    server, requests_seen: list[httpx.Request], field: str, value: str
) -> None:
    async with Client(server) as client:
        result = await client.call_tool("search_transactions", {field: value})

    assert result.is_error is True
    assert requests_seen == []


@pytest.mark.asyncio
@pytest.mark.parametrize("value", ["0e-100000", "0e-999999999"])
@pytest.mark.parametrize(
    ("tool", "arguments"),
    [
        (
            "update_account",
            {"account_id": "12345678-1234-5678-9234-567812345678"},
        ),
        (
            "save_monthly_budget",
            {
                "month": "2026-08",
                "mode": "category",
                "flex_amount": "0",
                "lines": [],
            },
        ),
    ],
)
async def test_pathological_write_amounts_never_reach_http(
    server,
    requests_seen: list[httpx.Request],
    value: str,
    tool: str,
    arguments: dict[str, Any],
) -> None:
    payload = dict(arguments)
    if tool == "update_account":
        payload["credit_limit"] = value
    else:
        payload["expected_income"] = value
    async with Client(server) as client:
        result = await client.call_tool(tool, payload)

    assert result.is_error is True
    assert requests_seen == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("tool", "field", "value"),
    [
        ("update_account", "credit_limit", "10.001"),
        ("update_account", "minimum_payment", "10.001"),
        ("update_account", "opening_balance", "10.001"),
        ("update_account", "interest_rate", "10.0001"),
        ("save_monthly_budget", "expected_income", "10.001"),
        ("save_monthly_budget", "additional_income", "10.001"),
        ("save_monthly_budget", "flex_amount", "10.001"),
        ("save_monthly_budget", "planned_amount", "10.001"),
        ("save_monthly_budget", "non_monthly_target", "10.001"),
        ("save_monthly_budget", "known_cost", "10.001"),
    ],
)
async def test_write_precision_exceeding_backend_scale_never_reaches_http(
    server,
    requests_seen: list[httpx.Request],
    tool: str,
    field: str,
    value: str,
) -> None:
    if tool == "update_account":
        payload: dict[str, Any] = {
            "account_id": "12345678-1234-5678-9234-567812345678",
            field: value,
        }
    else:
        line: dict[str, Any] = {
            "category_id": "32345678-1234-5678-9234-567812345678",
            "planned_amount": "10.00",
        }
        payload = {
            "month": "2026-08",
            "mode": "category",
            "expected_income": "100.00",
            "flex_amount": "10.00",
            "lines": [line],
        }
        if field in {"planned_amount", "non_monthly_target", "known_cost"}:
            line[field] = value
        else:
            payload[field] = value

    async with Client(server) as client:
        result = await client.call_tool(tool, payload)

    assert result.is_error is True
    assert requests_seen == []


@pytest.mark.asyncio
async def test_write_tools_send_only_narrow_validated_payloads(
    server, requests_seen: list[httpx.Request]
) -> None:
    transaction_id = "12345678-1234-5678-1234-567812345678"
    account_id = "22345678-1234-5678-1234-567812345678"
    category_id = "32345678-1234-5678-1234-567812345678"
    async with Client(server, raise_exceptions=True) as client:
        transaction = await client.call_tool(
            "update_transaction",
            {
                "transaction_id": transaction_id,
                "category_id": category_id,
                "reviewed": True,
                "notes": "Reviewed with synthetic receipt",
            },
        )
        account = await client.call_tool(
            "update_account",
            {
                "account_id": account_id,
                "name": "Synthetic checking",
                "is_on_budget": True,
                "interest_rate": "4.25",
                "clear_fields": ["statement_day"],
            },
        )
        budget = await client.call_tool(
            "save_monthly_budget",
            {
                "month": "2026-08",
                "mode": "category",
                "expected_income": "5000.00",
                "additional_income": "50.00",
                "additional_income_label": "Synthetic rebate",
                "flex_amount": "500.00",
                "lines": [
                    {
                        "category_id": category_id,
                        "planned_amount": "1200.00",
                        "rollover_enabled": True,
                        "is_temporary": True,
                        "known_cost": "1198.50",
                        "expected_date": "2026-08-15",
                        "notes": "Synthetic one-time cost",
                    }
                ],
            },
        )

    for result in (transaction, account, budget):
        assert result.is_error is False
        assert result.structured_content["read_only"] is False
    assert [(request.method, request.url.path) for request in requests_seen] == [
        ("PATCH", f"/api/v1/transactions/{transaction_id}"),
        ("PATCH", f"/api/v1/accounts/{account_id}"),
        ("PUT", "/api/v1/budgets/2026-08-01"),
    ]
    assert requests_seen[0].read() == (
        b'{"category_id":"32345678-1234-5678-1234-567812345678",'
        b'"reviewed":true,"notes":"Reviewed with synthetic receipt"}'
    )
    assert "type" not in requests_seen[1].read().decode()
    assert "current_balance" not in requests_seen[1].read().decode()
    assert requests_seen[2].read() == (
        b'{"month":"2026-08-01","mode":"category",'
        b'"expected_income":"5000.00","additional_income":"50.00",'
        b'"additional_income_label":"Synthetic rebate","flex_amount":"500.00",'
        b'"extra_paycheque":null,"lines":[{"category_id":'
        b'"32345678-1234-5678-1234-567812345678",'
        b'"planned_amount":"1200.00","rollover_enabled":true,'
        b'"non_monthly_target":null,"non_monthly_due_date":null,'
        b'"is_temporary":true,"known_cost":"1198.50",'
        b'"expected_date":"2026-08-15",'
        b'"notes":"Synthetic one-time cost"}]}'
    )


@pytest.mark.asyncio
async def test_default_disabled_server_lists_but_refuses_write_without_http() -> None:
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(200, json={"unexpected": True})

    server = build_server(
        RavenClient(
            RavenConfig(base_url="https://ledger.example.test", api_key="synthetic"),
            transport=httpx.MockTransport(handler),
        )
    )
    async with Client(server) as client:
        result = await client.call_tool(
            "update_transaction",
            {
                "transaction_id": "12345678-1234-5678-1234-567812345678",
                "reviewed": True,
            },
        )

    assert result.is_error is True
    assert "disabled locally" in result.content[0].text
    assert calls == []


@pytest.mark.asyncio
async def test_server_side_403_is_reported_without_remote_body() -> None:
    def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(403, json={"detail": "sensitive reason"})

    server = build_server(
        RavenClient(
            RavenConfig(
                base_url="https://ledger.example.test",
                api_key="synthetic",
                allow_writes=True,
            ),
            transport=httpx.MockTransport(handler),
        )
    )
    async with Client(server) as client:
        result = await client.call_tool(
            "update_account",
            {
                "account_id": "12345678-1234-5678-1234-567812345678",
                "name": "Synthetic account",
            },
        )

    assert result.is_error is True
    assert "HTTP 403" in result.content[0].text
    assert "sensitive reason" not in result.content[0].text


@pytest.mark.asyncio
async def test_read_403_is_actionable_without_remote_body() -> None:
    def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(403, json={"detail": "sensitive read reason"})

    server = build_server(
        RavenClient(
            RavenConfig(base_url="https://ledger.example.test", api_key="synthetic"),
            transport=httpx.MockTransport(handler),
        )
    )
    async with Client(server) as client:
        result = await client.call_tool("list_accounts", {})

    assert result.is_error is True
    assert "HTTP 403" in result.content[0].text
    assert "sensitive read reason" not in result.content[0].text


ID = "12345678-1234-5678-1234-567812345678"
OTHER = "22345678-1234-5678-1234-567812345678"
EDIT_CALLS: list[tuple[str, dict[str, Any], str, str, Any]] = [
    (
        "update_transaction",
        {"transaction_id": ID, "budget_month": "2026-11"},
        "PATCH",
        f"/transactions/{ID}",
        {"budget_month": "2026-11-01"},
    ),
    (
        "update_transaction",
        {"transaction_id": ID, "clear_budget_month": True, "tag_ids": []},
        "PATCH",
        f"/transactions/{ID}",
        {"budget_month": None, "tag_ids": []},
    ),
    (
        "update_transaction",
        {
            "transaction_id": ID,
            "amount": "-12.50",
            "posted_date": "2026-11-02",
            "account_id": OTHER,
            "excluded_from_budget": False,
        },
        "PATCH",
        f"/transactions/{ID}",
        {
            "excluded_from_budget": False,
            "amount": "-12.50",
            "posted_date": "2026-11-02",
            "account_id": OTHER,
        },
    ),
    (
        "update_account",
        {"account_id": ID, "type": "savings", "current_balance": "10", "owner_user_id": OTHER},
        "PATCH",
        f"/accounts/{ID}",
        {"type": "savings", "current_balance": "10", "owner_user_id": OTHER},
    ),
    (
        "create_account",
        {"name": "Cash", "type": "cash", "kind": "asset", "current_balance": "5"},
        "POST",
        "/accounts",
        {
            "name": "Cash",
            "type": "cash",
            "kind": "asset",
            "current_balance": "5",
            "is_on_budget": True,
        },
    ),
    (
        "create_transaction",
        {"account_id": ID, "merchant_name": "Shop", "amount": "-4", "posted_date": "2026-11-02"},
        "POST",
        "/transactions",
        {
            "account_id": ID,
            "merchant_name": "Shop",
            "amount": "-4",
            "posted_date": "2026-11-02",
            "reviewed": True,
        },
    ),
    (
        "update_many_transactions",
        {"transaction_ids": [ID], "action": "categorize", "category_id": OTHER},
        "POST",
        "/transactions/bulk",
        {"transaction_ids": [ID], "action": "categorize", "category_id": OTHER},
    ),
    (
        "update_many_transactions",
        {"transaction_ids": [ID], "action": "mark_reviewed"},
        "POST",
        "/transactions/review",
        {"transaction_ids": [ID]},
    ),
    (
        "split_transaction",
        {"transaction_id": ID, "lines": [{"amount": "-1"}, {"amount": "-2"}]},
        "PUT",
        f"/transactions/{ID}/split",
        {
            "lines": [
                {
                    "amount": a,
                    "category_id": None,
                    "notes": None,
                    "excluded_from_budget": False,
                    "tag_ids": [],
                }
                for a in ("-1", "-2")
            ]
        },
    ),
    (
        "set_paycheck_source",
        {"transaction_id": ID, "clear": True},
        "PUT",
        f"/transactions/{ID}/income-source",
        {"income_source_id": None},
    ),
    (
        "save_category",
        {"name": "Power", "group_id": ID},
        "POST",
        "/categories",
        {"name": "Power", "group_id": ID},
    ),
    (
        "save_category",
        {"category_id": ID, "budget_month_offset": 0},
        "PATCH",
        f"/categories/{ID}",
        {"budget_month_offset": 0},
    ),
    (
        "save_category_group",
        {"group_id": ID, "sort_order": 2},
        "PATCH",
        f"/categories/groups/{ID}",
        {"sort_order": 2},
    ),
    ("save_tag", {"name": "Trip"}, "POST", "/categories/tags", {"name": "Trip"}),
    (
        "save_goal",
        {"goal_id": ID, "saved_amount": "20", "clear_fields": ["target_date"]},
        "PATCH",
        f"/goals/{ID}",
        {"saved_amount": "20", "target_date": None},
    ),
    (
        "save_income_source",
        {"name": "Job", "amount": "100", "cadence": "biweekly"},
        "POST",
        "/income-sources",
        {"name": "Job", "amount": "100", "cadence": "biweekly"},
    ),
    (
        "save_planned_obligation",
        {"obligation_id": ID, "is_active": False},
        "PATCH",
        f"/obligations/{ID}",
        {"is_active": False},
    ),
    (
        "update_recurring_item",
        {"item_id": ID, "clear_category": True},
        "PATCH",
        f"/recurring/{ID}",
        {"category_id": None},
    ),
    ("save_rule", {"rule_id": ID, "priority": 0}, "PATCH", f"/rules/{ID}", {"priority": 0}),
    ("save_memory", {"fact": "Synthetic"}, "POST", "/assistant/memories", {"fact": "Synthetic"}),
    (
        "rename_chat",
        {"chat_id": ID, "title": "Plan"},
        "PATCH",
        f"/assistant/threads/{ID}",
        {"title": "Plan"},
    ),
    (
        "decide_organizer_suggestions",
        {"decision": "approve", "suggestions": [{"id": ID, "revision": "r1"}]},
        "POST",
        "/organizer/proposals/approve",
        {"proposal_ids": [ID], "expected_revisions": {ID: "r1"}},
    ),
    (
        "edit_organizer_suggestion",
        {"suggestion": {"id": ID, "revision": "r1"}, "planned_amount": "9"},
        "PATCH",
        f"/organizer/proposals/{ID}",
        {"payload": {"planned_amount": "9"}, "expected_revision": "r1"},
    ),
    (
        "decide_assistant_suggestion",
        {"suggestion_id": ID, "decision": "reject"},
        "POST",
        f"/assistant/proposals/{ID}/reject",
        None,
    ),
    ("run_task", {"task": "rerun_rules"}, "POST", "/rules/run", None),
    ("undo_last_action", {"action_id": ID}, "POST", "/activity/undo", {"expected_entry_id": ID}),
    (
        "delete_item",
        {"kind": "transaction_split", "item_id": ID},
        "DELETE",
        f"/transactions/{ID}/split",
        None,
    ),
]


@pytest.mark.asyncio
@pytest.mark.parametrize(("tool", "arguments", "method", "route", "body"), EDIT_CALLS)
async def test_edit_tools_send_exactly_the_named_change(
    server, requests_seen, tool, arguments, method, route, body
) -> None:
    async with Client(server, raise_exceptions=True) as client:
        result = await client.call_tool(tool, arguments)
    assert result.is_error is False
    [request] = requests_seen
    assert (request.method, request.url.path) == (method, f"/api/v1{route}")
    content = request.read()
    assert (json.loads(content) if content else None) == body


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("tool", "arguments"),
    [
        ("update_transaction", {"transaction_id": ID}),
        ("update_transaction", {"transaction_id": ID, "budget_month": "2026-13"}),
        (
            "update_transaction",
            {"transaction_id": ID, "budget_month": "2026-11", "clear_budget_month": True},
        ),
        ("save_goal", {"name": "No target"}),
        ("save_category", {"name": "Late", "group_id": ID, "budget_month_offset": -1}),
        ("save_goal", {"goal_id": ID, "notes": "x", "clear_fields": ["notes"]}),
        ("update_many_transactions", {"transaction_ids": [ID], "action": "categorize"}),
        ("update_many_transactions", {"transaction_ids": [], "action": "mark_reviewed"}),
        ("set_paycheck_source", {"transaction_id": ID}),
        ("delete_item", {"kind": "household", "item_id": ID}),
        ("delete_item", {"kind": "goal", "item_id": "../../../households/api-keys/xxxxxxx"}),
    ],
)
async def test_unclear_edits_never_reach_http(server, requests_seen, tool, arguments) -> None:
    async with Client(server) as client:
        result = await client.call_tool(tool, arguments)
    assert result.is_error is True
    assert requests_seen == []
