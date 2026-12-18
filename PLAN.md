# Plans

Deferred work, written up so it can be picked up later. Nothing here is
implemented yet.

## 1. Version filtering for APT mirrors

Name filters (`apt.includePackages` / `apt.excludePackages`) shipped in 0.20.0.
They keep upstream's signed index verbatim, so they keep every version of each
selected package. HashiCorp's core products, measured 2026-12-17:

| Selection | Package versions | Size |
| --- | ---: | ---: |
| Everything | 3,686 | 241.8 GiB |
| Core products, all versions (name filter, shipped) | 920 | 49.4 GiB |
| Core products, newest 5 versions each | 35 | 3.1 GiB |
| Core products, newest version only | 7 | 0.6 GiB |

Core products: terraform, vault, consul, nomad, packer, boundary, vagrant.

### Version filtering (approach B)

If keeping every version of the chosen products wastes too much space, add a
regenerating mode: sync and verify upstream, select packages (including
"newest N per package"), then build and sign a new index with repokiln's
existing hosted-publishing code (`worker/hosted_repository.py`, as used for
`private-debian-13`). Clients would trust repokiln's key instead of upstream's.

### Alternatives considered for HashiCorp

- **Caching proxy (Squid) instead of a mirror:** stores only what clients
  install, with no repokiln change, but gives no complete offline copy.
- **More storage:** mirror the whole repository (242 GiB) unfiltered.

## 2. Remove old RPM metadata

### Problem

RPM syncs publish new `repodata/` files and replace `repodata/repomd.xml`
last, but never delete metadata files the new `repomd.xml` no longer lists.
`promote` in `worker/rpm_repository.py` only deletes unreferenced `.rpm`
files, and retention's `candidates` in `worker/package_retention.py` skips
`repodata/` on purpose.

Repositories whose metadata changes often grow without bound. Fedora 45 updates
(`fedora-45-updates`) carries about 100 MB of metadata and syncs every six
hours. If its metadata changes on most syncs, that is roughly 0.4 GB a day, or
about 12 GB a month, until the release reaches end of life. Release trees such
as `fedora-45` do not change, so they are unaffected. APT mirrors are fine:
debmirror cleans `dists/` itself and `worker/apt_by_hash.py` cleans `by-hash`.

### Plan

- After `promote` succeeds, list `repodata/` and delete files that neither the
  new `repomd.xml` nor the previous one references.
- Keep the previous generation for a grace period, so a client that fetched
  the old `repomd.xml` just before the switch can still download what it
  points to. Record the superseded file list and its time in a small state file
  beside the repository (like `.rpm-verified.json`), and delete it on a later
  sync once the grace period (a few hours, configurable) has passed.
- Only ever delete regular files directly inside `repodata/`, never
  `repomd.xml`, `repomd.xml.asc` or anything the current `repomd.xml` lists,
  with the same symlink and path guards as package cleanup.
- Respect `retention.enabled`: if retention keeps old packages for clients on
  older metadata, keep the matching metadata for the same period.

### Tests

- Old metadata survives the sync that replaces it and is removed after the
  grace period.
- Current metadata, `repomd.xml` and `repomd.xml.asc` are never removed.
- A failed sync removes nothing.
- Unexpected entries (symlinks, directories) in `repodata/` are left alone.
