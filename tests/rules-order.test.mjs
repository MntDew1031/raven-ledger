import assert from "node:assert/strict";
import test from "node:test";
import { componentHarness } from "./helpers/component-harness.mjs";

const rule = (id, priority) => ({
  id, name: id, match_type: "contains", merchant_pattern: id, min_amount: null, max_amount: null,
  category_id: "food", category_name: "Food", priority, is_active: true,
});

async function rulesHarness(rows) {
  const writes = [];
  const view = componentHarness("components/rules-manager.tsx", "RulesManager", {
    apiFetch: async (path, init = {}) => {
      if (path === "/rules" && !init.method) return rows;
      if (path === "/categories") return [];
      if (path === "/auth/me") return { role: "owner" };
      writes.push({ path, body: init.body && JSON.parse(init.body) });
      return {};
    },
  });
  await view.flush();
  return { view, writes };
}

const moveLater = (name) => (node) => node.type === "button" && node.props["aria-label"] === `Move ${name} later`;

test("moving a rule trades priorities with its neighbour", async () => {
  const { view, writes } = await rulesHarness([rule("a", 10), rule("b", 20), rule("c", 30)]);
  await view.find(moveLater("a")).props.onClick();
  await view.flush();
  assert.deepEqual(writes, [
    { path: "/rules/a", body: { priority: 20 } },
    { path: "/rules/b", body: { priority: 10 } },
  ]);
});

test("rules sharing a priority are renumbered, because a trade would change nothing", async () => {
  // Rules the assistant created all had priority 100.
  const { view, writes } = await rulesHarness([rule("a", 100), rule("b", 100), rule("c", 100)]);
  await view.find(moveLater("a")).props.onClick();
  await view.flush();
  assert.deepEqual(writes, [
    { path: "/rules/b", body: { priority: 10 } },
    { path: "/rules/a", body: { priority: 20 } },
    { path: "/rules/c", body: { priority: 30 } },
  ]);
});
