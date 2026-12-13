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

A future approved relay must admit only authenticated client traffic, forward
only to the dedicated loopback listener and preserve Mongo's end-to-end TLS
and SCRAM checks. The driver's seed and advertised replica member must both
resolve over the approved path and match the certificate SAN. Do not copy
the loopback member name into hosted application configuration. Plan and
test the routed member DNS and certificate before any deployment. An
Access-authenticated Tunnel route still needs its client and a real hosted
reconnect rehearsal. A Workers VPC binding does not give the Rocket
container's Linux process a private interface.

## Backup and recovery

A backup input directory contains mode-0600 `backup.pem`, `dump.yml` and
`recipient.fingerprint`. The YAML contains only the backup login's
`password`. Import the separately verified backup recipient's public key
into the input directory's mode-0700 `keyring/` and save its fingerprint in
`recipient.fingerprint`. Keep the private key off the database host. Run
`./backup.sh BACKUP_DIR PROTECTED_OUTPUT_DIR/backup.gpg`. The script streams
the dump into GPG and publishes only a completed encrypted file under a
mode-0700 directory. It does not write backup data to the terminal.
Transfer ciphertext only to an approved off-host backup
destination independent of active R2 attachments. Check its checksum after
transfer. Proposed retention is seven daily and four weekly backups, with
alerts on failed, missing or oversized transfers.

Rehearse decrypting off host and streaming into a fresh isolated Mongo
instance with `mongorestore --archive --gzip --oplogReplay`. Verify counts,
indexes and authenticated application reads before considering a restore
complete. Keep the decrypt key off the database host. Only the dedicated
replica set is in scope for the full oplog-consistent dump. Validate the
retention job and off-host restore before a real migration.
