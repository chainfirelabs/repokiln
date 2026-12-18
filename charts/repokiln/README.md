# Repository mirrors Helm chart

Each `repositories` entry creates its own sync CronJob, mirror/web ConfigMap,
NGINX Deployment, Service, optional Ingress, and optional PVC. Workers always run
once using the image's `sync-repository.py` entry point. The chart supports APT (Debian/Ubuntu), RPM (Fedora and similar), Alpine APK, and Arch Linux/Pacman upstreams.
Requires Kubernetes 1.27+, Helm 3+, shared storage and an ingress controller if
using ingress. The chart does not install an ingress controller or manage DNS.

## Install

From the repository root:

```sh
docker build --pull --no-cache -t ghcr.io/chainfirelabs/repokiln:0.21.0 ./worker
docker push ghcr.io/chainfirelabs/repokiln:0.21.0
cp charts/repokiln/values.yaml mirrors.yaml
# Edit image, repository definitions, storage, and hostnames in mirrors.yaml.
helm upgrade --install mirrors ./charts/repokiln \
  --namespace repokiln --create-namespace -f mirrors.yaml
```

The worker image uses `debian:13-slim` with the Python, Perl, DNF/RPM, static Alpine apk-tools, GnuPG and
compression tools needed for syncing. Both the image and chart run as UID/GID
1000. Temporary files live on writable `emptyDir` mounts while the root filesystem
stays read-only. NGINX uses its separate unprivileged image. Rebuild the worker
image to pick up Debian security updates.

The default mirrors Debian 13 `trixie/main`, amd64, every six hours UTC. See
[examples/multiple-repositories.yaml](examples/multiple-repositories.yaml) for
Debian, security, Ubuntu, and Fedora using mixed NFS/PVC storage. Its Ubuntu and
Fedora signing-key placeholders must be replaced with official public keys you
have verified. For example, export verified Ubuntu archive keys from a trusted
Ubuntu system with:

```sh
gpg --no-default-keyring \
  --keyring /usr/share/keyrings/ubuntu-archive-keyring.gpg --armor --export
```
For ARM Ubuntu architectures select the appropriate ports upstream instead.

Lists replace defaults in Helm: supply the complete desired `repositories` list.
Use unique names, storage directories/claims and ingress hostnames per mirror.
The combined release name, hyphen and repository name must fit 52 characters.
Sync Jobs need no Kubernetes API permissions. The optional trigger service has
namespace-scoped permission to read its CronJob and create/read Jobs.

## Image versions and refreshes

The web image is `nginx/nginx-unprivileged:1.30.8-alpine`, pulled directly from
Docker Hub and referenced by version tag in `values.yaml`. No custom NGINX build
is required; Helm mounts the server configuration.
Upstream moved new builds from `nginxinc` to `nginx`; use the new namespace in
custom registry/ociproxy overrides too. The worker's Debian base uses the
`debian:13-slim` tag. Its build updates indexes and upgrades installed
Debian packages before installing the sync tools. These are Debian-maintained
package versions, rather than arbitrary upstream language/tool versions.

Version tags need maintenance to stay current. Check the upstream
[NGINX image repository](https://github.com/nginx/docker-nginx-unprivileged) and
[NGINX stable releases](https://nginx.org/en/download.html) when updating the web
image tag. Pull the current Debian base tag and rebuild using
`docker build --pull --no-cache`, publish under a new worker tag, then upgrade the
chart. The `latest` tag alone does not refresh already-running Pods or rebuild
cached package layers. Use a dependency-update bot or a scheduled release process
if you need this to happen continuously; this repository does not install one.

## Storage per repository

Choose exactly one:

```yaml
storage:
  type: nfs
  nfs:
    server: nfs.example.com
    path: /exports/repokiln/debian-13
```

```yaml
storage:
  type: pvc
  pvc:
    existingClaim: my-rwx-claim
```

```yaml
storage:
  type: pvc
  pvc:
    size: 500Gi
    storageClassName: shared-rwx
```

An existing claim must be in the release namespace and permit concurrent access
by the writer and HTTP server across nodes. New claims request `ReadWriteMany`;
provide a StorageClass supporting it. `ReadWriteOncePod` is unsuitable; ordinary
RWO claims can also prevent Jobs and web Pods scheduling across nodes. Claims
created by this chart have Helm's `keep` annotation to retain data on uninstall
or repository removal. Retained claims require explicit management before
reinstalling under a different release. Existing claims are never created or
owned by the chart. Set `storageClassName: ""` for static binding, or omit it to
use the cluster default.

NFS exports must already exist, support file locking, and be readable/writable
by UID/GID 1000; files must be readable by the web server (also UID/GID 1000).
Kubernetes nodes need NFS clients and network access. Direct mounts use node
mount defaults. PVC mounts request fsGroup 1000 for the writer; verify your CSI
driver/export actually grants those permissions. A volume is dedicated to one
mirror, stores content in `repository/`, and stores its lock outside that folder.
The web server mounts the same volume read-only and serves only `repository/`.
Capacity planning and quotas for NFS are managed outside the chart.


### Shared volume with automatic repository directories

Set `storage.subPath` to a unique directory name to share one NFS export or
existing PVC between repositories:

```yaml
storage:
  type: nfs
  subPath: docker-debian-13
  nfs:
    server: nfs.example.com
    path: /exports/repokiln
```

Only the NFS export itself must already exist. A non-root init container using
the configured worker image creates `docker-debian-13/repository/` before each
sync or web Pod starts. The export root must allow UID/GID 1000 to create
directories (or grant access through your NFS identity mapping). The web init
container briefly mounts the share writable to create directories; NGINX's mount
remains read-only. No additional image or root permission is required.

Package files, the writer lock, and optional retention state stay within each
repository's directory. Use a unique `subPath` for every repository on the same
volume. Names allow letters, numbers, hyphens and underscores, starting with a
letter or number; nested paths and symlink directories are rejected. Omitting
`subPath` preserves the existing layout at the volume root. Adding or changing
it on an existing mirror selects a new directory: it does not move existing
packages. Stop writers and migrate the directory separately if needed.

## Configuration and updates

APT settings select host, root, suites, components, architectures, and optional
sources. Empty `apt.signingKeys` uses Debian's archive keyring from the image.
For Ubuntu/third-party APT repositories, supply ASCII-armored public signing keys.
APT Release signatures are verified. RPM settings select an explicit
`baseurl`, `releasever`, and trusted ASCII-armored package signing keys. RPM syncs
mirror upstream metadata verbatim, check every file against its upstream checksum
and check RPM signatures against an isolated trust database. The base URL must not
contain credentials. It does not authenticate RPM repository metadata;
HTTPS and upstream trust are still required. RPM package/architecture filtering
is intentionally omitted to preserve consistency with upstream metadata.
APT mirrors can be limited to selected packages; see
[APT package filters](#apt-package-filters-aptincludepackages-aptexcludepackages).

### Upstream transport (`method`)

Every mirror type downloads from upstream over HTTPS by default. Set `method: http`
in the type's settings block to use plain HTTP instead, for example for a local
mirror without TLS or a caching proxy that only intercepts HTTP:

```yaml
apt:
  method: http        # https (default) or http; passed to debmirror --method
  host: deb.debian.org
  root: debian
rpm:                  # The same applies to apk and pacman.
  method: http
  baseurl: http://mirror.example.com/fedora/linux/releases/43/Everything/x86_64/os/
```

For `rpm`, `apk` and `pacman`, the `baseurl` scheme must match `method`: an
`http://` base URL is rejected unless `method: http` is set, and `method: http`
rejects an `https://` base URL. APK and pacman downloads never follow a redirect
from HTTPS to HTTP; downloads over HTTP may be redirected to HTTPS.

Plain HTTP removes transport confidentiality and authenticity. Package
signatures are still verified for every type, and APT Release signatures are
always checked, so tampered packages are rejected. Metadata that upstream does
not sign (RPM metadata without `metadataGpgcheck: true`, unsigned pacman
databases) is then authenticated by nothing, and an on-path attacker can withhold
updates or replay older metadata. Use HTTP only on networks you trust.

### APT package filters (`apt.includePackages`, `apt.excludePackages`)

Large vendor repositories often hold far more than a mirror needs.
HashiCorp's trixie repository, for example, is about 242 GiB, most of it
Enterprise, FIPS and HSM builds. A package filter downloads only the binary
packages whose `Package` name matches:

```yaml
apt:
  host: apt.releases.hashicorp.com
  root: /                        # The archive sits at the top of the host.
  suites: [trixie]
  components: [main]
  architectures: [amd64]
  signingKeys: |
    <HashiCorp's ASCII-armored public key>
  includePackages: [terraform, vault, consul, nomad, packer, boundary, vagrant]
  excludePackages: ['.*-enterprise']
```

- Without `includePackages`, every package is mirrored except those matching
  `excludePackages`.
- With `includePackages`, only packages matching one of its entries are
  mirrored, minus any matching `excludePackages`.
- Each entry is a regular expression matched against the whole package name:
  `vault` does not match `vault-enterprise`, `vault.*` does. Entries may use
  letters, digits and `. + _ - * ? | ( ) [ ] { } , ^ $`, and a backslash only
  before punctuation. `(?...)` groups are rejected.
- With `source: true`, a source package is mirrored when it builds at least
  one mirrored binary package.

The filter selects package files only. Upstream's signed `InRelease` and
`Packages` indexes are mirrored unchanged, so clients keep trusting upstream's
key. Those indexes still list every package. `apt` therefore offers filtered-out
packages, and downloading one fails with `404 Not Found`. A client that needs a
filtered-out package needs a wider filter.

Changing the filter takes effect on the next sync. Files that are no longer
selected are removed with the mirror's retention policy: at once by debmirror
without retention, after the grace period with it. Validation and replication
check only the selected packages. A replica must use the same filter as its
source, or replication verification fails on the packages it lacks. Hosted
repositories reject package filters.

### APT index diffs (`apt.diff`)

`apt.diff` is passed to debmirror `--diff` and controls `Packages.diff/Index`
(pdiff) files:

- `use` (default): download pdiffs to update local indexes, but do not keep them.
  The unchanged upstream `Release` still lists them, so requests return 404.
  APT clients fall back to full indexes; another debmirror treats it as an error.
- `mirror`: also keep the pdiff files, so the mirror holds everything its `Release`
  lists. Set this on a repository that other mirrors sync from. APT clients are
  unaffected and may download smaller index updates.
- `none`: ignore pdiffs and always download full indexes. Set this on a mirror
  whose upstream does not publish the pdiffs its `Release` lists.

```yaml
repositories:
  - name: debian-unstable        # Syncs from the internet; others chain from it.
    apt: {host: deb.debian.org, root: debian, diff: mirror, ...}
    ingress: {enabled: true, host: mirrors.example.com, path: /debian-unstable}
  - name: debian-stable          # Syncs from debian-unstable on demand.
    suspend: true
    apt: {method: http, host: mirrors.example.com, root: debian-unstable, ...}
```

Edit your values file and run `helm upgrade --install` again to add/remove mirrors
or update settings. Alternatively edit `<release>-<repository>` ConfigMap's
`repository.json`; new Jobs read it at startup. Helm upgrades overwrite direct
ConfigMap edits. Changes to web config require a Deployment restart when editing
ConfigMaps directly. Helm-managed repository changes roll out the web Deployment.

Each CronJob uses `concurrencyPolicy: Forbid`, two retries, and retains three
successful/five failed Jobs. These limits apply per repository, so distinct
mirrors can run concurrently. Stagger schedules and use `syncResources` and
`webResources` to control resource use. Set `suspend: true` per repo to pause new
scheduled starts. Removing a repo removes its workloads and URL; retained PVCs
and NFS data remain. Jobs are not launched immediately on install.

```sh
kubectl -n repokiln get cronjobs,jobs,deployments,services,ingresses
kubectl -n repokiln create job --from=cronjob/mirrors-debian-13 debian-manual
kubectl -n repokiln logs -f job/debian-manual
```

Manual Jobs bypass the CronJob concurrency policy; volume locks still prevent
concurrent writes. First mirrors can take hours. Monitor failed Jobs, last
successful sync time, bandwidth and free space. Use central logging for retention
beyond Pod/Job history. `/healthz` checks the HTTP server only, not mirror freshness.

## Optional package retention

Configure this independently inside each `repositories` entry (APT or RPM):

```yaml
retention:
  enabled: true
  days: 7
```

Retention is disabled by default; `days` defaults to 7 and must be a positive
integer. With it disabled, the sync tools retain their existing immediate cleanup
behavior. Enabling it requires worker image **0.6.0 or newer**.

APT by-hash index retention is separate from immediate package cleanup: mirrored
indexes are published at immutable SHA256/SHA512 URLs before the new Release is
exposed. At least two previous versions per index are retained. Superseded hash indexes also have a one-day grace period even when package
retention is disabled; enabling retention uses `days` for both. Their timers are
stored in `<volume>/.apt-by-hash.json` and expired indexes are removed only after
a successful sync. This does not preserve older `.deb` packages unless package
retention is enabled too.

After a successful download and signature verification, the worker reads current
package indexes and starts a timer for each package file no longer referenced.
For APT this includes all configured suites, components, architectures, and source
indexes when enabled. Referenced packages are never expired. A package that becomes
referenced again loses its pending expiry; a later removal starts a new timer.
The timer starts when a successful sync first observes the removal, rather than
using the package's download time or last client access.

Expired files are deleted at the end of the next successful sync after the full
period elapses, including manually triggered syncs. There is no background cleanup
timer. Failed downloads/signature checks do not advance retention state. Missing
or invalid indexes, checksum mismatches, or corrupt state fail the Job and stop
retention cleanup. A lost state file starts a new full grace period. Cleanup
errors can leave some already-expired files deleted; retries continue safely.

State is persisted as `<volume>/.repo-retention.json`, outside the served
`repository/` directory, and shares the existing writer lock. Keep it with the
mirror when migrating storage. Retention needs extra capacity for obsolete
packages. Turning it off restores native cleanup on the next sync, including
files still within their former grace period.

This protects old package URLs during routine updates. Syncs still publish in
place: retention does not provide atomic metadata snapshots or prevent every
transient APT metadata mismatch. Old metadata is not retained by this option.

## Optional programmatic sync API

Add `trigger` to a repository entry to deploy a small HTTP trigger service:

```yaml
trigger:
  enabled: true
  existingSecret: debian-trigger-token
  tokenKey: token
  jobTTLSeconds: 3600
```

It is disabled by default. Create the token Secret in the release namespace
through your normal Secret management workflow. For local setup:

```sh
token_file=$(mktemp)
openssl rand -hex 32 | tr -d '\n' > "$token_file"
kubectl -n repokiln create secret generic debian-trigger-token \
  --from-file=token="$token_file"
rm "$token_file"
```

Tokens must have at least 16 characters without newlines. The trigger Deployment
reads the token from the Secret at startup; restart it after rotating the token.
Keep `suspend: false` for both scheduled and on-demand syncs, or set the
repository's `suspend: true` for API-only scheduling. This suspends the CronJob,
not the trigger API. `schedule` is optional while `suspend: true`; the dashboard
shows suspended mirrors as "Manual only" when `trigger.enabled` is set and
"Suspended" otherwise, instead of their cron schedule. Set `trigger.enabled: false` to remove the listener and its
RBAC resources. Already-created Jobs continue independently.

The API uses the same image with `--serve-trigger`, but does not sync packages
itself. It reads the current CronJob template and creates a normal Kubernetes Job,
so storage, proxy settings, image, retry behavior and pod logs match scheduled
syncs. Each enabled repository gets its own ClusterIP Service/Deployment named
`<release>-<repository>-trigger` on port 8081. It mounts neither mirror storage
nor proxy credentials. Only this Deployment receives a Kubernetes service-account
token. RBAC grants read access to its named CronJob and get/list/create Jobs
within the release namespace. Kubernetes RBAC cannot restrict Job creation by
labels; use a dedicated namespace when you need a separate trust boundary.

Example from a client inside the cluster (set `TOKEN` from your Secret manager):

```sh
curl --fail-with-body -X POST \
  -H "Authorization: Bearer $TOKEN" \
  http://mirrors-debian-13-trigger.repokiln.svc.cluster.local:8081/sync
```

The endpoint accepts no body or `{}`; callers cannot change repository settings,
images or Job commands. A successful submission returns HTTP 202:

```json
{"job":"mirrors-debian-13-api-abcde","status":"pending","statusUrl":"/sync/mirrors-debian-13-api-abcde"}
```

Poll that URL on the same Service with the same bearer header. Status values
are `pending`, `running`, `succeeded`, or `failed`; this endpoint reports the Job's
result after Kubernetes retries, not only one container attempt. Unknown or
expired Jobs return 404. Invalid credentials return 401; failed Kubernetes API
calls return 503. `/healthz` is unauthenticated and checks the listener only.

Requests are serialized per API instance. An existing labeled pending/running
Job or active scheduled Job returns HTTP 409. The Deployment has one replica and
uses `Recreate`; do not scale it up without implementing distributed request
coordination. A scheduler race can still create an API Job and a scheduled Job
together: `concurrencyPolicy: Forbid` applies only to CronJob-created Jobs. The
shared storage file lock remains the final guard against simultaneous writes.

API-created Jobs are deleted by Kubernetes TTL cleanup one hour after finishing
by default (`jobTTLSeconds`); CronJob history settings apply only to scheduled
Jobs. Export logs elsewhere for longer retention. Lost HTTP responses do not
provide exactly-once delivery guarantees; check Job status before retrying.

For external callers, either port-forward the Service or configure a **separate**
API ingress hostname with TLS:

```yaml
trigger:
  enabled: true
  existingSecret: debian-trigger-token
  ingress:
    enabled: true
    className: nginx
    host: debian-sync.example.com
    tls:
      - hosts: [debian-sync.example.com]
        secretName: debian-sync-tls
```

The repository web ingress remains independent and never exposes API routes.
Do not send bearer tokens over an untrusted plain HTTP connection. Configure
network access controls and ingress rate limits for your environment.

## Proxy configuration

The top-level `proxy` setting configures standard proxy environment variables
for every repository. These are passed only to sync Jobs; the worker inherits
them and the native APT/RPM tools handle proxying. There is no custom proxy server or TLS bridge.
Omit `proxy` or set `proxy: {}` for direct connections.

For a Squid proxy without authentication, add this at the top level of your Helm
values, alongside `repositories` and `webapp`. See
[the global proxy overlay](examples/global-proxy.yaml):

```yaml
proxy:
  httpProxy: http://squid.example.com:3128
  httpsProxy: http://squid.example.com:3128
  noProxy: localhost,127.0.0.1,.internal.example.com
```

`httpProxy` configures `http_proxy`; `httpsProxy` configures `https_proxy`.
Uppercase equivalents are also set. The **destination protocol** determines which
variable is used: an `http://` Squid endpoint can tunnel HTTPS destinations using
CONNECT. TLS verification of upstream repositories remains enabled. The chart's
public URL settings accept HTTP proxy endpoints, which both tools support;
TLS-encrypted `https://` proxy endpoints are not a supported cross-backend option.
HTTP Basic proxy credentials are not encrypted between the worker and an HTTP
proxy, so use a trusted network for that connection.

For authentication, supply full proxy URLs through an existing Secret instead
of putting credentials into Helm values:

```yaml
proxy:
  existingSecret: squid-proxy
  noProxy: localhost,127.0.0.1,.internal.example.com
```

Use [examples/proxy-secret.yaml](examples/proxy-secret.yaml) as a starting point.
The Secret must be in the Helm release namespace and contain both `http_proxy`
and `https_proxy` keys. Each value is a complete URL, for example
`http://user:password@squid.example.com:3128`. Percent-encode reserved characters
in the username/password (`@` becomes `%40`, `:` becomes `%3A`, etc.). You can use
an empty value for a protocol that should connect directly. Do not combine
`existingSecret` with public `httpProxy`/`httpsProxy` settings. No-auth public URLs
are kept in the CronJob; credentials are never included in its ConfigMap or the
web/API/controller Pods. Child-process logs are filtered to redact proxy URLs and credentials.

Secret changes take effect for new Jobs without rebuilding the image. Existing
Jobs retain their original environment. `noProxy` is a comma-separated list
consumed by the underlying clients; use hostnames/domain suffixes rather than
assuming all clients support CIDR or identical matching rules. Perl's native
LWP environment handling is enabled so debmirror consumes bypass settings too.
These settings affect downloads for all repositories, not Kubernetes image pulls,
NFS mounts, ingress, management/IdP/database traffic, or web client traffic.
Scheduled and manually triggered Jobs inherit the same global proxy settings.
Per-repository `repositories[].proxy` settings are no longer accepted: move that
block to the top-level `proxy` key when upgrading.

## URLs and client configuration

Set `ingress.enabled: true`, an ingress class, and a `host` per repo. Point DNS
at your ingress controller. Optionally specify annotations and `tls` with
existing TLS Secret names. With ingress disabled, use the ClusterIP Service or
port forwarding. No authentication is configured; use ingress authentication
or network controls if needed.

By default the repository is served at the root of its host; there is no
additional `/debian` prefix:

```text
deb [signed-by=/usr/share/keyrings/debian-archive-keyring.gpg] https://debian.example.com trixie main
```

Set `ingress.path` to serve a repository under a prefix instead. Repositories
with different paths can share one host, as on `deb.debian.org`:

```yaml
repositories:
  - name: debian
    apt: {host: deb.debian.org, root: debian,
          suites: [bookworm, bookworm-updates, trixie, trixie-updates, trixie-backports], ...}
    ingress: {enabled: true, host: debian.example.com, path: /debian}
  - name: debian-security
    apt: {host: security.debian.org, root: debian-security,
          suites: [bookworm-security, trixie-security], ...}
    ingress: {enabled: true, host: debian.example.com, path: /debian-security}
```

```text
deb [signed-by=/usr/share/keyrings/debian-archive-keyring.gpg] https://debian.example.com/debian trixie trixie-updates trixie-backports main
deb [signed-by=/usr/share/keyrings/debian-archive-keyring.gpg] https://debian.example.com/debian-security trixie-security main
```

`path` is `/` (the default) or one or more segments such as `/debian` or
`/mirrors/debian`; a trailing slash is ignored. Segments start with a letter or
digit and may contain letters, digits, `.`, `_` and `-`. Paths on the same host
must not overlap: `/` claims the whole host, and `/debian` conflicts with
`/debian/sub` but not with `/debian-security`. Requests outside the prefix get
404, and `<path>/healthz` answers the management application's endpoint check.
Changing the path of an existing repository moves its URL: update clients at the
same time.

Use `http://` unless you configured TLS. RPM clients use `baseurl=https://fedora.example.com/` and retain appropriate
package signing-key verification settings.

Syncs update files in place. They are not atomic snapshots: a first sync, failed
sync or an RPM signature-check failure can leave partial content visible. Do not
point clients at a new mirror until its first Job succeeds. For transactional
publication and promotion, use a repository manager such as Pulp or
add a separate staging/publication mechanism.

## Migration and validation

Helm is the only supported deployment method. The previous standalone manifests
and Bash worker have been removed. If upgrading an existing standalone install,
stop its CronJob (and any old sync Deployment) and wait for running Jobs to
finish before sharing its storage. Removing local files does not remove
workloads already running in your cluster. The chart uses
`<volume>/repository/` rather than the old `debian/`/`debian-security/` folders;
use fresh storage or migrate the matching archive into `repository/` while all
writers are stopped. Do not run both configurations against the same content.

```sh
helm lint charts/repokiln
helm template mirrors charts/repokiln -f mirrors.yaml
python -m unittest discover -s tests -v
```

Validation performed locally: Helm lint for default and mixed-repository values,
automated chart/worker/proxy/trigger checks, a real Debian updates sync, a signed RPM
fixture sync through DNF, NGINX config/HTTP checks, authenticated Squid proxy
syncs for APT HTTPS and RPM HTTP, and APT `no_proxy` bypass. These do not replace
validation of your cluster's storage driver, NFS permissions, ingress and DNS.
No cluster resources were deployed during development.

## Optional management application

Set `webapp.enabled: true` to install the management API/UI, controller, catalog,
external-PostgreSQL migration Job and optional read-only storage collectors.
It requires a separately built application image and database. Local administrator
login is enabled by default with a unique Secret-backed bootstrap password; OIDC
is optional through `webapp.oidc.enabled`.
See [application setup and limitations](../../webapp/README.md) and
[example overrides](../../webapp/examples/values.yaml). It is part of this same chart and is disabled by default:

```yaml
webapp:
  enabled: false # true installs the management app; configure database and login settings first
```

When enabled, per-repository `trigger.enabled` controls central authenticated
triggering, and the legacy bearer-token listener resources are suppressed.

## Private downloads and hosted packages

Per-repository `access.enabled` defaults to `false`; set it to `true` to require
credentials over TLS. Secret-backed Basic access also works with the management
application disabled. Managed repository-scoped tokens require the application
and fail closed if its authorization backend is unavailable.

See [private-basic.yaml](examples/private-basic.yaml),
[hosted-private.yaml](examples/hosted-private.yaml), and the
[application guide](../../webapp/README.md) for Secret provisioning, credential
rotation, APT/DNF clients, hosted signed publication and CI credentials.
`mode: hosted` is independent of public/private access. Publication requires the
application; existing hosted data can be served headlessly with publishing disabled.

The application guide also documents optional log recovery spooling, read-only
validation, coordinated storage measurements, incident webhooks and separate
migration/runtime database identities.

Local administrator settings: `webapp.localAdmin.enabled` defaults to `true`,
`username` to `admin`; OIDC defaults to disabled. Leave
`webapp.auth.existingSecret` empty for a generated/retained `<release>-app-auth`
Secret, or supply one with `SESSION_SECRET` and `LOCAL_ADMIN_PASSWORD`. First login
requires changing the bootstrap password. See the application guide for retrieval,
rotation, recovery, GitOps use and upgrading earlier OIDC-only configuration.

## Primary / replica repositories

Set `replication.role` to `primary` or `replica` with `webapp.enabled: true` and
PostgreSQL. Replication defaults to `standalone`. See
[the replication guide](../../webapp/REPLICATION.md),
[primary values](examples/replication-primary.yaml) and
[private replica values](examples/replication-replica.yaml).

## Alpine APK mirrors

Use `type: apk` with an `apk` selection. A complete NFS/Ingress example is in
[examples/alpine.yaml](examples/alpine.yaml). Merge it into your full repositories
list; Helm replaces lists rather than appending entries.

```yaml
repositories:
  - name: alpine
    type: apk
    schedule: "0 */6 * * *"
    apk:
      baseurl: https://dl-cdn.alpinelinux.org/alpine
      branches: [v3.23]           # Multiple version branches or edge
      repositories: [main, community]
      architectures: [x86_64]     # Add aarch64, etc. as required
      indexFormat: v2
    retention: {enabled: true, days: 7}
    storage:
      type: nfs
      nfs: {server: nfs.example.com, path: /exports/repos}
      subPath: alpine
    ingress:
      enabled: true
      host: alpine.example.com
      tls: [{hosts: [alpine.example.com], secretName: alpine-tls}]
```

The mirror preserves upstream paths. On an Alpine client using that branch, put
these entries in `/etc/apk/repositories`, then run `apk update`:

```text
https://alpine.example.com/v3.23/main
https://alpine.example.com/v3.23/community
```

The client adds its architecture to the URL. Keep the client's normal trusted
Alpine keys: the mirror preserves upstream signed indexes and packages instead
of re-signing them. Use branches matching your client release. Each selected
branch/repository/architecture mirrors its entire package index, with no package
name filter. Storage requirements grow with every selection.

The Debian worker includes static Alpine `apk-tools` and Alpine public signing
keys from its `alpine:3.23` build stage. It verifies index signatures and uses
native offline APK verification to bind every package to the signed index and
verify its payload without installing packages or running package scripts.
HTTPS downloads use the existing global proxy environment variables.

`indexFormat: v2` uses `APKINDEX.tar.gz`, including the v3.23 public upstream in
this example. `indexFormat: v3` uses `Packages.adb` and requires an upstream that
actually publishes that format and compatible clients. There is no automatic
fallback to unsigned indexes. Nonstandard package filename templates are
rejected. To use a different trusted signing-key set, supply
`apk.signingKeys` as a map of original `*.pub` filenames to PEM public-key content;
a nonempty map replaces bundled trust. Configure the same trust on replicas.

Packages download into place through atomic file replacement. New indexes remain
staged until every selected index and referenced package has passed verification;
then each index is atomically replaced. Publication is per index, not a transaction
across all architectures/branches. A failed download or verification leaves old
served indexes intact. Enable `retention` to keep obsolete `.apk` files for the
configured grace period, measured from the first successful sync where they are
unreferenced; later successful syncs delete expired files. With retention disabled,
APK mirrors keep obsolete packages. Consider grace periods for clients using an
older cached index.

Scheduling, manual triggers, UI status/logs/storage, optional private download
credentials and primary/replica assignment work as for other mirrors. For a replica,
use `mode: replica`, `replication.source: <primary-repository-name>`, matching APK
branch/repository/architecture/index-format/trust selections, and omit `apk.baseurl`.
Use the existing installation-level replication configuration and independent
local download credentials. APK custom package uploads/hosted publication are
not supported; the chart rejects `mode: hosted` and publishing for APK entries.

Native integration checks (one small public Alpine package is downloaded):

```sh
docker build -t repokiln:apk-dev ./worker
docker run --rm --entrypoint python3 \
  -v "$PWD/tests/smoke/alpine.py:/smoke.py:ro" repokiln:apk-dev /smoke.py
```

This covers signed v2/v3 indexes, package tampering, cache repair, failed-publication
preservation, snapshot verification and replica activation. Run regular worker and
chart regression tests with `python3 -m unittest discover -s tests -v`.


## Completed Job/pod cleanup

```yaml
jobs:
  measurementTTLSeconds: 600
  syncTTLSeconds: 3600
  maintenanceTTLSeconds: 600
```

Kubernetes deletes each finished Job and its pods after the configured number of
seconds (minimum 60), for successes and failures. Active Jobs are unaffected.
Sync TTL applies to scheduled/manual syncs, publication, validation, snapshots and
replica Jobs. The per-repository `trigger.jobTTLSeconds` overrides it only for the
standalone trigger API. Controller-created Jobs inherit their CronJob template TTL.
Maintenance TTL applies to log-spool cleanup Jobs. Keep enough time for the
controller to collect terminal status/logs; an outage longer than the TTL can
prevent collection. Increase TTLs when longer Kubernetes-level inspection is needed.

These settings do not change `webapp.retention` database history/audit/archived-log
retention or mirrored package retention. Existing Jobs retain their old TTL until
patched; chart upgrades apply these defaults to newly created Jobs. CronJob
history limits also apply to their scheduled executions.

## Repository categories

Set an optional `category` on each repository to organize the dashboard:

```yaml
repositories:
  - name: debian-13
    category: Stable
    # ...normal type, upstream, storage and ingress settings...
  - name: alpine-edge
    category: Unstable
    # ...normal repository configuration...
  - name: private-debian-13
    category: Internal
    # ...normal repository configuration...
```

Merge categories into your complete repository definitions; Helm replaces lists.
Names are user-defined, case-sensitive, and limited to 80 characters, without
leading/trailing whitespace or line breaks. Each repository has one optional
category. Omit it or use `category: ""` for the **Uncategorized** group. The UI
shows named groups, a category dropdown, and normal repository-name search.
Categories are configured through Helm and shown read-only in Settings; they
are organizational metadata, independent of access permissions and replication
assignments. Replicas can define their own local categories.

Changing a category preserves repository identity/history and does not change
the sync configuration hash or restart the package web server. Existing installs
require no database migration. API list/detail responses expose `category` and
`config.category`. `GET /api/v1/repositories?category=Stable` filters server-side;
`?category=` selects uncategorized repositories. The list response also includes
`categories` across the entire authorized catalog (not just the current page),
for the selected archived/non-archived view. Pagination cursors are bound to
that category filter, and categories never grant access to repositories.


## Arch Linux / Pacman mirrors

Use `type: pacman` and a `pacman` selection. A complete storage/Ingress example
is in [examples/archlinux.yaml](examples/archlinux.yaml). Add these fields to each
normal repository definition:

```yaml
name: archlinux
type: pacman
category: Rolling release
pacman:
  baseurl: https://geo.mirror.pkgbuild.com
  repositories: [core, extra] # Include every repository enabled on your clients.
  architectures: [x86_64]
  includeFiles: true
  requireDatabaseSignature: false
retention: {enabled: true, days: 7}
```

All packages in each selected repository/architecture are mirrored. `extra` can
be large; the example initially selects only `core`. Official Arch Linux uses
x86_64; other compatible binary repositories can supply their own public
`pacman.signingKeys` and mirror base URL. This does not build or mirror AUR
PKGBUILDs or enable hosted/custom Pacman package uploads.

Paths preserve the standard `$repo/os/$arch` layout. Configure clients with:

```ini
# /etc/pacman.d/mirrorlist
Server = https://archlinux.example.com/$repo/os/$arch
```

Keep the normal Arch signing policy (`SigLevel = Required DatabaseOptional`) and
Arch keyring. Include all client-enabled repositories in the mirror, including
`multilib` if used, or configure those repositories to use other servers. Run
`pacman -Syu` for full upgrades; `pacman -Fy` refreshes file-search databases when
`includeFiles` is enabled. Repository names such as `core-testing` are explicit
selections, not a switch to change the contents of `core`.

Every package must match its database SHA-256, compressed size and embedded
`.PKGINFO` name/version/architecture, and have a valid OpenPGP signature. Embedded
`PGPSIG` signatures are preserved as detached `.sig` files; otherwise the upstream
`.sig` is downloaded. Missing/invalid signatures and unknown, expired, revoked or
distribution-blocklisted signing keys fail the sync. No keys are fetched on demand.
The Debian worker bundles the public keyring/revocation list from the official
`archlinux:base` image build stage. Rebuild with `--pull` to refresh distribution
trust, or provide a verified armored public key set with `pacman.signingKeys`;
custom keys replace bundled trust. No private keys are needed for mirroring.

Official upstream databases currently do not publish signatures. HTTPS transport
is the default for upstream downloads (see `method` above); database signatures
are verified whenever present. `requireDatabaseSignature: true` additionally rejects missing database
signatures, for upstreams that support signing. Optional database signatures mean
database metadata itself is not cryptographically authenticated when unsigned;
package authentication remains mandatory. Validation reports distinguish package
signatures from signed-database policy. The original `.db`/`.files` bytes are
served unchanged. With `includeFiles: false`, `pacman -F` databases are not mirrored.

Indexes/packages are staged on the mirror filesystem. All selected cells pass
verification before package and metadata promotions; each file replacement is
atomic, with no transaction across files/architectures. Failed downloads or
verification leave previous published indexes and package files intact. Preserve
immutable package filenames upstream and use retention grace periods for clients
with cached databases. Retention tracks obsolete packages **and their signatures**;
with retention disabled, old Pacman packages remain on disk.

Proxy environment variables, manual triggers, private download credentials,
status/logs/storage and replica assignments work through the existing chart.
A replica uses `mode: replica`, `replication.source`, matching Pacman selections
and trusted keys, and can omit `pacman.baseurl`. Replicas verify checksums,
package identities, package signatures and any database signatures before activation.
Private replicas still require protected local download access.

Verification helpers:

```sh
python3 -m unittest discover -s tests -v
# Docker + GnuPG: disposable signed fixture, real Pacman package/file database sync.
python3 tests/smoke/pacman_client.py
# Worker: verify one small real Arch package using the bundled distribution trust.
docker build -t repokiln:pacman-dev ./worker
docker run --rm --read-only --tmpfs /tmp:rw,mode=1777 \
  -v "$PWD/tests/smoke/pacman_upstream.py:/smoke.py:ro" \
  --entrypoint python3 repokiln:pacman-dev /smoke.py
```


## Admission controls and request limits

`jobAdmission.enabled` defaults to true. When the management controller or standalone
triggers are enabled, Kubernetes 1.30+ and Helm permission to manage cluster-scoped
ValidatingAdmissionPolicies/Bindings are required. The policies apply only to this
release's Job-creating ServiceAccounts in this namespace. They require a trusted
CronJob template label and pin Pod identity/security, images, entrypoints,
environment, initialization, Secret/configuration volumes and mounts to that
CronJob. Only validated snapshot/replica UUID arguments and a scoped immutable
publication manifest are permitted as overrides. Controllers can create/delete
only immutable publication-manifest ConfigMaps, protecting Helm configuration
from replacement. Ordinary cluster operators and the Kubernetes CronJob controller
are not restricted by these policies. Keep template names stable during an upgrade.

An older cluster or a tenant Helm identity without policy permissions can explicitly
set `jobAdmission.enabled: false`; namespace-wide Job-creation privileges then need
an equivalent administrator-managed admission policy. Admission policy behavior was
checked against a disposable Kubernetes API server, including normal templates and
rejection of changed entrypoints and unrelated ConfigMaps.

Standalone trigger ingress requires TLS (`tls`, Traefik `router.tls: "true"`, or
explicit `trigger.ingress.externalTLS: true` when a trusted outer proxy terminates
TLS). The internal ClusterIP service continues to use HTTP. Browser streams are
limited to two per authenticated account and sixteen per API process. File/log
transfers have separate limits of two per caller and eight per process. Replication
long-polls allow one per peer and sixteen in total. Limits return HTTP 429 for a
caller or 503 for overall capacity and release slots after disconnects/errors.

## Verified RPM promotion

RPM syncs download upstream metadata into an isolated directory and new packages
into a download cache, both on the repository volume. They check each file against
the checksum upstream lists for it, and check the signature of every new package
before publishing anything. Extra free space is only needed for new packages and
metadata. Verified
packages and indexes are promoted before `repodata/repomd.xml`, which is replaced
last. This prevents publication of unchecked downloads; it does not promise a
transaction spanning multiple HTTP requests or preserve old packages unless
retention is enabled. Up to three downloads run in parallel and each is retried,
since redirectors such as `download.fedoraproject.org` may send each request to a
different mirror.

A failed or interrupted sync keeps what it downloaded. Finished packages stay in
the download cache (`.rpm-downloads` beside the repository) and a package cut off
partway stays as `<name>.part`. The next sync, or the Job's next retry, checks
each cached file against the upstream checksum, resumes partial files with an
HTTP Range request (starting the file over if the server ignores it) and downloads
only what is missing. A cached file that fails its checksum is downloaded again,
and every cached package is still signature-checked before publication. The cache
is removed after a successful sync. Packages left in the staging directory of a
sync that was killed are moved into the cache by the next sync.

Upstream can remove packages while a long sync runs: an updates repository
replaces packages several times a day, and a first sync may take hours. When
packages listed in the metadata being synced are no longer served, the sync reads
upstream metadata again and continues with the new package list, up to two times,
keeping everything already downloaded. If packages keep disappearing it fails, and
the next attempt starts from the cache.

Upstream errors that may pass do not end a sync. Redirectors such as
`download.fedoraproject.org` answer with HTTP 500 now and then, mostly while an
update is being pushed. A package that still fails after its own four tries with
an HTTP 5xx, 408, 416, 425 or 429 answer, a timeout, a refused or dropped
connection or a cut-off download is set aside while the other packages download.
The set-aside packages are tried again after 60 seconds and once more after
5 minutes; the sync fails only if some still fail, with downloads kept in the
cache. A `Retry-After` header in seconds is honoured, up to 2 minutes. Errors
that will not pass by waiting fail the sync at once: other HTTP errors (such as
403), certificate failures, unsafe redirects, oversized files, checksum
mismatches and local errors such as a full disk. Upstream metadata that cannot be
read (a server error, or a mirror caught mid-update whose `repomd.xml` names files
it does not have yet) is read again after a minute, up to two times.

Packages that are already published are not downloaded, copied or read again.
After each successful sync the worker records, beside the repository, every
published package's verified checksum and file identity (inode, size and
modification time). On the next sync a package is reused untouched when its file
identity still matches that record and upstream still lists the same checksum. A
published file whose identity changed is hashed and signature-checked in place; if
its bytes no longer match upstream, the sync fails. An upstream changing the bytes
at an existing package URL is rejected.

Reused packages are trusted because their file identity is unchanged, not because
their bytes were re-read. A writer that bypasses repokiln and preserves a file's
size and modification time would not be noticed until the next full verification.
Every `rpm.fullVerifyDays` days (default 30) a sync hashes and signature-checks all
published packages again; `0` does so on every sync. A full verification also runs
when the record is missing or unreadable and when `rpm.signingKeys` change. The
first sync after upgrading from a release without the record is a full
verification of existing packages; it does not download them again.

Set `rpm.metadataGpgcheck: true` when upstream supplies a signed `repomd.xml` using
the configured `rpm.signingKeys`. It defaults to false for upstreams that do not
sign repository metadata: those use HTTPS for metadata transport and trusted RPM
signatures for packages. Package signature verification cannot be disabled.

Public project: https://github.com/chainfirelabs/repokiln. GHCR paths in examples
are release targets; build/publish or override them until public artifacts exist.


When renaming an existing Helm release or namespace with a retained database, set
`webapp.identity.installationID` and `webapp.identity.repositoryIDs` to the existing
database UUIDs. Leave them empty for new installations. See the
[stable identity migration guide](../../webapp/README.md#stable-identities-when-renaming-kubernetes-resources)
before moving database/storage resources.
