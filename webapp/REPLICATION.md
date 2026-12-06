# Primary / replica distribution

Replication is optional. Existing installations default to `replication.role:
standalone`. Each primary/replica installation requires `webapp.enabled: true`
and its own PostgreSQL database. Package storage remains local NFS/PVC storage;
no database, signing secrets, client credentials or Kubernetes credentials are
copied between sites.

## Connection and publication flow

The primary downloads upstream content as before (or publishes hosted packages).
After a successful sync/publication, an assigned exported repository gets a
separate snapshot Job. It holds the repository writer lock while copying and
validating the published tree, then exposes a completed immutable generation.
Copying can be expensive: allow space for the live repository plus two full
snapshots and temporary replica data. Snapshot copying and upstream writing do
not run concurrently for the same repository.

The replica controller registers its locally configured destinations, reports
progress, and long-polls the primary over outbound HTTPS. It launches a local
one-shot Job for assigned changed generations. That Job downloads the manifest
and missing files, verifies SHA-256, validates metadata and configured signing
trust, then activates the completed generation. Failed transfers keep the old
published generation. Identical files are reused from the prior local generation.
Replica serving continues while the primary is offline; managed-token downloads
still depend on the replica's own authorization backend/database.

Snapshot and replication Jobs appear separately in normal job history with
attempts, progress and archived logs. The primary's Replicas page shows reported
state and links to job/log views on the replica, which require a local login.
It does not copy the replica's entire log archive into the primary's database.

## Primary setup

1. Deploy the normal chart/webapp/database configuration with `replication.role:
   primary`.
2. For every repository you want to offer, add:

   ```yaml
   replication:
     export: true
     existingSecret: debian-replication-gateway
   ```

   This per-repository Secret must contain `token`, with at least 32 random
   characters. It authenticates only the primary API to the internal read-only
   snapshot gateway. It is different from the replica's enrollment credential.
   Supply it through your usual Secret/SealedSecret mechanism. Gateways have no
   ingress and their NetworkPolicy allows the local API only.
3. Log into the primary as an installation administrator. Open **Replicas**,
   enter a site name, and click **Enroll replica**. Save its peer ID and the
   one-time raw token. The primary stores a verifier, never the recoverable token.
4. Ensure the exported repository has a successful sync/publication under its
   current configuration. Enabling export can change the configuration hash;
   trigger a new normal sync/publication if necessary.

See [primary example](../charts/repokiln/examples/replication-primary.yaml).
Examples are merged with your normal webapp, database, authentication and ingress
settings; they intentionally do not include credential values.

## Replica setup

Create a Secret in the replica namespace with key `token` containing the raw
one-time enrollment token. Set:

```yaml
replication:
  role: replica
  primaryURL: https://primary.example.com
  peerID: "UUID_FROM_ENROLLMENT"
  existingSecret: primary-peer-credential
  # caSecret: primary-private-ca # optional Secret containing ca.crt
```

`primaryURL` is the primary **management API origin**, not a package repository
URL. HTTPS certificate verification is mandatory. Peer connections ignore the
global internet proxy settings. If a private CA is used, configure its Secret on
the replica; do not disable TLS verification. Peer/gateway credentials must not
be placed in Helm values, URLs, ConfigMaps or Git.

Configure each approved local destination as `mode: replica`:

```yaml
repositories:
  - name: site-debian
    mode: replica
    type: apt
    replication:
      source: debian-13 # primary's stable repository catalog id/key
    apt:
      suites: [trixie]
      components: [main]
      architectures: [amd64]
      source: false
    storage:
      type: nfs
      nfs: {server: nfs-site.example.com, path: /exports/repositories}
      subPath: debian-13
    ingress:
      enabled: true
      host: debian-site.example.com
      tls: [{hosts: [debian-site.example.com], secretName: site-tls}]
```

A replica destination has no scheduled upstream sync and cannot enable upstream
manual triggers, hosted publishing or re-export. Other unrelated local mirrors
may coexist on the replica. Storage/ingress provisioning stays in Helm; a primary
assignment cannot mount arbitrary paths or create Kubernetes resources remotely.
Use an empty destination. Converting an existing in-place mirror directory into
a replica requires an explicit operator migration; workers refuse to overwrite it.

For Debian's archive, the bundled Debian trust keyring is used. For Ubuntu,
Docker, hosted/custom APT content or another signer, supply the trusted **public**
key in `apt.signingKeys` on the replica (and on the source as appropriate). RPM
replicas require `rpm.signingKeys`; RPM package signatures are checked using an
isolated temporary RPM database. No replica needs a primary private signing key.

## Private repositories

Private exports use the same replication protocol, not a public bypass URL.
Each manifest/file request checks the peer identity, enabled state, repository
assignment, approved completed generation and compatible local destination.
Regular APT/DNF download tokens and publishing credentials cannot authenticate
as replication peers; peer tokens cannot administer the application.

For a private source, configure `access.enabled: true` and working local Basic or
managed-token credentials on the replica **before** assigning it. The primary
will not assign or advertise private content to an unprotected reported slot;
the replica controller independently refuses that configuration too. Download
users and tokens remain local to each site. For Basic mode, use a separate
`htpasswd` Secret on each installation. Managed mode requires that replica's
local authorizer configuration. Require TLS for client-facing private downloads.

A replica administrator necessarily controls the received files: reported local
access policy is not remote attestation. Enroll only trusted sites authorized to
receive the content. Turning a private source public, or exposing files outside
its approved web server, is a separate operator-controlled policy change.

See [private replica example](../charts/repokiln/examples/replication-replica.yaml).

## Assignments and operations

Each replica appears in an independently collapsible section, initially closed,
matching the Settings page. Headers show connection status, assignment count and
any unsaved changes. Expand a replica by clicking its header or using Enter/Space
while the header is focused. Details include last contact, assignments, transfer
status and management actions. Automatic refreshes preserve the open sections and
unsaved selections; collapsing a replica does not discard edits.

After the replica connects, its compatible destinations appear in the primary's
Replicas page. Select repository checkboxes and **Save assignments**. Private
sources without a protected compatible slot are disabled. Edits use a revision
check; if another administrator changed assignments, discard/refresh before
retrying. Changes and credential lifecycle events are audited.

The checkbox records desired state. Each row separately shows pending snapshot,
transfer state, applied generation and last reported errors. Connected means an
authenticated request was received within 90 seconds; it does not mean every
repository is current. Heartbeats continue while local transfer Jobs run.

**Sync now** wakes reconciliation on the next long poll. It does not re-copy an
already-current generation. It rejects a reported active transfer with 409;
automatic failed transfers retry after a bounded delay without queueing every
old generation. An offline replica converges to the newest desired version when
it reconnects. Different repositories may sync concurrently under their own
writer locks, bounded by `replication.maxConcurrent` (default two, range 1–16)
per installation for snapshot/transfer Jobs. Use one for constrained NFS storage.

Unchecking a repository stops further content access and updates. A worker
rechecks assignment before activation. Already-downloaded files and the current
serving generation remain in place; unassignment is not an implicit disk purge
or a promise to recall bytes already transferred. Disable its local serving
configuration explicitly if clients must lose access. **Enabled** revokes the
peer's access when unchecked. **Rotate token** invalidates its old credential;
update the replica Secret and restart its controller to pick up the new value.

The primary retains two completed snapshots per exported repository, pruning
older versions before the next build while keeping the last good one. An old
in-flight transfer may therefore get 410 and retry from the current snapshot.
There are no unbounded offline-peer pins. Replica promotion carries old package
and immutable metadata URLs forward for at least one day, or configured
`retention.days` (default seven), and keeps one prior generation. Maintenance
occurs on subsequent successful snapshot/replication jobs, not a timer.

## API

Human endpoints require an installation-wide administrator and browser CSRF
protection for writes. Machine endpoints require the peer-specific bearer value
`rpl_<peer-id>.<raw-token>` and are separate from browser/OIDC sessions.

| Endpoint | Purpose |
| --- | --- |
| `GET /api/v1/replication` | Role, peers, liveness, destination slots, desired/applied state |
| `POST /api/v1/replication/peers` | Enroll; returns peer ID and token once |
| `PUT /api/v1/replication/peers/{id}` | Revision-checked repository assignments and enablement |
| `POST /api/v1/replication/peers/{id}/rotate` | Rotate peer token; reveal replacement once |
| `POST /api/v1/replication/peers/{id}/sync` | Wake reconciliation; reject reported overlap |
| `POST /api/v1/replication/contact` | Authenticated slot registration, heartbeat and progress |
| `GET /api/v1/replication/changes?cursor=...&wait=25` | Scoped desired-state long poll |
| `GET /api/v1/replication/content/{repo}/{generation}/manifest.json` | Assigned immutable manifest |
| `GET /api/v1/replication/content/{repo}/{generation}/files/{path}` | Assigned file stream |

The change cursor hashes durable desired state; losing a notification or
restarting the primary does not lose an assignment. Replicas reconcile the
complete scoped catalog, not a transient notification queue.

This initial release does not include multi-primary writes, relay replicas,
UI-created storage resources, Helm-owned assignment bootstrap, transfer leases,
partial-file range resume or a full cross-cluster production acceptance claim.
Existing complete files are reused on retry. Large-scale/NFS failure testing and
more advanced transport controls remain future work.


## Controller polls and worker checks

Waiting controller polls are limited independently from immediate catalog reads.
Workers use `changes?wait=0` to check assignment before download and activation;
these checks do not consume the controller's one waiting-poll slot. Peer
authentication and current private-repository assignments remain mandatory.

Replication GET requests retry HTTP 429, 502, 503 and 504 up to six attempts, with
exponential backoff and numeric Retry-After support capped at 30 seconds between
attempts. HTTP 401/403 and unavailable or expired content (404/410) are not retried
inside the worker. Failures report the HTTP status without logging credentials,
headers or response content. Mid-stream failures still preserve the last complete
generation and return to normal controller reconciliation.
