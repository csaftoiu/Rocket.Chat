# Dedicated Rocket.Chat MongoDB

Use the reviewed clean fork `origin/main` and the digest pinned in
`osaid-mongo.container`. The service is a single-member MongoDB 8 replica set
with a dedicated data directory. It supports change streams and restart
persistence. Restoring a backup is required after storage loss.

## Isolated installation

Install the Quadlet under the designated rootless operator's
`~/.config/containers/systemd/`. Create `~/.local/share/osaid-mongo/{data,tls}`
with mode 0700 owned by that operator. Stage the reviewed image in the operator
store, then use `systemctl --user daemon-reload` and
`systemctl --user start osaid-mongo.service`. Boot without an interactive
session requires separately verified user-manager persistence. The service
uses a private network namespace, binds to 127.0.0.1:27018 within it and
publishes no port. Keep the existing Mongo service and its storage separate.
Use a dedicated volume or filesystem quota and alert on free space before
loading any real data.

Place `ca.pem`, `crl.pem`, `server.pem` and a randomly generated
`replica.key` in the TLS directory with mode 0600. The dedicated CA signing
key stays off host. The server PEM contains the leaf plus private key with
serverAuth and clientAuth and the SAN for the replica member. The local
member is `localhost:27018`. Use a separate short-lived clientAuth PEM for
each role. Mongo verifies certificate trust and revocation as well as a
separate SCRAM-SHA-256 login.

Run `./bootstrap.sh OPERATOR_DIR` from the dedicated operator account. The
mode-0700 directory contains mode-0600 `operator.pem` and distinct
`{operator,rocket,adapter,reader,backup}.password` files. Bootstrap checks
roles and topology on rerun. Rotate passwords explicitly, then update the
corresponding secret reference. Issue replacement certificates off host,
test the replacement before switching, update the CRL and restart the
service to apply it and close sessions authenticated with revoked leaves.

| Login | Auth database | Database capability |
| --- | --- | --- |
| `osaid_rocket` | `rocketchat` | Read/write and index creation in Rocket's database |
| `osaid_adapter` | `osaid_sso` | Read/write and index creation in the adapter's database |
| `osaid_reader` | `rocketchat` | Find on the five public-reader collections |
| `osaid_backup` | `admin` | Full replica backup and no application writes |
| `osaid_operator` | `admin` | Provisioning and recovery only |

For the eventual Rocket runtime, use separate protected Mongo URIs with
`replicaSet=osaid`, the respective `authSource`, and TLS hostname validation.
The runtime's CA input is `OSAI_MONGO_TLS_CA_PEM`. Its three client inputs
are `OSAI_ROCKET_MONGO_TLS_CLIENT_PEM`,
`OSAI_ADAPTER_MONGO_TLS_CLIENT_PEM` and `OSAI_READER_MONGO_TLS_CLIENT_PEM`.

## Private path

The Access-authenticated Tunnel forwards to the dedicated Mongo loopback
listener and preserves end-to-end TLS and SCRAM. The hosted Rocket runtime
starts its own IPv4 loopback relay at `127.0.0.1:27018` before connecting.
Use `localhost:27018` in the hosted Mongo URIs so the seed and advertised
replica member both resolve through that relay and match the certificate
SAN. Check access denial and hosted reconnect behavior before deployment.
A Workers VPC binding does not give the Rocket container's Linux process a
private interface.

## Backup and recovery

A backup input directory contains mode-0600 `backup.pem`, `dump.yml` and
`recipient.fingerprint`. The YAML contains only the backup login's
`password`. Import the separately verified backup recipient's public key
into the input directory's mode-0700 `keyring/` and save its fingerprint in
`recipient.fingerprint`. Keep the private key off the database host. Run
`./backup.sh BACKUP_DIR PROTECTED_OUTPUT_DIR/backup.gpg`. The script streams
the dump into GPG and publishes only a completed encrypted file under a
mode-0700 directory. It does not write backup data to the terminal.
Transfer ciphertext to the private Standard R2 bucket
`osaid-rocket-backups`, using its dedicated bucket-scoped writer. Retrieve
it with the separate read-only restore credential and verify the checksum.
Proposed retention is seven daily and four weekly backups, with alerts
on failed, missing or oversized transfers.

Rehearse decrypting off mgmweb and streaming into a fresh isolated Mongo
instance with `mongorestore --archive --gzip --oplogReplay`. Verify counts,
indexes and authenticated application reads before considering a restore
complete. Only the dedicated replica set is in scope for the full
oplog-consistent dump. Validate the retention job and off-host restore
before a real migration.

## Optional outbound connector

Install the units and Mongo drop-in from `outbound/` only after approval of
the dedicated Tunnel and its Service Auth policy. The pod gives the outbound
connector and Mongo the same private loopback. Pasta has automatic port
forwarding disabled in both directions. Mongo still binds only to
`127.0.0.1:27018`, the connector publishes no host port, and its metrics
listener is private. The connector needs DNS and outbound Cloudflare Tunnel
connectivity. No host firewall or incumbent Mongo changes are required.

Before installing the connector service, stage the official linux/amd64
cloudflared 2026.12.0 executable under the operator's mode-0700
`~/.local/share/osaid-mongo/connector/`. Verify SHA-256
`55a73f40dfac9bee4a3bde83d8e8ff9364ba35816c4921adca949dc4fb9ba3ef` before
installation. Store only the named Tunnel's runtime token as mode-0600
`connector.token` beside it. The connector uses a read-only mount and
`--token-file`. Keep management credentials off mgmweb. Review the
authorized hostname and strict Service Auth before starting the connector.

The remote Rocket client uses an IPv4 loopback relay at `127.0.0.1:27018`.
The URL uses `localhost:27018`, which is also the advertised replica
member. The Mongo server certificate must cover DNS `localhost`; retain
the IPv4 SAN for direct local tests. The Tunnel transports the inner Mongo
TLS bytes to the private loopback listener. Verify accepted and denied
Access identities, correct certificate and SCRAM behavior, idle and forced
transport recovery, and a fresh change event before hosted use.

For unattended recovery, keep the backup writer credential in the host
operator's protected scheduler context. Keep the restore reader and
recipient GPG private key under restricted owner custody on a separate
recovery host. Keep a password-protected export and its recovery material
in separate protected directories. Only the recipient public key and
verified fingerprint belong on the Mongo host. Losing the recovery host
can lose all key copies kept there. Verify persistent rootless user-manager
units and rehearse isolated connector and Mongo service restarts before
cutover. The one member has no failover during host maintenance or storage
loss.
