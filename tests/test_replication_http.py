"""Transient HTTP failures must not immediately abort a replication transfer."""

import io
import sys
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.error import HTTPError

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "worker"))
from replication_transfer import Client


class ReplicationHttpTests(unittest.TestCase):
    def client(self, failures):
        client = Client.__new__(Client)
        client.origin = "https://primary.example.com"
        client.auth = "Bearer secret-peer-token"
        client.http = Mock()
        client.http.open.side_effect = failures
        return client

    def error(self, status, retry_after=None):
        headers = {} if retry_after is None else {"Retry-After": retry_after}
        body = io.BytesIO(b"sensitive response")
        return HTTPError(
            "https://primary.example.com", status, "secret-message", headers, body
        ), body

    def test_throttle_retries_without_logging_credentials_or_response(self):
        error, body = self.error(429, "5")
        response = io.BytesIO(b"manifest")
        client = self.client([error, response])
        output = io.StringIO()
        with patch("replication_transfer.time.sleep") as sleep, redirect_stdout(output):
            self.assertIs(client.get("/manifest.json"), response)
        sleep.assert_called_once_with(5)
        self.assertTrue(body.closed)
        self.assertEqual(client.http.open.call_count, 2)
        self.assertIn("HTTP 429", output.getvalue())
        self.assertNotIn("secret", output.getvalue())
        self.assertNotIn("sensitive", output.getvalue())

    def test_gateway_errors_back_off_and_cap_retry_after(self):
        errors = [
            self.error(502)[0],
            self.error(503, "3600")[0],
            self.error(504, "later")[0],
        ]
        response = io.BytesIO(b"package")
        client = self.client([*errors, response])
        with (
            patch("replication_transfer.time.sleep") as sleep,
            redirect_stdout(io.StringIO()),
        ):
            self.assertIs(client.get("/package.deb"), response)
        self.assertEqual([c.args[0] for c in sleep.call_args_list], [1, 30, 4])

    def test_denied_revoked_or_expired_content_is_not_retried(self):
        for status in (401, 403, 404, 410):
            with self.subTest(status=status):
                error, _ = self.error(status)
                client = self.client([error])
                with (
                    patch("replication_transfer.time.sleep") as sleep,
                    self.assertRaises(HTTPError) as raised,
                ):
                    client.get("/manifest.json")
                self.assertIs(raised.exception, error)
                self.assertEqual(client.http.open.call_count, 1)
                sleep.assert_not_called()
                error.close()

    def test_retries_are_bounded(self):
        errors = [self.error(429)[0] for _ in range(6)]
        client = self.client(errors)
        with (
            patch("replication_transfer.time.sleep") as sleep,
            redirect_stdout(io.StringIO()),
            self.assertRaises(HTTPError),
        ):
            client.get("/manifest.json")
        self.assertEqual(client.http.open.call_count, 6)
        self.assertEqual([c.args[0] for c in sleep.call_args_list], [1, 2, 4, 8, 16])
        errors[-1].close()


if __name__ == "__main__":
    unittest.main()
