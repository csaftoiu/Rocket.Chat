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
| `OSAI_ROCKET_SYNC_USER`, `OSAI_ROCKET_SYNC_PASSWORD` | Existing scoped Rocket profile synchronization role |
| `OSAI_UPLOAD_BUCKET`, `OSAI_UPLOAD_ENDPOINT`, `OSAI_UPLOAD_REGION` | Private S3-compatible bucket. Set region to `auto` for R2 |
| `OSAI_UPLOAD_ACCESS_KEY`, `OSAI_UPLOAD_SECRET_KEY` | Rocket object read/write credentials |
| `OSAI_READER_UPLOAD_ACCESS_KEY`, `OSAI_READER_UPLOAD_SECRET_KEY` | Separate read-only object credentials |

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
Cloudflare launcher already leaves the process flag unset, so the approved
behavior requires no runtime change.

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

1. Provision empty Rocket and adapter databases with separate scoped users.
   Set up the reserved bootstrap administrator and least-privilege profile
   sync identity before opening login. Use a fresh private attachment bucket.
2. Configure a dedicated Mattermost OAuth client with the exact canonical
   Rocket callback. The first successful login creates an ordinary local
   Rocket account and binds the active Mattermost subject to its new Rocket
   ID. The canonical launcher disables username-based merging at bootstrap and
   on subsequent starts. The legacy launcher and shared OAuth settings retain
   their existing behavior.
3. Before opening public routes, verify first and repeated login with a
   synthetic active identity, rejection of an inactive identity, the posting
   gate above and a protected file roundtrip. Check that the ordinary login
   receives no administrative role.

Keep the incumbent workspace and data in place. Start the new workspace
without copying accounts, mappings, rooms, posts, or attachments. Before
users write to the new workspace, rollback is a routing change back to the
incumbent. After they write, the two workspaces have independent state.
