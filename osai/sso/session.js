// Shared OSAI session and site bar on Rocket.Chat's own pages, loaded by the stock custom scripts.
// osai_s (Domain=osaid.io, set by the shared identity) is a random value per Mattermost sign-in and grants nothing:
// a new value only triggers one status check with Mattermost, whose answer decides, and a missing one (the
// provider's sign-out clears it) only signs this tab out. Sign-in itself is
// Rocket.Chat's stock OAuth login; provider sign-out and deactivation are enforced by the adapter's gate.
(() => {
  if (window.osaiRocketSession) return;
  const { chat, auth, www, forum } = document.currentScript.dataset;
  const meteor = () => window.Package?.meteor?.Meteor;
  const userId = () => meteor()?.userId?.() ?? localStorage.getItem('Meteor.userId');
  const cookie = (name) => document.cookie.split('; ').find((c) => c.startsWith(`${name}=`))?.slice(name.length + 1);
  const here = () => encodeURIComponent(location.href);
  let busy = false;

  const status = async () => {
    const response = await fetch(`${chat}/sso/v2/session`, { credentials: 'include', cache: 'no-store' });
    if (!response.ok) throw new Error('status');
    return response.json();
  };
  const signIn = () => location.assign(`/auth/osai/login?return=${here()}`);
  const signOutLocal = () => new Promise((done) => (meteor() ? meteor().logout(() => done()) : done()));
  // Meteor's logout waits for the server; once the gate has closed the connection it never answers, and a reload
  // then meets the gate's refusal (the shared sign-in) instead. Signed out, Rocket.Chat's own guest screens show.
  const signOutNow = () => Promise.race([signOutLocal(), new Promise((done) => setTimeout(done, 1500))])
    .then(() => (userId() ? location.reload() : hold(false)));
  // While the shared session is in doubt the previous account stays out of sight: the app is hidden and the bar
  // shows the signed-out slot, from the moment the page is back in front, before any request.
  let held = false;
  const hold = (on) => {
    held = on;
    document.documentElement.classList.toggle('osai-held', on);
    render();
  };

  async function check() {
    if (busy) return;
    busy = true;
    const hint = cookie('osai_s') ?? '';
    try {
      if (userId()) {
        const back = cookie('osai_return');
        if (back !== undefined) {
          // Finish a sign-in trip on the exact page it started from (same origin only).
          document.cookie = 'osai_return=; Max-Age=0; Path=/; Secure; SameSite=Lax';
          localStorage.setItem('osai.s', hint);
          const target = new URL(decodeURIComponent(back), location.href);
          if (target.origin === location.origin && target.href !== location.href) {
            // Rocket.Chat's own navigate(): its router follows this event, so no second application load.
            const state = { path: target.pathname + target.search + target.hash };
            history.replaceState(state, '', state.path);
            dispatchEvent(new PopStateEvent('popstate', { state }));
          }
          return;
        }
        if (hint === localStorage.getItem('osai.s')) return;
        hold(true);
        if (!hint) {
          // The provider clears the hint when it signs this browser out.
          await signOutNow();
          return;
        }
        const shared = await status();
        const current = meteor()?.user?.()?.username;
        if (!shared.signed_in) {
          await signOutNow();
        } else if (shared.username && current && shared.username !== current) {
          // Another account signed in elsewhere: follow it.
          await signOutNow();
          sessionStorage.setItem('osai.tried', hint);
          signIn();
          return;
        } else {
          localStorage.setItem('osai.s', hint);
        }
        hold(false);
      } else if (hint && sessionStorage.getItem('osai.tried') !== hint) {
        // One silent attempt per shared sign-in value and tab; a refusal never loops.
        sessionStorage.setItem('osai.tried', hint);
        if ((await status()).signed_in) signIn();
      }
    } catch {
      // Provider unreachable: keep the current state; the next shared value or focus retries.
      if (held && userId()) hold(false);
    } finally {
      busy = false;
      render();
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
      signOutLocal().then(() => location.assign(link.href));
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

  // A sign-out elsewhere while this tab is in front, or Rocket.Chat's own sign-out: local cookie and state reads.
  let seen = cookie('osai_s') ?? '';
  setInterval(() => {
    const hint = cookie('osai_s') ?? '';
    if (hint !== seen && !busy) {
      seen = hint;
      check();
    } else {
      render();
    }
  }, 500);

  window.osaiRocketSession = { check };
  addEventListener('focus', check);
  addEventListener('pageshow', (event) => event.persisted && check());
  document.addEventListener('visibilitychange', () => document.visibilityState === 'visible' && check());
  check();
})();
