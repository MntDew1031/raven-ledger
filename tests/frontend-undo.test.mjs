import assert from "node:assert/strict";
import test from "node:test";
import { ApiError, componentHarness, deferred, textContent } from "./helpers/component-harness.mjs";

const undoButton = (node) => node.type === "button" && textContent(node).trim() === "Undo";
const action = (id, summary = "Organized synthetic transactions") => ({
  available: true, id, summary, affects: 2,
});

test("Undo sends the displayed action and explains skipped old or changed records without claiming they were restored", async () => {
  const writes = [];
  let events = 0;
  const view = componentHarness("components/undo-bar.tsx", "UndoBar", {
    window: { dispatchEvent() { events += 1; } },
    apiFetch: async (path, options = {}) => {
      if (path === "/activity/undoable") return action("shown-action");
      writes.push({ path, method: options.method, body: JSON.parse(options.body) });
      return { restored: 2, skipped: 1 };
    },
  });
  await view.flush();
  view.find(undoButton).props.onClick();
  await view.flush();
  assert.deepEqual(writes, [{ path: "/activity/undo", method: "POST", body: { expected_entry_id: "shown-action" } }]);
  assert.match(view.text(), /Put back 2 changes/);
  assert.match(view.text(), /1 could not be safely restored and were left unchanged/);
  assert.match(view.text(), /newer edit or for an older action record/);
  assert.equal(events, 1);
  assert.equal(view.all(undoButton).length, 0);
  view.unmount();
});

test("a changed latest action requires another explicit Undo click after displaying its new summary", async () => {
  let reads = 0;
  const writes = [];
  const view = componentHarness("components/undo-bar.tsx", "UndoBar", {
    window: { dispatchEvent() {} },
    apiFetch: async (path, options = {}) => {
      if (path === "/activity/undoable") return ++reads === 1
        ? action("old-action", "First synthetic action")
        : action("new-action", "Second synthetic action");
      writes.push(JSON.parse(options.body));
      if (writes.length === 1) throw new ApiError("The latest action changed", 409);
      return { restored: 1, skipped: 0 };
    },
  });
  await view.flush();
  view.find(undoButton).props.onClick();
  await view.flush();
  assert.equal(writes.length, 1, "Refreshing the summary must not automatically undo the newer action");
  assert.match(view.text(), /Second synthetic action/);
  assert.match(view.text(), /Review the new summary before undoing/);
  view.find(undoButton).props.onClick();
  await view.flush();
  assert.deepEqual(writes, [{ expected_entry_id: "old-action" }, { expected_entry_id: "new-action" }]);
  assert.match(view.text(), /Put back 1 change\./);
  view.unmount();
});

test("a repeated Undo click while its request is pending does not submit a second action", async () => {
  const pending = deferred();
  let writes = 0;
  const view = componentHarness("components/undo-bar.tsx", "UndoBar", {
    window: { dispatchEvent() {} },
    apiFetch: async (path) => {
      if (path === "/activity/undoable") return action("shown-action");
      writes += 1;
      return pending.promise;
    },
  });
  await view.flush();
  const click = view.find(undoButton).props.onClick;
  click();
  click();
  await view.flush();
  assert.equal(writes, 1);
  assert.equal(view.find(undoButton).props.disabled, true);
  pending.resolve({ restored: 0, skipped: 2 });
  await view.flush();
  assert.match(view.text(), /Put back 0 changes/);
  assert.match(view.text(), /left unchanged/);
  view.unmount();
});
