// The public reader's way into the signed-in app, in members mode only: the Worker appends this function to the
// reader's /public/return.js (return.js itself, in the image, keeps serving guest-only mode unchanged).
//  - Sign in goes through the adapter's shared sign-in (/auth/osai/signin) straight to this page's native view.
//  - A tab kept open sees a new shared sign-in hint (osai_s) appear: while visible it opens that view, once per hint
//    value. The hint the page loaded with, a cleared hint (sign-out) or a hidden tab opens nothing.
// The native view comes only from the page's own "Open in Rocket.Chat" link (a channel or one of its threads) or is
// /home for the index; a #post-<id> fragment becomes Rocket.Chat's ?msg=<id>. Anything else stays as it is.
// Self-contained: the Worker serializes it, so it refers to nothing outside its own body.
export function readerHandoff() {
  const NATIVE = /^\/channel\/[^/?#\s]+(?:\/thread\/[A-Za-z0-9._-]{1,128})?$/;
  const open = document.querySelector('main .actions a[href^="/channel/"]')?.getAttribute("href");
  const base = open && NATIVE.test(open) ? open : /^\/public\/?$/.test(location.pathname) && !open ? "/home" : null;
  if (!base) return;
  const native = () => {
    const post = /^#post-([A-Za-z0-9._-]{1,128})$/.exec(location.hash);
    return post ? `${base}?msg=${post[1]}` : base;
  };

  // Capture phase, before return.js points the link back at this page: without data-sso, return.js leaves it be.
  document.addEventListener("click", (event) => {
    const link = event.target.closest?.('a[data-sso][href*="/sso/signin"]');
    if (!link) return;
    link.removeAttribute("data-sso");
    link.href = "/auth/osai/signin?" + new URLSearchParams({ return: location.origin + native() });
  }, true);

  const KEY = "osai.reader.entered";
  const hint = () => /(?:^|;)\s*osai_s=([^;\s]+)/.exec(document.cookie)?.[1] ?? "";
  const loaded = hint();
  const enter = () => {
    const now = hint();
    if (!now || now === loaded || document.visibilityState !== "visible") return;
    try {
      if (sessionStorage.getItem(KEY) === now) return;
      sessionStorage.setItem(KEY, now);
    } catch {
      return; // no storage: no automatic entry (it could not be limited to once)
    }
    location.assign(native());
  };
  addEventListener("focus", enter);
  addEventListener("pageshow", enter);
  document.addEventListener("visibilitychange", enter);
  setInterval(enter, 500);
}
