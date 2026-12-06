"""Bounded watches wake reconciliation; periodic full lists remain authoritative."""

import threading
from kubernetes import watch
from kubernetes.client.exceptions import ApiException


class WatchFeed:
    def __init__(self, kube, release, checkpoints=None):
        self.lock = threading.Lock()
        self.changed = threading.Event()
        self.stopped = threading.Event()
        self.counter = 0
        self.versions = dict(checkpoints or {})
        self.healthy = {}
        self.watchers = []
        methods = {
            "jobs": kube.batch.list_namespaced_job,
            "pods": kube.core.list_namespaced_pod,
            "catalog": kube.core.list_namespaced_config_map,
            "cronjobs": kube.batch.list_namespaced_cron_job,
        }
        for name, method in methods.items():
            threading.Thread(
                target=self.run,
                args=(name, method, kube.namespace, release),
                daemon=True,
            ).start()

    def record(self, name, version, healthy=True):
        with self.lock:
            self.counter += 1
            if version:
                self.versions[name] = version
            self.healthy[name] = healthy
        self.changed.set()

    def snapshot(self):
        with self.lock:
            return (
                self.counter,
                dict(self.versions),
                len(self.healthy) == 4 and all(self.healthy.values()),
            )

    def run(self, name, method, namespace, release):
        version = self.versions.get(name)
        delay = 1
        selector = "app.kubernetes.io/instance=" + release
        while not self.stopped.is_set():
            stream = None
            try:
                if version is None:
                    page = method(
                        namespace, label_selector=selector, limit=1, _request_timeout=15
                    )
                    version = page.metadata.resource_version
                    self.record(name, version)
                stream = watch.Watch()
                self.watchers.append(stream)
                for event in stream.stream(
                    method,
                    namespace,
                    label_selector=selector,
                    resource_version=version,
                    allow_watch_bookmarks=True,
                    timeout_seconds=20,
                    _request_timeout=25,
                ):
                    if self.stopped.is_set():
                        stream.stop()
                        break
                    raw = event.get("raw_object", {})
                    if event["type"] == "ERROR":
                        if raw.get("code") == 410:
                            version = None
                        raise RuntimeError("Watch must relist")
                    version = raw.get("metadata", {}).get("resourceVersion", version)
                    if event["type"] != "BOOKMARK":
                        self.record(name, version)
                    else:
                        with self.lock:
                            self.versions[name] = version
                self.watchers.remove(stream)
                self.record(name, version)
                delay = 1
            except Exception as error:
                if stream is not None and stream in self.watchers:
                    stream.stop()
                    self.watchers.remove(stream)
                if isinstance(error, ApiException) and error.status == 410:
                    version = None
                self.record(name, version, False)
                self.stopped.wait(delay)
                delay = min(30, delay * 2)
                # Resume the last event on transport failure; 410 resets to a fresh list.

    def close(self):
        self.stopped.set()
        for stream in list(self.watchers):
            stream.stop()
