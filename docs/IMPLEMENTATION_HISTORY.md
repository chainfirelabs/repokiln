# Historical design and delivery notes

This document preserves earlier designs and release checkpoints. Project labels
are normalized to repokiln for readability; the historical deployments used the
previous name. Unchecked tasks
and statements such as "implemented locally" describe their original checkpoint,
not the current release. Use [README.md](../README.md) for installation.
Example hosts are illustrative.

# Plan: repokiln web application and API

Status: the optional management application, private downloads, hosted APT/RPM
publication, local administrator/OIDC options and Helm credential bootstrap are
implemented. The application and vendored Flux chart have been deployed and
verified in the test cluster. Current release artifacts: webapp **0.9.2**, worker
**0.11.4**, chart **0.14.4** (2026-12-05). See
[webapp/README.md](../webapp/README.md) for deployment and recovery.

Progress notation: `[x] ~~completed task~~` records implemented work with the
verification scope stated alongside it; `[ ]` records outstanding work. A test
cluster deployment does not establish production readiness. Live authentik,
large-scale failure/load tests and complete disaster recovery remain open.
The first replication delivery in Sections 26–27 is implemented locally; its
remaining enhancements and live multi-cluster acceptance are still open.

Implementation checkpoint:

- [x] ~~Same-chart optional webapp, external PostgreSQL, separate API/controller
  identities, migration hooks and global worker-only proxy settings.~~
- [x] ~~Repository catalog, durable watches/reconciliation, configuration revisions,
  run/attempt history, manual triggers, overlap rejection and archived logs.~~
- [x] ~~Scoped OIDC roles plus optional local administrator login, current repository
  storage/capacity views, incidents, notifications and read-only validation.~~
- [x] ~~Compressed/checksummed logs, resumable SSE, polling fallback and optional
  bounded redacted worker spool with commit-before-ack cleanup.~~
- [x] ~~Optional Secret-backed Basic downloads and managed expiring/revocable read
  credentials, with fail-closed authorization.~~
- [x] ~~Hosted package intake/inventory, signed APT/RPM generation publication,
  retention grace periods and restoration of retained generations.~~
- [x] ~~Optional Helm-managed credentials, read-only credential UI/API ownership,
  rotation/removal handling and blank unscheduled-repository displays.~~
- [x] ~~Testbench charcoal/orange theme, white page titles, simplified login and
  transparent version/copyright corner overlays.~~
- [x] ~~Publish tagged images/OCI Helm charts, push source and Flux commits, and
  deploy/verify webapp 0.5.5 with chart 0.10.5 in the test cluster.~~
- [ ] Complete the remaining production acceptance and replication work below.

## 1. Intended outcome

Build an optional management application around the existing repository mirrors.
A user signs in through an OpenID Connect identity provider such as authentik,
sees all managed repositories, checks current and previous syncs, opens an active
Job to follow its logs, and manually triggers a repository when permitted.
The application also shows each repository's disk usage and the total, used,
and available capacity of its backing NFS share or PVC filesystem.

The Python FastAPI backend exposes the same capabilities through a documented,
versioned API. PostgreSQL stores durable application data, including repository
inventory snapshots, trigger requests, run history, attempts, logs, identities,
sessions, authorization mappings, and audit records.

Repository package files remain on the configured NFS shares or PVCs. They are
not application records and will not be copied into PostgreSQL.

MVP boundaries:

- One Kubernetes cluster, one application installation, and an explicit allowlist
  of managed namespaces/releases. Design database identifiers for future clusters.
- Discover all repositories managed by this chart in that scope, including
  repositories with manual triggering disabled. This is not an upstream package
  repository search engine.
- Keep Helm/GitOps authoritative for mirror configuration, storage, schedules,
  proxy configuration, and trigger enablement. The first UI release is for
  observation and triggering, not editing Helm values or administering the IdP.
- Do not add cancellation, arbitrary shell commands, repository creation, or
  user-selected Job images to the MVP. Private access and hosted publishing are
  later opt-in extensions in Sections 16–17; repository definitions remain GitOps-managed.

## 2. Existing implementation to preserve

The current chart creates per-repository CronJobs, configuration ConfigMaps,
shared NFS/PVC mounts, and NGINX file servers. The worker in
`worker/sync-repository.py` syncs APT or RPM content once and exits. It already
supports proxy environment variables, credential redaction, and an NFS file lock.

When `trigger.enabled` is true, the existing optional per-repository HTTP service
creates Jobs from the CronJob template. It uses a static bearer token and reports
live Kubernetes state. It does not persist history or logs in a database.

Preserve these working behaviors:

- Scheduled syncs continue to be Kubernetes CronJobs.
- Manual syncs are Kubernetes Jobs with the same repository configuration,
  storage, proxy settings, identity, and retry policy as scheduled syncs.
- Repository storage keeps its current layout and UID/GID requirements.
- `repositories[].suspend: true` pauses scheduled starts without disabling manual triggering.
- Public and Secret-backed private package downloads remain independently available
  while the management app or PostgreSQL is unavailable. Optional managed-token
  downloads fail closed on authorization-backend/DB outages (Section 16).
- Headless installs remain supported when the new application is disabled.

## 3. Architecture

Use one management application across all repositories, rather than another
web application for each mirror.

```mermaid
flowchart LR
    User[Browser or API client] --> Ingress[Traefik or NGINX ingress]
    Ingress --> API[FastAPI API and UI assets]
    API <--> IdP[authentik or another OIDC provider]
    API <--> DB[(PostgreSQL)]
    Controller[Background controller and log collector] <--> DB
    Controller <--> Kube[Kubernetes API]
    Kube --> Jobs[Scheduled and manual sync Jobs]
    Jobs --> Storage[NFS or PVC per repository]
    Storage --> NGINX[Existing package web servers]
    Clients[APT and DNF clients] --> NGINX
```

Components:

1. **Frontend:** React with TypeScript and Vite, using a generated client from
   FastAPI's OpenAPI schema. Serve compiled assets from the management backend
   for a same-origin deployment. The UI contains no Kubernetes credentials.
2. **FastAPI service:** authentication, authorization, inventory/history queries,
   durable trigger requests, audit records, and live event/log delivery.
3. **Background controller:** a separate process/Deployment using the backend
   image. Discovers resources, reconciles Job state, dispatches persisted manual
   requests, and archives logs. Do not run this loop in every ASGI worker.
4. **PostgreSQL:** the durable store for all application records and collected
   logs. Start without Redis; database-backed work and notifications are enough.
5. **Existing sync workers and package web servers:** retain their responsibilities.

Use a supported ASGI runtime for FastAPI. If Gunicorn is selected, use a supported
ASGI worker integration, not its synchronous WSGI worker. Pin and verify dependency
versions during implementation; do not select versions from this plan alone.

Keep package serving separate from the management API in the first release.
NGINX already handles large static packages efficiently. A management ingress
can route UI and API traffic to FastAPI without redirecting APT/DNF clients
through OIDC. Combining package serving with Python can be evaluated later.

## 4. Repository inventory and source of truth

Add a non-secret, machine-readable catalog to the chart, or equivalent explicit
resource annotations, describing each repository's stable identity, type,
CronJob, public package URL, schedule, suspension state, and trigger capability.
Do not require inference from generated names alone.

The catalog must publish `manual_trigger_enabled` independently of whether a
legacy trigger Deployment exists. The current worker ConfigMap intentionally
omits some chart-only settings, so it is not sufficient as the whole catalog.

The controller reconciles this catalog with live CronJobs/Jobs/Pods and writes
normalized snapshots to PostgreSQL. Store a configuration hash and observation
time so the UI can show configuration changes and stale observations.

- Use a stable repository identifier; do not use display names as primary keys.
- Identify Kubernetes objects by cluster, namespace, and UID, not name alone.
- Match resources by installation/repository labels plus verified ownership.
- Archive removed repositories instead of deleting their historical runs.
- Show removed repositories in an archived filter; disable their trigger action.
- Do not copy proxy credentials, registry credentials, Secret values, or entire
  unfiltered Kubernetes Pod specs into inventory snapshots.

Helm remains the desired-configuration source. PostgreSQL is the durable read
model and history store. Kubernetes is authoritative for actual Job execution.
The controller must reconcile disagreement instead of trusting a stale cache.

## 5. PostgreSQL data model

Use SQLAlchemy with a supported PostgreSQL driver and Alembic migrations.
Apply timestamps in UTC and expose explicit timezone information in API responses.

| Entity | Important fields and constraints |
| --- | --- |
| installations | UUID, cluster identity, allowed namespace/release scope |
| repositories | UUID, installation, stable chart ID, name/type, config hash, schedule, trigger policy, last observed/last successful sync, archived timestamp |
| repository_snapshots | Repository, observed configuration revision and safe settings |
| storage_targets | UUID, installation, NFS/PVC identity, measurement scope, optional verified shared-capacity group, configured PVC size/quota metadata |
| repository_storage_samples | Repository/target, measurement timestamps, published/temporary/spool allocated and apparent bytes, file count, consistency/completeness and error state |
| volume_storage_samples | Storage target, measurement timestamp, filesystem total/used/free/available/reserved bytes, optional inode counts and quota source, observation status |
| users | UUID, OIDC issuer and subject, display attributes, last login; unique issuer/subject |
| sessions | Hashed opaque session identifier, user, expiry, revocation, encrypted provider tokens only if needed |
| role_bindings | Configured identity/group mappings and repository scope |
| trigger_requests | UUID, repository, actor, idempotency key, request/dispatch state, timestamps, failure reason |
| runs | UUID, repository, scheduled/manual/external origin, Kubernetes Job UID/name, configuration snapshot, Job phase, application outcome/reason, start/end times |
| run_attempts | Run, Pod UID/name, container, restart/attempt index, node, exit code, timestamps, failure reason |
| run_events | Append-only state transitions, source observations and timestamps |
| log_chunks | Attempt, stream, monotonic sequence/cursor, timestamp range, compressed content and checksum |
| collection_state | Watch checkpoints, log cursors, completeness/gap state, last reconciliation |
| audit_events | Actor, action, repository/run, timestamp, request ID, result; no credential material |

Key rules:

- Unique Job UID mapping prevents duplicate imports when a watch reconnects.
- One run represents a Kubernetes Job; retries and replacement Pods become its
  attempts rather than unrelated jobs in the UI.
- API requests can exist before a Kubernetes Job is created.
- Record final Job conditions separately from application outcomes such as lock
  contention, missing configuration, permission failure, or incomplete logging.
- A request's idempotency key is unique for its actor/repository and retained for
  a documented retry window. Reject reuse with incompatible parameters.
- Index repository/time, run status/time, Job UID, and attempt/log sequence.
- Start with bounded chunked log tables. Add time partitioning as volume warrants;
  coordinate partition keys with uniqueness constraints rather than assuming a
  global primary key works unchanged on every partition layout.

Proposed configurable retention defaults: 90 days of run/event metadata, 30 days
of logs, and 180 days of audit events. These are initial product defaults, not
hard limits. Purge in controlled batches/partitions, preserve referential
integrity, and expose retention deadlines in the UI. Repository removal does not
implicitly purge history.

Implementation note for the target data model above: the initial schema uses
`runs` for both accepted trigger requests and execution state, `attempts` for
Pods, `browser_sessions` for sessions, `storage_samples` for measurements, and
`controller_state` for observation health. Role bindings currently come from
Helm settings. Installations, users, configuration snapshots, storage targets, compressed/
checksummed logs and durable watch checkpoints have since been added. Separate
trigger-request tables, database-backed role bindings and the entire proposed
collection-state model are not all implemented; the table remains a target model.

## 6. Kubernetes reconciliation and Job lifecycle

Use the maintained Kubernetes Python client, with in-cluster authentication,
TLS verification and service-account token rotation. Scope resource operations
to configured namespaces and labeled resources.

Controller startup and recovery:

1. List catalog/CronJobs, Jobs and Pods in the allowed scope.
2. Upsert repository inventory and import all still-existing runs and attempts.
3. Start watches from the list resource versions; persist observations atomically.
4. Re-list after expired watches/resource versions, reconnect with backoff, and
   run periodic full reconciliation so missed events do not permanently corrupt
   state. Kubernetes watch delivery is not a durable history database.
5. Track scheduled Jobs, application-triggered Jobs and externally created Jobs
   associated with the managed repositories.
6. Collect logs as soon as containers start and fetch final logs after termination.

Run states should distinguish requested/dispatching, pending, running, succeeded,
failed, cancelled/deleted, and unknown/stale. Map Kubernetes conditions, Pod
states and exit codes explicitly. Do not mark a pending image pull as an active
package download, and do not mark a disappeared Job successful by assumption.

Store failure context suitable for troubleshooting: image-pull errors, NFS mount
failures, permission errors, backoff exhaustion, deadlines, and scheduling failures.
Bound event payload size and redact messages before persistence.

Retained history must remain visible after Kubernetes deletes Jobs/Pods. Jobs
that were deleted before the application first observed them cannot be recovered;
show the installation's history coverage start time rather than inventing history.

## 7. Durable manual triggering and concurrency

Expose a repository-scoped trigger endpoint. It must check both:

- The current chart/catalog policy says manual triggering is enabled.
- The authenticated actor has permission to trigger that repository.

Reject requests for disabled, archived, unknown or unauthorized repositories on
the server, even if someone bypasses the UI.

Overlap policy: **reject; do not queue behind another sync**. A manual request
must return HTTP 409 when a scheduled, externally started, or application-started
sync is pending or running for that repository, or another manual request is
already reserved/dispatching. Include the conflicting run ID and URL when known
and authorized. Explain the rejection in the UI and require the user to retry
after the existing run finishes; never automatically start the rejected request.
An identical idempotent retry returns its existing request/result rather than
creating another request. Different repositories may still sync concurrently.

Submission flow:

1. Check current live Kubernetes activity and observation freshness. Reject a
   known overlap with 409; if activity cannot be established, return 503 rather
   than accepting a request on stale information.
2. In one database transaction, record the actor/audit event and durable trigger
   request, enforce idempotency and reserve a pending manual run per repository.
3. Return HTTP 202 with application run/request IDs and a status URL.
4. A dispatcher claims pending requests using database coordination, checks current
   policy and live Kubernetes activity, and builds a Job from the approved
   CronJob template. Never accept arbitrary commands, images, paths or upstream
   URLs in the trigger payload.
5. Give each application-created Job a deterministic name derived from the run
   UUID and labels containing the run/repository IDs. If creation times out,
   reconcile that name before retrying; a crash between Job creation and the
   database update must not create a duplicate Job.
6. Persist the Kubernetes Job UID and normal lifecycle updates.

Do not hold a database transaction open throughout a network call or sync.
Use a durable outbox/dispatch state machine so an API-process crash does not lose
an accepted request. Pending dispatch is a short-lived delivery/recovery state,
not a queue waiting for another sync to finish. Recheck trigger enablement and
live activity before dispatch. If a competing sync starts after acceptance,
mark the accepted request rejected with an overlap reason and the conflicting
run link; do not defer it until the competing sync completes. Its status endpoint
must expose that terminal result even though submission previously returned 202.

Database reservation coordinates application requests across replicas. Check
live scheduled Jobs as well as the database, but retain the shared storage lock
as the final guard against a scheduler/API race or an external kubectl Job.
CronJob `concurrencyPolicy: Forbid` alone does not cover every manual Job.
Classify lock contention clearly as a blocked overlapping attempt, with a link
to the active run when identifiable; preserve the actual Kubernetes Job result
and show its retries as attempts. A final lock race must not turn into a deferred
application-triggered sync after the other run finishes. Define a worker exit
reason and Kubernetes Job failure policy that makes lock contention terminal for
new application-triggered Jobs; ordinary retry policy can still cover transient
download failures.
Do not promise exactly-once execution; provide idempotent submission and explicit
recovery behavior.

If PostgreSQL is unavailable, reject new manual requests with 503 rather than
creating unaudited Jobs. Existing CronJobs, running Jobs and package serving
continue independently, and the controller catches up on recovery.

## 8. Logs: active viewing and historical storage

Clicking a run opens its attempts and a live log viewer. The backend uses
Kubernetes `pods/log`, including follow mode and previous-container logs when
available. Never expose Kubernetes credentials or a direct API-server URL to
browser clients.

Persistence and streaming:

- Capture stdout/stderr as available from the runtime, with per-attempt metadata;
  do not claim separate streams if the Kubernetes log API does not distinguish them.
- Redact credentials before PostgreSQL insertion and before live delivery. Reuse
  and strengthen worker-side redaction for proxy URL variants and authorization
  values. Treat log messages as untrusted text, never HTML.
- Persist bounded chunks before advertising their cursors to clients. Use
  checksums and an explicit replay/deduplication strategy around timestamp-based
  log reconnection; timestamps alone are not unique log identifiers.
- Stream persisted chunks to browsers with authenticated Server-Sent Events.
  Support resumable event IDs, heartbeats, bounded backpressure and reconnects.
  Use polling as a fallback. PostgreSQL LISTEN/NOTIFY can wake readers, but is
  only a hint: PostgreSQL rows/cursors are the durable replay source.
- Keep database reads paginated and tail windows bounded. Download full retained
  logs through a streaming API without loading the whole run into memory.
- Record log collection state: pending, streaming, complete, partial, unavailable,
  or expired by policy. Explain gaps in both the UI and API.

Kubernetes logs can rotate or disappear after eviction, node failure or Pod
cleanup. Increasing retention and collecting promptly reduce risk but do not
provide lossless logging. Do not use a Job finalizer as a claim that node logs
cannot disappear.

For production outage recovery, add a redacted worker log spool outside the
NGINX-served `repository/` directory on the existing persistent mirror volume.
Identify files by Job/Pod/attempt identity. A collector can read these through
explicit read-only mounts for managed repositories and import missing chunks
into PostgreSQL after an outage. Persist acknowledgement/checksum information
before a separate scoped cleanup operation removes spooled files. Bound spool
storage, surface disk-pressure failures and incomplete data, and test NFS/PVC
permissions and recovery. Do not give web/API Pods general mirror write access.

PostgreSQL remains the durable application store; this spool is a transport and
recovery buffer, not the historical UI's source of truth. Until spooling is
implemented and tested, label log durability as best-effort across collector
outages and retain incomplete-log indicators. Never silently drop logs and call
them complete. Automated Job cleanup must allow enough time for final archival;
archive failure must not prevent package syncs indefinitely.

## 9. Repository storage usage and volume capacity

Report two separate measurements for every repository:

1. **Repository usage:** how much space that repository's files occupy. Show
   published content under `repository/` and a separate breakdown for temporary
   sync data and log spools; their sum is the attributable mirror footprint.
2. **Backing storage capacity:** total, used, free and worker-available space
   reported by the mounted NFS share or PVC filesystem. This includes other
   consumers of the same filesystem and is not the repository's own usage.

Show both in bytes through the API and human-readable IEC units in the UI. Every
measurement needs its own timestamp, scope and quality indicator. Unknown,
inaccessible, unsupported or stale capacity must never appear as zero usage or
unlimited space.

### Measuring repository usage

Use a filesystem-aware directory scan comparable to `du`, not downloaded-byte
counters or a sum of HTTP Content-Length values. Capture allocated blocks and
apparent file size separately, deduplicate hard-linked inodes within the scan,
and do not follow symlinks outside the approved repository root or descend into
unrelated nested mounts. Account for sparse files. If an allocated-block metric
is unavailable, return apparent size with an explicit fallback label.

Allocated usage is a filesystem-reported estimate, not exact physical pool usage
on compressed, deduplicated, reflinked or snapshotting storage such as ZFS.
Do not count snapshots or shared blocks as uniquely attributable to one repo.
Separate the published mirror size from download staging, lock files and the
application's log spool. A single staging area must not be attributed to multiple
repositories. Existing installs sharing one directory without distinct roots
should report ambiguous attribution rather than inventing per-repository totals.

Collect a baseline, refresh after successful and failed syncs, and schedule a
bounded full scan approximately hourly by default. Repositories must update
while idle too. Scans during an active sync are approximate; record whether the
repository changed during collection and schedule a settled post-run sample.
A failed or partial scan must not replace a known complete value with zero.

Large mirrors can contain millions of files. Never scan synchronously in a UI/API
request. Limit scan concurrency per storage target, enforce resource/deadline
budgets, stagger schedules and retain the last good sample while reporting errors.

### Measuring mounted storage capacity

Measure the actual mounted filesystem using native filesystem statistics such
as Python `os.statvfs`, under the worker's UID/GID. Derive:

- Total bytes: fragment size multiplied by total blocks.
- Used bytes: total minus filesystem-free bytes.
- Free bytes: filesystem-free blocks multiplied by fragment size.
- Available bytes: blocks available to an unprivileged process multiplied by
  fragment size; this is the useful headroom for the sync worker.
- Reserved/unavailable-free bytes: the difference between free and available.
- Inode capacity/availability where meaningful and supported.

Validate inconsistent/negative statistics and expose unavailable fields rather
than manufacturing values. Capacity is not a write-permission check; a read-only
or denied mount can still report free space. Report mount/access issues separately.

A PVC's requested size, declared PV capacity, observed PVC capacity, mounted
filesystem capacity and applicable quota are distinct values. Display their
sources explicitly; do not substitute the Helm/PVC request for measured disk usage.
For NFS, the server may report an export quota, a dataset boundary, or a larger
shared filesystem. Label this as **client-visible filesystem/export capacity**.
Do not claim it is the entire TrueNAS pool size. NAS-side pool allocation,
snapshots and exact dataset quotas need an optional future vendor integration
with separate read-only credentials; that integration is not required for MVP.

Sample cheap capacity statistics approximately every five minutes, independently
of expensive directory scans and sync schedules. Store historical samples in
PostgreSQL so the UI can show growth, free-space trends and before/after run
changes. A run's storage delta is observational, not an exact downloaded-byte
counter, especially when cleanup or other writers run concurrently.

### Collection, shared storage and presentation

Use approved read-only helper Jobs near each repository mount as the initial
collection mechanism. They use the worker identity, emit bounded structured
measurements, and are imported by the controller. They require no PostgreSQL
credentials and do not download packages or modify mirror content. Label them
as measurement Jobs so they never appear as sync runs or block trigger busy
checks. Add an execution-kind label to Job metadata and make busy/history
selectors explicitly select sync Jobs rather than every Job with a repo label. Add explicit read-only mount templates and controller scheduling for
these helpers; allow reuse of a dedicated collector process at larger scale.

The storage collector must support both direct NFS and existing/chart-created
PVCs, including repositories with manual triggering disabled. Publish metrics
through the same PostgreSQL-backed API used by the UI. The API itself gains no
arbitrary path selection, NFS write access, or on-demand shell execution.

Identify PVCs by cluster/namespace/claim UID and NFS targets by configured server
and canonical export/root identity. An export path alone does not prove two
mounts have independent capacity: different subdirectories can share a pool or
quota, and equivalent server aliases can refer to the same export. Provide an
explicit shared-capacity grouping setting when automatic identity is uncertain.
Never sum repeated capacity samples across repositories and call that total
cluster storage. Show known shared targets once and clearly label unverified
capacity groups. Displaying shared-volume usage must not reveal unauthorized
repository names or paths.

UI additions:

- Repository list: published/total attributable size, available storage and
  low-space indicator, with a last-measured timestamp.
- Repository detail: usage breakdown, logical versus allocated size when useful,
  storage capacity bar, measurement scope, and historical growth chart.
- Storage overview: NFS/PVC targets, associated authorized repositories, total,
  used, available space, optional quota/inode data, and collector errors.
- Job detail: latest available pre-run/post-run size and delta, clearly indicating
  missing or approximate measurements.

Proposed warning defaults are less than 15% available space and critical below
5%, with configurable absolute-byte thresholds and inode alerts. These are
notifications, not automatic sync cancellation or dataset quota changes. Keep
last-good samples and label them stale after missed collection intervals. Make
sample intervals, retention and scan budgets configurable in Helm; initially
retain storage samples for 90 days with a later downsampling option.

## 10. Authentication and authorization

Use an established OIDC library and the provider's discovery document. For
browser login, use Authorization Code with PKCE (S256), state and nonce checks,
strict configured redirect URIs and HTTPS. Validate issuer, signature, audience,
expiry and authorized algorithms, and support JWKS rotation safely.

Browser sessions:

- Use an opaque, secure, HttpOnly, SameSite cookie with server-side session state
  in PostgreSQL. Do not store access/refresh tokens in browser localStorage.
- Protect state-changing cookie-authenticated requests with CSRF controls.
- Keep OIDC client credentials in Kubernetes Secrets and provider tokens encrypted
  if they must be stored. Session identifiers are hashed at rest.
- Support login, callback, session inspection, logout/revocation and session expiry.
  Provider logout support must follow discovery/provider capabilities.
- Define role/group refresh and session expiry behavior so removed access does
  not last indefinitely. Fail closed on invalid or expired identities.

Map authentik groups/claims to application permissions, using configurable names:

| Role | Capabilities |
| --- | --- |
| Viewer | See allowed repositories, status, run history and logs |
| Operator | Viewer access plus trigger enabled repositories in their scope |
| Administrator | All management-app scopes, audit/collector health and role configuration |

Require an explicit allowed identity/group mapping. Key identities by issuer and
subject, not mutable email addresses. Log visibility can be sensitive and must
use the same repository authorization as metadata. Recheck authorization when
opening/reopening streams; terminate or bound streams when sessions expire.

For programmatic clients, support IdP-issued access tokens with the expected
issuer, API audience and application scopes/roles. Configure authentik machine
clients/service accounts separately. Do not accept an ID token as a general API
access token or trust unsigned identity headers from an arbitrary reverse proxy.

A webapp-enabled install should require valid OIDC settings and fail closed;
retain the existing headless chart option rather than adding an anonymous admin
mode. A down IdP must not stop repository file serving or scheduled syncs.

## 11. API and UI contract

All UI data and actions must be available through `/api/v1`, documented in OpenAPI.
Use consistent error bodies, request IDs, cursor pagination, bounded page sizes,
UTC timestamps and stable identifiers. Apply identical RBAC checks for UI sessions
and machine access tokens.

| Endpoint | Purpose |
| --- | --- |
| GET /api/v1/me | Current identity, roles and permissions |
| GET /api/v1/repositories | Inventory, freshness, current run, trigger availability and latest storage summary |
| GET /api/v1/repositories/{id} | Safe configuration, schedule, last success and observation health |
| GET /api/v1/repositories/{id}/runs | Filterable history for one repository |
| GET /api/v1/repositories/{id}/storage | Latest usage breakdown and backing-storage capacity, scopes and timestamps |
| GET /api/v1/repositories/{id}/storage/history | Bounded/downsampled repository usage and capacity samples |
| GET /api/v1/storage-targets | Authorized NFS/PVC targets with shared-capacity grouping and latest statistics |
| GET /api/v1/storage-targets/{id}/history | Historical capacity and availability for an authorized target |
| POST /api/v1/repositories/{id}/sync | Submit an authorized, idempotent manual trigger |
| GET /api/v1/runs | Global active/history listing with repository, origin, result and time filters |
| GET /api/v1/runs/{id} | Job status, timings, attempts, actor and failure context |
| GET /api/v1/runs/{id}/events | State transitions and execution events |
| GET /api/v1/runs/{id}/logs | Paginated retained logs, selectable by attempt |
| GET /api/v1/runs/{id}/logs/stream | Resumable live SSE log delivery |
| GET /api/v1/runs/{id}/logs/download | Download retained logs |
| GET /api/v1/updates/stream | Authorized repository/run status updates |
| GET /api/v1/audit | Administrator-scoped audit listing |
| GET /healthz and /readyz | Minimal liveness and dependency readiness |

Use 401 for unauthenticated requests, 403 for disallowed actions, 404 without
leaking out-of-scope resource identities, 409 for conflicts, 422 for validation,
and 503 when a required control-plane dependency is unavailable. A durable 202
request can later become a failed dispatch; expose that state rather than losing
it behind an initial success response.

UI pages:

- **Repository overview:** searchable list/cards, type, package URL, last result,
  last successful sync, schedule, active Job, repository disk usage, backing-storage
  headroom and collector freshness.
- **Repository detail:** safe settings, history, current activity and a Trigger
  button shown only when enabled and authorized. Include usage/capacity details
  and history charts; return explicit disabled reasons.
- **Jobs:** active and past runs with pass/fail/pending states, duration, origin and
  actor. A failed attempt followed by a successful retry is one successful run
  with the earlier failure visible in its attempts.
- **Job detail:** timeline, attempts, image/runtime failure reasons and log viewer.
  Include follow/pause, attempt selection, copy/download and connection status.
- **Storage overview:** authorized storage targets, repository sizes, capacity,
  free-space/inode warnings, shared-volume grouping and measurement freshness.
- **Operational view:** controller health, stale inventory, archival gaps and
  database/retention indicators for authorized administrators.

Do not infer failure solely from log text. Do not display a healthy web-server
probe as proof that a mirror is current. Show unknown/stale data explicitly.
Provide accessible status labels, keyboard navigation and responsive layouts.

## 12. Helm, infrastructure and deployment

Introduce an optional `webapp.enabled` feature while preserving headless defaults.
Plan chart configuration for:

- Web/API and controller image references, resources, replicas and image-pull Secrets.
- Managed namespace/release scope and explicit repository catalog metadata.
- OIDC issuer, client ID, audience/group mappings and existing client/session
  Secret references. Never put credentials in the repository ConfigMap.
- Storage measurement enablement, capacity/scan intervals, helper resources,
  shared-capacity groups, sample retention and warning thresholds.
- External PostgreSQL connection settings and an existing credential Secret,
  TLS configuration, pool limits, retention and archival/spool settings.
- Management Service and optional standard Ingress. Supply a Traefik IngressRoute
  example for clusters using that CRD without requiring Traefik for all installs.
- SSE timeouts/buffering/connection limits appropriate to Traefik or NGINX ingress.
- Independent package URLs and management hostname; package clients need no
  management login unless separately configured by the operator.
- A controlled one-off Alembic migration Job before new application versions
  become ready. Never run racing migrations in every API replica.

Prefer an existing/operator-managed PostgreSQL instance with persistent storage,
backups and tested restoration. Do not silently install a database operator.
If an optional development database is packaged, distinguish it clearly from
production HA/backup requirements. Database readiness should fail cleanly without
putting existing package web servers into a restart loop.

RBAC separation:

- API Pods need PostgreSQL and IdP access; prefer no Kubernetes service-account
  token when the controller owns all Kubernetes operations.
- Controller: read catalog/CronJobs, list/watch/get managed Jobs/Pods/events,
  read pods/log and create approved sync Jobs in allowed namespaces. Grant cleanup
  permissions only if implementing managed cleanup. No Secret list/get, arbitrary
  exec, cluster-admin, or namespace creation for ordinary application operations.
- Sync Jobs and NGINX keep their existing restricted service accounts and mounts.
- Label filters are not Kubernetes RBAC boundaries. Document namespace isolation
  and the implications of namespace-scoped Job creation permission.

Use startup/readiness/liveness probes with distinct meanings. Enable network
policies, TLS, trusted proxy configuration, request/trigger rate limits, log-output
sanitization and application metrics appropriate to the actual deployment.
Database migrations, chart upgrades and vendored Flux chart copies need explicit
version/update procedures; an image push alone does not deploy new templates.

## 13. Migration, scaling and failure behavior

Migration should be opt-in and reversible:

1. Deploy PostgreSQL schema and the observer/controller in read-only discovery mode.
2. Import surviving Jobs/Pods and record when coverage begins.
3. Enable the OIDC-protected read-only UI and verify it against kubectl results.
4. Enable central manual triggering for selected repositories.
5. When central triggering is enabled, suppress that repository's legacy trigger
   Deployment/Service/RBAC to avoid two manual-control paths. Preserve the old
   service only in headless compatibility mode; do not route OIDC users through
   its shared static bearer token.
6. Roll out durable spool/archival and then enforce retention/cleanup settings.

Keep schema changes backward compatible through rolling updates where possible.
Use expand/migrate/contract migrations and test rollback with existing history.
Disabling the webapp must not delete mirror data or silently drop its database.

Start with one controller and one API replica. Scale API replicas independently
once sessions, idempotency and event replay are database-backed. Use database
leader election or partitioned claims for controller work and reconnection after
leadership changes. Bound concurrent log streams, Kubernetes requests, database
connections and manual syncs; respect NFS and upstream bandwidth limits.

Failure cases to handle explicitly include Kubernetes API outages, database
outages, IdP downtime/key rotation, controller restarts, lost submission responses,
Pod eviction, node loss, log rotation, full storage, missing registry Secrets,
NFS permission errors, missing repositories and GitOps policy changes mid-request.
A stale observer must not make the UI claim current state is healthy.

## 14. Delivery phases and acceptance criteria

### Feature priorities

Deliver these in dependency order across the phases below. The existing OIDC,
authorization, durable history and API requirements remain release requirements.

**Priority 1: operational visibility and safe manual control**

- **Structured progress:** emit versioned worker events for metadata download,
  package download, signature verification and cleanup, including last activity,
  transferred bytes and package counts when available. Store progress separately
  from raw logs and expose it through both API and UI. Show a percentage only
  when a reliable total is known; report unknown totals explicitly. These events
  must not contain credentials. Define the event contract in Phase 1, collect it
  in Phase 2 and present it in Phase 3.
- **Mirror health:** distinguish HTTP reachability, initial sync incomplete,
  active syncing, last sync failed, last successful sync and stale content.
  Preserve independent signals: an older successful mirror may remain usable
  after a failed update, but in-place publication means success history alone
  does not guarantee the currently served metadata is consistent. Make freshness
  thresholds configurable. Implement observation in Phase 2 and UI/API in Phase 3.
- **Overlap rejection:** implement Section 7's reject-without-queueing policy,
  conflict links and explicit lock-contention outcomes. Define the state contract
  in Phase 1 and verify scheduled/manual/external races in Phase 4.
- **Shared-storage awareness:** explicitly support `storage.subPath`. Scope
  package scans, retention state and spool attribution to the repository's
  selected directory, while measuring capacity at the shared filesystem level.
  Include both legacy volume-root layouts and subdirectories on one NFS export.
  Detect duplicate/overlapping repository roots; flag unsafe configurations and
  reject manual dispatch for affected repositories rather than inventing
  independent storage or lock ownership. Deliver this in Phases 1–3.

**Priority 2: explain changes and reduce operational effort**

- **Package-retention visibility:** show enabled state, configured grace period,
  observed pending file count/bytes, earliest expiry and files/bytes reclaimed
  per run. Explain that expiration is processed after a successful sync, rather
  than by a background timer. Measurements may be stale or unavailable. Keep
  package retention distinct from application log/history retention; reading its
  state must not delete files or advance timers.
- **Configuration traceability:** record chart version, resolved worker image
  digest and safe configuration hash per run. Show configuration awaiting its
  first successful sync separately from a successfully applied configuration.
  Preserve historical revisions without retaining Secret values.
- **Notifications:** optionally alert on failed syncs, stale mirrors, stalled
  activity and low storage. Make thresholds and destinations configurable,
  deduplicate repeated alerts into incidents, and send recovery notifications.
  Notification delivery failures must not change sync outcomes.

**Priority 3: stronger publication guarantees**

- **Mirror validation:** check current indexes reference existing package files
  and probe expected metadata through the published HTTP endpoint. Record the
  validation scope and result separately from download and web health status.
- **Atomic publication:** evaluate staging, validated promotion and rollback as
  a separate later design. Account for NFS behavior, extra storage, retained
  package URLs and APT/RPM metadata consistency before promising atomicity.

### Phase 1: Foundation and contracts — initial implementation complete locally

- [x] ~~Define stable repository/run IDs, catalog labels, state mapping and OpenAPI schema.~~
- [x] ~~Package separate API/controller processes in one application image, with locked Python/npm dependencies and generated TypeScript API models.~~
- [x] ~~Add SQLAlchemy/PostgreSQL connectivity and an explicit Alembic migration; avoid automatic schema creation in API workers.~~
- [x] ~~Test fresh-database migration, downgrade/re-upgrade and headless/enabled chart rendering locally.~~
- [x] ~~Include the app in the same repokiln chart behind top-level `webapp.enabled: false` by default.~~
- [x] ~~Move proxy configuration to top-level `proxy` for all sync Jobs; reject repository-specific overrides and keep credentials out of management/web/measurement Pods.~~
- [ ] Validate an upgrade/rollback with retained production-like history and multiple application versions; the first migration roundtrip is not that acceptance test.

Evidence: [application schema](../webapp/repokiln_app/db.py),
[migrations](../webapp/migrations/versions/0001_foundation.py),
[chart resources](../charts/repokiln/templates/webapp.yaml),
[chart regression tests](../tests/test_chart.py).

### Phase 2: Observation and durable history — implemented locally; cluster acceptance open

- [x] ~~Discover the release catalog and reconcile surviving Jobs into PostgreSQL using stable repository IDs and unique Job UIDs.~~
- [x] ~~Archive removed repositories, retain their history, distinguish attempts, and record observation freshness and history coverage start.~~
- [x] ~~Implement a polling controller and separate its process from ASGI workers; serialize controller ownership with a PostgreSQL advisory lock.~~
- [x] ~~Emit versioned worker stage events and expose the current observed stage separately from raw logs.~~
- [x] ~~Add read-only NFS/PVC measurement Job templates for five-minute capacity samples and hourly published-directory scans.~~
- [x] ~~Support `storage.subPath`, group configured shared exports/claims without summing capacity, and reject manual dispatch for detected overlapping content roots.~~
- [x] ~~Test hard-link deduplication, symlink exclusion, measurement failure handling, last-good samples, and exclusion of measurement Jobs from sync history/busy checks.~~
- [x] ~~Implement watches, durable resource-version checkpoints, reconnect/backoff and expired-watch recovery alongside periodic full reconciliation.~~
- [x] ~~Add measured verification byte/package totals when available, durable progress events and last-activity/stall reporting; do not invent download percentages.~~
- [x] ~~Persist configuration revision snapshots and strengthen resource ownership verification, including external Job classification.~~
- [x] ~~Refresh storage after successful/failed runs, detect changes during scans, attribute staging/spool usage, and coordinate scans across a shared storage target.~~
- [x] ~~Add explicit `storage.capacityGroup` overrides and attributed retention/spool/staging measurements.~~
- [ ] Add PVC UID/quota sources and the remaining sparse-file, nested-mount, independent-quota and large-tree acceptance tests.
- [ ] Acceptance in a real cluster: scheduled/external runs import once, retries group correctly, reconciliation recovers after controller restarts, and idle NFS/PVC measurements remain accurate and fresh.

Evidence: [controller](../webapp/repokiln_app/controller.py),
[storage collector](../webapp/repokiln_app/measure.py),
[integration fixtures](../webapp/tests/test_application.py),
[measurement templates](../charts/repokiln/templates/measurements.yaml).

### Phase 3: OIDC and web application — implemented locally; IdP acceptance open

- [x] ~~Implement OIDC Authorization Code login with PKCE, hashed opaque database sessions, secure cookies, CSRF checks and local logout/revocation.~~
- [x] ~~Implement group/repository-scoped permissions and signed machine access tokens with a distinct API audience.~~
- [x] ~~Build React repository overview/detail, archived filtering, sync history, attempt detail, progress and log views using the FastAPI contract.~~
- [x] ~~Expose repository usage, client-visible filesystem capacity, timestamps and stale/unavailable indicators; display unmeasured HTTP health and unverified publication consistency explicitly.~~
- [x] ~~Test token issuer/audience/signature/expiry, session CSRF/logout, scoped access, and browser sign-in/navigation fixtures locally.~~
- [ ] Validate login, group mapping, JWKS rotation, logout and session expiry against live authentik; provider exchange is currently mocked in tests.
- [x] ~~Add storage-target UI, labeled filtering and signed stable cursor pagination.~~
- [x] ~~Replace the original usage/capacity history charts with current-only storage
  views at user request; retain internal measurements for fallback/API compatibility.~~
- [x] ~~Add the remaining scoped storage-target history/status-update APIs and configuration revision comparisons.~~
- [ ] Acceptance: verify UI/API values against live Kubernetes and storage, including expired sessions during long streams and removal of IdP access.

Evidence: [authentication](../webapp/repokiln_app/auth.py),
[API](../webapp/repokiln_app/api.py),
[frontend](../webapp/frontend/src/main.tsx),
[auth tests](../webapp/tests/test_auth.py),
[browser tests](../webapp/frontend/tests/dashboard.spec.ts).

### Phase 4: Central manual triggering — core implemented and tested locally

- [x] ~~Persist accepted requests and audit events, reserve one active request per repository transactionally, and enforce idempotency.~~
- [x] ~~Reject known pending/running/reserved overlaps with 409 instead of queueing; fail closed when controller observations are stale.~~
- [x] ~~Recheck live Jobs and repository policy at dispatch; permanently reject an accepted request if a conflict appears before creation.~~
- [x] ~~Use deterministic Job names and recover a lost creation response without creating a second Job.~~
- [x] ~~Enforce trigger policy and operator permissions server-side, clone approved CronJob settings, and exclude measurement Jobs from busy checks.~~
- [x] ~~Return worker exit code 75 for lock contention and attach a FailJob policy to application-created Jobs so a lock race cannot become a later retry sync.~~
- [x] ~~Test concurrent PostgreSQL submissions, idempotent retries, disabled policy, stale observations, changed configuration and lost-create-response recovery.~~
- [x] ~~Add conflict-run navigation for overlap responses and request-ID context on audit/dispatch transitions.~~
- [ ] Acceptance in a real cluster: scheduled/API/external races cannot write concurrently, an overlap never starts automatically later, and restart/outage recovery preserves accepted request outcomes.
- [ ] Exercise PostgreSQL/Kubernetes outages and GitOps policy changes during actual dispatch and rollouts, beyond local fake-Kubernetes tests.

Evidence: [trigger endpoint](../webapp/repokiln_app/api.py),
[dispatcher](../webapp/repokiln_app/controller.py),
[worker lock handling](../worker/sync-repository.py),
[concurrency/recovery tests](../webapp/tests/test_application.py).

### Phase 5: Live logs and archival — implemented locally; failure/load acceptance open

- [x] ~~Persist redacted, bounded PostgreSQL log chunks with attempt identity and timestamp/occurrence replay cursors.~~
- [x] ~~Deliver authenticated SSE with chunk IDs, heartbeats, reconnect support and bounded connection lifetimes; expose retained-log download and attempt selection.~~
- [x] ~~Track pending/streaming/complete/partial/unavailable/expired log status and enforce configurable log/history/audit retention.~~
- [x] ~~Test duplicate timestamps, nanosecond ordering, redaction, retained logs after simulated Pod deletion, partial collection and per-Job collection error isolation.~~
- [x] ~~Implement checksummed/compressed chunks and a log-polling fallback. Previous-container/rotation gap acceptance remains below.~~
- [x] ~~Implement the persistent redacted worker spool, bounded storage, acknowledgement and scoped cleanup described in Section 8.~~
- [ ] Add replay notification optimizations and partitioning only after measuring database load; PostgreSQL rows remain authoritative.
- [ ] Acceptance: measure the five-second live-log latency target through ingress, verify replay across API replicas, and recover spooled logs after collector/database outages.
- [ ] Demonstrate unavoidable log-loss cases visibly without claiming lossless archival.

### Phase 6: Deployment hardening and rollout — local packaging verified; production acceptance open

- [x] ~~Build worker/application images and verify the API image runs with a read-only root, serves the frontend, checks database readiness and rejects unauthenticated data access.~~
- [x] ~~Render optional app, migration hook, namespace-scoped RBAC, separate API/controller identities and read-only measurement workloads.~~
- [x] ~~Test global-proxy credential isolation and headless/management chart behavior; update and render the local vendored Flux chart/values.~~
- [x] ~~Run local PostgreSQL integration, worker/chart regression and browser workflow tests; scan reviewable source for secrets.~~
- [ ] Validate Traefik and NGINX streaming/timeouts/TLS, live authentik, least-privilege RBAC and environment-specific network policies.
- [x] ~~Support separate migration/runtime database credentials, per-actor mutation limits, bounded SSE connections, metrics and startup/controller health checks; operator database grants remain deployment configuration.~~
- [ ] Exercise backup/restore, compatible schema upgrades, API/controller restarts, node loss, full storage and permission failures under production-like load.
- [ ] Verify disabling the app preserves mirror files, scheduled downloads and database history, then perform a controlled opt-in rollout.
- [ ] Validate the remaining storage acceptance matrix, bounded database/spool growth and multi-replica replay before declaring production readiness.

### Phase 7: Optional private-download credentials — implemented and locally exercised

Local evidence: real HTTPS Basic/managed authorization, HEAD/Range, symlink confinement,
expiry/revocation, backend-outage denial, APT installation and signed DNF downloads.
Remaining items below include live ingress/rollout and concurrency acceptance.

- [x] ~~Implement per-repository `access.enabled: true/false`, default false, independently of mirror/hosted content mode.~~
- [x] ~~Add Secret-backed NGINX Basic authentication over HTTPS with public/headless compatibility and no management-backend dependency.~~
- [ ] Test enabled/disabled behavior, metadata/package protection, missing/invalid Secret handling, rotation, path confinement and direct-Service bypass prevention.
- [x] ~~Optionally add webapp-managed, repository-scoped read tokens, internal authorization subrequests, expiry/revocation and credential-management UI/API.~~
- [ ] Acceptance: real APT/DNF clients work with credentials; invalid/missing credentials are rejected when enabled; disabling authentication intentionally makes downloads unrestricted; backend failures never make an enabled private repo public.

### Phase 8: Hosted custom packages — implemented and locally exercised

- [x] ~~Introduce mirror/hosted mode selection, package inventory and scoped upload/publication permissions.~~
- [x] ~~Start with custom Debian `.deb` uploads from GitLab CI, validated staging, signed APT metadata and tracked publication Jobs.~~
- [x] ~~Implement staged signed publication generations, package grace-period
  retention, retained-generation restore and Secret-backed signing-key configuration.~~
- [ ] Validate production signing-key rotation/escrow and NFS promotion/client-cache
  behavior under concurrent readers and failures.
- [x] ~~Extend to RPM uploads, signature policy and generated RPM metadata after the APT publication path is accepted.~~
- [ ] Acceptance: uploads cannot escape staging, read credentials cannot publish, publication overlaps are rejected, and package-manager clients see complete verifiable generations.

Use unit tests for state transitions, authorization, redaction and idempotency;
PostgreSQL integration tests for transactions/migrations and dispatch recovery;
Kubernetes integration tests for Jobs, watches, logs and locks; and browser tests
for login, inventory, trigger, history and live-log workflows. Include both APT
and RPM runs and a small synthetic sync fixture so tests do not download full
production mirrors. Checked items describe implemented/local verification only;
they do not mark outstanding live-cluster or production acceptance complete.

## 15. Decisions to confirm before production rollout

The proposed defaults above are actionable. Confirm deployment-specific settings
before production rollout:

- Management hostname/TLS, authentik issuer/client configuration, API audience,
  allowed groups and repository-level role mappings.
- PostgreSQL provider/version/storage, backup policy, encryption key custody and
  retention/log-volume limits.
- Managed namespace/release scope and whether multi-cluster support is a later phase.
- Storage scan budgets, warning thresholds, shared filesystem grouping and whether
  exact NAS-side quota/pool reporting is needed beyond client-visible capacity.
- Acceptable log-loss window before persistent spooling is enabled, and who can
  access potentially sensitive historical logs.
- Ownership of Helm versus vendored Flux chart updates and the legacy-trigger
  migration window.
- Which repositories enable `access.enabled`, Secret-backed versus managed-token
  credentials, credential administrator scopes, rotation/revocation expectations
  and acceptable authorization-service dependency.
- Hosted package formats/suites, publisher identities, signing-key custody,
  duplicate/version policy, publication storage budget and rollback requirements.

## 16. Optional private repositories and download credentials — implemented; rollout acceptance open

The chart implements Basic and managed-token modes. Authentication remains
optional for each repository, with an explicit boolean independent of whether it
mirrors an upstream or hosts custom packages. Existing repositories remain public
unless their access restriction is explicitly enabled. A hosted/internal repo is
not automatically private merely because of its name or content source.

### 16.1 Configuration and enable/disable behavior

Supported values (merge with ordinary repository/storage settings):

```yaml
repositories:
  - name: internal-debian
    # Existing mirror settings/storage omitted in this example.
    access:
      enabled: false # Default: no download credentials required.
      mode: basic    # or managedTokens when the application is enabled.
      existingSecret: internal-debian-readers
      realm: Private package repository
```

- [x] ~~`access.enabled: false`: do not render authentication directives, credential
  mounts or authorization dependencies. Downloads are intentionally unrestricted;
  an unused mode/Secret reference must not make the server require credentials.~~
- [x] ~~`access.enabled: true`: require authentication for repository metadata,
  indexes, directory listings and package bodies, including HEAD and Range requests.~~
- [x] ~~When enabled, validate mode/required Secret references and HTTPS configuration.
  Missing/invalid credentials or an unavailable authorization service must fail
  closed; never silently fall back to public serving.~~
- [x] ~~Default access restriction to false for compatibility. Expose desired access
  and enforcement observation separately in UI/API; an unrestricted hosted
  repository is not described as credential-protected.~~
- [x] ~~Keep this boolean separate from `webapp.enabled`, `trigger.enabled`, global
  sync `proxy` and package signing. None of those settings grant download access.~~
- [x] ~~Keep desired policy in Helm/GitOps. The webapp may manage credentials within
  that policy, but cannot override a chart-disabled restriction silently.~~
- [ ] Enabling/disabling requires a documented rollout: verify all serving Pods and
  routes enforce the new policy before reporting it active. When transitioning
  from public to private, block external traffic during rollout if necessary to
  prevent old public Pods from remaining reachable. Disabling intentionally makes
  subsequent requests public; keep credential records/Secrets for explicit reuse
  or revocation rather than deleting them implicitly.

### 16.2 Separate access planes and permissions

| Plane | Authentication | Authorization |
| --- | --- | --- |
| Management UI/API | Existing browser OIDC or validated IdP API access token | Existing scoped viewer/operator/admin permissions, extended with explicit credential administration |
| Package downloads | Basic-compatible noninteractive credentials over HTTPS | Read access to the specific repository; no upload, publication or trigger capability |
| Package upload/publication | OIDC-authorized publisher or scoped CI machine credential | Explicit upload/publish permission for selected hosted repositories |

- [x] ~~Keep download credentials, publisher credentials, OIDC client secrets,
  upstream/proxy credentials and signing keys separate. Never reuse a user's IdP
  password or the legacy trigger bearer token as a package-download password.~~
- [x] ~~Do not redirect APT/DNF to interactive authentik login. Clients must receive
  machine-readable authentication responses, not a successful HTML login page.~~
- [x] ~~Permission to operate syncs or view logs does not automatically grant package
  upload, signing-key access or creation of download credentials.~~
- [x] ~~Allow access restrictions on existing upstream mirrors as well as hosted
  custom-package repositories; authentication does not require a custom publisher.~~

### 16.3 First delivery: Secret-backed NGINX credentials

Use the existing per-repository NGINX server as the enforcement point, so both
Ingress and direct ClusterIP access are protected. An ingress-only login rule
would leave other routes to the Service outside that protection.

- [x] ~~For enabled `basic` mode, mount a release-namespace Secret containing an
  `htpasswd` file into that repository's NGINX Pod read-only. Configure
  `auth_basic` and `auth_basic_user_file`; never put passwords or hashes in the
  repository ConfigMap, catalog, rendered Helm values or logs.~~
- [x] ~~Use one Secret per repository initially; multiple named machine accounts
  may be present. Validate supported strong password-hash formats against the
  actual NGINX image; reject plaintext and weak legacy hashes. Secrets/password
  files still require normal Kubernetes access controls even when values are hashed.~~
- [x] ~~Invalid/missing credentials return 401 with a Basic challenge. Authenticate
  metadata and files equally; leave only a minimal `/healthz` probe unauthenticated,
  without exposing inventory or storage details.~~
- [ ] Restrict downloads to GET/HEAD, confine paths to the approved published root,
  prevent traversal/symlink escapes and isolate repositories on shared NFS/PVCs.
- [ ] Require HTTPS on every supported client-facing route and avoid forwarding
  credentials to untrusted redirect targets. Define the trusted in-cluster path
  and network policies when TLS terminates at ingress.
- [x] ~~Mount this Secret only into the required NGINX Pod, never sync workers,
  measurement helpers, API/controller Pods or publication workers.~~
- [ ] Document account creation/removal and hash-file rotation. Secret projection
  and reload/rollout delays must be bounded and tested; verify new serving Pods
  use the new credentials before declaring revocation effective.
- [x] ~~Keep public and Secret-backed private downloads independent of the management
  app/PostgreSQL. A failure of those services must not interrupt these modes.~~
- [x] ~~Support `webapp.enabled: false` with `access.enabled: true, mode: basic`;
  basic private downloads must work in headless installs.~~
- [x] ~~When moving from managed tokens to headless operation, first migrate to
  independent Secret-backed credentials (or explicitly disable access restriction).
  Reject disabling the required backend while managed protection remains enabled;
  never remove authentication implicitly when switching `webapp.enabled` off.~~

### 16.4 Optional delivery: webapp-managed read tokens

This mode adds per-machine expiry, repository scopes and individual revocation.
It is opt-in and depends on the authorization service and PostgreSQL. It does
not replace Secret-backed mode for operators who need independent downloads.

- [x] ~~Mint a cryptographically random high-entropy read secret, shown only once.
  Use a public token ID as the Basic username and the secret as its password so
  APT/DNF can authenticate without custom token-refresh plugins.~~
- [x] ~~Store only an approved verifier/digest, never recoverable plaintext. Define
  constant-time verification, any server-side pepper and key backup/rotation
  requirements before implementing token storage.~~
- [x] ~~Persist token ID, display name, actor, repository scopes, created/expiry/
  revoked timestamps and explicit download/publish purpose in `credentials`;
  migration 0004 adds Helm ownership without exposing credential values.~~
- [x] ~~Add scoped management endpoints to list/create/revoke credentials and a UI
  that reveals a secret only at creation. Lists/audit/history must never return it.~~
- [x] ~~NGINX authenticates with an internal `auth_request` subrequest to the backend,
  then serves files directly; package bytes never pass through FastAPI/PostgreSQL.
  Verify required NGINX modules in the shipped image before enabling the mode.~~
- [x] ~~Authenticate the NGINX-to-authorizer caller and bind it to the configured
  repository. Do not trust client-supplied repository IDs or original-URI headers.
  Keep authorization endpoints internal and enforce network boundaries.~~
- [x] ~~Reject invalid/expired/revoked credentials and valid credentials without the
  requested repository scope. Return 401/403 appropriately, and a fail-closed
  service error for authorization/database outages rather than an OIDC redirect.~~
- [x] ~~Reject chart configuration enabling managed-token protection without its
  required backend. Never permit enabled managed auth to fall back to Basic/public
  after an outage. An IdP outage need not invalidate otherwise valid read tokens;
  management login and repository token verification have different dependencies.~~
- [x] ~~Start without positive authorization caching. If added later, bound and
  document its revocation delay and isolate cache keys by repository and token.
  Revocation blocks subsequent requests; it cannot recall bytes already delivered
  or guarantee termination of an in-flight authorized download.~~
- [ ] Rate-limit authentication attempts, bound authorization timeouts/connection
  pools, redact Authorization headers everywhere and avoid per-file database audit
  writes. Audit credential lifecycle changes and aggregate download access safely.

Implemented management API additions:

| Endpoint | Purpose |
| --- | --- |
| GET /api/v1/repositories/{id}/access | Desired/effective restriction, mode, observation status and enforcement errors; no credential values |
| GET /api/v1/download-credentials | Authorized token metadata/scopes only |
| POST /api/v1/download-credentials | Create an authorized scoped credential; return secret once |
| POST /api/v1/download-credentials/{id}/revoke | Revoke a credential within the actor's administration scope |

### 16.5 Package-manager client configuration

- [ ] Generate instructions using the real repository URL and public verification
  key. Do not embed credentials in source URLs, public ConfigMaps or shell history.
- [x] ~~For Debian/Ubuntu, use root-owned mode-0600
  `/etc/apt/auth.conf.d/<repository>.conf`, for example:~~

  ```text
  machine https://packages.example.com
  login machine-token-id
  password REPLACE_WITH_READ_SECRET
  ```

- [x] ~~For DNF, document repository `username`/`password` settings and restrictive
  permissions on the credential-bearing configuration. Keep TLS and package
  signature verification enabled.~~
- [x] ~~Support GitLab CI/automation through separately scoped publishing credentials;
  a read-only APT/DNF credential must never permit uploads or publication.~~
- [x] ~~Explain signing-key bootstrap and rotation separately from authentication:
  possession of a public signing key verifies authenticity but grants no read access.~~

### 16.6 Acceptance and delivery order

Secret-backed and managed modes have local chart/API and real HTTPS checks.
External ingress, rollout and shared-storage acceptance remain environment-specific.

- [ ] Test the boolean matrix: omitted/false permits ordinary credential-free access;
  true rejects missing/invalid credentials; switching it off intentionally removes
  enforcement; switching it on does not leave a public route during rollout.
- [ ] Exercise real APT/DNF update/install, metadata/package GET/HEAD/Range, large
  downloads and simultaneous readers while syncing/publishing.
- [ ] Verify direct Service, ingress, encoded paths, redirects and symlinks cannot
  bypass authentication or reach another repository's files.
- [ ] Test missing Secrets, unsupported hashes, Secret rotation, token expiry and
  revocation, unauthorized scope, auth-backend/DB outages and bounded cache delays.
- [x] ~~Verify cross-repository authorization, token-management permissions, secret
  redaction, non-disclosure on list/error/audit endpoints and no OIDC login redirects.~~
- [x] ~~Verify public/headless installs and global sync proxies retain their existing
  behavior; neither private access mode changes upstream sync credentials.~~

## 17. Hosted repositories for custom packages — implemented; production acceptance open

Hosted content and access restriction are separate dimensions. A repository can
mirror an upstream with credentials enabled, or host custom packages with
credentials disabled. Initial delivery targets Debian 13 `.deb` packages from
GitLab CI; add RPM publishing after the APT path is accepted.

Supported values (alongside ordinary storage/ingress settings):

```yaml
repositories:
  - name: internal-debian
    mode: hosted # mirror remains the default for existing repos
    type: apt
    apt:
      suites: [trixie]
      components: [main]
      architectures: [amd64]
      source: false
    access:
      enabled: true # false permits downloads without credentials
      mode: basic
      existingSecret: internal-debian-readers
    publishing:
      enabled: true
      signingSecret: internal-debian-signing
```

- [x] ~~Extend schema/catalog/controller to distinguish mirror sync runs from hosted
  publication runs. Hosted repos do not run debmirror/repokiln cleanup against
  custom content and do not require upstream host/baseurl settings.~~
- [x] ~~Add repository-scoped upload/publication endpoints and explicit publisher
  permissions, with independent GitLab CI machine credentials, idempotency and
  append-only audit records. Neither download credentials nor sync-operator roles
  automatically permit publishing.~~
- [x] ~~Stream uploads to a dedicated intake component restricted to the repository's
  staging directory; keep the general API free of arbitrary mirror write mounts.
  Package bytes stay on NFS/PVC, not in PostgreSQL. Reject arbitrary filesystem
  paths, oversized requests, malformed packages and unapproved architectures.~~
- [x] ~~Record immutable artifact identity, checksum, package name/version/architecture,
  size, uploader, upload state and publication associations in PostgreSQL. Define
  duplicate/version replacement rules; initially reject a different file with an
  already accepted package identity instead of overwriting published content.~~
- [x] ~~Run validation and publication in approved Jobs with bounded resources.
  Inspect packages without executing install scripts; define sandboxing and scan
  policy for untrusted metadata. Do not accept commands or image choices in uploads.~~
- [x] ~~Generate APT Packages/Release/InRelease and detached signatures using reviewed
  repository tooling. Start with binary packages; source publishing is a separate
  explicitly supported feature, not implied by accepting `.deb` files.~~
- [x] ~~Mount signing credentials only into publication workers. Never place private
  keys in values, package trees, API responses, logs or the download credential
  Secret. Specify encrypted-key unlocking, custody, backup, rotation and public-key
  distribution; consider a separate signer if stronger isolation is required.~~
- [x] ~~Stage a complete immutable publication generation, verify metadata checksums,
  signatures and referenced artifacts, then promote through a tested publication
  mechanism. Verify NFS rename/symlink and client-cache behavior before claiming
  transactional publication. Failed validation must preserve the prior generation.~~
- [x] ~~Serialize publication/removal/retention against the repository writer lock;
  reject overlapping manual publish operations rather than queue them implicitly.
  Preserve old package URLs for the configured grace period and retain rollback
  generations according to an explicit storage budget.~~
- [x] ~~Add package inventory, upload/publication history, generation status and
  authorized removal/promotion UI/API. Package removal means a new publication,
  not immediate deletion of a file still referenced by an active generation.~~
- [x] ~~Attribute staging, published generations, retained packages and signing/spool
  overhead correctly in storage reporting. Respect shared NFS/PVC subdirectories.~~
- [x] ~~Add RPM intake, signature requirements, createrepo_c metadata generation and
  optional repository-metadata signing after the Debian acceptance suite passes.~~
- [ ] Acceptance: a CI-published custom package installs through real APT/DNF with
  trusted signatures and optional read credentials; failed/overlapping publication
  cannot corrupt the current generation; read credentials cannot upload; traversal,
  duplicate conflicts, full disk, key rotation and interrupted promotion are tested.

## References

- [FastAPI response streaming](https://fastapi.tiangolo.com/advanced/custom-response/)
- [authentik OAuth2/OIDC provider](https://docs.goauthentik.io/add-secure-apps/providers/oauth2/)
- [OAuth 2.0 security best current practice](https://www.rfc-editor.org/rfc/rfc9700.html)
- [Kubernetes API list/watch semantics](https://kubernetes.io/docs/reference/using-api/api-concepts/)
- [Kubernetes logging architecture and retention limits](https://kubernetes.io/docs/concepts/cluster-administration/logging/)
- [PostgreSQL partitioning](https://www.postgresql.org/docs/current/ddl-partitioning.html)
- [Flux Git-backed Helm chart reconciliation](https://fluxcd.io/flux/components/source/helmcharts/)
- [Python filesystem statistics](https://docs.python.org/3/library/os.html#os.statvfs)
- [Kubernetes persistent volume capacity](https://kubernetes.io/docs/concepts/storage/persistent-volumes/)

- [NGINX Basic authentication](https://nginx.org/en/docs/http/ngx_http_auth_basic_module.html)
- [NGINX authorization subrequests](https://nginx.org/en/docs/http/ngx_http_auth_request_module.html)
- [APT credential files](https://manpages.debian.org/trixie/apt/apt_auth.conf.5.en.html)
- [DNF repository credentials](https://dnf.readthedocs.io/en/stable/conf_ref.html)
- [Debian archive signing](https://wiki.debian.org/SecureApt)
- [RPM repository metadata tooling](https://github.com/rpm-software-management/createrepo_c)

## 18. Local delivery evidence and remaining acceptance

Latest full backend/worker check: 59 PostgreSQL integration tests and 46 worker/
chart tests passed. Subsequent UI releases passed the production build and all
8 browser workflows. Tagged worker/application images and the OCI Helm chart
have been published, and the vendored Flux release is healthy in the test cluster.
Source scan reports no detected secrets. A disposable PostgreSQL `pg_dump`/
`pg_restore` smoke test preserves run history, compressed logs/checksums and
credential verifiers; this does not replace production disaster-recovery testing.

The implementation includes migrations `0001`–`0004`, private/headless and hosted
Helm examples, disposable PostgreSQL integration, browser fixtures, signed APT/RPM
publication smoke scripts and HTTPS NGINX/managed-authorizer tests. Real APT
installed the test package in an isolated root; DNF verified signed package and
repository metadata. No private fixture signing keys are shipped.

- [x] ~~Keep validation runs separate from successful sync freshness and show
  promotion separately when subsequent publication maintenance fails.~~
- [x] ~~Add immutable manifest garbage collection after Job expiry, scoped spool
  receipts, streaming intake limits and package-inventory pagination.~~
- [ ] Validate complete production backup/restore, retained-history multi-version
  migration rollback, old-generation recovery and signing-key escrow together.
- [ ] Run live authentik/JWKS rotation, Traefik/NGINX SSE, real Kubernetes watch/
  restart/race and NFS client-cache tests with deployment-specific network policy.
- [ ] Exercise node loss, full filesystem, quota/permission changes, large trees,
  many simultaneous readers, API replicas and measured latency/database growth.
- [ ] Consider PVC UID/quota discovery, previous-container log recovery, database
  partitioning and controller sharding after workload measurement. Current storage
  grouping is configured identity, not proof of physical-disk or quota identity.

Operational bounds: one installation scope, 5,000 non-retired artifacts per hosted
publication, bounded per-upload/concurrent intake, bounded spool and scan budgets.
Staging can contain orphan blobs after an interrupted API/database transaction;
monitor its capacity and reconcile against inventory before manual reclamation.
Automatic hosted generations do not change ordinary mirror in-place semantics.

## 19. Optional OIDC and local administrator login

- [x] ~~Default to local administrator login when the application is enabled; make
  OIDC independently optional and permit both login methods together.~~
- [x] ~~Bootstrap username `admin` with a unique generated or existing-Secret
  password, never a universal password. Require a first-login password change.~~
- [x] ~~Persist salted scrypt password hashes, shared lockout state and local
  sessions in PostgreSQL; apply HTTPS cookies, CSRF checks and audit records.~~
- [x] ~~Expose local login/password-change UI, revoke sessions on password change
  or recovery, reject local sessions when disabled and document operator recovery.~~
- [x] ~~Add migration `0003`, Helm schema/Secret isolation tests and local-only
  API/browser coverage, while retaining OIDC-only configuration support.~~

Local account settings: `webapp.localAdmin.enabled: true`, username `admin`,
`webapp.oidc.enabled: false`; `webapp.auth.existingSecret` optionally supplies
`SESSION_SECRET` and `LOCAL_ADMIN_PASSWORD`. Generated Secrets are retained.
See [the application guide](../webapp/README.md) for GitOps, upgrade and recovery.

## 20. Storage display refinement

The Storage page and repository detail now show only the latest available usage
and capacity samples, with timestamps and stale/unavailable indicators. Historical
storage charts and navigation were removed from the UI at user request. Internal
measurement records remain available for last-good fallback and API compatibility.

## 21. Read-only Helm settings page

- [x] ~~Add disabled settings fields for proxy, deployment metadata, auth modes,
  ingress, resource limits, measurements/retention and scoped repository settings.~~
- [x] ~~Expose authenticated GET /api/v1/settings with explicit public field
  allowlists, URL credential scrubbing and no settings-write endpoint.~~
- [x] ~~Mount public Helm metadata only in the API, preserve worker-only proxy
  credential access, and test Secret omission and repository scoping.~~

## 22. Expandable settings and logo palette

- [x] ~~Make settings categories independent, initially collapsed disclosures with
  keyboard support; preserve open categories when values refresh.~~
- [x] ~~Apply logo charcoal/orange colors using shared CSS variables throughout
  the UI, retain semantic status colors and add the supplied logo to app branding.~~
- [x] ~~Verify category toggles, read-only fields and desktop/mobile layouts with
  browser checks and visual review.~~

## 23. Optional Helm credential bootstrap and unscheduled display

- [x] ~~Add per-repository opt-in Secret-backed download/publish credentials via
  an idempotent Helm hook, with explicit IDs, expiry and ownership.~~
- [x] ~~Lock Helm-managed credential controls in UI/API; preserve normal credential
  management when omitted and keep upload/publication operational.~~
- [x] ~~Support Secret rotation through a revision bump and revoke removed Helm
  credentials without changing API-issued credentials.~~
- [x] ~~Leave schedule displays blank when no schedule was configured; retain only
  the suspended internal Kubernetes publication template's required cron value.~~


## 24. Delivered login, theme and test-cluster rollout

- [x] ~~Simplify login to logo, repokiln Login, local fields and optional SSO; keep
  the Made by ChainFire Labs attribution unlinked.~~
- [x] ~~Apply Testbench's charcoal surfaces, orange controls/accents, semantic status
  palette, tables and dialogs to the authenticated application.~~
- [x] ~~Use white page titles on every page, including login.~~
- [x] ~~Show the package-derived application version bottom-left and linked
  copyright bottom-right as transparent overlays without a footer strip or blur.~~
- [x] ~~Verify desktop/mobile previews, build the production frontend and pass all
  eight browser workflows.~~
- [x] ~~Commit/push source, publish webapp 0.5.5 and chart 0.10.5, update the vendored
  Flux chart/image reference and verify the live login/dashboard titles and release.~~

## 25. Storage measurement follow-up — diagnosed, not fixed

- [x] ~~Investigate debian-13's Storage stale/unavailable warning: filesystem
  capacity checks succeed, but the most recent usage scan returned unavailable.~~
- [x] ~~Confirm last-good fallback: the prior complete scan counted approximately
  113 GiB across 68,848 package files; the latest scan lasted about four minutes,
  consistent with exhausting its 240-second scan budget.~~
- [ ] Distinguish timeout, permission, missing publication and transient I/O errors
  in measurement results instead of the current combined error message.
- [ ] Make the usage scan budget configurable through Helm, with appropriate Job
  deadlines, resource bounds and validation; measure NFS scan latency before tuning.
- [ ] Distinguish old successful data, failed latest measurement and a currently
  running scan in the UI, and make the next retry/measurement time understandable.
- [ ] Exercise a representative large NFS tree and recovery after a failed scan.

This diagnosis did not change measurement settings. It is not evidence that NFS
was offline, nor proof of the exact exception hidden by the generic error message.

## 26. Primary/replica repository distribution — first delivery implemented locally

### 26.1 Transport decision and OCIProxy reference

Use **replica-initiated pull with long polling**, rather than direct primary-push
file uploads or a long fixed polling interval. The primary decides which content
a replica may receive; the replica makes every cross-site connection.

The local OCIProxy implementation inspected for this design uses
`src/ociproxy/replication.py` (`PrimaryClient`, `ReplicaTail`) and
`src/ociproxy/api.py` (`internal_register`, `internal_changelog`, `internal_sync`)
in `/home/user/Projects/chainfirelabs/ociproxy`. Its public-v2 protocol:

- Registers each replica with a separate peer identity/token.
- Tails a durable changelog from a saved serial using HTTP requests that normally
  wait up to 25 seconds and return early on changes.
- Uses authenticated requests as liveness observations and reports applied cursors.
- Downloads manifests/blobs from the primary and retries/reconnects with backoff.
- Wakes connected long polls when an operator requests sync; that action does not
  initiate file-upload connections from the primary to replicas.
- Excludes accounts, credentials and private/local sources from public replication.

Adopt its connection pattern, not its OCI content semantics: APT/RPM replicas
must download and verify a complete selected repository generation before
activation. Lazy package fetches would make a supposedly complete replica depend
on primary availability. Private repokiln repositories may be explicitly assigned,
but require separately scoped replication permissions and local download access.

```mermaid
flowchart LR
    Internet[Upstream APT/RPM repositories] --> PrimarySync[Primary sync Jobs]
    PrimarySync --> Snapshot[Validated immutable repository snapshot]
    Operator[Primary UI: replica assignments] --> API[Primary API and durable change feed]
    Snapshot --> API
    Replica[Replica controller] -->|Outbound registration, heartbeat, long poll| API
    API -->|Assigned generations and events in HTTP responses| Replica
    Replica --> Worker[Local replication Job: download and verify]
    Snapshot -->|Authenticated file downloads initiated by replica| Worker
    Worker --> Stage[Replica staging on local NFS/PVC]
    Stage --> Promote[Validate and activate]
    Promote --> Web[Replica package server and local clients]
    Replica -->|Applied generation and progress acknowledgement| API
```

The diagram's file arrows describe data flow, not TCP connection initiation.
Only replicas need outbound HTTPS reachability to the primary. They need not
expose a replication receiver, and the primary must not call advertised replica
URLs. Primary outages do not stop replicas serving their last complete version.

### 26.2 Optional roles, enrollment and connected-replica inventory

- [x] ~~Add optional Helm roles `standalone` (default), `primary` and `replica` in
  the existing chart. Preserve today's headless, mirror and hosted deployments.~~
- [x] ~~Keep replicas in separate installations with their own PostgreSQL records,
  storage, ingress, local users/OIDC and download credentials. Never share the
  primary database or Kubernetes credentials between sites.~~
- [ ] Give each replica a stable installation/peer UUID, display name, site label,
  protocol version and per-peer machine credential stored in a Kubernetes Secret.
  Bind registration to that identity; a request-supplied name is not authority.
- [ ] Permit pre-enrollment using Helm Secret references; optionally issue a
  single-use expiring enrollment token through an authorized primary UI/API.
  New peers start pending or with zero assignments, never receive all repos.
- [x] ~~Support credential rotation, revocation and peer approval/disablement.
  Store credential verifiers only; never replicate accounts or user sessions.~~
- [ ] Persist registered/last-contact times, version/capabilities, reported free
  space, connection errors, applied generations and acknowledged feed cursors.
- [ ] Show every registered replica, including offline/disabled peers. Distinguish
  connected/idle, syncing, behind, offline, incompatible and error states. Define
  connected from a configurable recent authenticated contact, not an open socket
  count or a browser session. Show last seen and threshold explicitly.
- [x] ~~Replicas heartbeat independently of long file transfers; the primary shows
  last reported state and marks it stale if acknowledgements stop.~~

### 26.3 Repository selection with checkboxes

- [ ] Add a **Replicas** navigation page on the primary, plus a detail page for
  each replica showing connection health, current jobs, logs and storage reports.
- [ ] Present a checkbox matrix: rows are primary repositories, columns are
  replicas. Also provide searchable repository checkboxes in replica detail for
  larger installations; show type, source/publication mode and approximate size.
- [ ] Show desired assignment separately from actual delivery: checked/pending,
  transferring, validating, current, failed, offline and removed/stopped. A checked
  box means selected, not already copied. Show desired/applied generation and lag.
- [x] ~~Require an explicit Save/apply action; audit actor, old/new assignments and
  revision. Use optimistic concurrency to reject stale edits rather than silently
  overwrite another user's selection. Confirm changes that remove assignments.~~
- [ ] Support per-repository/per-replica scopes and a replication-administrator
  permission. Unapproved, archived or unauthorized entries are disabled/hidden.
  Checkbox state never substitutes for server-side authorization.
- [x] ~~On assignment, schedule initial delivery of the newest complete generation.
  On later successful upstream sync/publication, advertise a new generation only
  to assigned replicas. Failed primary syncs do not replace replica content.~~
- [ ] On unassignment, immediately revoke further manifest/file access for that
  repo and invalidate in-flight promotion authority. Retain existing replica files
  and serving state initially; expose **retained, no longer updating** clearly.
  Stop-serving and disk purge are separate, explicit actions with confirmation.
  Permission revocation cannot recall bytes a replica has already downloaded.
- [ ] Offer **Sync now** on assigned repositories/replicas: wake a long poll or
  persist a wake request for the next connection; report offline/pending truthfully.
  Reject overlapping manual replication attempts with HTTP 409 and a run link.
- [ ] Keep physical destination mounts/ingresses/resources in Helm. Allow runtime
  UI/API assignments in PostgreSQL by default when primary administration is
  enabled. Optional Helm-owned assignments are greyed out, like existing bootstrap
  credentials; reconcile removals/revisions and prohibit conflicting authorities.
- [x] ~~Define replica-local destination slots in Helm, with approved storage roots,
  ingress and allowed repository types. Map assignment to a compatible slot, or
  display **waiting for destination configuration**; never create arbitrary NFS
  mounts, PVCs, paths or ingresses from a primary-supplied payload.~~

### 26.4 Stable snapshots and safe content transfer

- [ ] Introduce immutable mirror snapshots on the primary before reliable
  replication: mirrored repositories currently publish in place, while hosted
  repositories already use generations. Do not expose a live mutable tree as a
  stable snapshot. Pin validated snapshots independently of the next upstream sync.
- [ ] Define a versioned manifest with repository/generation identity, parent or
  revision, normalized relative paths, lengths, SHA-256 checksums and metadata
  entrypoints. Stream/page large manifests; preserve upstream signatures verbatim.
- [ ] Preserve APT by-hash and still-supported package URLs, RPM metadata references
  and signing-key fingerprints. Replicas verify signatures with public trust keys;
  private signing keys remain solely at the primary publication boundary.
- [ ] Download missing/changed files into a repository-scoped staging generation
  using bounded parallelism, resumable range transfers and checksum validation.
  Reuse local immutable files/hardlinks only within compatible approved storage.
- [x] ~~Exclude Secrets, private signing keys, auth files, local configuration, logs,
  lock/retention control files and unfinished uploads from replication manifests.~~
- [ ] Verify file paths, limits, metadata signatures and every referenced package
  before promotion. Reject traversal, arbitrary URLs, symlinks and cross-repo
  references; stream package bytes to storage rather than PostgreSQL or API RAM.
- [ ] Activate a validated generation under the repository writer lock; preserve
  the previous serving version on interruption or validation failure. Test actual
  NFS rename/symlink/client-cache behavior before promising atomic publication.
- [ ] Preserve old referenced metadata/package URLs for the configured grace period.
  Do not immediately delete old packages because a newer generation was activated.
- [ ] Pin primary generations while valid replica transfers use them, with bounded
  leases and retention budgets so an offline replica cannot hold snapshots forever.
  If a lease/feed history expired, report it and rebootstrap from an available
  complete snapshot; never silently mix generations or mark partial data current.
- [x] ~~Assigned replica repos have one content authority: disable upstream sync and
  local publishing for that destination, while preserving independent unassigned
  local repositories. No multi-primary or replica-to-primary package merge in MVP.~~

### 26.5 Durable protocol, Jobs, API and observability

- [ ] Add PostgreSQL models for peers, credential verifiers, assignments/revisions,
  immutable manifests/generations, per-peer applied state, delivery attempts,
  leases, acknowledgements and an event/outbox feed with monotonic cursors.
- [ ] Commit generation/assignment events durably with their state changes before
  waking clients. Long polling is a notification optimization; reconciliation of
  desired versus applied state remains authoritative across lost notifications.
- [ ] Propose versioned endpoints under `/api/v1/replication`: registration,
  heartbeat, assigned catalog, changelog, generation manifests, scoped file fetch,
  progress/final acknowledgement, and peer/assignment management. Expose all UI
  functionality through authenticated documented APIs and generated client models.
- [ ] Scope every catalog, event and file request by authenticated peer plus current
  assignment. Peer cursors must advance across filtered events without leaking
  unauthorized repository details. Reject unsupported protocol versions clearly.
- [ ] Authenticate file bytes at their serving boundary: package-server shortcuts
  must not bypass peer/repository/generation authorization. Use TLS verification,
  optional custom CA/mTLS support, separate machine roles and bounded request limits.
- [ ] The replica controller consumes the feed and launches approved one-shot
  replication Jobs using local templates. Persist cursors and acknowledgements
  only after durable processing; acknowledge applied generations after activation.
- [ ] Track replication separately from upstream sync/publication, while reusing
  run/attempt/log/progress UX. A failed replica must not change primary sync success.
  Different replicas may transfer independently with global/per-target limits.
- [ ] Reject manual overlaps without a deferred manual run. Automatic reconciliation
  may retry failures with bounded exponential backoff and jitter, and converge to
  the latest desired generation after the active run finishes. Show superseded
  generations instead of queueing every historical version behind a slow replica.
- [ ] Show bytes/files transferred, reliable totals where known, last success,
  last error, retry time, throughput, desired/applied generation and storage usage.
  Keep heartbeat, transfer completion and publication success separate signals.
- [ ] Add replica lag/failure/offline/low-space incidents and recovery notifications,
  plus metrics and structured logs without credentials. Bound feed/history retention.
- [ ] Preserve trust separation: assigning a private repository transfers its
  content, not its users/download tokens; require replica-local access policy at
  least as restrictive as the primary unless an explicit authorized override exists.
- [ ] Do not forward global internet proxy credentials to peer connections by
  default. Configure peer-specific proxy/CA settings explicitly where needed.

### 26.6 Delivery order and acceptance

1. [ ] **Foundation:** peer enrollment/auth, replica inventory/liveness, roles,
   database migration and documented protocol; no package transfer yet.
2. [ ] **Assignments:** checkbox UI, scoped management APIs, desired/applied state,
   audit/conflict checks, approved destination slots and optional Helm ownership.
3. [ ] **Safe APT replication:** immutable primary mirror snapshot, initial and
   incremental transfer, signature/hash validation, activation, lease/retention
   recovery and local serving while disconnected. Include hosted APT generations.
4. [ ] **Automation:** durable long-poll feed, heartbeat/reconnect, automatic
   post-sync delivery, Sync now, Job/log/progress integration and outage recovery.
5. [ ] **RPM and scale:** preserve RPM signatures/metadata, large manifests/files,
   multiple replicas, bandwidth/concurrency controls and replica storage summaries.
6. [ ] **Acceptance:** test selection/unselection/revocation mid-transfer, disjoint
   per-peer scopes, simultaneous assignment edits, duplicate/lost events, cursor
   expiry, primary restore/identity change, replica restart, corrupt/interrupted
   downloads, unavailable snapshots, full disk and NFS/cache behavior. Real APT/DNF
   clients must install from a replica with the primary unreachable. Existing
   downloads must work during promotion, and no partial version may appear current.

Direct primary-initiated package push, relay chains, multi-primary writes, dynamic
Kubernetes provisioning from UI payloads and lazy on-demand package caching are
explicitly outside this first replication release. Add a push transport only if a
real network restriction prevents replicas from reaching the primary; reuse the
same assignments, manifests and verification rules rather than a second data model.


## 27. Replication implementation checkpoint

Implemented locally for webapp **0.6.0**, worker **0.9.0**, chart **0.11.0**.
These artifacts are published for the Flux rollout. Replication remains optional
and defaults to standalone until primary/replica roles and peers are configured.
Publishing/deploying the capability does not establish multi-cluster acceptance.

- [x] ~~Migration 0005 adds durable peers, assignment revisions, replica desired/
  applied state and structured audit details without storing plaintext peer tokens.~~
- [x] ~~Add installation-administrator enrollment, one-time credentials, rotation,
  disablement, scoped catalog/content APIs and 25-second replica-initiated polling.~~
- [x] ~~Show enrolled/connected/offline peers, compatible destination checkboxes,
  explicit assignment saves/conflicts, desired/applied generations, progress and
  links to jobs/logs on each replica.~~
- [x] ~~Create separate snapshot/replication Runs and approved one-shot Kubernetes
  Job templates; reuse history, attempts, bounded progress and log collection.~~
- [x] ~~Copy the primary's published tree under the writer lock into an immutable
  completed snapshot. Only snapshots from successful Jobs are advertised.~~
- [x] ~~Validate signed APT metadata, package/index checksums and configured trust;
  require trusted RPM package signatures. Preserve metadata/signatures verbatim.~~
- [x] ~~Reuse identical complete files, stage and validate downloads before switching
  the replica's published generation, retain prior content on failure/revocation,
  and preserve old package URLs through a grace period.~~
- [x] ~~Require explicit assignment and a protected compatible destination for
  private source repositories. Keep client download credentials/signing keys local;
  check assignment on every content request and again before activation.~~
- [x] ~~Add role/schema validation, isolated gateway credentials and NetworkPolicy,
  read-only gateway mounts, no Kubernetes tokens in transfer/gateway Pods, custom
  CA support and no inherited internet proxy on peer connections.~~
- [x] ~~Add primary/private-replica Helm examples and an operator/API guide in
  [webapp/REPLICATION.md](../webapp/REPLICATION.md).~~

Initial implementation choices superseding parts of the design above:

- Use a deterministic hash of complete durable desired state as the change token,
  rather than requiring a separate append-only monotonic event feed for delivery.
- Primary inventory uses per-replica checkbox panels. Searchable cross-replica
  matrix views and delegated per-repository replication administrators remain open.
- The primary retains two completed snapshots, pruning older snapshots before a
  build while preserving the last good version. Expired transfers fail safely and
  converge to the latest available generation; transfer leases are not implemented.
- Retry reuses complete verified local files; partial-file range resume is deferred.
- Private-policy checks depend on trusted replica administration, not remote
  attestation. Unassignment cannot recall already-downloaded content.
- Physical destination storage/ingress stays in Helm; assignments are UI/API-owned.
  Optional Helm-owned assignment bootstrap and its read-only UI are deferred.
- No remote primary-initiated connections are made. Logs stay in each replica's
  local database, with authenticated browser links from the primary.

Remaining acceptance: deploy independent primary/replica installations, run actual
Kubernetes/NFS transfers and APT/DNF clients, test ingress large-file limits,
failures/restarts and realistic storage/load. Local signed APT and real HTTPS peer
transfer tests are evidence for that path, not a production multi-cluster claim.

Local replication delivery verification: **68 PostgreSQL/API integration tests**,
**50 worker/chart tests**, **9 browser workflows**, production frontend build and
both container builds pass. Tests include a private authenticated HTTPS APT
transfer, signature/checksum validation, offline retained content, token rotation,
scoped revocation, incompatible/private destination rejection, symlink/path
rejection and revision-checked checkbox saves. The OCI chart packages locally;
source scanning reports no detected secrets.


## 28. Alpine APK support

Implemented locally for worker **0.10.0**, webapp **0.7.0**, chart **0.12.0**.
Published to GitLab and deployed through Flux to both primary and test replica
on 2026-12-04. The primary now includes `alpine-3-23`: v3.23/main/x86_64,
NFS subdirectory `alpine-3-23`, URL `https://alpine.example.org`. Its schedule is
suspended, manual triggering is enabled, and its first full sync has been started.
The upstream index listed 5,869 packages / 7,073,351,264 bytes (~6.59 GiB) at setup.
Both webapps passed readiness checks; worker/chart tests (57), PostgreSQL tests
(70), browser tests (9), signed native APK smoke checks and both image builds passed.

- [x] ~~Add `type: apk` with branch/repository/architecture selections and explicit
  signed v2/v3 index formats, Helm schema validation and an NFS/Ingress example.~~
- [x] ~~Bundle native static apk-tools and Alpine public keys in the Debian worker;
  verify signed indexes, expected package identities and payloads without installing.~~
- [x] ~~Stage metadata, atomically replace indexes after verification, repair corrupt
  cached packages, and integrate optional obsolete-package grace retention.~~
- [x] ~~Support current UI/API inventory, settings, logs, storage, manual triggers,
  optional private downloads, primary snapshots and verified replica activation.~~
- [x] ~~Exercise signed v2/v3 fixtures, tampered package rejection, failed publication,
  cache repair, retention, Helm validation and private replica assignment.~~
- [x] ~~Publish worker/webapp images and chart, upgrade the Flux installations,
  add a manually synced Alpine main mirror and verify UI discovery/job progress.~~
- [ ] After the initial full Alpine sync succeeds, validate real Alpine `apk update`
  and package installation through the HTTPS mirror ingress.
- [ ] Add hosted/custom APK package publishing as a separate feature if required;
  Alpine support currently mirrors and replicates upstream repositories only.

## 29. Kubernetes Job/pod cleanup

- [x] ~~Add Helm `jobs.measurementTTLSeconds` (600), `jobs.syncTTLSeconds`
  (3600), and `jobs.maintenanceTTLSeconds` (600), with schema validation.~~
- [x] ~~Apply TTLs to scheduled and controller-created Jobs; inherit template
  values instead of overriding them with a hardcoded 24-hour lifetime.~~
- [x] ~~Expose cleanup values in read-only settings and keep database history,
  archived logs and package retention independent of Kubernetes object cleanup.~~
- [x] ~~Publish and deploy chart 0.12.1 / webapp 0.7.1 / worker 0.10.1 through
  Flux for primary/replica; shorten existing finished Jobs' TTLs, preserving active
  syncs. Worker/chart tests (59), PostgreSQL tests (72), image builds and Helm
  rendering/lint passed.~~

Gateway-timeout investigation (2026-12-04): Cilium's cluster-pool IPAM and native
routing CIDR are `10.43.0.0/16`, overlapping Service addresses. The primary API
pod was assigned `10.43.0.10`, also the kube-dns ClusterIP. Same-node Traefik
could reach it; Traefik on both other nodes timed out, while reaching the replica
API on a different pod address succeeded. A rollout replaces that pod as an
immediate mitigation; a planned cluster-wide IPAM/routing migration is required
to eliminate the overlap. This release does not change Cilium configuration.

Cleanup release verification: both HelmReleases report Ready. The primary API
rolled from colliding `10.43.0.10` to `10.43.0.4` (no matching Service address).
Readiness requests from all three Traefik pods now succeed. Existing completed
Jobs were patched to the configured TTL, letting Kubernetes cascade pod deletion.
The separate cluster IPAM/routing correction remains outstanding.

## 30. Repository categories

Published and deployed through Flux for webapp **0.8.0**, chart **0.13.0**;
worker **0.10.1** is unchanged. Both HelmReleases report Ready and the primary
HTTPS readiness check succeeds. The live catalog/database confirms `debian-13`
and `alpine-3-23` in **Unstable**, and `private-debian-13` in **Internal**.
Worker/chart tests (60), PostgreSQL tests (74), browser tests (10), Helm rendering
and the webapp image build passed.

- [x] ~~Add optional Helm repository `category` metadata with schema validation.~~
- [x] ~~Display user-defined category sections/filtering, repository details and
  read-only Settings; keep omitted categories in Uncategorized.~~
- [x] ~~Expose category data and permission-scoped category discovery/filtering
  through the paginated API, including uncategorized and archived repositories.~~
- [x] ~~Keep category changes independent of sync configuration hashes, identities,
  package web-server restarts, access permissions and replication assignments.~~
- [x] ~~Test Helm metadata/hash behavior, PostgreSQL filtering/pagination/permissions,
  reclassification, legacy configs and browser grouping/filtering.~~
- [x] ~~Publish the category image/chart, deploy through Flux, and verify the
  requested category assignments in the live repository catalog/database.~~


## 31. Collapsible replica details

Published and deployed through Flux for webapp **0.8.1**, chart **0.13.1**.
Both primary and replica HelmReleases are Ready. HTTPS checks against the internal
ingress verified readiness and the served 0.8.1 frontend disclosure code. All 10
browser tests, the webapp image build and Helm validation passed.

- [x] ~~Use Settings-style, independently collapsible replica sections, initially
  closed, with connection status, assignment count and unsaved-edit indicators.~~
- [x] ~~Keep all assignment/transfer details and actions available when expanded;
  preserve section state and unsaved choices through polling and toggling.~~
- [x] ~~Verify keyboard operation, independent sections, refresh/edit preservation,
  assignment saves and desktop/mobile layouts in the browser suite.~~
- [x] ~~Publish the webapp image and chart, commit/push source and Flux updates,
  and verify both installed releases.~~

## 32. Arch Linux / Pacman mirrors

Published to GitLab and deployed through Flux for worker **0.11.0**, webapp
**0.9.0**, chart **0.14.0**. Both primary and replica HelmReleases report Ready.
Worker/chart tests (73), PostgreSQL tests
(76), browser tests (11), native Pacman signed download/file-database checks and
a real Arch package/keyring/database compatibility check passed.

- [x] ~~Add `type: pacman` with explicit repositories/architectures, HTTPS upstream,
  optional file databases, signature policy and a Helm NFS/Ingress example.~~
- [x] ~~Bundle the official Arch public keyring/revocation list in the Debian worker;
  verify package SHA-256/size, signatures and embedded .PKGINFO identities without
  installing packages or running their scripts.~~
- [x] ~~Accept official unsigned databases over HTTPS with mandatory package
  authentication, verify every present database signature, and support a strict
  signed-database requirement for compatible upstreams.~~
- [x] ~~Bound archive parsing, reject traversal/links/oversized headers, stage all
  selected cells before promotion, repair corrupt cached packages and retain
  obsolete packages and detached signatures through optional grace periods.~~
- [x] ~~Support ordinary UI/API inventory, settings, triggers, storage, private
  download protection, authenticated snapshots and verified replica activation.~~
- [x] ~~Test tampering, missing/unknown/revoked/expired signatures, identity mismatch,
  optional/strict database signatures, unsafe archives, retention, snapshots,
  private assignments, and real Pacman downloads/file searches.~~
- [x] ~~Publish the worker/webapp images and chart; deploy through Flux and validate
  a complete initial `core-testing` mirror sync and real Pacman HTTPS package/file
  database downloads through ingress with normal signature checks.~~
- [ ] Hosted/custom Pacman package publishing and AUR source/build management are
  separate future features; this implementation mirrors binary repositories.

Arch deployment test: primary repository `archlinux-test`, category **Unstable**,
mirrors `core-testing/os/x86_64` (18 packages / 316,945,331 package bytes, ~302 MiB
at setup) into the NFS `archlinux-test` subdirectory. URL:
`https://archlinux.example.org/core-testing/os/x86_64`. Scheduling is suspended;
manual triggering is enabled. This is a testing overlay, not a complete Arch
mirror; clients need core/extra elsewhere for dependencies. The first in-cluster
sync succeeded, and an isolated official Arch client downloaded signed `xz`
and refreshed the file database over HTTPS. The existing replica remains Docker
only on its Longhorn PVC. No packages were installed on the host or cluster.


## 33. Issue-review hardening (worker 0.11.4, webapp 0.9.2, chart 0.14.4)

- [x] ~~Bound JWKS refreshes, replace account-wide login lockouts with shared
  per-client budgets, and move password hashing outside database locks.~~
- [x] ~~Authenticate metrics, bound streams/transfers/log pages, fix live-update
  identity binding, and redact secrets split across log writes.~~
- [x] ~~Stage and verify RPM updates before publication; reject changes to existing
  package URLs and support optional signed upstream metadata verification.~~
- [x] ~~Constrain controller-created Jobs and publication ConfigMaps with native
  admission policies; require TLS or explicit external termination for triggers.~~
- [x] ~~Batch dashboard/credential queries, add migration 0006 indexes, bound log
  cleanup, offload blocking async-route database work and reduce controller scans.~~
- [x] ~~Reuse immutable snapshot files safely, use independent CoW copies where
  supported, and maintain a shared log spool quota ledger.~~
- [x] ~~Verify 90 worker/chart tests, 92 PostgreSQL-backed API tests and 11 browser
  tests; exercise native Kubernetes admission and real signed RPM/APT containers.~~
- [x] ~~Publish versioned worker/API images and chart to the GitLab registry.~~
- [x] ~~Deploy both primary and replica through Flux and verify rollout.~~
  Run migration 0006 first; configure trusted ingress proxy CIDRs and authenticated
  metrics scraping. Admission requires Kubernetes 1.30+ and cluster-policy rights.
- [ ] Validate upgrade/rollback and workload behavior in the deployed environment.
  Existing production acceptance tasks remain open. OIDC session claim refresh,
  viewer visibility of non-secret settings and authorized APT publishing retain
  their documented policy; this work does not claim immediate IdP revocation.

Release verification: both HelmReleases report Ready on chart **0.14.4**, worker
**0.11.4** and webapp **0.9.2**. Both databases report migration **0006**;
HTTPS readiness and UI routes return 200, the API reports 0.9.2, and unauthenticated
metrics return 401. Replica contact/long polling succeeds, new capacity Jobs
complete, and server-side impersonation checks accept approved controller Jobs
and reject forged commands for both releases. Pre-upgrade database dumps were
saved outside Git. Broader production failure/load and rollback tests remain open.
