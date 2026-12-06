# Third-party software notices

repokiln: https://github.com/chainfirelabs/repokiln

Copyright 2026 ChainFire Labs applies to original repokiln code. Apache-2.0 does
not relicense dependencies, distribution packages, upstream verification keys,
or packages downloaded into a mirror. Their original terms continue to apply.

## Included texts and inventories

| Component | Attribution location | License information |
| --- | --- | --- |
| Worker Debian packages, including debmirror, DNF/RPM, GnuPG and Python | `worker/licenses/dependencies/usr/share/doc/*/copyright`, `usr/share/common-licenses`, `debian-packages.tsv` | Package-specific notices and full referenced license texts |
| Copied Alpine apk-tools static binary and linked musl/OpenSSL/zlib | `worker/licenses/copied-components/` | GPL-2.0-only, MIT, Apache-2.0 and Zlib respectively; preserve component terms |
| Copied Arch Linux public keyring | `worker/licenses/copied-components/archlinux-keyring/LICENSE` | GPL-3.0-or-later; release keyring 20260909-1 |
| Copied Alpine public signing keys | `worker/licenses/copied-components/SOURCES.txt` | Upstream alpine-keys package declares MIT; public verification keys |
| Webapp Python runtime and installed Python libraries | `webapp/licenses/dependencies/python-runtime/`, `python/` | Original copyright, license and bundled-library notices from installed distributions |
| Webapp Debian runtime packages | `webapp/licenses/dependencies/usr/share/doc/`, `usr/share/common-licenses`, `debian-packages.tsv` | Package-specific Debian copyright/license records |
| Bundled React, React DOM and scheduler | `webapp/licenses/frontend/` | MIT; exact locked versions/integrities in `packages.json` |
| Upstream NGINX image (pulled separately) | [NGINX notice below](#nginx-notice) | Upstream NGINX attribution; the image publisher supplies its bundled component notices |

The chart references the unmodified upstream
[`nginx/nginx-unprivileged`](https://github.com/nginx/docker-nginx-unprivileged)
image. This project does not build or publish a custom NGINX image. Its dependency
license inventory is maintained by the upstream image publisher; retain applicable
notices if redistributing that image yourself.

Frontend notices are copied into image assets under `/assets/licenses/` so they
accompany downloaded bundles. The worker and webapp images also include project and dependency
notices under `/usr/share/repokiln/licenses/`. The Helm archive includes project
LICENSE and NOTICE under `licenses/`. Build-only Node/npm/Vite/TypeScript and test
dependencies are not copied into runtime images; their own packages retain their
licenses when installed during development/builds.

## External programs and modified debmirror

The worker invokes separately licensed package tools as external programs.
`worker/apt_by_hash.py` installs a repokiln publication hook into debmirror at image
build time. This produces a modified debmirror executable; its upstream copyright
and license remain applicable. The Dockerfile and hook source document that change.
This project does not claim Apache-2.0 ownership of debmirror or any other tool.

## Release maintenance and corresponding source

Collect notices from the actual release images and the frontend lockfile:

```sh
npm --prefix webapp/frontend ci
python3 scripts/collect-licenses.py --worker YOUR-WORKER-IMAGE --webapp YOUR-WEBAPP-IMAGE
```

The collector exports installed Debian copyright/common-license files, Python
library notices and production frontend dependency notices. Copied worker
component inventories/texts require a separate review when their bases change.
Preserve upstream notices when rebuilding; include project LICENSE/NOTICE and
these directories in source releases and containers. OS packages installed in
images also retain the distribution's original license files.

**License texts and upstream links are not corresponding-source bundles.** Before
public redistribution of release images, prepare and publish the corresponding
source, patches and build instructions required by their licenses, including the
modified debmirror, apk-tools/static dependencies and Arch keyring. Retain the
matching distribution sources for other copyleft packages as required. This is
an outstanding release task; no source-availability offer or complete
GPL redistribution compliance is asserted by this notice alone.

Downloaded repository content is not part of the repokiln source license. Mirror
operators must observe the licensing and redistribution terms of that content.

## NGINX notice

Upstream: https://nginx.org/LICENSE

```text
Copyright (C) 2002-2021 Igor Sysoev
Copyright (C) 2011-2026 Nginx, Inc.
All rights reserved.

Redistribution and use in source and binary forms, with or without
modification, are permitted provided that the following conditions
are met:
1. Redistributions of source code must retain the above copyright
   notice, this list of conditions and the following disclaimer.
2. Redistributions in binary form must reproduce the above copyright
   notice, this list of conditions and the following disclaimer in the
   documentation and/or other materials provided with the distribution.

THIS SOFTWARE IS PROVIDED BY THE AUTHOR AND CONTRIBUTORS ``AS IS'' AND
ANY EXPRESS OR IMPLIED WARRANTIES, INCLUDING, BUT NOT LIMITED TO, THE
IMPLIED WARRANTIES OF MERCHANTABILITY AND FITNESS FOR A PARTICULAR PURPOSE
ARE DISCLAIMED.  IN NO EVENT SHALL THE AUTHOR OR CONTRIBUTORS BE LIABLE
FOR ANY DIRECT, INDIRECT, INCIDENTAL, SPECIAL, EXEMPLARY, OR CONSEQUENTIAL
DAMAGES (INCLUDING, BUT NOT LIMITED TO, PROCUREMENT OF SUBSTITUTE GOODS
OR SERVICES; LOSS OF USE, DATA, OR PROFITS; OR BUSINESS INTERRUPTION)
HOWEVER CAUSED AND ON ANY THEORY OF LIABILITY, WHETHER IN CONTRACT, STRICT
LIABILITY, OR TORT (INCLUDING NEGLIGENCE OR OTHERWISE) ARISING IN ANY WAY
OUT OF THE USE OF THIS SOFTWARE, EVEN IF ADVISED OF THE POSSIBILITY OF
SUCH DAMAGE.
```
