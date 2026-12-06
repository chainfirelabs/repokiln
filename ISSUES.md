# Review findings

Findings from a read-only review of the webapp backend, the worker scripts in
`worker/`, the Dockerfiles and the Helm templates. The frontend got a lighter
pass. This is the original review. See section 33 of [the delivery history](docs/IMPLEMENTATION_HISTORY.md) for the implemented patches,
validation and remaining policy decisions; individual findings below preserve
the original review context.

The code is generally careful: secrets are compared in constant time, there
are symlink and path-traversal guards throughout, archive sizes are bounded,
CSRF checks require a matching Origin header, cookies use the `__Host-`
prefix, and containers run read-only and non-root. The items below are what
remains.

## Security

### Higher priority

#### S1. Anyone can make the API refetch the identity provider's signing keys on every request

`webapp/repokiln_app/auth.py:223`

Any bearer token that fails to validate sets `jwks_time = 0`, so the next
request fetches OIDC discovery and the key set again. That is two blocking
HTTP calls, each with a 10s timeout, inside a request thread. An
unauthenticated attacker sending `Authorization: Bearer garbage` in a loop
turns the API into a relay that hammers the identity provider and ties up the
API's own threads.

**Fix:** rate-limit refetches, or refetch only when the token names a key ID
(`kid`) that isn't in the cached key set.

#### S2. The local admin can be locked out indefinitely, and login attempts can starve the server

`webapp/repokiln_app/local_auth.py:108-139`

- Five bad attempts lock the account for 15 minutes, with no limit per client
  IP. The Origin check doesn't stop a script, which can just set the header.
  An attacker can keep the only break-glass account locked forever.
- The slow password hash (scrypt, ~128 MiB, a noticeable fraction of a second)
  runs while the request holds a `SELECT ... FOR UPDATE` row lock. Concurrent
  login attempts line up on that lock, using request threads and connections
  from a database pool of only 10 (`db.py:182`).

**Fix:** throttle per client IP (or add backoff) instead of a hard account
lockout, and run the hash outside the row lock.

#### S3. RPM mirrors serve packages before checking their signatures

`worker/sync-repository.py:162-227`

- `dnf repokiln` downloads straight into the served directory with
  `gpgcheck=0`. `rpmkeys --checksig` runs only afterwards.
- Until that check finishes, clients can fetch unverified packages. If it
  fails, those packages stay on disk, and the metadata already points at them.
- Repository metadata isn't verified at all (no `repo_gpgcheck`).

APT and Pacman don't have this problem.

**Fix:** download into a staging directory, verify, then promote.

#### S4. The replication RPM signature check is fragile

`worker/replication_transfer.py:177`

The check accepts any output line containing both "Signature" and "OK", and
`NOKEY` (signature present, key unknown) contains "OK". Today the non-zero
exit code from `check=True` probably still catches that case, but the text
check gives no protection of its own. `sync_rpm` checks for
`"signatures OK"`, which is safer.

**Fix:** use the same check as `sync_rpm`, or match the status on each
signature line exactly.

#### S5. The controller and trigger ServiceAccounts can create any Job in the namespace

`charts/repokiln/templates/webapp.yaml:96-98`,
`charts/repokiln/templates/triggers.yaml:19-21`

If either pod is compromised, the attacker can start a Job that mounts any
Secret in the namespace: signing keys, database credentials, OIDC secrets.
Kubernetes can't restrict `create` to specific resource names.

**Fix:** add an admission policy (e.g. a ValidatingAdmissionPolicy that pins
the image and allowed volumes), or move the sensitive Secrets elsewhere.

### Medium / low priority

#### S6. The trigger API can be exposed without TLS

`worker/trigger_api.py`, `charts/repokiln/templates/triggers.yaml:98-126`

The trigger API listens on plain HTTP, and its optional Ingress doesn't
require TLS, unlike private repositories, which fail to render without it.
The bearer token can then cross the network in cleartext.

#### S7. APT publisher credentials can get any package signed with the repository key

`worker/hosted_repository.py`

Hosted RPM uploads must carry a trusted package signature; hosted APT uploads
have no package-level check. If that is intended, document it clearly.

#### S8. `/metrics` needs no authentication

`webapp/repokiln_app/api.py:326`

It is reachable through the management Ingress and exposes route names and
request counts.

#### S9. `/api/v1/settings` shows installation-wide details to any viewer

`webapp/repokiln_app/deployment_settings.py:36`

The endpoint returns Secret names, image tags, the OIDC client ID and the
no-proxy list, even to someone scoped to a single repository.

#### S10. Any one user can block live views for everyone

`webapp/repokiln_app/api.py:184`

There are 16 live-stream slots per process, shared by all users, and each
stream holds a slot for up to 60s. One user opening 16 tabs or scripted
connections makes everyone else get 503s.

**Fix:** add a per-user limit.

#### S11. Log redaction has gaps

`webapp/repokiln_app/redaction.py`, `worker/log_spool.py`

- It misses `token=`, `api_key`, `secret=` and `X-repokiln-Caller`.
- The log spool redacts each `write()` separately, so a secret split across
  two writes gets through.

#### S12. Minor

- `SESSION_SECRET` is used both for the session cookie and for signing
  pagination cursors.
- The API sends no HSTS header (the Ingress may already add one).
- OIDC sessions keep the groups captured at login for the whole session
  (1 hour), so revoking someone's group takes effect up to an hour later.

## Performance

#### P1. The dashboard runs one batch of queries per repository, and the live view repeats it every 2 seconds

`webapp/repokiln_app/api.py:226` (`repo_summary`)

- `repo_summary` runs about 8 queries per repository, so listing 200
  repositories costs about 1,600 queries.
- `/api/v1/updates/stream` (`api.py:929`) reruns that every 2 seconds per
  client. With 16 clients that is thousands of queries per second.
- `storage_targets` runs the full summary for every repository just to read
  storage figures, and `target_history` calls `storage_targets` in full.

**Fix:** batch the queries (e.g. `DISTINCT ON` or window queries), and have
the stream send only what changed.

#### P2. Two `async` endpoints make blocking database calls on the event loop

- `upload`: `webapp/repokiln_app/hosted.py:96`
- Replication long-poll `changes`: `webapp/repokiln_app/replication.py:349`
  (a database call every second for up to 25s, across up to 16 polls)

There is one uvicorn worker and one API replica, so this stalls every
request.

**Fix:** wrap the database calls in `asyncio.to_thread`, or make these
handlers sync.

#### P3. Long transfers can use up the request threads

`webapp/repokiln_app/replication.py:376`, `webapp/repokiln_app/api.py:759`

Replication file transfers and log downloads stream through ordinary
(threadpool) request threads, which they hold until the transfer ends. There
are 40 such threads and 10 database connections. Large replication transfers
aren't capped by the 16-slot limit, so they can exhaust the threads and stall
the rest of the API.

**Fix:** cap concurrent transfers, and stream them asynchronously.

#### P4. Log reads can use a lot of memory

`webapp/repokiln_app/api.py:69`, `api.py:689-702`

One page decompresses up to 100 chunks of up to 1 MiB each, so roughly 100 MB
per request, and it is available to any viewer.

**Fix:** page by decompressed size rather than chunk count.

#### P5. Replication does far more disk I/O than it needs to

`worker/replication_transfer.py`

- Each snapshot copies the whole published tree byte by byte (`:258`) and then
  hashes it. For a large mirror that is terabytes of I/O and up to 3× the
  storage. Hardlinks would avoid both, since the source files are immutable.
- Each replica run re-hashes every file from the previous version (`:412`).

#### P6. The log spool lists and stats every chunk from every pod on each flush

`worker/log_spool.py:104`

Flushes happen every 2s or 64 KB. On NFS this gets slow as the spool grows.

**Fix:** keep a running byte counter instead of re-scanning.

#### P7. Hosted APT publishing starts one `apt-ftparchive` process per package

`worker/hosted_repository.py:249`

A 5,000-package repository means 5,000 processes.

**Fix:** pass all the files to a single run.

#### P8. The controller loop does too much per tick

`webapp/repokiln_app/controller.py`, `webapp/repokiln_app/endpoints.py`

- `collect()` lists pods for every retained Job, including finished ones, on
  every tick.
- `dispatch()` lists every Job once per queued request.
- `reconcile()` rewrites every repository row's config.
- The storage-overlap check (`roots_conflict`) compares every pair of
  repositories.
- The endpoint probe runs inline and can block for about 6s.

#### P9. Some indexes are missing

- `storage_samples(repository_id, mode, measured_at)`
- `runs(repository_id, operation, requested_at)`
- `runs.finished_at` (used by the purge)
- `audit_events(actor, created_at)` (the rate limiter in `limits.py` runs this
  query on every write)

Config columns use `JSON` rather than `JSONB`, so they can't be indexed.

#### P10. Smaller ones

- The credential list (`credentials.py:68`) checks access repository by
  repository, for up to 1,000 credentials.
- The purge (`controller.py` `purge`) deletes old log chunks in one unbounded
  statement.
- Each long-poll iteration writes `last_seen`, so up to once a second per
  replica.

## Suggested order

1. Security S1–S3: the two denial-of-service issues are open to
   unauthenticated attackers, and S3 lets clients fetch packages that haven't
   been verified.
2. Performance P1 and P2: these will hurt first as the number of repositories
   and users grows.
3. Security S4–S5, then the rest.
