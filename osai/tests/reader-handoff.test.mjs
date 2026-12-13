// The reader handoff (public-reader/handoff.js) as the Worker serves it, in a stand-in page:
// node --test osai/tests/reader-handoff.test.mjs
import assert from "node:assert/strict";
import test from "node:test";
import vm from "node:vm";

import { readerHandoff } from "../public-reader/handoff.js";

function page({ path = "/public/channels/R1", hash = "", open = "/channel/general", cookie = "", storage = true } = {}) {
  const listeners = {};
  const on = (name, fn) => { (listeners[name] ??= []).push(fn); };
  const stored = new Map();
  const state = { assigned: [], visibility: "visible", cookie };
  const signin = {
    attrs: new Map([["data-sso", ""], ["href", "https://auth.osaid.io/sso/signin?return=x"]]),
    closest(selector) {
      return selector.includes("data-sso") && !this.attrs.has("data-sso") ? null : this;
    },
    removeAttribute(name) { this.attrs.delete(name); },
    set href(value) { this.attrs.set("href", value); },
    get href() { return this.attrs.get("href"); },
  };
  const context = {
    URLSearchParams,
    location: { pathname: path, hash, origin: "https://chat.osaid.io", assign: url => state.assigned.push(url) },
    document: {
      get cookie() { return state.cookie; },
      get visibilityState() { return state.visibility; },
      querySelector: () => (open ? { getAttribute: () => open } : null),
      addEventListener: on,
    },
    sessionStorage: {
      getItem: key => { if (!storage) throw Error("blocked"); return stored.get(key) ?? null; },
      setItem: (key, value) => { if (!storage) throw Error("blocked"); stored.set(key, value); },
    },
    addEventListener: on,
    setInterval: () => 0,
  };
  vm.runInNewContext(`(${readerHandoff})();`, context);
  return {
    state,
    signin,
    click: () => (listeners.click ?? []).forEach(fn => fn({ target: signin })),
    fire: name => (listeners[name] ?? []).forEach(fn => fn()),
  };
}

test("Sign in leads to this page's native view through the shared sign-in", () => {
  const cases = [
    [{ hash: "#post-M1" }, "/channel/general?msg=M1"],
    [{ open: "/channel/general/thread/T1" }, "/channel/general/thread/T1"],
    [{ path: "/public/", open: null }, "/home"],
    [{ hash: "#other" }, "/channel/general"],
  ];
  for (const [options, target] of cases) {
    const reader = page(options);
    reader.click();
    assert.equal(reader.signin.href, "/auth/osai/signin?" + new URLSearchParams({ return: "https://chat.osaid.io" + target }));
    assert.equal(reader.signin.attrs.has("data-sso"), false);
  }
});

test("pages without a safe native view keep the reader's own links", () => {
  for (const options of [{ open: "//evil.example/x" }, { open: "/channel/a/b" }, { path: "/public/channels/R1", open: null }]) {
    const reader = page(options);
    reader.click();
    assert.equal(reader.signin.href, "https://auth.osaid.io/sso/signin?return=x");
  }
});

test("a kept tab opens the native view once per new sign-in, only while visible", () => {
  const reader = page({ cookie: "osai_s=old" });
  reader.fire("focus");
  assert.deepEqual(reader.state.assigned, []); // the hint the page loaded with
  reader.state.cookie = "";
  reader.fire("focus");
  assert.deepEqual(reader.state.assigned, []); // signed out
  reader.state.cookie = "x=1; osai_s=new";
  reader.state.visibility = "hidden";
  reader.fire("visibilitychange");
  assert.deepEqual(reader.state.assigned, []); // not while hidden
  reader.state.visibility = "visible";
  reader.fire("visibilitychange");
  reader.fire("pageshow"); // back from the app: not again for the same sign-in
  assert.deepEqual(reader.state.assigned, ["/channel/general"]);
  const blocked = page({ storage: false });
  blocked.state.cookie = "osai_s=new";
  blocked.fire("focus");
  assert.deepEqual(blocked.state.assigned, []);
});
