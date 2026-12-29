"""Drive every MCP edit tool against a disposable Raven with synthetic data.

Never point this at a real ledger: it registers a household and writes to it.
Run inside the MCP image, sharing the disposable backend's network:

  docker run --rm --network container:<backend> -v "$PWD/scripts/qa:/qa:ro" \
    raven-ledger-mcp:<tag> python /qa/mcp_edits.py
"""

import asyncio
import os
import secrets

import httpx
from mcp import Client
from raven_ledger_mcp.client import RavenClient
from raven_ledger_mcp.config import RavenConfig
from raven_ledger_mcp.server import build_server

BASE = "http://127.0.0.1:8000"  # loopback only, so this cannot reach a live ledger
ORIGIN = os.environ.get("QA_ORIGIN", "http://127.0.0.1:18000")
checks = 0


def check(label, ok):
    global checks
    assert ok, label
    checks += 1
    print("ok  ", label)


async def main():
    async with httpx.AsyncClient(base_url=BASE + "/api/v1", headers={"Origin": ORIGIN}) as web:
        reply = await web.post("/auth/register", json={
            "email": f"mcp-{secrets.token_hex(4)}@example.com", "display_name": "Synthetic",
            "password": secrets.token_urlsafe(18), "household_name": "Synthetic household"})
        reply.raise_for_status()
        owner = (await web.get("/households/members")).json()[0]
        owner_id = owner.get("user_id") or owner["id"]
        key = (await web.post("/households/api-keys", json={"name": "qa", "can_write": True})).json()["secret"]
    raven = RavenClient(RavenConfig(base_url=BASE, api_key=key, allow_writes=True))
    async with Client(build_server(raven)) as mcp:
        used = set()

        async def call(tool, fails=None, **args):
            used.add(tool)
            result = await mcp.call_tool(tool, args)
            text = result.content[0].text if result.content else ""
            if fails:
                check(f"{tool} refused: {fails}", result.is_error and fails in text)
                return None
            assert not result.is_error, (tool, args, text)
            return result.structured_content["data"]

        async def spent(month, category):
            rows = await call("get_spending_report", start=f"{month}-01", end=f"{month}-28",
                              basis="effective_budget_month")
            return sum(abs(float(r.get("amount", r.get("total", 0)))) for r in rows
                       if r.get("category_id") == category)

        group = await call("save_category_group", name="QA home")
        await call("save_category_group", group_id=group["id"], name="QA house", sort_order=3)
        cat = await call("save_category", name="QA utilities", group_id=group["id"])
        other = await call("save_category", name="QA other", group_id=group["id"], flex_bucket="fixed")
        tag = await call("save_tag", name="QA tag")
        tag = await call("save_tag", tag_id=tag["id"], color="#112233")
        check("tag recolored", tag["color"] == "#112233" and tag["name"] == "QA tag")

        acct = await call("create_account", name="QA checking", type="checking", kind="asset", current_balance="1000")
        acct = await call("update_account", account_id=acct["id"], current_balance="900.25", owner_user_id=owner_id)
        check("account balance and owner", float(acct["current_balance"]) == 900.25 and acct["owner_user_id"] == owner_id)
        acct = await call("update_account", account_id=acct["id"], clear_fields=["owner_user_id"])
        check("account shared again", acct["owner_user_id"] is None)

        tx = await call("create_transaction", account_id=acct["id"], merchant_name="QA Power Co",
                        amount="-80.10", posted_date="2026-12-02", category_id=cat["id"])
        check("spend starts in December", await spent("2026-12", cat["id"]) == 80.10)
        moved = await call("update_transaction", transaction_id=tx["id"], budget_month="2026-11")
        check("budget month moved, date kept", moved["budget_month"] == "2026-11-01"
              and moved["effective_budget_month"] == "2026-11-01" and moved["posted_date"] == "2026-12-02")
        check("November carries the spend", (await spent("2026-11", cat["id"]), await spent("2026-12", cat["id"])) == (80.10, 0))
        back = await call("update_transaction", transaction_id=tx["id"], clear_budget_month=True)
        check("budget month cleared", back["budget_month"] is None and back["effective_budget_month"] == "2026-12-01")
        edited = await call("update_transaction", transaction_id=tx["id"], amount="-90.00", posted_date="2026-12-03",
                            tag_ids=[tag["id"]], paid_by_user_id=owner_id, merchant_name="QA Power", notes="synthetic")
        check("amount, date, tag, notes", (float(edited["amount"]), edited["posted_date"], len(edited["tags"]), edited["notes"])
              == (-90.0, "2026-12-03", 1, "synthetic"))
        edited = await call("update_transaction", transaction_id=tx["id"], tag_ids=[], excluded_from_budget=True)
        check("tags emptied, excluded", edited["tags"] == [] and edited["excluded_from_budget"] is True)
        await call("update_many_transactions", transaction_ids=[tx["id"]], action="include")
        await call("update_many_transactions", transaction_ids=[tx["id"]], action="categorize", category_id=other["id"])
        await call("update_many_transactions", transaction_ids=[tx["id"]], action="mark_reviewed")

        await call("split_transaction", fails="HTTP 4", transaction_id=tx["id"], lines=[{"amount": "-1"}, {"amount": "-2"}])
        split = await call("split_transaction", transaction_id=tx["id"], lines=[
            {"amount": "-60", "category_id": cat["id"], "notes": "power"}, {"amount": "-30", "category_id": other["id"]}])
        check("split into two", len(split["splits"]) == 2)
        await call("update_transaction", fails="HTTP 409", transaction_id=tx["id"], amount="-5")
        await call("delete_item", kind="transaction_split", item_id=tx["id"])

        src = await call("save_income_source", name="QA job", amount="2000", cadence="biweekly", first_paid_on="2026-12-04")
        src = await call("save_income_source", income_source_id=src["id"], amount="2100", clear_fields=["first_paid_on"])
        check("income source edited", float(src["amount"]) == 2100 and src["first_paid_on"] is None)
        pay = await call("create_transaction", account_id=acct["id"], merchant_name="QA Employer", amount="2100", posted_date="2026-12-04")
        await call("set_paycheck_source", transaction_id=pay["id"], income_source_id=src["id"])
        await call("set_paycheck_source", transaction_id=pay["id"], clear=True)

        goal = await call("save_goal", name="QA goal", target_amount="500", target_date="2027-06-01")
        goal = await call("save_goal", goal_id=goal["id"], saved_amount="50", clear_fields=["target_date"])
        check("goal edited", float(goal["saved_amount"]) == 50 and goal["target_date"] is None)
        bill = await call("save_planned_obligation", name="QA rent", amount="700", cadence="monthly",
                          start_date="2026-12-01", first_due_date="2026-12-05", category_id=cat["id"])
        bill = await call("save_planned_obligation", obligation_id=bill["id"], is_active=False)
        check("obligation retired", bill["is_active"] is False)

        await call("preview_rule", match_type="contains", merchant_pattern="power")
        rule = await call("save_rule", name="QA rule", match_type="contains", merchant_pattern="power",
                          category_id=cat["id"], max_amount="500")
        rule = await call("save_rule", rule_id=rule["id"], is_active=False, clear_fields=["max_amount"])
        check("rule edited", rule["is_active"] is False and rule["max_amount"] is None)
        memory = await call("save_memory", fact="Synthetic fact")
        memory = await call("save_memory", memory_id=memory["id"], is_active=False)
        check("memory off", memory["is_active"] is False)
        await call("save_category", category_id=other["id"], budget_month_offset=-1, excluded_from_budget=True)

        await call("run_task", task="rerun_rules")
        await call("run_task", task="detect_recurring")
        await call("run_task", task="find_organizer_suggestions")
        for kind in ("tags", "category_groups", "income_sources", "rules", "memories", "chats",
                     "organizer_suggestions", "assistant_suggestions", "undoable_action"):
            await call("list_records", kind=kind)

        # Nothing exists for these here; a 404/409 proves the route and body were accepted.
        missing = "12345678-1234-5678-1234-567812345678"
        ref = {"id": missing, "revision": "r"}
        await call("update_recurring_item", fails="HTTP 404", item_id=missing, is_active=False)
        await call("rename_chat", fails="HTTP 404", chat_id=missing, title="x")
        await call("decide_organizer_suggestions", fails="HTTP 409", decision="reject", suggestions=[ref])
        await call("edit_organizer_suggestion", fails="HTTP 409", suggestion=ref, planned_amount="1")
        await call("decide_assistant_suggestion", fails="HTTP 404", suggestion_id=missing, decision="reject")
        await call("undo_last_action", fails="HTTP 409", action_id=missing)

        await call("delete_item", fails="HTTP 409", kind="category_group", item_id=group["id"])
        for kind, item in (("rule", rule), ("goal", goal), ("income_source", src), ("memory", memory), ("tag", tag),
                           ("transaction", tx), ("transaction", pay), ("category", cat), ("category", other),
                           ("category_group", group), ("account", acct)):
            await call("delete_item", kind=kind, item_id=item["id"])
        await call("delete_item", fails="HTTP 404", kind="chat", item_id=missing)
        check("transactions gone", tx["id"] not in str(await call("search_transactions")))
        check("account gone", acct["id"] not in str(await call("list_accounts")))

        edits = {t.name for t in (await mcp.list_tools()).tools if not t.annotations.read_only_hint}
        check(f"every edit tool driven (missing: {sorted(edits - used - {'save_monthly_budget'})})",
              edits - used <= {"save_monthly_budget"})
    print(f"{checks} checks passed")


asyncio.run(main())
