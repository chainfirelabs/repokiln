"""Stable identities shared by discovery and pre-discovery Helm bootstrap."""

import uuid


def installation_id(settings):
    return str(
        uuid.uuid5(
            uuid.NAMESPACE_URL,
            "/".join((settings.cluster, settings.namespace, settings.release)),
        )
    )


def repository_id(settings, key):
    return str(
        uuid.uuid5(
            uuid.NAMESPACE_URL,
            "/".join((settings.cluster, settings.namespace, settings.release, key)),
        )
    )
