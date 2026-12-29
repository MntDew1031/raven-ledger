import assert from "node:assert/strict";
import test from "node:test";
import { componentHarness } from "./helpers/component-harness.mjs";
import { headerLayoutProblems } from "./helpers/header-layout.mjs";

for (const isSandbox of [false, true]) test(`the ${isSandbox ? "sandbox" : "real"} ledger switcher names its state and opens its advertised dialog`, async () => {
  const view = componentHarness("components/ledger-switcher.tsx", "LedgerSwitcher", {
    props: { currentId: "real" },
    apiFetch: async (path) => {
      assert.equal(path, "/households/ledgers");
      return [{ id: "real", name: "Household", role: "owner", is_sandbox: isSandbox }];
    },
  });
  await view.flush();
  const label = isSandbox ? "Sandbox — switch ledger" : "Ledgers — switch ledger";
  const trigger = () => view.find((node) => node.type === "button" && node.props["aria-label"] === label);
  assert.equal(trigger().props["aria-haspopup"], "dialog");
  assert.equal(trigger().props["aria-expanded"], false);
  trigger().props.onClick();
  await view.flush();
  assert.equal(trigger().props["aria-expanded"], true);
  assert.ok(view.find((node) => node.props.role === "dialog"));
  view.unmount();
});

// Validate the browser checker against the two measured regressions. These
// fixtures test the checker, not the stylesheet or actual browser rendering.
function compactLayout() {
  return {
    compact: true, clientWidth: 393, pageWidth: 393,
    avatar: { x: 118, y: 16, width: 29, height: 29 },
    identity: { x: 118, y: 10, width: 100, height: 40 },
    controls: [14, 66, 226, 278, 330].map((x, index) => ({
      name: ["Menu", "Switch ledger", "Search", "Privacy", "Notifications"][index],
      box: { x, y: 8.5, width: 44, height: 44 },
      icon: { x: x + 12, y: 20.5, width: 20, height: 20 },
    })),
  };
}

test("browser layout checker accepts centered controls and a circular avatar", () => {
  assert.deepEqual(headerLayoutProblems(compactLayout()), []);
});

test("browser layout checker rejects the squeezed photo and off-center lab icon", () => {
  const layout = compactLayout();
  layout.avatar.width = 4;
  layout.controls[1].icon.x -= 3;
  assert.deepEqual(headerLayoutProblems(layout), [
    "The household avatar must remain 29 × 29 CSS pixels",
    "Switch ledger: icon is not centered",
  ]);
});
