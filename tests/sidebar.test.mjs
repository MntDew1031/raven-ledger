import assert from "node:assert/strict";
import test from "node:test";
import { componentHarness } from "./helpers/component-harness.mjs";

async function shell(storage, { unavailable = false } = {}) {
  const frames = new Map();
  const listeners = new Map();
  const classes = new Set();
  let nextFrame = 0;
  const view = componentHarness("components/app-shell.tsx", "AppShell", {
    props: { active: "Accounts", children: "Page content" },
    apiFetch: async () => { throw new Error("Offline"); },
    mocks: { "next/image": "Image", "@/lib/profile": { applyAppearance() {} } },
    window: {
      localStorage: {
        getItem(key) {
          if (unavailable) throw new Error("Storage unavailable");
          return storage.get(key) ?? null;
        },
        setItem(key, value) {
          if (unavailable) throw new Error("Storage unavailable");
          storage.set(key, value);
        },
      },
      requestAnimationFrame(callback) { frames.set(++nextFrame, callback); return nextFrame; },
      cancelAnimationFrame(id) { frames.delete(id); },
      addEventListener(type, handler) {
        if (!listeners.has(type)) listeners.set(type, new Set());
        listeners.get(type).add(handler);
      },
      removeEventListener(type, handler) { listeners.get(type)?.delete(handler); },
    },
    document: {
      documentElement: { dataset: {} },
      body: { classList: { add: (value) => classes.add(value), remove: (value) => classes.delete(value) } },
    },
  });
  for (const callback of frames.values()) callback();
  frames.clear();
  await view.flush();
  return { view, classes, listeners };
}

const toggle = (view) => view.find((node) => node.props.className === "sidebar-toggle");
const collapsed = (view) => view.find((node) => node.type === "div" && node.props.className?.startsWith("app-shell")).props.className.includes("sidebar-collapsed");

test("sidebar choice survives a new page and retains named active navigation", async () => {
  const storage = new Map();
  let { view } = await shell(storage);
  assert.equal(collapsed(view), false);
  assert.equal(toggle(view).props["aria-expanded"], true);
  toggle(view).props.onClick();
  await view.flush();
  assert.equal(collapsed(view), true);
  assert.equal(storage.get("raven-sidebar-collapsed"), "true");
  assert.equal(toggle(view).props["aria-label"], "Expand sidebar");
  view.unmount();

  ({ view } = await shell(storage));
  assert.equal(collapsed(view), true);
  const nav = view.find((node) => node.props["aria-label"] === "Main navigation");
  const links = view.all((node) => node.type === "a", nav);
  assert.equal(links.length, 9);
  assert.ok(links.every((link) => link.props["aria-label"] && link.props.href));
  assert.ok(links.every((link) => link.props.title === link.props["aria-label"]));
  assert.equal(links.find((link) => link.props.href === "/accounts").props["aria-current"], "page");
  assert.equal(view.find((node) => node.props.alt === "Raven Ledger").props.src, "/icon-192.png?v=black-feather");
  toggle(view).props.onClick();
  await view.flush();
  assert.equal(collapsed(view), false);
  assert.equal(storage.get("raven-sidebar-collapsed"), "false");
  const expandedNav = view.find((node) => node.props["aria-label"] === "Main navigation");
  assert.ok(view.all((node) => node.type === "a", expandedNav).every((link) => link.props.title === undefined));
  view.unmount();
});

test("sidebar toggle remains usable when its preference cannot be stored", async () => {
  const { view } = await shell(new Map(), { unavailable: true });
  assert.equal(collapsed(view), false);
  toggle(view).props.onClick();
  await view.flush();
  assert.equal(collapsed(view), true);
  toggle(view).props.onClick();
  await view.flush();
  assert.equal(collapsed(view), false);
  view.unmount();
});

test("mobile drawer opens and closes independently of the saved desktop preference", async () => {
  const { view, classes, listeners } = await shell(new Map([["raven-sidebar-collapsed", "true"]]));
  view.find((node) => node.props["aria-label"] === "Open navigation").props.onClick();
  await view.flush();
  assert.equal(classes.has("navigation-open"), true);
  assert.equal(view.find((node) => node.type === "aside").props.className, "sidebar open");
  for (const handler of listeners.get("keydown")) handler({ key: "Escape" });
  await view.flush();
  assert.equal(classes.has("navigation-open"), false);
  assert.equal(view.find((node) => node.type === "aside").props.className, "sidebar ");
  assert.equal(collapsed(view), true);
  view.unmount();
});
