# Rocket.Chat on Cloudflare Containers

This candidate runs the pinned stock Rocket.Chat 8.9.2 image with the OSAI OAuth
adapter, public reader and an HTTP/WebSocket proxy. A single named Durable Object
routes the workspace so the adapter can keep short-lived OAuth flows in memory.
Rocket.Chat history, user accounts and settings live in external MongoDB. The
adapter keeps its profile mappings and sync cursor in a separate Mongo database.
Uploads live in a private S3-compatible bucket. Container restarts can interrupt
an in-progress OAuth flow. Clients reconnect to the same workspace.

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
| `OSAI_ADAPTER_MONGO_URL` | Write access to the adapter's own database only |
| `OSAI_ROCKET_CLIENT_ID`, `OSAI_ROCKET_CLIENT_SECRET` | Local Rocket-to-adapter OAuth pair |
| `OSAI_SSO_CLIENT_ID`, `OSAI_SSO_CLIENT_SECRET` | Mattermost client registered for Rocket's callback |
| `OSAI_ROCKET_SYNC_USER`, `OSAI_ROCKET_SYNC_PASSWORD` | Scoped Rocket profile-sync account, created during private bootstrap |
| `OSAI_UPLOAD_BUCKET`, `OSAI_UPLOAD_ENDPOINT`, `OSAI_UPLOAD_REGION` | Private S3-compatible bucket. Set region to `auto` for R2 |
| `OSAI_UPLOAD_ACCESS_KEY`, `OSAI_UPLOAD_SECRET_KEY` | Rocket object read/write credentials |
| `OSAI_READER_UPLOAD_ACCESS_KEY`, `OSAI_READER_UPLOAD_SECRET_KEY` | Separate read-only object credentials |

The hosted Mongo endpoint requires mutual TLS. Supply all four Worker secrets
`OSAI_MONGO_TLS_CA_PEM`, `OSAI_ROCKET_MONGO_TLS_CLIENT_PEM`,
`OSAI_ADAPTER_MONGO_TLS_CLIENT_PEM`, and `OSAI_READER_MONGO_TLS_CLIENT_PEM`.
Use a separate combined client certificate and private key per DB user.
Keep SCRAM, `authSource`, and `replicaSet` in the three protected Mongo URLs.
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
limited to its existing HTTP port. Configure all three Mongo URLs with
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

## Launch a fresh workspace

1. Provision empty Rocket and adapter databases with separate scoped users, a
   fresh private attachment bucket, and a Mattermost client for the exact
   canonical Rocket callback.
2. Leave the target Worker without public routes or a preview hostname. Set
   Worker secrets `OSAI_ROCKET_BOOTSTRAP_TOKEN` (at least 32 randomly generated
   characters), `ADMIN_USERNAME` (`rcadmin`), `ADMIN_NAME`, and `ADMIN_PASS`.
   Set `OSAI_ROCKET_SYNC_USER` to `osai-sync` and give it a separate password.
   The adapter reserves both usernames from OAuth. The target Worker permits only
   authenticated provisioning API calls in this mode. OAuth is inaccessible
   and stock reporting is suppressed in the container.
3. Start the operator caller in your release checkout. It listens only on
   loopback and uses a remote service binding to the route-free target Worker.
   Keep the caller local and stop it after provisioning.

   ```sh
   wrangler dev --config osai/cloudflare/bootstrap/wrangler.jsonc --ip 127.0.0.1 --port 0 --inspector-port 0 --show-interactive-dev-session=false
   ```

   Use the allocated port and a mode-0600 file containing the bootstrap token,
   admin username/password, and sync username/password as plain `KEY=value`
   entries.

   ```sh
   python3 -I osai/deploy/provision.py --profile-sync-only "http://127.0.0.1:$rocket_bootstrap_port" < "$rocket_bootstrap_env"
   ```

   Stock 8.9.2 Community creates Rocket.Cat with the built-in `bot` role
   on an empty workspace. The provisioner requires the role to be exclusive
   to the sync account before granting profile edit permissions. It stops
   before changing users or permissions when it finds the stock assignment,
   including on repeat attempts. Keep the candidate unrouted until a
   supported exclusive-role setup has been tested. A dedicated custom role
   requires a licensed plan.
4. Stop the loopback caller, wait for the private instance to stop, and verify
   shutdown before removing the bootstrap token and the three admin secrets.
   This scheduling policy can retain an already-running container across
   Worker updates. Start a fresh public-mode container through a separate private
   acceptance binding before attaching the public route.
5. The first successful login binds the active Mattermost subject to a newly
   created ordinary Rocket account. The canonical launcher disables username
   merging at bootstrap and on subsequent starts. Before admitting users,
   verify first and repeated login with a synthetic active identity, rejection
   of an inactive identity, the ordinary posting gate above, an authenticated
   private file roundtrip, and browser WebSocket reconnect. Check that the
   ordinary login receives no administrative role.

Keep the incumbent workspace and data in place. Start the new workspace
without copying accounts, mappings, rooms, posts, or attachments. Before
users write to the new workspace, rollback is a routing change back to the
incumbent. After they write, the two workspaces have independent state.

## Guest-only launch

The hosted configuration sets `OSAI_ROCKET_GUEST_ONLY=true`. The Worker
redirects `/` to `/public/` and allows only GET and HEAD for the public
reader, its stylesheet, public channel and thread views, and verified public
attachments. It rejects WebSockets, native login, registration, and admin
or write APIs, including when a bootstrap token is configured. The launcher
omits the OAuth adapter and its profile poller together. Leave their OAuth,
sync-account and adapter-database bindings unset. Stock Rocket and the reader
still require their own Mongo TLS/SCRAM identities and R2 credentials.

Before re-enabling identity, verify the approved provisioning path, install
the dedicated identity bindings, and stop the old container. Set
`OSAI_ROCKET_GUEST_ONLY=false` and start the replacement privately for
acceptance before opening its broader routes.
