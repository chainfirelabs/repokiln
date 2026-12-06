"""Stable identities shared by discovery and pre-discovery Helm bootstrap."""

import uuid


def installation_id(settings):
    if settings.stable_installation_id:
        return str(uuid.UUID(settings.stable_installation_id))
    return str(
        uuid.uuid5(
            uuid.NAMESPACE_URL,
            "/".join((settings.cluster, settings.namespace, settings.release)),
        )
    )


def repository_id(settings, key):
    if key in settings.stable_repository_ids:
        return str(uuid.UUID(settings.stable_repository_ids[key]))
    return str(
        uuid.uuid5(
            uuid.NAMESPACE_URL,
            "/".join((settings.cluster, settings.namespace, settings.release, key)),
        )
    )
