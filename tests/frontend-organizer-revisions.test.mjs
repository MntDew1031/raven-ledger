import assert from "node:assert/strict";
import test from "node:test";
import { ApiError, componentHarness, deferred, textContent } from "./helpers/component-harness.mjs";

const revision = (value) => value.repeat(64);
const buttonNamed = (label) => (node) => node.type === "button" && textContent(node) === label;
const actionNamed = (label) => (node) => node.type === "button" && node.props["aria-label"] === label;
const makeProposal = (extra = {}) => ({
  id: "plan-food", kind: "budget", status: "pending", revision: revision("a"),
  payload: { category_id: "food", category_name: "Food", planned_amount: "100" },
  rationale: "Based on synthetic spending.", confidence: 0.8, created_at: "2026-08-29T10:00:00Z",
  ...extra,
});

async function organizerHarness({ rows = [makeProposal()], categories = [], request = async () => ({ applied: 1, skipped: [] }), load = async () => rows } = {}) {
  let reads = 0;
  let events = 0;
  const writes = [];
  const view = componentHarness("components/organizer-review.tsx", "OrganizerReview", {
    window: { dispatchEvent() { events += 1; } },
    apiFetch: async (path, init = {}) => {
      if (path === "/categories") return categories;
      if (path === "/organizer/proposals") {
        reads += 1;
        if (reads === 1) return rows;
        return load(reads);
      }
      const call = { path, method: init.method, body: init.body && JSON.parse(init.body) };
      writes.push(call);
      return request(call);
    },
  });
  await view.flush();
  return { view, writes, reads: () => reads, events: () => events };
}

const amount = (view, category = "Food") => view.find((node) =>
  node.type === "input" && node.props["aria-label"] === "Planned amount for " + category,
);
const row = (view, id = "plan-food") => view.find((node) => node.type === "li" && node.key === id);
const apply = (view, id) => view.find(actionNamed("Apply this one"), row(view, id));
const dismiss = (view, id) => view.find(actionNamed("Dismiss this one"), row(view, id));

test("an unedited approval binds the displayed proposal revision and removes only its confirmed row", async () => {
  const { view, writes, events, reads } = await organizerHarness();
  apply(view).props.onClick();
  await view.flush();
  assert.deepEqual(writes, [{
    path: "/organizer/proposals/approve", method: "POST",
    body: { proposal_ids: ["plan-food"], expected_revisions: { "plan-food": revision("a") } },
  }]);
  assert.equal(reads(), 1, "A successful decision must not replace unrelated drafts with a new list");
  assert.equal(view.all((node) => node.type === "li").length, 0);
  assert.equal(events(), 1);
  assert.match(view.text(), /Applied 1\./);
  view.unmount();
});

test("Apply captures a focused amount, waits for PATCH, and uses its returned revision instead of the render closure", async () => {
  const pending = deferred();
  const { view, writes } = await organizerHarness({
    request: ({ method }) => method === "PATCH" ? pending.promise : { applied: 1, skipped: [] },
  });
  const oldApply = apply(view).props.onClick;
  amount(view).props.onChange({ target: { value: "250" } });
  oldApply();
  await view.flush();
  assert.equal(writes.length, 1);
  assert.deepEqual(writes[0].body, { payload: { planned_amount: "250" }, expected_revision: revision("a") });
  assert.equal(apply(view).props.disabled, true);
  pending.resolve(makeProposal({ revision: revision("b"), payload: { category_id: "food", category_name: "Food", planned_amount: "250" } }));
  await view.flush();
  assert.equal(writes.length, 2);
  assert.equal(writes[1].body.expected_revisions["plan-food"], revision("b"));
  assert.match(view.text(), /Applied 1\./);
  view.unmount();
});

test("server-normalized money acknowledges only the matching draft and does not leave the organizer stuck", async () => {
  const first = deferred();
  const second = deferred();
  let patches = 0;
  const { view } = await organizerHarness({
    request: ({ method }) => method === "PATCH" ? (++patches === 1 ? first.promise : second.promise) : {},
  });
  amount(view).props.onChange({ target: { value: "250" } });
  amount(view).props.onBlur();
  await view.flush();
  amount(view).props.onChange({ target: { value: "275" } });
  first.resolve(makeProposal({ revision: revision("b"), payload: { category_id: "food", category_name: "Food", planned_amount: "250.00" } }));
  await view.flush();
  assert.equal(amount(view).props.value, "275", "A saved older request cannot erase a newer draft");
  assert.equal(view.find(buttonNamed("Look over my ledger")).props.disabled, true);
  amount(view).props.onBlur();
  await view.flush();
  second.resolve(makeProposal({ revision: revision("c"), payload: { category_id: "food", category_name: "Food", planned_amount: "275.00" } }));
  await view.flush();
  assert.equal(amount(view).props.value, "275.00", "The acknowledged input adopts the server's money format");
  assert.equal(view.find(buttonNamed("Look over my ledger")).props.disabled, false);
  view.unmount();
});

test("queued edits use the prior PATCH response revision and approval waits for the final queued value", async () => {
  const first = deferred();
  const second = deferred();
  let patches = 0;
  const { view, writes } = await organizerHarness({
    request: ({ method }) => method === "PATCH" ? (++patches === 1 ? first.promise : second.promise) : { applied: 1, skipped: [] },
  });
  const oldApply = apply(view).props.onClick;
  amount(view).props.onChange({ target: { value: "125" } });
  amount(view).props.onBlur();
  await view.flush();
  amount(view).props.onChange({ target: { value: "275" } });
  amount(view).props.onBlur();
  oldApply();
  await view.flush();
  assert.equal(writes.length, 1);
  first.resolve(makeProposal({ revision: revision("b"), payload: { category_id: "food", category_name: "Food", planned_amount: "125" } }));
  await view.flush();
  assert.equal(writes.length, 2);
  assert.deepEqual(writes[1].body, { payload: { planned_amount: "275" }, expected_revision: revision("b") });
  second.resolve(makeProposal({ revision: revision("c"), payload: { category_id: "food", category_name: "Food", planned_amount: "275" } }));
  await view.flush();
  assert.equal(writes.length, 3);
  assert.equal(writes[2].body.expected_revisions["plan-food"], revision("c"));
  assert.match(view.text(), /Applied 1\./);
  view.unmount();
});

test("a stale PATCH blocks queued edits and approval, keeps drafts, and requires a deliberate successful refresh", async () => {
  const first = deferred();
  let refreshes = 0;
  const fresh = makeProposal({ revision: revision("d"), payload: { category_id: "food", category_name: "Food", planned_amount: "400" } });
  const { view, writes, reads } = await organizerHarness({
    request: ({ method }) => {
      if (method === "PATCH") return first.promise;
      return { applied: 1, skipped: [] };
    },
    load: () => {
      refreshes += 1;
      if (refreshes === 1) throw new Error("Refresh unavailable");
      return [fresh];
    },
  });
  const oldApply = apply(view).props.onClick;
  view.find(buttonNamed("Select all")).props.onClick();
  amount(view).props.onChange({ target: { value: "225" } });
  amount(view).props.onBlur();
  await view.flush();
  amount(view).props.onChange({ target: { value: "250" } });
  amount(view).props.onBlur();
  first.reject(new ApiError("Suggestion changed. Refresh before applying.", 409));
  await view.flush();
  oldApply();
  await view.flush();
  assert.equal(writes.length, 1, "No queued PATCH or stale handler may run after a conflict");
  assert.equal(reads(), 1, "A conflict must not silently load and apply a newer suggestion");
  assert.equal(amount(view).props.value, "250", "The failed draft stays readable");
  assert.equal(apply(view).props.disabled, true);
  assert.equal(dismiss(view).props.disabled, true);
  assert.match(view.text(), /1 of 1 selected/);
  view.find(buttonNamed("Refresh suggestions")).props.onClick();
  await view.flush();
  assert.match(view.text(), /Refresh unavailable/);
  assert.equal(amount(view).props.value, "250", "A failed refresh must not discard the draft");
  assert.equal(apply(view).props.disabled, true);
  view.find(buttonNamed("Refresh suggestions")).props.onClick();
  await view.flush();
  assert.equal(amount(view).props.value, "400");
  assert.equal(apply(view).props.disabled, false);
  assert.match(view.text(), /0 of 1 selected/);
  assert.doesNotMatch(view.text(), /Refresh unavailable|This suggestion has not been applied/);
  assert.equal(writes.length, 1, "Refresh never automatically applies or resaves the old draft");
  apply(view).props.onClick();
  await view.flush();
  assert.equal(writes[1].body.expected_revisions["plan-food"], revision("d"));
  view.unmount();
});

test("a stale approval leaves the selection visible and blocks repeated approve or dismiss until refresh", async () => {
  const { view, writes, reads } = await organizerHarness({
    request: () => { throw new ApiError("Suggestions changed. Refresh before applying.", 409); },
  });
  view.find(buttonNamed("Select all")).props.onClick();
  await view.flush();
  const oldApply = apply(view).props.onClick;
  const oldDismiss = dismiss(view).props.onClick;
  oldApply();
  await view.flush();
  oldApply();
  oldDismiss();
  await view.flush();
  assert.equal(writes.length, 1);
  assert.equal(reads(), 1);
  assert.equal(apply(view).props.disabled, true);
  assert.match(view.text(), /1 of 1 selected/);
  assert.equal(view.all(buttonNamed("Refresh suggestions")).length, 1);
  view.unmount();
});

test("Dismiss also waits for an in-flight edit and uses its returned revision", async () => {
  const pending = deferred();
  const { view, writes } = await organizerHarness({
    request: ({ method }) => method === "PATCH" ? pending.promise : { rejected: 1 },
  });
  amount(view).props.onChange({ target: { value: "300" } });
  amount(view).props.onBlur();
  await view.flush();
  dismiss(view).props.onClick();
  await view.flush();
  assert.equal(writes.length, 1);
  pending.resolve(makeProposal({ revision: revision("b"), payload: { category_id: "food", category_name: "Food", planned_amount: "300" } }));
  await view.flush();
  assert.equal(writes[1].path, "/organizer/proposals/reject");
  assert.equal(writes[1].body.expected_revisions["plan-food"], revision("b"));
  assert.match(view.text(), /Dismissed 1\./);
  view.unmount();
});

test("ordinary edit failures remain retryable without refreshing or losing the draft", async () => {
  let attempts = 0;
  const { view, writes, reads } = await organizerHarness({
    request: ({ method }) => {
      if (method === "PATCH") {
        attempts += 1;
        if (attempts === 1) throw new Error("Connection unavailable");
        return makeProposal({ revision: revision("b"), payload: { category_id: "food", category_name: "Food", planned_amount: "350" } });
      }
      return { applied: 1, skipped: [] };
    },
  });
  amount(view).props.onChange({ target: { value: "350" } });
  amount(view).props.onBlur();
  await view.flush();
  assert.match(view.text(), /Connection unavailable/);
  assert.equal(amount(view).props.value, "350");
  assert.equal(view.all(buttonNamed("Refresh suggestions")).length, 0);
  view.find(buttonNamed("Retry save")).props.onClick();
  await view.flush();
  assert.equal(writes[1].body.expected_revision, revision("a"));
  apply(view).props.onClick();
  await view.flush();
  assert.equal(writes[2].body.expected_revisions["plan-food"], revision("b"));
  assert.equal(reads(), 1);
  view.unmount();
});

test("deciding another row does not replace an in-flight draft or resurrect a removed proposal", async () => {
  const pending = deferred();
  const other = makeProposal({ id: "plan-travel", payload: { category_id: "travel", category_name: "Travel", planned_amount: "50" } });
  const { view, writes, reads } = await organizerHarness({
    rows: [makeProposal(), other],
    request: ({ method }) => method === "PATCH" ? pending.promise : { applied: 1, skipped: [] },
  });
  amount(view, "Travel").props.onChange({ target: { value: "80" } });
  amount(view, "Travel").props.onBlur();
  await view.flush();
  apply(view).props.onClick();
  await view.flush();
  assert.equal(view.all((node) => node.type === "li" && node.key === "plan-food").length, 0);
  assert.equal(amount(view, "Travel").props.value, "80");
  assert.equal(reads(), 1);
  pending.resolve({ ...other, revision: revision("b"), payload: { ...other.payload, planned_amount: "80" } });
  await view.flush();
  assert.equal(view.all((node) => node.type === "li" && node.key === "plan-food").length, 0);
  apply(view, "plan-travel").props.onClick();
  await view.flush();
  assert.equal(writes.at(-1).body.expected_revisions["plan-travel"], revision("b"));
  view.unmount();
});

test("a missing revision fails closed instead of approving an unspecified version", async () => {
  const { view, writes } = await organizerHarness({ rows: [makeProposal({ revision: undefined })] });
  apply(view).props.onClick();
  await view.flush();
  assert.equal(writes.length, 0);
  assert.equal(apply(view).props.disabled, true);
  assert.equal(view.all(buttonNamed("Refresh suggestions")).length, 1);
  view.unmount();
});

test("category edits consume the complete returned proposal, including its rationale and next revision", async () => {
  const initial = makeProposal({
    kind: "category", payload: { category_id: "food", category_name: "Food", merchant: "Synthetic Shop", amount: 10 },
  });
  const { view, writes } = await organizerHarness({
    rows: [initial], categories: [{ id: "travel", name: "Travel", group_name: "Wants", group_is_income: false }],
    request: ({ method, body }) => method === "PATCH" ? {
      ...initial, revision: revision("b"), rationale: "Updated suggestion from the server.",
      payload: { ...initial.payload, ...body.payload },
    } : { applied: 1, skipped: [] },
  });
  view.find((node) => node.type === "SelectField").props.onChange("travel");
  await view.flush();
  assert.equal(writes[0].body.expected_revision, revision("a"));
  assert.deepEqual(writes[0].body.payload, { category_id: "travel", category_name: "Travel" });
  assert.match(view.text(), /Updated suggestion from the server/);
  apply(view).props.onClick();
  await view.flush();
  assert.equal(writes[1].body.expected_revisions["plan-food"], revision("b"));
  view.unmount();
});

test("a new Organizer run cannot replace an unsaved draft, and successful runs clear old saved overlays", async () => {
  const latest = makeProposal({ revision: revision("c"), payload: { category_id: "food", category_name: "Food", planned_amount: "400" } });
  const { view, writes } = await organizerHarness({
    request: ({ method, path }) => {
      if (method === "PATCH") return makeProposal({ revision: revision("b"), payload: { category_id: "food", category_name: "Food", planned_amount: "250" } });
      if (path === "/organizer/run") return { budget: 1 };
      return { applied: 1, skipped: [] };
    },
    load: () => [latest],
  });
  const oldRun = view.find(buttonNamed("Look over my ledger")).props.onClick;
  amount(view).props.onChange({ target: { value: "250" } });
  await view.flush();
  oldRun();
  await view.flush();
  assert.equal(writes.length, 0);
  assert.equal(view.find(buttonNamed("Look over my ledger")).props.disabled, true);
  amount(view).props.onBlur();
  await view.flush();
  assert.equal(view.find(buttonNamed("Look over my ledger")).props.disabled, false);
  view.find(buttonNamed("Look over my ledger")).props.onClick();
  await view.flush();
  assert.equal(amount(view).props.value, "400", "A prior saved draft must not conceal the new server suggestion");
  apply(view).props.onClick();
  await view.flush();
  assert.equal(writes.at(-1).body.expected_revisions["plan-food"], revision("c"));
  view.unmount();
});

test("a PATCH response missing its new revision blocks later queued edits instead of guessing a revision", async () => {
  const pending = deferred();
  const { view, writes } = await organizerHarness({ request: () => pending.promise });
  amount(view).props.onChange({ target: { value: "120" } });
  amount(view).props.onBlur();
  await view.flush();
  amount(view).props.onChange({ target: { value: "140" } });
  amount(view).props.onBlur();
  pending.resolve(makeProposal({ revision: undefined }));
  await view.flush();
  assert.equal(writes.length, 1);
  assert.equal(amount(view).props.value, "140");
  assert.equal(apply(view).props.disabled, true);
  assert.equal(view.all(buttonNamed("Refresh suggestions")).length, 1);
  view.unmount();
});
