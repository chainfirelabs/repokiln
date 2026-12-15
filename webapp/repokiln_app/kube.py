"""Namespaced Kubernetes adapter; only the controller owns an API token."""

from kubernetes import client, config
from kubernetes.client.exceptions import ApiException


class Kubernetes:
    def __init__(self, namespace):
        config.load_incluster_config()
        self.namespace = namespace
        self.serializer = client.ApiClient()
        self.batch = client.BatchV1Api(self.serializer)
        self.core = client.CoreV1Api(self.serializer)

    def value(self, model):
        return self.serializer.sanitize_for_serialization(model)

    def listing(self, method, selector):
        result, token = [], None
        while True:
            page = method(
                self.namespace,
                label_selector=selector,
                limit=200,
                _continue=token,
                _request_timeout=15,
            )
            result.extend(self.value(item) for item in page.items)
            token = page.metadata._continue
            if not token:
                return result

    def catalogs(self, release):
        return self.listing(
            self.core.list_namespaced_config_map,
            f"app.kubernetes.io/instance={release},repokiln-catalog=true",
        )

    def jobs(self, release):
        return self.listing(
            self.batch.list_namespaced_job, f"app.kubernetes.io/instance={release}"
        )

    def cron(self, name):
        return self.value(
            self.batch.read_namespaced_cron_job(
                name, self.namespace, _request_timeout=15
            )
        )

    def job(self, name):
        try:
            return self.value(
                self.batch.read_namespaced_job(
                    name, self.namespace, _request_timeout=15
                )
            )
        except ApiException as error:
            if error.status == 404:
                return None
            raise

    def create_job(self, body):
        try:
            return self.value(
                self.batch.create_namespaced_job(
                    self.namespace, body, _request_timeout=15
                )
            )
        except ApiException as error:
            if error.status == 409:
                return self.job(body["metadata"]["name"])
            raise

    def delete_job(self, name, uid):
        """Delete one Job, only if it is still the exact object (uid) observed.

        Foreground propagation keeps the Job visible, and therefore still counted
        as active by overlap checks, until its pods have terminated.
        Returns False when the Job is already gone or was replaced.
        """
        try:
            self.batch.delete_namespaced_job(
                name,
                self.namespace,
                body=client.V1DeleteOptions(
                    propagation_policy="Foreground",
                    preconditions=client.V1Preconditions(uid=uid),
                ),
                _request_timeout=15,
            )
            return True
        except ApiException as error:
            if error.status in (404, 409):
                return False
            raise

    def ensure_manifest(self, name, manifest, labels):
        body = {
            "apiVersion": "v1",
            "kind": "ConfigMap",
            "metadata": {
                "name": name,
                "labels": {**labels, "repokiln-manifest": "true"},
            },
            "immutable": True,
            "data": {
                "manifest.json": __import__("json").dumps(manifest, sort_keys=True)
            },
        }
        if len(body["data"]["manifest.json"].encode()) > 800000:
            raise ValueError("Publication manifest is too large")
        try:
            self.core.create_namespaced_config_map(
                self.namespace, body, _request_timeout=15
            )
        except ApiException as error:
            if error.status != 409:
                raise
            existing = self.value(
                self.core.read_namespaced_config_map(
                    name, self.namespace, _request_timeout=15
                )
            )
            if (
                existing.get("data") != body["data"]
                or existing["metadata"].get("labels", {}).get("repokiln-run-id")
                != labels["repokiln-run-id"]
            ):
                raise ValueError(
                    "Publication manifest conflicts with an existing object"
                )

    def manifests(self, release):
        return self.listing(
            self.core.list_namespaced_config_map,
            f"app.kubernetes.io/instance={release},repokiln-manifest=true",
        )

    def delete_manifest(self, name):
        try:
            self.core.delete_namespaced_config_map(
                name, self.namespace, _request_timeout=15
            )
        except ApiException as error:
            if error.status != 404:
                raise

    def pods(self, job_name):
        return self.listing(self.core.list_namespaced_pod, f"job-name={job_name}")

    def logs(self, pod, *, since_seconds=None, limit=262144):
        return self.core.read_namespaced_pod_log(
            pod,
            self.namespace,
            container="sync",
            timestamps=True,
            since_seconds=since_seconds,
            limit_bytes=limit,
            _request_timeout=15,
        )

    def measurement_logs(self, pod):
        return self.core.read_namespaced_pod_log(
            pod,
            self.namespace,
            container="measure",
            limit_bytes=65536,
            _request_timeout=15,
        )
