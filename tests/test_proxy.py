import base64
from contextlib import redirect_stdout
import io
import os
import subprocess
import sys
import unittest
from unittest.mock import patch

from test_worker import worker


class ProxyTests(unittest.TestCase):
    def test_credentials_are_redacted_without_changing_environment(self):
        endpoint = 'http://mirror%20user:p%40ss%3A%2Fword@squid.example.com:3128'
        with patch.dict(os.environ, {'https_proxy': endpoint, 'no_proxy': 'localhost'}), patch.object(worker, 'REDACTIONS', set()):
            worker.register_proxy_redactions()
            self.assertEqual(os.environ['https_proxy'], endpoint)
            self.assertEqual(os.environ['no_proxy'], 'localhost')
            output = io.StringIO()
            with redirect_stdout(output):
                worker.run([sys.executable, '-c',
                            'import os; print(os.environ["https_proxy"]); print("p@ss:/word")'])
            self.assertNotIn('p@ss:/word', output.getvalue())
            self.assertNotIn('p%40ss%3A%2Fword', output.getvalue())
            self.assertNotIn('mirror%20user', output.getvalue())
            token = base64.b64encode(b'mirror user:p@ss:/word').decode()
            self.assertEqual(worker.redact(token), '[REDACTED]')

    def test_child_failures_keep_secrets_out_of_errors(self):
        with patch.dict(os.environ, {'http_proxy': 'http://mirror:password@proxy:3128'}), patch.object(worker, 'REDACTIONS', set()):
            worker.register_proxy_redactions()
            output = io.StringIO()
            with redirect_stdout(output), self.assertRaises(subprocess.CalledProcessError) as error:
                worker.run([sys.executable, '-c', 'print("password"); exit(1)'])
            self.assertNotIn('password', str(error.exception))
            self.assertNotIn('password', output.getvalue())

    def test_no_proxy_credentials_needed_for_direct_operation(self):
        with patch.dict(os.environ, {}, clear=True), patch.object(worker, 'REDACTIONS', set()):
            worker.register_proxy_redactions()
            self.assertEqual(worker.redact('ordinary sync output'), 'ordinary sync output')
