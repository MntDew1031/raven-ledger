import assert from "node:assert/strict";
import test from "node:test";
import { RequestScope } from "../lib/request-scope.ts";
import { PendingEdits } from "../lib/pending-edits.ts";

function deferred() {
  let resolve;
  let reject;
  const promise = new Promise((yes, no) => { resolve = yes; reject = no; });
  return { promise, resolve, reject };
}

test("an older month or conversation cannot replace a newer response", async () => {
  const scope = new RequestScope();
  const slow = deferred();
  const fast = deferred();
  let displayed;
  async function load(request) {
    const current = scope.begin();
    const value = await request.promise;
    if (current()) displayed = value;
  }
  const first = load(slow);
  const second = load(fast);
  fast.resolve("September");
  await second;
  slow.resolve("August");
  await first;
  assert.equal(displayed, "September");
});

test("approval waits for all serialized edits, including edits queued on blur", async () => {
  const edits = new PendingEdits();
  const first = deferred();
  const second = deferred();
  const events = [];
  const savedFirst = edits.enqueue("proposal", async () => {
    events.push("first-start");
    await first.promise;
    events.push("first-saved");
  });
  const savedSecond = edits.enqueue("proposal", async () => {
    events.push("second-start");
    await second.promise;
    events.push("second-saved");
  });
  const approval = edits.wait(["proposal"]).then(() => events.push("approve"));
  assert.equal(edits.hasPending("proposal"), true);
  await Promise.resolve();
  await Promise.resolve();
  assert.deepEqual(events, ["first-start"]);
  first.resolve();
  await savedFirst;
  await Promise.resolve();
  assert.deepEqual(events, ["first-start", "first-saved", "second-start"]);
  second.resolve();
  await Promise.all([savedSecond, approval]);
  assert.deepEqual(events, ["first-start", "first-saved", "second-start", "second-saved", "approve"]);
  assert.equal(edits.hasPending(), false);
});

test("a failed edit blocks approval until a successful retry, but not dismissal", async () => {
  const edits = new PendingEdits();
  await assert.rejects(edits.enqueue("failed", async () => {
    throw new Error("Network unavailable");
  }));
  assert.equal(edits.failed("failed"), true);
  await assert.rejects(edits.wait(["failed"]), /has not saved/);
  await edits.wait(["failed"], false);
  await edits.wait(["unrelated"]);
  await edits.enqueue("failed", async () => {});
  await edits.wait(["failed"]);
  assert.equal(edits.failed("failed"), false);
});

test("an edit queued after waiting begins must also finish before approval", async () => {
  const edits = new PendingEdits();
  const first = deferred();
  const latest = deferred();
  let approved = false;
  const savedFirst = edits.enqueue("proposal", () => first.promise);
  const approval = edits.wait(["proposal"]).then(() => { approved = true; });
  const savedLatest = edits.enqueue("proposal", () => latest.promise);
  first.resolve();
  await savedFirst;
  await Promise.resolve();
  assert.equal(approved, false);
  latest.resolve();
  await Promise.all([savedLatest, approval]);
  assert.equal(approved, true);
});

test("navigation invalidates late copy/save responses and late errors immediately", async () => {
  const scope = new RequestScope();
  const pending = deferred();
  const current = scope.begin();
  let notice = "";
  let error = "";
  const action = pending.promise
    .then(() => { if (current()) notice = "Saved"; })
    .catch(() => { if (current()) error = "Failed"; });
  scope.invalidate();
  pending.reject(new Error("Old month failed"));
  await action;
  assert.equal(notice, "");
  assert.equal(error, "");
});

test("a captured approval ticket survives within its view but not after leaving", () => {
  const scope = new RequestScope();
  scope.begin();
  const approve = scope.capture();
  assert.equal(approve(), true);
  scope.invalidate();
  assert.equal(approve(), false);
  const next = scope.begin();
  assert.equal(next(), true);
  assert.equal(approve(), false);
});
