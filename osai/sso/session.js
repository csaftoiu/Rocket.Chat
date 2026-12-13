// Shared OSAI session and site bar on Rocket.Chat's own pages, loaded by the stock custom scripts.
// osai_s (Domain=osaid.io, set by the shared identity) is a random value per Mattermost sign-in and grants nothing:
// a new or missing value only triggers one status check with Mattermost, whose answer decides. Sign-in itself is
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
        const shared = await status();
        const current = meteor()?.user?.()?.username;
        if (!shared.signed_in) {
          await signOutLocal();
        } else if (shared.username && current && shared.username !== current) {
          // Another account signed in elsewhere: follow it.
          await signOutLocal();
          sessionStorage.setItem('osai.tried', hint);
          signIn();
        } else {
          localStorage.setItem('osai.s', hint);
        }
      } else if (hint && sessionStorage.getItem('osai.tried') !== hint) {
        // One silent attempt per shared sign-in value and tab; a refusal never loops.
        sessionStorage.setItem('osai.tried', hint);
        if ((await status()).signed_in) signIn();
      }
    } catch {
      // Provider unreachable: keep the current state; the next shared value or focus retries.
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
  function render() {
    if (served) return;
    const anchor = ([href, label, kind]) => {
      const a = document.createElement('a');
      a.href = href;
      a.textContent = label;
      if (kind) a.dataset.osai = kind;
      if (label === 'Rocket.Chat') a.setAttribute('aria-current', 'page');
      return a;
    };
    const sites = document.createElement('div');
    sites.append(...[[`${www}/`, 'Website'], [`${forum}/`, 'Forum & Wiki'], [`${chat}/`, 'Mattermost'],
      ['/', 'Rocket.Chat']].map(anchor));
    const account = document.createElement('div');
    account.append(...(userId()
      ? [[`${auth}/sso/account`, 'Account'], ['/auth/osai/signout', 'Sign out', 'signout']]
      : [['/auth/osai/signin', 'Sign in', 'signin']]).map(anchor));
    bar.replaceChildren(sites, account);
  }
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

  window.osaiRocketSession = { check };
  addEventListener('focus', check);
  document.addEventListener('visibilitychange', () => document.visibilityState === 'visible' && check());
  check();
})();
