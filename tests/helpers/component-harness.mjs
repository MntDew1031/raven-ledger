import assert from "node:assert/strict";
import { existsSync, readFileSync } from "node:fs";
import { dirname, resolve } from "node:path";
import { fileURLToPath } from "node:url";
import vm from "node:vm";
import ts from "typescript";

const root = fileURLToPath(new URL("../../", import.meta.url));

export class ApiError extends Error {
  constructor(message, status) {
    super(message);
    this.status = status;
  }
}

export function deferred() {
  let resolvePromise;
  let rejectPromise;
  const promise = new Promise((resolve, reject) => {
    resolvePromise = resolve;
    rejectPromise = reject;
  });
  return { promise, resolve: resolvePromise, reject: rejectPromise };
}

export function textContent(node) {
  if (node == null || typeof node === "boolean") return "";
  if (typeof node === "string" || typeof node === "number") return String(node);
  if (Array.isArray(node)) return node.map(textContent).join("");
  return textContent(node.props?.children);
}

function walk(node, predicate, found = []) {
  if (!node || typeof node !== "object") return found;
  if (Array.isArray(node)) {
    node.forEach((item) => walk(item, predicate, found));
  } else {
    if (predicate(node)) found.push(node);
    walk(node.props?.children, predicate, found);
  }
  return found;
}

/**
 * Transpile the actual component in memory and exercise its returned handlers.
 * Hooks preserve state, memo dependencies, effect cleanup and async rerenders.
 * Network, navigation, portals and child rendering are explicit test doubles.
 * This is not a DOM/layout/accessibility substitute for browser verification.
 */
export function componentHarness(file, name, { props = {}, apiFetch, window: windowOverrides = {}, document: documentOverrides = {}, mocks = {} } = {}) {
  const slots = [];
  const effects = [];
  let cursor = 0;
  let dirty = true;
  let tree;
  const same = (left, right) => left && right && left.length === right.length &&
    left.every((value, index) => Object.is(value, right[index]));
  const memo = (factory, dependencies) => {
    const index = cursor++;
    if (!slots[index] || !same(slots[index].dependencies, dependencies)) {
      slots[index] = { value: factory(), dependencies };
    }
    return slots[index].value;
  };
  const react = {
    useState(initial) {
      const index = cursor++;
      if (!slots[index]) {
        slots[index] = {
          value: typeof initial === "function" ? initial() : initial,
          set(next) {
            const value = typeof next === "function" ? next(slots[index].value) : next;
            if (!Object.is(slots[index].value, value)) {
              slots[index].value = value;
              dirty = true;
            }
          },
        };
      }
      return [slots[index].value, slots[index].set];
    },
    useRef(initial) {
      return memo(() => ({ current: initial }), []);
    },
    useSyncExternalStore(subscribe, getSnapshot) {
      const [value, setValue] = react.useState(getSnapshot);
      react.useEffect(() => subscribe(() => setValue(getSnapshot())), [subscribe, getSnapshot]);
      return value;
    },
    useMemo: memo,
    useCallback(callback, dependencies) {
      return memo(() => callback, dependencies);
    },
    useId() {
      return memo(() => "test-id-" + cursor, []);
    },
    useEffect(effect, dependencies) {
      const index = cursor++;
      const previous = slots[index];
      if (!previous || !same(previous.dependencies, dependencies)) {
        slots[index] = { dependencies, cleanup: previous?.cleanup };
        effects.push(() => {
          slots[index].cleanup?.();
          slots[index].cleanup = effect();
        });
      }
    },
  };
  react.useLayoutEffect = react.useEffect;
  const element = (type, elementProps, key) => ({ type, props: elementProps ?? {}, key });
  const windowMock = {
    confirm() { return true; },
    innerWidth: 1280,
    innerHeight: 900,
    location: { reload() { throw new Error("Unexpected navigation"); } },
    addEventListener() {},
    removeEventListener() {},
    setTimeout() { return 1; },
    clearTimeout() {},
    ...windowOverrides,
  };
  const documentMock = {
    body: {},
    addEventListener() {},
    removeEventListener() {},
    ...documentOverrides,
  };
  const stubComponents = new Proxy({}, {
    get(_target, key) { return String(key); },
  });
  const imports = {
    react,
    "react/jsx-runtime": { jsx: element, jsxs: element, Fragment: "test-fragment" },
    "react-dom": { createPortal: (child) => element("test-portal", { children: child }) },
    "lucide-react": stubComponents,
    "@/lib/api": {
      ApiError,
      apiFetch: apiFetch ?? (() => { throw new Error("Unexpected API request"); }),
    },
    ...mocks,
  };
  const cache = new Map();
  function load(path) {
    if (cache.has(path)) return cache.get(path).exports;
    const compiledModule = { exports: {} };
    cache.set(path, compiledModule);
    const source = ts.transpileModule(readFileSync(path, "utf8"), {
      compilerOptions: {
        module: ts.ModuleKind.CommonJS,
        target: ts.ScriptTarget.ES2022,
        jsx: ts.JsxEmit.ReactJSX,
        esModuleInterop: true,
      },
      fileName: path,
    }).outputText;
    const require = (specifier) => {
      if (specifier.endsWith(".css")) return {};
      if (Object.hasOwn(imports, specifier)) return imports[specifier];
      if (specifier.startsWith("@/components/")) return stubComponents;
      const target = specifier.startsWith("@/")
        ? resolve(root, specifier.slice(2))
        : specifier.startsWith(".") ? resolve(dirname(path), specifier) : null;
      if (!target) throw new Error("Unmocked dependency: " + specifier);
      const local = [target, target + ".ts", target + ".tsx"].find(existsSync);
      if (!local) throw new Error("Missing test dependency: " + specifier);
      return load(local);
    };
    new vm.Script(source, { filename: path }).runInNewContext({
      require, module: compiledModule, exports: compiledModule.exports,
      window: windowMock, document: documentMock, Error, Date, Intl, URL, URLSearchParams, AbortController, Event,
    });
    return compiledModule.exports;
  }
  const Component = load(resolve(root, file))[name];
  const render = () => {
    for (let attempt = 0; dirty || effects.length; attempt += 1) {
      assert.ok(attempt < 30, "Component must settle without an effect loop");
      if (dirty) {
        dirty = false;
        cursor = 0;
        tree = Component(props);
      }
      effects.splice(0).forEach((effect) => effect());
    }
  };
  render();
  return {
    async flush() {
      for (let attempt = 0; attempt < 30; attempt += 1) {
        render();
        await new Promise((resolve) => setImmediate(resolve));
        if (!dirty && !effects.length) return;
      }
      assert.fail("Async component state must settle");
    },
    all(predicate, within = tree) { return walk(within, predicate); },
    find(predicate, within = tree) {
      const matches = walk(within, predicate);
      assert.equal(matches.length, 1, "Expected exactly one matching element");
      return matches[0];
    },
    text() { return textContent(tree); },
    unmount() { slots.forEach((slot) => slot.cleanup?.()); },
  };
}
