# Rocket.Chat on Cloudflare Containers

This candidate runs the pinned Rocket.Chat 8.9.2 image with the OSAI OAuth
adapter, public reader, nginx and a WebSocket connection proxy. With sign-in on,
the server module is rebuilt from source with a small patch (below). A single
named Durable Object routes the workspace so the adapter can keep short-lived
OAuth flows and provider gates in memory. Rocket.Chat history, user accounts and
settings live in external MongoDB; the adapter writes to no database. Uploads
live in a private S3-compatible bucket. A container restart ends every gate, so
signed-in browsers sign in again silently; it can also interrupt an in-progress
OAuth flow.

## Provider gate and identity patch

nginx asks the adapter (`auth_request`) before every Rocket.Chat request except
the OAuth start and callback, `/api/info`, `/public` and the theme files. A gate
opens only at the end of the provider's own prompt=none login, from the grant
Mattermost recorded for it, and lives in memory behind an HttpOnly
`__Host-osai_gate` cookie for at most 24 hours. The adapter follows the
provider's profile feed every 15 seconds: an ended provider login or a
deactivated account closes its gate and, through `wsproxy/` (http-proxy), only
that login's WebSocket connections. The gate answers with the provider user it
vouches for; nginx forwards it as `X-OSAI-Provider-User` and drops any client
value.

Stock Rocket.Chat cannot tie its own login token to that user. `rocket-patch/`
holds a small source patch against tag 8.9.2 (`provider-identity.patch`). With
`OSAI_PROVIDER_IDENTITY=required`, the server accepts a login, a resumed login, a
REST token, a file or avatar token, a data export token or an OAuth-provider
token only when the account's `services.osai.id` equals that header. Any other
token answers as if it were invalid. Logins over the WebSocket carry the header
only with Meteor's stock `DDP_TRANSPORT=uws`; the default SockJS transport drops
it. The launcher sets both variables with sign-in on and leaves the check off in
private bootstrap. In the client, the same patch makes the room reload that
follows a sign-in (`useReloadAfterLogin`) keep the room's exact current address,
query and fragment included, in place, so the page a sign-in returns to stays
exact and gains no extra history entry. `rocket-patch/build.sh` builds the whole patched Meteor bundle
(server and client) from the pinned source in an official Node image, and
`rocket-patch/image.sh` turns it into the runtime image with Rocket.Chat's own
Debian recipe on Debian 13 (uws needs its glibc).

An anonymous visitor's bare `/` (no query, no sign-in hint, gate, pending trip
or Rocket.Chat session cookie) is redirected to `/public/` by the Worker itself,
so following another site's "Rocket.Chat" link never waits for Rocket.Chat's
cold start; `/public/` waits only for the reader.

The Wrangler configuration has no public route or preview hostname. The adapter
uses the exact callback `https://chat.osaid.io/_oauth/osai` and the existing
`mm.osaid.io` provider. Existing Zapto installation and SQLite settings continue
using their own entry point.

## Runtime bindings

For inert staging, leave all bindings unset and leave the Worker without a
route. The container cannot start until every required binding is supplied.
Next steps involving private or public traffic require separate approval.

Give each Mongo client its own account. Provide a replica-set TLS connection
to MongoDB 8 and validate DNS discovery, hostname verification, access to each
advertised member and change-stream delivery from the actual Container.

| Binding | Use |
| --- | --- |
| `MONGO_URL` | Rocket workspace database, Rocket's application roles |
| `OSAI_READER_MONGO_URL` | Read access to public-reader collections only |
| `OSAI_SSO_CLIENT_ID`, `OSAI_SSO_CLIENT_SECRET` | Mattermost client registered for Rocket's callback; it also reads the grant API and profile feed |
| `OSAI_UPLOAD_BUCKET`, `OSAI_UPLOAD_ENDPOINT`, `OSAI_UPLOAD_REGION` | Private S3-compatible bucket. Set region to `auto` for R2 |
| `OSAI_UPLOAD_ACCESS_KEY`, `OSAI_UPLOAD_SECRET_KEY` | Rocket object read/write credentials |
| `OSAI_READER_UPLOAD_ACCESS_KEY`, `OSAI_READER_UPLOAD_SECRET_KEY` | Separate read-only object credentials |

The Rocket-to-adapter OAuth pair is generated afresh inside the container at
each start and is not a binding.

The hosted Mongo endpoint requires mutual TLS. Supply all three Worker secrets
`OSAI_MONGO_TLS_CA_PEM`, `OSAI_ROCKET_MONGO_TLS_CLIENT_PEM` and
`OSAI_READER_MONGO_TLS_CLIENT_PEM`.
Use a separate combined client certificate and private key per DB user.
Keep SCRAM, `authSource`, and `replicaSet` in the two protected Mongo URLs.
The launcher adds the CA and client certificate paths in its private ephemeral
directory and requires hostname verification. Omit TLS file paths, insecure
TLS flags and any setting that disables TLS from the Mongo URLs. Each advertised
replica member must be reachable and match its server certificate. Missing or invalid TLS bindings stop the hosted
container from starting.

### Private Mongo transport

The hosted image runs official cloudflared 2026.12.0, pinned by SHA-256.
Supply the exact dedicated Access hostname as `OSAI_MONGO_ACCESS_HOSTNAME`
and its service-token pair as `OSAI_MONGO_ACCESS_CLIENT_ID` and
`OSAI_MONGO_ACCESS_CLIENT_SECRET`. Apply a Service Auth policy for that
specific token. Verify strict service-token authentication is already enabled.
Do not enable a browser login policy on this Access application.

The token enters only the cloudflared child environment. The process has an
empty search path, an ephemeral home, and no console output. It listens on
`127.0.0.1:27018` inside the container. The outbound connector reaches the
dedicated Mongo origin on its own loopback. Keep the public Worker ingress
limited to its existing HTTP port. Configure both Mongo URLs with
`mongodb://` and the single seed `localhost:27018`, and configure the replica
to advertise that same address. Its certificate must verify for `localhost`.
The Mongo drivers still perform mutual TLS inside the Access stream.

Startup requires a scoped Mongo read and checks the advertised replica
address before starting the application. Each client owns its Mongo
connections and reconnects after a stream drops. If cloudflared exits, the
launcher stops its whole process group and the application processes.
The next Worker request starts a fresh container. Credential rotation
requires stopping the old container so the new process reads the new bindings.

Before activation, test service-token success and denial against the approved
isolated origin, verify that strict Mongo TLS rejects missing or invalid client
certificates, and measure driver recovery and change-stream delivery after an
idle interval, connector restart and client restart. A listening local socket
proves only that the client bound the port. Cloudflare's published TCP
transport runs over WebSockets and may drop persistent connections.
See [Cloudflare TCP protocol guidance](https://developers.cloudflare.com/cloudflare-one/networks/connectors/cloudflare-tunnel/routing-to-tunnel/protocols/)
and [service-token authentication](https://developers.cloudflare.com/cloudflare-one/access-controls/service-credentials/service-tokens/).

Stock Rocket proxies protected uploads. The signed-out reader opens an object
only after it verifies that the attachment belongs to the requested visible
message in a public room, and repeats the check before sending bytes. Keep
the bucket private. Keep runtime credentials outside Git and build arguments.
Worker and Nginx request logging should remain disabled for OAuth callback URLs.

## Stock usage reports and posting

The approved `chat.osaid.io` configuration continues Rocket.Chat 8.9.2's
standard usage reports, as the incumbent does. Keep
`RC_DISABLE_STATISTICS_REPORTING` unset in the stock Rocket process. Only
`RC_DISABLE_STATISTICS_REPORTING=true` (case-insensitive) disables that
reporter. The legacy `OVERWRITE_SETTING_Statistics_reporting=false` and
`OVERWRITE_SETTING_Register_Server=false` settings do not control it. The
launcher leaves the flag unset after private bootstrap. During private bootstrap
it suppresses reporting.

The workspace sends its public URL, installation identifier and stock usage
statistics, including aggregate user, room and message counts, to Rocket.Chat
at `https://collector.rocket.chat/`. Stock checks at startup and daily and
can reuse a recent receipt. An offline license also suppresses transmission.
The trade-off is that Rocket.Chat receives these
statistics and, without a valid license, ordinary posting depends on a valid
collector receipt. An absent, invalid or expired receipt causes
`restricted-workspace`. The stock gate expires receipts after ten UTC days.
Cloud registration is separate.

Before opening the new workspace to users, verify that the launched stock
instance is unrestricted and that an authorized synthetic account can post
an ordinary message. Verify this only in an explicitly authorized release
smoke. Keep isolated development fixtures offline, or set
`RC_DISABLE_STATISTICS_REPORTING=true` directly on their stock Rocket
process. An isolated fixture can verify reads and attachments while posting
is restricted.

[Stock reporting schedule](https://github.com/RocketChat/Rocket.Chat/blob/8.9.2/apps/meteor/server/cron/usageReport.ts)
and [collector payload](https://github.com/RocketChat/Rocket.Chat/blob/8.9.2/apps/meteor/server/lib/statistics/functions/sendUsageReport.ts).
[Stock posting gate](https://github.com/RocketChat/Rocket.Chat/blob/8.9.2/ee/packages/license/src/AirGappedRestriction.ts).

## Validation

From the repository root, an offline Worker-only check is
`wrangler deploy --config osai/cloudflare/wrangler.jsonc --containers-rollout=none --dry-run`.
The image builds with `osai/` as its Docker context. An isolated image test
should use a synthetic Mongo replica set and a private S3 endpoint. Check a
WebSocket DDP connect, stock file upload and authenticated retrieval, signed-out
public attachment access, and persistence after replacing the app container.

Before considering release, verify Mongo connectivity and private R2 with hosted
fixtures, and test WebSocket subscriptions with reconnects.

The isolated Community fixture can exercise uploads and retrieval, but stock
Rocket rejects posting as `restricted-workspace` when its air-gap guard applies.
A seeded synthetic message can test public attachment reads separately. Prove
ordinary message posting on an authorized fixture before announcing readiness.

## Launch a fresh workspace (v3: gated sign-in)

The v3 rollout uses no profile-sync account, no adapter database and no
permission or role changes; the provider (Mattermost) account it uses is the
OAuth client registered for the callback, with no extra privileges.

1. Provision an empty Rocket database with its scoped user, the reader's
   read-only user, a fresh private attachment bucket, and a Mattermost client
   for the exact canonical Rocket callback.
2. Private bootstrap, Worker without public routes or a preview hostname: set
   Worker secrets `OSAI_ROCKET_BOOTSTRAP_TOKEN` (at least 32 randomly generated
   characters), `ADMIN_USERNAME` (`rcadmin`), `ADMIN_NAME` and `ADMIN_PASS`.
   Stock Rocket.Chat creates `rcadmin` on the empty workspace. The Worker then
   admits only the token-authenticated operator REST calls; the gate is open,
   the identity check is off, OAuth is inaccessible and stock reporting is
   suppressed. The adapter refuses OAuth sign-in as `rcadmin` and `rocket.cat`.
   Use the loopback operator caller only for administration:

   ```sh
   wrangler dev --config osai/cloudflare/bootstrap/wrangler.jsonc --ip 127.0.0.1 --port 0 --inspector-port 0 --show-interactive-dev-session=false
   ```

3. Stop the caller, wait for the private instance to stop, verify shutdown, then
   remove the bootstrap token and the three admin secrets. The scheduling policy
   can retain a running container across Worker updates.
4. Build the sign-in image: `rocket-patch/build.sh <Rocket.Chat checkout at
   8.9.2> <out>` (source to bundle), `rocket-patch/image.sh <checkout>
   <out>/bundle.tar.gz <tag>` (Rocket.Chat's Debian recipe on Debian 13, whose
   glibc the uws transport needs), then the OSAI layer
   from `Dockerfile.identity` with `--build-arg ROCKET_IMAGE=<tag>`. The patch
   also sends the server's own `osai` token exchange and identity read
   straight to the adapter at `http://127.0.0.1:3200` (the launcher sets
   `OSAI_ROCKET_LOOPBACK_OAUTH=true`), so they never leave the container; the
   browser's authorize URL and callback stay on the public origin. The
   launcher refuses sign-in mode on a server without the identity patch, and
   (startup stage 32) on a database without the active `rcadmin` admin from
   step 2: stock Rocket.Chat would make the first account signing in an admin.
5. Start a fresh sign-in container through a separate private acceptance
   binding before attaching the public route. The first login creates an
   ordinary Rocket account bound to the Mattermost id. Before admitting users,
   verify: first and repeated sign-in, a deactivated identity refused, account
   switching and stale tabs refused, the ordinary posting gate above, an
   authenticated private file roundtrip, WebSocket reconnect, and that the
   ordinary login has no administrative role.

Keep the incumbent workspace and data in place. Start the new workspace
without copying accounts, mappings, rooms, posts, or attachments. Before
users write to the new workspace, rollback is a routing change back to the
incumbent. After they write, the two workspaces have independent state.

## Guest-only launch

The hosted configuration sets `OSAI_ROCKET_GUEST_ONLY=true` and keeps the stock
Alpine image (`Dockerfile`). The Worker redirects `/` to `/public/` and allows
only GET and HEAD for the public reader, its stylesheet, public channel and
thread views, and verified public attachments. It rejects WebSockets, native
login, registration, and admin or write APIs, including when a bootstrap token
is configured. The launcher omits the OAuth adapter and the connection proxy.
Leave the OAuth bindings unset. Stock Rocket and the reader still require their
own Mongo TLS/SCRAM identities and R2 credentials.

Before enabling sign-in, follow the v3 steps above: install the identity
bindings, build the sign-in image, stop the old container, set
`OSAI_ROCKET_GUEST_ONLY=false` and start the replacement privately for
acceptance before opening its broader routes.

## Warm workspace and maintenance hold

One workspace stays warm. A running container stops 15 minutes after its
Durable Object goes inactive. When the object starts the container, it records
the Worker's mode (`guest`, `members` or `bootstrap`) and `imageRelease` in
its storage, and sets a native alarm for 10 minutes later. Each alarm renews the
inactivity timeout and sets the next alarm, but only while the container runs,
no hold is set, and the recorded mode and release are the Worker's own. The
alarm never starts a container; a stopped workspace starts on the next request.
The private bootstrap is never renewed: it ends by the hold or 15 minutes after
its last request. Change `imageRelease` in `worker.js` whenever the image
changes.

A running container whose recorded mode or release differs from the Worker's
(including one started before they were recorded) is neither served nor
renewed: requests get a 503 and the Worker logs `Rocket.Chat mismatch: hold
required`. A private bootstrap or an older image therefore never carries over
into another mode.

Hold (private setup, release and rollback): deploy the Worker with
`--var OSAI_ROCKET_MAINTENANCE:1`. The Worker then answers every request itself,
whatever its method, path or mode (WebSocket upgrades and the bare root
included), with a 503 carrying `Cache-Control: no-store`, `Retry-After: 30` and
`X-OSAI-Container: running|stopped|stop-failed|unavailable`; no client request
is ever forwarded to the Durable Object. It learns the container state only by
calling the object's no-argument RPC `maintenanceStatus()`, waiting at most 10
seconds. The object answers only if its own copy of the variable is `1`
(otherwise `unavailable`); it then starts nothing, deletes its renewal alarm,
waits until requests it admitted earlier have their response headers, and sends
one graceful SIGTERM, shared by concurrent calls and never repeated; the
launcher stops its children (SIGKILL only after 8 seconds). A failure to signal
is logged, reported as `stop-failed` and retried on the next call; nothing is
destroyed or killed by the Worker. An object still running older code (during
Cloudflare's gradual code update, which can take minutes), one without the RPC,
an error or a timeout all report `unavailable`, which proves nothing; the
Worker never falls back to the object's `fetch` and never starts a container.
The RPC is not reachable from the internet. Trigger the hold with any request,
e.g. `GET https://chat.osaid.io/public/`, and repeat until the header says
`stopped`, then confirm that the Rocket Mongo user holds zero sessions, twice.
Release the hold by deploying the intended Worker without the variable; the next
request starts the container and records its mode and release.

The first deploy of this Worker over a container that is already running is the
hold itself: deploy it with the maintenance variable, wait for `stopped`, then
deploy without it. Roll back the same way: hold until `stopped`, then deploy the
earlier Worker. A Worker without this hold ignores the record and would adopt
whatever container is running.

## Private acceptance

In members mode (`OSAI_ROCKET_GUEST_ONLY` not `true`, no bootstrap token) the
Worker requires `OSAI_ROCKET_MEMBER_ACCESS`. Without it, or with any value it
cannot parse, every request gets the maintenance 503 (`Cache-Control:
no-store`) and the Worker logs `Rocket.Chat member access misconfigured`, so
a members deploy that omits the setting admits nobody.

- `open`: the release; everyone reaches the workspace as usual.
- `acceptance <digest>@<expiry>[,<digest>@<expiry>…]`: operator-only acceptance
  on the canonical origin. `<digest>` is the lowercase hex SHA-256 of a random
  token, `<expiry>` is in Unix seconds and at most 24 hours ahead; digests
  must be distinct. Every request (pages, APIs, the reader and WebSockets) needs
  exactly one `__Host-osai_accept` cookie whose token matches an unexpired
  digest; anything else gets the maintenance 503 before reaching the workspace.
  The hold (`OSAI_ROCKET_MAINTENANCE=1`) still answers as described above.

The Worker removes `__Host-osai_accept` from every request it forwards. Generate
the token into a mode-0600 file and print only the digest and expiry:

```sh
umask 077 && python3 -c 'import hashlib,secrets,sys,time
t=secrets.token_urlsafe(32); open(sys.argv[1],"x").write(t)
print(hashlib.sha256(t.encode()).hexdigest()+"@"+str(int(time.time())+4*3600))' <token-file>
```

The browser automation reads the file and adds the cookie itself (host-only on
`chat.osaid.io`, `Path=/`, `Secure`, `HttpOnly`, `SameSite=Lax`, the same
expiry). The token never goes in a URL, command line, header log, trace or
screenshot. End acceptance by deploying with `open` (release) or the hold, then
delete the token file.

## Legacy profile-sync bootstrap (not part of v3)

Before the gate, the launch created a profile-sync account (`OSAI_ROCKET_SYNC_USER`
`osai-sync`) and ran `osai/deploy/provision.py --profile-sync-only` through the
operator caller to grant it profile edit permissions in the built-in `bot` role.
That provisioner stops when stock Rocket.Cat holds the `bot` role, which it
does on every empty 8.9.2 workspace, so the step never completed; the gated v3
rollout replaces it and grants nothing. The script and the Podman installer
(`osai/deploy`) remain for the legacy hosts only.
