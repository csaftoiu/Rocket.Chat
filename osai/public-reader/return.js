// Sign-in and sign-out links return to the exact page, including any fragment.
document.addEventListener("click", (event) => {
    const link = event.target.closest?.("a[data-sso]");
    if (!link) return;
    const target = new URL(link.href);
    target.searchParams.set("return", window.location.href);
    link.href = target.href;
});

// The account links follow the shared sign-in hint (osai_s) when it changes in another window: presentation only,
// the hint grants nothing and nothing reloads.
(() => {
    const slot = document.querySelector("header nav > div:last-child");
    const any = slot?.querySelector("a");
    if (!any) return;
    const auth = new URL(any.href).origin;
    const signedIn = () => /(?:^|;)\s*osai_s=[^;\s]/.test(document.cookie);
    let shown = slot.querySelector('a[href*="/sso/signin"]') ? "out" : "in"; // as served
    const link = (path, label, sso) => {
        const a = document.createElement("a");
        a.href = auth + path;
        a.textContent = label;
        if (sso) a.dataset.sso = "";
        return a;
    };
    const update = () => {
        const now = signedIn() ? "in" : "out";
        if (now === shown) return;
        shown = now;
        const back = "?return=" + encodeURIComponent(window.location.href);
        slot.replaceChildren(...(now === "in"
            ? [link("/sso/account", "Account"), link("/sso/signout" + back, "Sign out", true)]
            : [link("/sso/signin" + back, "Sign in", true)]));
    };
    update();
    addEventListener("focus", update);
    addEventListener("pageshow", update);
    document.addEventListener("visibilitychange", update);
    // Cookie Store change events where the browser has them; otherwise a light local check twice a second.
    if (window.cookieStore) cookieStore.addEventListener("change", update);
    else setInterval(update, 500);
})();
