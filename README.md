# repokiln

[GitHub](https://github.com/chainfirelabs/repokiln) · Apache-2.0 · Copyright 2026 ChainFire Labs

Pre-production Kubernetes repository mirroring and package publishing. See
[deployment guide](webapp/README.md) for validation requirements.

Deploy repository mirrors with the [Helm chart](charts/repokiln/README.md).
Each configured repository gets its own sync CronJob, ConfigMap, read-only NGINX
web server, Service, optional Ingress, and NFS or PVC storage.

The only application entry point is `sync-repository.py`. By default it
reads `/config/repository.json`, syncs one repository, and exits with success or
failure. An optional authenticated trigger API can create these same Kubernetes
Jobs on demand; enable it per repository with `trigger.enabled`. Scripts and CI
can call it with personal API keys created in the web interface
([API keys](webapp/README.md#api-keys)). Kubernetes
handles scheduling and retries. APT repositories use
`debmirror`; RPM repositories download only new packages, checked against upstream
checksums and package signatures before publication; an interrupted RPM sync
keeps and resumes its downloads, and packages hit by passing upstream errors are
tried again later in the sync.
Arch Linux/Pacman mirrors verify package checksums, identities and OpenPGP signatures;
see the [Arch Helm example](charts/repokiln/examples/archlinux.yaml).
Alpine APK mirrors use native signed-index/package verification; see the
[Alpine Helm example](charts/repokiln/examples/alpine.yaml) and
[configuration guide](charts/repokiln/README.md#alpine-apk-mirrors).

## Dashboard

![repokiln dashboard after login, showing repository sync status and storage usage](docs/images/dashboard.png)

*Dashboard shown with sample repository data.*

## Repository layout

- `worker/`: sync worker build context: Dockerfile, repository sync/verification,
  replication/publication helpers, optional trigger API and worker license notices.
- `charts/repokiln/`: Helm chart, configuration examples, and deployment guide.
- `webapp/`: optional FastAPI API/controller, React UI and PostgreSQL migrations.
- `tests/`: worker, API, proxy, and Helm chart tests.
- `scripts/`: release support, including license inventory collection.

GHCR images and the OCI chart are published by the GitHub workflows after a
successful run. Before the first successful publication, build/push the images
yourself or override the image values with your own published images.

Run the commands below from the repository root. The image build context is
`./worker`, which keeps chart files and local configuration out of the image.

## Container runtime

The sync worker uses `debian:13-slim` with Python and the APT/RPM sync tools.
It runs as UID/GID 1000 with a read-only root filesystem in Kubernetes. NGINX
uses its separate unprivileged image. Optional standard `http_proxy`,
`https_proxy`, and `no_proxy` environment variables are configured once using
the top-level `proxy` values and shared by all repository sync Jobs;
credentials can be supplied through an existing Kubernetes Secret. See the
[proxy examples](charts/repokiln/README.md#proxy-configuration).

The web server pulls `nginx/nginx-unprivileged:1.30.8-alpine` directly from
Docker Hub. The chart mounts its NGINX configuration; no custom NGINX build is
required. The worker base uses `debian:13-slim`; the webapp
uses Python 3.13 on Debian trixie with a Node 26 build stage. All images use tags.
Refresh the NGINX version tag when upgrading; `latest` tags do not automatically update running Pods.
Build with `--pull --no-cache` to refresh Debian package indexes and apply package
upgrades. Publish a new worker tag after each rebuild and update Helm values.

## Install

```sh
docker build --pull --no-cache -t ghcr.io/chainfirelabs/repokiln:0.21.0 ./worker
docker push ghcr.io/chainfirelabs/repokiln:0.21.0
docker build --pull -t ghcr.io/chainfirelabs/repokiln/webapp:0.21.0 ./webapp
docker push ghcr.io/chainfirelabs/repokiln/webapp:0.21.0
cp charts/repokiln/values.yaml mirrors.yaml
# Edit the image reference, repositories, storage and ingress hostnames.
helm upgrade --install mirrors ./charts/repokiln \
  --namespace repokiln --create-namespace -f mirrors.yaml
```

The default example mirrors Debian 13 `trixie/main` for amd64 every six hours UTC.
See [example values](charts/repokiln/examples/multiple-repositories.yaml) for
multiple Debian, Ubuntu and RPM mirrors using mixed NFS/PVC storage. Ubuntu and
RPM examples require replacing the signing-key placeholders.

## Configuration

Maintain repository definitions in your values file and run Helm upgrade to
apply changes. Each repository's generated ConfigMap contains `repository.json`;
new sync Jobs read it at startup. Direct ConfigMap edits are overwritten by
subsequent Helm upgrades. Sync Jobs use `concurrencyPolicy: Forbid` and a storage
lock to prevent overlapping writes for the same mirror.

Storage must support simultaneous access from the writer and web server.
Chart-created PVCs request `ReadWriteMany`. NFS exports must support locking and
be writable by UID/GID 1000. Repositories can share an export using separate configured subdirectories. Wait
for a successful first sync before configuring clients. Publication behavior
depends on the format: APT uses immutable by-hash indexes, RPM stages and verifies
updates before exposing metadata, and replicas activate validated generations.

Optional per-repository `retention: {enabled: true, days: 7}` keeps unreferenced
packages until the grace period expires and a subsequent sync succeeds. It is
disabled by default. See [package retention](charts/repokiln/README.md#optional-package-retention).

APT mirrors can be limited to selected packages with `apt.includePackages` and
`apt.excludePackages`, for example to mirror a few products from a large vendor
repository. Upstream's signed indexes are kept unchanged, so they still list
every package, and clients get a 404 for filtered-out ones. See
[APT package filters](charts/repokiln/README.md#apt-package-filters-aptincludepackages-aptexcludepackages).

APT mirrors publish checksum-verified `by-hash/SHA256` and `by-hash/SHA512`
index URLs before debmirror exposes new Release metadata. These are independent
copies, so replacing a normal index cannot change an existing hash URL. Upstream
Release files and signatures remain unchanged. At least two previous index versions are retained. Superseded hash indexes are also kept
for one day by default, or `retention.days` when package retention is enabled;
deletion occurs on a successful sync after that period, measured from the first
successful sync that observes the index is no longer current. This adds metadata
storage and copy/checksum I/O, without duplicating package payloads. Enable package
retention too when clients need to finish downloads against older package lists.
The image build verifies the debmirror publication hook is still present and
fails if an upstream change moves that boundary. It also lets `root: /` address
an archive at the top of its host, such as `apt.releases.hashicorp.com`.

Helm and the Python worker are the only supported deployment and sync paths.
For migration from earlier standalone installs, see the
[chart migration instructions](charts/repokiln/README.md#migration-and-validation).

## Validate

```sh
helm lint charts/repokiln
helm template mirrors charts/repokiln -f mirrors.yaml
python -m unittest discover -s tests -v
```

## Optional management application

The [web application](webapp/README.md) adds a dashboard with local administrator
login, optional OIDC and a FastAPI API for repositories, sync history, live/retained logs, manual syncs
and storage measurements, backed by PostgreSQL. It uses a separate image and
controller; enable it with `webapp.enabled` after configuring an existing database,
Secrets and, optionally, an IdP. Package serving and headless installs remain independent.


## Management application and replication

Enable the optional management UI/API using the same chart. PostgreSQL is deployed
separately; configure its existing connection Secret before installation. See the
[webapp guide](webapp/README.md) for login, OIDC, private repositories and recovery,
and [replication guide](webapp/REPLICATION.md) for primary/replica operation.

## License

Original repokiln code is licensed under [Apache License 2.0](LICENSE).
Copyright 2026 ChainFire Labs. Third-party software retains its own licenses;
see [NOTICE](NOTICE) and [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).

## Renaming an existing installation

The lowercase project name is now `repokiln` (worker 0.12.0, webapp 0.10.0,
chart 0.15.0). Earlier releases were named reposync. This release changes the chart
path, Python package/entrypoint, image paths, Kubernetes labels, `REPOKILN_*`
environment variables, application headers and authentication identifiers.

Treat migration as an explicit upgrade: back up PostgreSQL, repository data,
signing keys and Secrets; stop the old controller and writers before enabling
repokiln against the same storage. Review Helm release/namespace names, PVC and
Secret references, ingress routes and generated resource names. Do not run both
controllers against the same repositories. Existing Jobs with old labels are not
adopted automatically. Sessions/cursors may need renewal; credentials and replica
enrollment must be verified and reissued where their signing context changed.
The database migration chain remains intact; do not delete migration history.

The GitLab development remote is retained separately from the public GitHub
project identity. A future `gl-public` GitLab remote will push-mirror to GitHub.
No existing Flux deployment is automatically migrated by this source rename.

## GitHub Actions and GHCR

The public GitLab project mirrors this source into
[`chainfirelabs/repokiln`](https://github.com/chainfirelabs/repokiln). GitHub Actions
run on GitHub, not on the private GitLab development repository.

`.github/workflows/ci.yml` checks worker/chart tests, PostgreSQL-backed API tests,
generated OpenAPI/client files, the frontend build and browser workflows. Pull
requests run these checks without registry publishing credentials.

`.github/workflows/publish.yml` runs the same checks on pushes to `main`, `v*`
tags, and manual runs from the Actions page. It builds Linux amd64 images, runs
native worker and read-only webapp authentication smoke tests, then pushes the
tested images. Chart publication waits until both image jobs succeed. No custom
NGINX image is built or published.

Current publication targets:

| Artifact | GHCR reference | Version source |
| --- | --- | --- |
| Worker | `ghcr.io/chainfirelabs/repokiln:0.21.0` | Chart `appVersion` and default worker image tag |
| Webapp | `ghcr.io/chainfirelabs/repokiln/webapp:0.21.0` | Frontend package/lockfile, OpenAPI version and default webapp image |
| Helm chart | `oci://ghcr.io/chainfirelabs/repokiln/charts/repokiln:0.21.0` | Chart `version` |

Images also receive `sha-<full GitHub commit SHA>` tags. The workflow validates
the version sources before publishing; a `v*` Git tag must match the chart
version. Bump the shared version across the chart, worker, webapp, frontend and API
before publishing changed runtime code. CI rejects mismatched component versions.
Successful main/manual runs republish the declared version tags, including any
base-package updates from that build; SHA tags identify the source commit; reruns may refresh its base packages.
The chart and each image have independent version numbers.

Enable Actions for the GitHub repository and allow the pinned actions used by
these workflows. Publishing uses the built-in `GITHUB_TOKEN` with `packages: write`;
no personal GHCR password is required. If a package already exists, grant the
repository Actions access to it. After first publication, check package visibility
and set the worker, webapp and chart packages to public if anonymous pulls are
intended. Organization policies may restrict package creation or visibility.

The GitLab push mirror credential must permit pushing workflow files to GitHub
(a classic PAT needs the `workflow` scope in addition to its repository access).
If GitHub has not received the commit, check the GitLab mirror status first.
Manual publishing is available as **Actions → Publish to GHCR → Run workflow**
on `main`. This also works after replacing the public branch with a single commit.

After the first successful publication:

```sh
helm upgrade --install repokiln oci://ghcr.io/chainfirelabs/repokiln/charts/repokiln \
  --version 0.21.0 --namespace repokiln --create-namespace -f mirrors.yaml
```
