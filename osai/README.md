# OSAI Defense Rocket.Chat

Everything OSAI-specific lives in this `osai/` directory. No Rocket.Chat source file is changed: the deployment runs the
stock Rocket.Chat **8.9.2 LTS Community** image (pinned by digest in `deploy/VERSIONS`) and adds:

| Piece | Path | What it does |
|---|---|---|
| Installer | `deploy/install.sh` | Rootless Podman pod (MongoDB, Rocket.Chat, adapter, reader) under a system user, via systemd quadlets |
| Settings | `deploy/env/*.env` | Stock `OVERWRITE_SETTING_*` values (re-applied on every start) and the site origins |
| Provisioning | `deploy/provision.py` | Theme CSS, sidebar and home links, logo, login scripts, profile-sync service user |
| Sign-in adapter | `sso/` | Bridges Rocket.Chat's stock Custom OAuth client to Mattermost; profile sync |
| Public reader (optional) | `public-reader/` | Read-only pages for signed-out visitors: public channels, threads, files |
| Theme | `theme/` | OSAI look in the stock Custom CSS setting; OFL fonts |
| Edge template | `deploy/nginx/rocket.conf` | nginx server block for the edge operator |

Sign-in is shared with the other OSAI sites: **Mattermost is the only identity provider** and the only place to sign
up or change names. The provider in use is **https://osai-defense-chat.zapto.org**. Its protocol is
[osai/SSO-CONTRACT.md](https://github.com/csaftoiu/mattermost/blob/6a5e3493ce4a0ad473de25bae3ff9b101b7ab117/osai/SSO-CONTRACT.md)
and its operator guide
[osai/README.md](https://github.com/csaftoiu/mattermost/blob/osai/upstream-integration/osai/README.md) in the OSAI
Mattermost repository.
The forum documents its side in
[OSAI-CHAT-SIGN-IN.md](https://github.com/csaftoiu/ForumMagnum/blob/osai/upstream-integration/OSAI-CHAT-SIGN-IN.md);
the website in its own repository.

## Roles

- **Chat operator**: administers the Mattermost provider (System Console, the `org.osaidefense.sso` and public-reader
  plugins). Registers the Rocket.Chat client and switches Rocket.Chat on in the sign-in trip.
- **Rocket.Chat owner**: runs this deployment on a host with Podman, systemd and sudo.
- **Edge operator**: runs nginx with the TLS certificate for the Rocket.Chat host. Often the same person as the owner.

## One origin per role

Each role (forum, website, Rocket.Chat) has exactly one origin on a provider. Pointing `RocketOrigin` at a new origin
moves the sign-in and sign-out trip for every user of that provider. Connecting a new Rocket.Chat to an existing
provider is therefore either a **coordinated replacement** agreed with that provider's operator, or an **isolated
copy**: your own Mattermost provider with its own origins. Never silently redirect the existing demo
(https://osai-defense-rocket.zapto.org on https://osai-defense-chat.zapto.org).

## Chat operator steps

1. Create a **trusted** OAuth 2.0 application (system admin only, unique name), in System Console > Integrations >
   OAuth 2.0 Applications or through the REST API. Callback URL exactly `<rocket-origin>/_oauth/osai` (Rocket.Chat
   service name `osai`), for example `https://osai-defense-rocket.zapto.org/_oauth/osai`.
2. Add its client id to "OAuth app ids allowed to read profiles" (`ProfileClientIDs`) in the "OSAI Defense sign-in"
   plugin settings (enables the profile feed for this client).
3. Hand the Rocket.Chat owner, **out-of-band only** (a private channel between the two of you, or a 0600 file on a
   shared host; never a PR, issue, chat message, URL or command line), a file containing:
   ```
   OSAI_SSO_CLIENT_ID=<client id>
   OSAI_SSO_CLIENT_SECRET=<client secret>
   OSAI_CHAT_URL=https://osai-defense-chat.zapto.org
   OSAI_CHAT_BACKEND_URL=https://osai-defense-chat.zapto.org
   ```
   Only the id and secret are secret. `OSAI_CHAT_BACKEND_URL` is where the adapter calls Mattermost server-side
   (`/oauth/access_token`, `/api/v4/users/me`, `/api/v4/users/logout`, `/plugins/org.osaidefense.sso/api/v1/profiles`):
   the public origin, or a loopback URL only when Mattermost runs on the same host.
4. **Last**, after the owner has proven the deployment (below) and the forum and website accept the Rocket.Chat
   origin: set "Rocket.Chat origin" (`RocketOrigin`) to the exact origin (`https://host[:port]`, no path) in both the
   "OSAI Defense sign-in" and the "OSAI Defense Public Chat" plugin settings. Allowed return
   origins are then chat's SiteURL plus `ForumOrigin`, `WWWOrigin` and `RocketOrigin`, matched exactly including the port.

## Rocket.Chat owner steps

Requirements: Linux with systemd, Podman 4.4+ (quadlets) with pasta networking, `sudo`, `openssl`, `curl`, Python 3;
about 7 GB RAM headroom (container limits: app 4 GB, MongoDB 2 GB, reader 0.5 GB, adapter 0.25 GB); an nginx edge
with a certificate for the Rocket.Chat host **on the same host**. Rocket.Chat calls its own public origin
server-side for the OAuth token and identity steps; the pod resolves that name to the host's edge.

1. Clone this repository to a permanent path the nginx workers can read, e.g. `/srv/osai-rocket`.
2. Write the site origins file (no secrets), starting from `deploy/env/prod.env`:
   ```
   ROOT_URL=https://rocket.example.org
   OSAI_ROCKET_URL=https://rocket.example.org
   OSAI_CHAT_URL=https://osai-defense-chat.zapto.org
   OSAI_FORUM_URL=<forum origin>
   OSAI_WWW_URL=<website origin>
   ```
3. Store the chat operator's file as a 0600 file readable by the installing user.
4. Install (generates MongoDB, admin, client-pair and sync passwords once into `/var/lib/osairocket/secrets`, 0600;
   none is printed):
   ```
   OSAI_SSO_ENV=/path/to/rocket.env OSAI_SITE_ENV=/path/to/site.env osai/deploy/install.sh prod
   ```
   Add `OSAI_CHAT_LOOPBACK_PORT=<port>` only when Mattermost runs on this host and `OSAI_CHAT_BACKEND_URL` is its
   loopback URL. Services listen on `127.0.0.1`: app 8874, adapter 8875, reader 8876 (bench mode: 18874/5/6, with
   `OSAI_BENCH_CA=<edge certificate>` for a self-signed bench edge). Re-running is safe; it restarts the pod
   (about 1.5 minutes of downtime).
5. Edge: install a rendered copy of `deploy/nginx/rocket.conf` with your host name, certificate paths and the absolute
   `osai/theme/assets/` path of your checkout, then `nginx -t` and reload. Logs stay off for this host: OAuth codes
   travel in query strings.
6. Administration: the only admin is the bootstrap user `rcadmin`; its password is `ADMIN_PASS` in
   `/var/lib/osairocket/secrets/prod-app.env`. Sign-in through Mattermost never grants roles.

### Prove it before activation

With `RocketOrigin` still empty:

- `https://<rocket-origin>/` and `/public/` load signed out; `/api/info` answers.
- `/auth/osai/login?return=https://<rocket-origin>/home` answers 302 to `<rocket-origin>/auth/osai/authorize`.
- `/auth/osai/logout?return=https://<rocket-origin>/home` answers 200 with the page that clears the Rocket.Chat session.
- `/auth/osai/signout?return=https://<rocket-origin>/home` answers 302 to `<chat-origin>/sso/signout`.
- The same three endpoints answer 401 for a return URL on any origin other than the four sites (strict return check).
- "Sign in with OSAI Defense" reaches Mattermost and returns signed in to Rocket.Chat.

## Activation order

1. Rocket.Chat deployed and proven (above).
2. Forum and website set `OSAI_ROCKET_URL=<rocket-origin>` (Rocket.Chat becomes a valid return target and nav link).
3. The chat operator sets "Rocket.Chat origin" in "OSAI Defense sign-in" and "OSAI Defense Public Chat".
4. Test: sign in from each of the four sites returns to the exact page and is recognised on all four; sign out from
   any site signs out all four; a Mattermost nickname change reaches Rocket.Chat within about a minute.

**Rollback** is the reverse: the chat operator clears "Rocket.Chat origin" in both plugins first, then the forum and
website drop `OSAI_ROCKET_URL`, then the operator deletes the OAuth app and the owner stops the pod
(`systemctl --user stop osairocket-prod-pod` as `osairocket`).

## How sign-in works

Rocket.Chat's stock Custom OAuth service `osai` (`deploy/env/sso.env`) talks to the adapter on its own origin
(`/auth/osai/authorize|token|identity`). The adapter runs the Mattermost authorization-code flow with PKCE, revokes the
Mattermost access token right after reading `/api/v4/users/me`, and hands Rocket.Chat only the immutable Mattermost user
id (the account key; email is never used to link), the username and the display name (`trim(nickname)`, else the
username). `rcadmin`, `rocket.cat` and `osai-sync` can never be signed into or renamed this way.
`/auth/osai/login`, `/auth/osai/logout` and `/auth/osai/signout` are the sign-in and sign-out trip endpoints of the
contract; the stock login scripts in `sso/custom-script-*.js` send the native Rocket.Chat buttons through them and keep
the exact page.

## Profile sync

Every 60 seconds the adapter reads the provider's profile feed with the client credentials and applies username,
display-name and active-status changes to Rocket.Chat users it has linked to a Mattermost id. It acts as the local
service user `osai-sync` in the built-in `bot` role, to which provisioning adds exactly two permissions:
`edit-other-user-info` and `edit-other-user-active-status`. Rocket.Chat asks for a second-factor confirmation on
`users.update`, even for this non-admin account; the adapter answers with Rocket.Chat's stock password confirmation.
Rocket.Chat refuses to deactivate a user who is the sole owner of a room or team; the adapter then keeps retrying
without the destructive confirmation, so that user stays active in Rocket.Chat until ownership changes.

## Public reader (optional)

Rocket.Chat 8.9 lets signed-out visitors read channel history, but threads and protected files need an account. The
reader (`public-reader/`, see its README) serves public channels, threads and files read-only under `/public/`, with
a read-only MongoDB user. The installer always runs it; to leave it out, drop the two `/public` locations from the edge
and stop `osairocket-prod-reader`. The home page's "Read public channels" link then answers 404.

## Limitations

- Community edition: up to 100 concurrent users; the login page's Rocket.Chat logo, title and "Powered by" cannot be
  hidden, and custom roles and login templates are unavailable (Premium only). Push notifications are off: they need
  Rocket.Chat's cloud gateway and workspace registration, which this deployment never does.
- One Rocket.Chat origin per provider (above).
- Rocket.Chat sees every visitor as the edge's loopback address (`HTTP_FORWARDED_COUNT` is unset), so its per-IP
  limits are shared by all visitors. Its stock REST rate limit (10 calls per minute per endpoint by default) also
  applies to scripted clients.
- Names and accounts are managed only in Mattermost; name changes reach Rocket.Chat on the next sync (up to about a
  minute) or the next sign-in. Deactivation of a sole room or team owner does not reach Rocket.Chat (above).
- The installer targets a single host with rootless Podman; MongoDB is a single-node replica set without backups.
  Back up the `osairocket-prod-mongo` and `osairocket-prod-uploads` volumes yourself.

## Canonical chat.osaid.io cutover

For the coordinated cutover, use `OSAI_SITE_ENV="$PWD/osai/deploy/env/osaid.env"` from the checkout root
with the existing `prod` deployment target. This retains the deployed Rocket.Chat
MongoDB, uploads volume, OAuth service name, and Mattermost user IDs. The new
trusted Mattermost OAuth client must use exactly
`https://chat.osaid.io/_oauth/osai`. Its provider URL and back-channel URL
are `https://mm.osaid.io`. The user-facing entry and signout links use
`https://auth.osaid.io`. The adapter's local login/logout URLs still accept the
controlled Mattermost continuation. The existing `prod.env` remains available
for the Zapto release and rollback.

Bring up the new TLS edge and OAuth client before changing Rocket.Chat's
canonical URL. Coordinate removing only the optional Rocket step from the
legacy Mattermost SSO trip at the switch. New-site SSO includes Rocket.Chat.
Drain active legacy callback flows before switching. The two callback origins
do not share browser state or authorization codes.

At the legacy edge, redirect browser deep links to the same path and query on
the canonical origin. Route API and WebSocket traffic explicitly to the
existing Rocket.Chat backend without redirecting it. Use a fixed restart
response for obsolete legacy OAuth callbacks and discard their query parameters.
Existing browser tabs reconnect after the service restart. Each browser needs
a fresh login on chat.osaid.io because Rocket.Chat's browser session belongs to
its origin. Saved chat data and existing API token records remain on the same
database. Verify any legacy API clients against the retained legacy proxy
before cutover.
