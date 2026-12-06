#!/usr/bin/env python3
"""Validate the image/chart version contract used by GitHub publishing."""

import argparse
import json
import os
import re
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
VERSION = re.compile(
    r"(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)(?:-[0-9A-Za-z]+(?:[.-][0-9A-Za-z]+)*)?"
)


def release_versions():
    chart = yaml.safe_load((ROOT / "charts/repokiln/Chart.yaml").read_text())
    values = yaml.safe_load((ROOT / "charts/repokiln/values.yaml").read_text())
    frontend = json.loads((ROOT / "webapp/frontend/package.json").read_text())
    lock = json.loads((ROOT / "webapp/frontend/package-lock.json").read_text())
    api = json.loads((ROOT / "webapp/openapi.json").read_text())
    versions = {
        "worker": str(chart["appVersion"]),
        "webapp": frontend["version"],
        "chart": chart["version"],
    }
    for component, version in versions.items():
        if not isinstance(version, str) or not VERSION.fullmatch(version):
            raise ValueError(f"Invalid {component} version: {version!r}")
    if len(set(versions.values())) != 1:
        raise ValueError("Chart, worker and webapp must use the same release version")
    api_source = (ROOT / "webapp/repokiln_app/api.py").read_text()
    if f'version="{versions["chart"]}"' not in api_source:
        raise ValueError("FastAPI version must match the release version")
    if chart["name"] != "repokiln":
        raise ValueError("Unexpected Helm chart name")
    if (
        values["image"]["repository"] != "ghcr.io/chainfirelabs/repokiln"
        or str(values["image"]["tag"]) != versions["worker"]
    ):
        raise ValueError(
            "Worker image defaults must match Chart.yaml appVersion and GHCR path"
        )
    if (
        values["webapp"]["image"]
        != "ghcr.io/chainfirelabs/repokiln/webapp:" + versions["webapp"]
    ):
        raise ValueError(
            "Webapp image default must match frontend version and GHCR path"
        )
    if any(
        v != versions["webapp"]
        for v in (
            lock["version"],
            lock["packages"][""]["version"],
            api["info"]["version"],
        )
    ):
        raise ValueError("Frontend lockfile and OpenAPI versions must match the webapp")
    if (
        os.environ.get("GITHUB_REF_TYPE") == "tag"
        and os.environ.get("GITHUB_REF_NAME") != "v" + versions["chart"]
    ):
        raise ValueError("Release tag must be v<Chart.yaml version>")
    return versions


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--github-output", type=Path)
    args = parser.parse_args()
    versions = release_versions()
    print(json.dumps(versions, indent=2))
    if args.github_output:
        with args.github_output.open("a") as output:
            for component, version in versions.items():
                output.write(f"{component}={version}\n")


if __name__ == "__main__":
    main()
