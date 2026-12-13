// Shared OSAI session and site bar on Rocket.Chat's own pages, loaded by the stock custom scripts.
// osai_s (Domain=osaid.io, set by the shared identity) is a random value per Mattermost sign-in and grants nothing:
// a value other than the one this tab confirmed hides the app at once; a new value then needs Mattermost's status
// to name this tab's own account before anything shows again, and a missing one (the provider's sign-out clears it)
// signs this tab out. Sign-in itself is Rocket.Chat's stock OAuth login; provider sign-out and deactivation are
// enforced by the adapter's gate.
(() => {
  if (window.osaiRocketSession) return;
  const { chat, auth, www, forum } = document.currentScript.dataset;
  const meteor = () => window.Package?.meteor?.Meteor;
  const userId = () => meteor()?.userId?.() ?? localStorage.getItem('Meteor.userId');
  const cookie = (name) => document.cookie.split('; ').find((c) => c.startsWith(`${name}=`))?.slice(name.length + 1);
  const hint = () => cookie('osai_s') ?? '';
  const here = () => encodeURIComponent(location.href);
  const delay = (ms) => new Promise((done) => setTimeout(done, ms));
  // The hint this tab's account is confirmed for. Per tab: another tab may confirm another account. This page passed
  // the gate with it, and the gate binds Rocket.Chat's login to the provider user of that sign-in.
  let confirmed = hint();
  let busy = false;
  // The page a sign-in trip started from: the adapter's /auth/osai/login page keeps it in the tab that made the trip
  // (sessionStorage osai.return, at most 300 s). Taken once, removed before use, by the first confirmed check after
  // the login, and only in the document Rocket.Chat's OAuth login opened (/home?loginCode=…, still this document's
  // navigation entry after Rocket.Chat replaces the address), or the plain /home a tab that waited on another tab's
  // trip opened just now (sessionStorage osai.joined, at most 60 s, taken by this document whatever it is).
  // Anything else, or nothing, stays on /home.
  let landing = (() => {
    let joined = false;
    try {
      const at = Number(sessionStorage.getItem('osai.joined'));
      sessionStorage.removeItem('osai.joined');
      joined = at > 0 && Date.now() - at <= 60000 && Date.now() >= at;
    } catch {
      // no storage: no joined landing
    }
    try {
      const opened = new URL(performance.getEntriesByType('navigation')[0].name);
      return opened.origin === location.origin && opened.pathname === '/home'
        && (Boolean(opened.searchParams.get('loginCode')) || (joined && !opened.search && !opened.hash));
    } catch {
      return false;
    }
  })();
  const refusedPath = /^\/(?:auth|oauth|_oauth|api|sockjs|websocket|__meteor__|file-upload|avatar|public)(?:[/?#]|$)/i;
  const refusedParameter = /^(?:loginCode|loginClient|resumeToken|rc_token|rc_uid)$/i;
  const returnPath = (raw) => {
    try {
      const target = new URL(raw, location.href);
      const path = target.pathname + target.search + target.hash;
      const safe = raw.length <= 2048 && !/[\s\\\u0000-\u001f\u007f]/.test(raw) && target.origin === location.origin
        && !target.username && !target.password && path.startsWith('/') && !path.startsWith('//')
        && !refusedPath.test(target.pathname) && ![...target.searchParams.keys()].some((k) => refusedParameter.test(k));
      return safe ? path : undefined;
    } catch {
      return undefined;
    }
  };

  const status = async () => {
    const response = await fetch(`${chat}/sso/v2/session`, { credentials: 'include', cache: 'no-store' });
    if (!response.ok) throw new Error('status');
    return response.json();
  };
  const signIn = () => location.assign(`/auth/osai/login?return=${here()}`);
  const signOutLocal = () => new Promise((done) => (meteor() ? meteor().logout(() => done()) : done()));
  // Meteor's logout waits for the server: with the connection down (the gate closes it) it would wait for a
  // reconnect the gate refuses, so it is skipped or cut short, and a reload meets the gate's refusal (the shared
  // sign-in) instead. Signed out, `next` runs: by default Rocket.Chat's own guest screens show.
  const signOutNow = async (next = () => hold(false)) => {
    if (meteor()?.status?.().connected !== false) await Promise.race([signOutLocal(), delay(1500)]);
    if (userId()) location.reload();
    else next();
  };
  // While this tab's account is not confirmed for the current hint it stays out of sight: the app is hidden and the
  // bar shows the signed-out slot.
  let held = false;
  const hold = (on) => {
    held = on;
    document.documentElement.classList.toggle('osai-held', on);
    render();
  };
  // Every trigger hides first (no request, no waiting on a check in flight), then checks.
  const guard = () => {
    if (userId() && hint() !== confirmed) hold(true);
    check();
  };

  async function check() {
    if (busy) return;
    busy = true;
    const seen = hint();
    let again = 0;
    try {
      if (userId()) {
        if (seen === confirmed) {
          if (landing && meteor()?.userId?.()) {
            // Finish this tab's sign-in trip on the exact page it started from (once; cleared before it is read).
            landing = false;
            try {
              localStorage.setItem('osai.trip', `done:${Date.now()}`); // a tab waiting on this trip opens its own page
            } catch {
              // no storage: waiting tabs run their own trip when their wait ends
            }
            let back;
            try {
              const saved = sessionStorage.getItem('osai.return');
              sessionStorage.removeItem('osai.return');
              back = JSON.parse(saved);
            } catch {
              back = undefined; // storage unavailable or unreadable: /home, as Rocket.Chat chose
            }
            const fresh = typeof back?.to === 'string' && Date.now() - back.at <= 300000 && Date.now() >= back.at;
            const path = fresh ? returnPath(back.to) : undefined;
            if (path !== undefined && path !== location.pathname + location.search + location.hash) {
              // Rocket.Chat's own navigate(): its router follows this event, so no second application load.
              const state = { path };
              history.replaceState(state, '', path);
              dispatchEvent(new PopStateEvent('popstate', { state }));
            }
          }
          if (held) hold(false);
          return;
        }
        hold(true);
        if (!seen) {
          await signOutNow();
          return;
        }
        const shared = await status();
        const current = meteor()?.user?.()?.username;
        if (hint() !== seen) {
          again = 1; // the hint changed while asking: decide on the newest
        } else if (!shared.signed_in) {
          await signOutNow();
        } else if (!current) {
          again = 500; // this tab's account is not loaded yet
        } else if (shared.username !== current) {
          // Another account signed in elsewhere in this browser: follow it, the old one never shows again.
          sessionStorage.setItem('osai.tried', seen);
          await signOutNow(signIn);
        } else {
          confirmed = seen;
          hold(false);
        }
      } else if (seen && sessionStorage.getItem('osai.tried') !== seen) {
        // One silent attempt per shared sign-in value and tab; a refusal never loops.
        sessionStorage.setItem('osai.tried', seen);
        if ((await status()).signed_in) signIn();
      }
    } catch {
      // Provider unreachable: whatever was hidden stays hidden; retry shortly.
      if (held && userId()) again = 3000;
    } finally {
      busy = false;
      render();
      if (again) setTimeout(guard, again);
    }
  }

  // The shared bar: same links, order and auth slot as the other three sites. Behind the provider gate the edge
  // serves it in the page itself (signed-in slot, from the first paint); otherwise it is built here.
  const served = document.querySelector('nav.osai-bar');
  const bar = served ?? document.createElement('nav');
  bar.className = 'osai-bar';
  bar.setAttribute('aria-label', 'OSAI Defense sites');
  const anchor = ([href, label, kind]) => {
    const a = document.createElement('a');
    a.href = href;
    a.textContent = label;
    if (kind) a.dataset.osai = kind;
    if (label === 'Rocket.Chat') a.setAttribute('aria-current', 'page');
    return a;
  };
  if (!served) {
    const sites = document.createElement('div');
    sites.append(...[[`${www}/`, 'Website'], [`${forum}/`, 'Forum & Wiki'], [`${chat}/`, 'Mattermost'],
      ['/', 'Rocket.Chat']].map(anchor));
    bar.replaceChildren(sites, document.createElement('div'));
  }
  // Only the account slot changes, and only when the state does (the served slot is the signed-in one).
  let known = false; // a served page keeps its signed-in slot while Rocket.Chat boots, until a sign-out
  function render() {
    const id = userId();
    known ||= Boolean(id);
    const signedIn = !held && (Boolean(id) || (Boolean(served) && !known));
    const account = bar.lastElementChild;
    if (account.dataset.signedIn === String(signedIn)) return;
    account.dataset.signedIn = String(signedIn);
    account.replaceChildren(...(signedIn
      ? [[`${auth}/sso/account`, 'Account'], ['/auth/osai/signout', 'Sign out', 'signout']]
      : [['/auth/osai/signin', 'Sign in', 'signin']]).map(anchor));
  }
  if (served) bar.lastElementChild.dataset.signedIn = 'true';
  bar.addEventListener('click', (event) => {
    const link = event.target.closest('a[data-osai]');
    if (!link) return;
    // Computed at click time so the trip returns to the page the user is on now.
    link.href = `/auth/osai/${link.dataset.osai}?return=${here()}`;
    if (link.dataset.osai === 'signout') {
      event.preventDefault();
      // The adapter's sign-out ends this browser's gate whether or not Meteor's logout got through.
      const connected = meteor()?.status?.().connected !== false;
      (connected ? Promise.race([signOutLocal(), delay(1500)]) : Promise.resolve())
        .then(() => location.assign(link.href));
    }
  });
  new ResizeObserver(() => document.documentElement.style.setProperty('--osai-bar-h', `${bar.offsetHeight}px`))
    .observe(bar);
  render();
  if (!served) document.body.prepend(bar);

  // A lost connection that stays lost may mean the gate closed (provider sign-out, deactivation, restart): if so,
  // reload, which signs in again silently or shows the shared sign-in. Local status reads only, one probe per outage.
  let lost = 0;
  setInterval(() => {
    const connected = meteor()?.status?.().connected;
    lost = connected === false ? lost + 1 : 0;
    if (lost === 2) {
      fetch('/auth/osai/alive', { cache: 'no-store' })
        .then((response) => response.status === 401 && location.reload(), () => {});
    }
  }, 2000);

  // A sign-out or sign-in elsewhere while this tab is in front, or Rocket.Chat's own sign-out: local reads only.
  setInterval(() => (userId() && hint() !== confirmed && !held ? guard() : render()), 500);

  window.osaiRocketSession = { check: guard };
  addEventListener('focus', guard);
  addEventListener('pageshow', guard);
  document.addEventListener('visibilitychange', () => document.visibilityState === 'visible' && guard());
  guard();
})();
