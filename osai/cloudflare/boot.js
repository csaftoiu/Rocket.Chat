// The native app's start-up watch, in members mode only: the Worker serves it at /osai-boot.js and puts it first in
// every native page's <head>, before Rocket.Chat's own scripts (same origin, so Rocket.Chat's CSP allows it).
// Rocket.Chat's first HTML shows its loading dots until the app has started. When it cannot start (its code failed to
// load, or loaded and never ran) or the dots are still there after SLOW_MS, a notice names the stage reached and
// offers two links: try again through a fresh silent sign-in to this page (never a login code, credential or
// fragment), and the public reader. It only reads: no request, no reload, no sign-out, no storage or cache change.
// It goes away by itself if the app opens after all.
// Self-contained: the Worker serializes it, so it refers to nothing outside its own body.
export function osaiBoot() {
  if (window.osaiBootWatch) return;
  window.osaiBootWatch = true;
  const SLOW_MS = 15000;
  const started = Date.now();
  const loaded = new Set();
  let failed = false;
  // Resource load and error events do not bubble; a capturing listener on the window sees every script's.
  addEventListener("load", (event) => { if (event.target?.tagName === "SCRIPT") loaded.add(event.target); }, true);
  addEventListener("error", (event) => {
    if (event.target?.tagName === "SCRIPT" && /meteor_js_resource|meteor_runtime_config/.test(event.target.src)) failed = true;
  }, true);

  const meteor = () => window.Package?.meteor?.Meteor;
  // The app replaced the dots: its layout, or (once the page is parsed, so never a root not yet filled) any other view.
  const opened = () => {
    const root = document.getElementById("react-root");
    return Boolean(document.querySelector("main#main-content") || (document.readyState !== "loading"
      && root?.firstElementChild && !root.querySelector(".page-loading")));
  };
  const storage = () => {
    try {
      localStorage.getItem("Meteor.userId");
      return true;
    } catch {
      return false;
    }
  };
  // The stage reached, as the only diagnostic shown.
  const stage = () => {
    if (failed) return ["The app could not be downloaded.", true];
    if (!meteor()) {
      const app = document.querySelector('script[src*="meteor_js_resource"]');
      if (document.readyState === "complete" || (app && loaded.has(app))) {
        return ["The app was downloaded but did not start in this browser. Updating the browser may help.", true];
      }
      return ["Still downloading the app.", false];
    }
    if (!storage()) return ["This browser does not allow the app to keep its sign-in (site storage is blocked).", false];
    if (!meteor().status?.().connected) return ["Connecting to the server.", false];
    return ["Opening your workspace.", false];
  };

  // Try again: Rocket.Chat's own sign-in once more (the adapter's silent sign-in, or the shared sign-in page when two
  // automatic tries were made this minute), back to the page this tab was going to: the one a sign-in trip
  // remembered, when this is its landing, else this page. Never another origin, a sign-in, API or reader page, an
  // ambiguous or overlong address, or a credential (parameter or fragment); any other fragment is kept.
  const CREDENTIAL = /^(?:loginCode|loginClient|resumeToken|rc_token|rc_uid)$/i;
  const CREDENTIAL_FRAGMENT = /[#&?](?:loginCode|loginClient|resumeToken|rc_token|rc_uid)=/i;
  const REFUSED = /^\/(?:auth|oauth|_oauth|api|sockjs|websocket|__meteor__|file-upload|avatar|public)(?:[/?#]|$)/i;
  const clean = (raw) => {
    try {
      if (typeof raw !== "string" || raw.length > 2048 || /[\s\\\u0000-\u001f\u007f]/.test(raw)) return null;
      const url = new URL(raw, location.href);
      if (url.origin !== location.origin || url.username || url.password || url.pathname.startsWith("//")
          || REFUSED.test(url.pathname) || /\/(?:\.|%2e)/i.test(url.pathname)) return null;
      for (const key of [...url.searchParams.keys()]) if (CREDENTIAL.test(key)) url.searchParams.delete(key);
      if (CREDENTIAL_FRAGMENT.test(url.hash)) url.hash = "";
      return url.href.length <= 2048 ? url.href : null;
    } catch {
      return null;
    }
  };
  const remembered = () => {
    try {
      const saved = JSON.parse(sessionStorage.getItem("osai.return"));
      const age = Date.now() - saved.at;
      return typeof saved.to === "string" && age >= 0 && age <= 300000 ? clean(saved.to) : null;
    } catch {
      return null;
    }
  };
  const retry = () => {
    const landing = new URLSearchParams(location.search).has("loginCode");
    const target = (landing && remembered()) || clean(location.href) || `${location.origin}/home`;
    let tries = false;
    try {
      tries = /(?:^|;)\s*osai_trip=2(?:;|$)/.test(document.cookie);
    } catch {
      // cookies unreadable here: the silent sign-in, whose third try in a minute offers the shared one itself
    }
    return `/auth/osai/${tries ? "signin" : "login"}?${new URLSearchParams({ return: target })}`;
  };

  let notice;
  let shown = "";
  const link = (href, label) => {
    const a = document.createElement("a");
    a.href = href;
    a.textContent = label;
    a.rel = "noreferrer"; // this page's address may still hold its login code
    a.referrerPolicy = "no-referrer";
    Object.assign(a.style, { color: "inherit", fontWeight: "600", marginRight: "1.25rem" });
    return a;
  };
  const show = ([text, final]) => {
    const key = text + final;
    if (key === shown) return;
    shown = key;
    if (!notice) {
      notice = document.createElement("div");
      notice.id = "osai-boot";
      notice.setAttribute("role", "status");
      Object.assign(notice.style, {
        position: "fixed", zIndex: "20", left: "50%", top: "calc(var(--osai-bar-h, 45px) + 1.5rem)",
        transform: "translateX(-50%)", width: "min(28rem, calc(100vw - 2rem))", boxSizing: "border-box",
        padding: "1rem 1.25rem", borderRadius: "8px", border: "1px solid rgba(0, 0, 0, 0.15)",
        background: "#fff", color: "#14213d", font: "400 0.9rem/1.5 system-ui, sans-serif",
        boxShadow: "0 4px 16px rgba(0, 0, 0, 0.12)",
      });
      (document.body ?? document.documentElement).append(notice);
    }
    const title = document.createElement("p");
    title.style.margin = "0 0 0.25rem";
    title.style.fontWeight = "600";
    title.textContent = final ? "Rocket.Chat could not open." : "Rocket.Chat is taking longer than usual to open.";
    const detail = document.createElement("p");
    detail.style.margin = "0 0 0.75rem";
    detail.textContent = text;
    const actions = document.createElement("p");
    actions.style.margin = "0";
    actions.append(link(retry(), "Try again"), link("/public/", "Read public channels"));
    notice.replaceChildren(title, detail, actions);
  };

  const watch = setInterval(() => {
    if (opened()) {
      clearInterval(watch);
      notice?.remove();
      return;
    }
    const now = stage();
    if (now[1] || Date.now() - started >= SLOW_MS) show(now);
  }, 500);
}
