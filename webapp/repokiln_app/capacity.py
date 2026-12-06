"""Bound concurrent work globally and per authenticated caller, without waiting."""

import threading
from contextlib import contextmanager

from fastapi import HTTPException


class Capacity:
    def __init__(self, total=16, per_caller=2):
        self.total, self.per_caller = total, per_caller
        self.lock = threading.Lock()
        self.callers = {}

    @contextmanager
    def slot(self, caller):
        with self.lock:
            if self.callers.get(caller, 0) >= self.per_caller:
                raise HTTPException(
                    429,
                    "Caller concurrency limit reached",
                    headers={"Retry-After": "5"},
                )
            if sum(self.callers.values()) >= self.total:
                raise HTTPException(
                    503,
                    "Service concurrency limit reached",
                    headers={"Retry-After": "5"},
                )
            self.callers[caller] = self.callers.get(caller, 0) + 1
        try:
            yield
        finally:
            with self.lock:
                self.callers[caller] -= 1
                if not self.callers[caller]:
                    del self.callers[caller]
