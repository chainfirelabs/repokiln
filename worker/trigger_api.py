"""Optional authenticated HTTP endpoint that dispatches existing sync Job templates."""
from copy import deepcopy
import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import signal
import ssl
import sys
import threading
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode
from urllib.request import build_opener, HTTPSHandler, ProxyHandler, Request


class ApiError(Exception):
    def __init__(self, code):
        self.code = code


class Kubernetes:
    def __init__(self, namespace):
        host = os.environ['KUBERNETES_SERVICE_HOST']
        if ':' in host:
            host = f'[{host}]'
        self.url = f"https://{host}:{os.environ.get('KUBERNETES_SERVICE_PORT_HTTPS', '443')}"
        self.account = Path('/var/run/secrets/kubernetes.io/serviceaccount')
        context = ssl.create_default_context(cafile=str(self.account / 'ca.crt'))
        # Control-plane requests must not go through the repository/Squid proxy.
        self.opener = build_opener(ProxyHandler({}), HTTPSHandler(context=context))
        self.base = '/apis/batch/v1/namespaces/' + quote(namespace, safe='')

    def request(self, method, resource, payload=None):
        # Read projected credentials each time to support Kubernetes token rotation.
        headers = {'Authorization': 'Bearer ' + (self.account / 'token').read_text().strip(),
                   'Content-Type': 'application/json'}
        request = Request(self.url + self.base + resource, method=method, headers=headers,
                          data=json.dumps(payload).encode() if payload is not None else None)
        try:
            with self.opener.open(request, timeout=20) as response:
                return json.load(response)
        except HTTPError as error:
            raise ApiError(error.code) from None
        except (URLError, OSError, ValueError):
            raise ApiError(503) from None


def job_state(job):
    status = job.get('status', {})
    for condition in status.get('conditions', []):
        if condition.get('status') == 'True' and condition.get('type') in ('Complete', 'Failed'):
            return 'succeeded' if condition['type'] == 'Complete' else 'failed'
    return 'running' if status.get('active', 0) else 'pending'


class Trigger:
    def __init__(self, client, cronjob, ttl=3600):
        self.client = client
        self.cronjob = cronjob
        self.ttl = ttl
        self.lock = threading.Lock()

    def submit(self):
        with self.lock:
            cron = self.client.request('GET', '/cronjobs/' + self.cronjob)
            labels = cron['spec']['jobTemplate']['metadata']['labels']
            selector = ','.join(f'{k}={v}' for k, v in sorted(labels.items()))
            jobs = self.client.request('GET', '/jobs?' + urlencode({'labelSelector': selector}))
            if cron.get('status', {}).get('active') or any(
                    job_state(job) in ('pending', 'running') for job in jobs.get('items', [])):
                return 409, {'error': 'A sync Job is already pending or running'}
            spec = deepcopy(cron['spec']['jobTemplate']['spec'])
            spec['ttlSecondsAfterFinished'] = self.ttl
            labels = {**labels, 'repokiln-trigger-of': self.cronjob}
            job = self.client.request('POST', '/jobs', {
                'apiVersion': 'batch/v1', 'kind': 'Job',
                'metadata': {'generateName': self.cronjob + '-api-', 'labels': labels},
                'spec': spec})
            name = job['metadata']['name']
            return 202, {'job': name, 'status': job_state(job), 'statusUrl': '/sync/' + name}

    def status(self, name):
        if not re.fullmatch(re.escape(self.cronjob) + r'-api-[a-z0-9-]+', name):
            return 404, {'error': 'Job not found'}
        job = self.client.request('GET', '/jobs/' + name)
        if job.get('metadata', {}).get('labels', {}).get('repokiln-trigger-of') != self.cronjob:
            return 404, {'error': 'Job not found'}
        return 200, {'job': name, 'status': job_state(job)}


def handler_for(trigger, token):
    class Handler(BaseHTTPRequestHandler):
        def setup(self):
            super().setup()
            self.connection.settimeout(30)

        def log_message(self, *_args):
            # Avoid logging request headers, tokens or attacker-supplied paths.
            pass

        def reply(self, code, body):
            payload = json.dumps(body).encode()
            self.send_response(code)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Cache-Control', 'no-store')
            if code == 401:
                self.send_header('WWW-Authenticate', 'Bearer')
            if code == 202:
                self.send_header('Location', body['statusUrl'])
            self.send_header('Content-Length', str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def authenticated(self):
            supplied = self.headers.get('Authorization', '').encode()
            if not hmac.compare_digest(supplied, ('Bearer ' + token).encode()):
                self.reply(401, {'error': 'Valid bearer token required'})
                return False
            return True

        def execute(self, callback):
            try:
                self.reply(*callback())
            except ApiError as error:
                print(f"Trigger Kubernetes request failed: HTTP {error.code}", file=sys.stderr, flush=True)
                if error.code == 404:
                    self.reply(404, {'error': 'Kubernetes resource not found'})
                else:
                    self.reply(503, {'error': 'Kubernetes API request failed'})
            except Exception:
                # Keep implementation errors and Kubernetes response bodies private.
                self.reply(503, {'error': 'Trigger service request failed'})

        def do_GET(self):
            if self.path == '/healthz':
                self.reply(200, {'status': 'ok'})
            elif self.authenticated():
                if self.path.startswith('/sync/'):
                    self.execute(lambda: trigger.status(self.path[len('/sync/'):]))
                else:
                    self.reply(404, {'error': 'Not found'})

        def do_POST(self):
            if not self.authenticated():
                return
            if self.path != '/sync':
                self.reply(404, {'error': 'Not found'})
                return
            try:
                length = int(self.headers.get('Content-Length', '0'))
                if self.headers.get('Transfer-Encoding') or length < 0 or length > 1024:
                    raise ValueError
                # Callers can trigger only the configured template, not supply a
                # new image, command, URL or other Kubernetes Job configuration.
                body = self.rfile.read(length)
                if body and json.loads(body) != {}:
                    raise ValueError
            except (ValueError, OSError):
                self.reply(400, {'error': 'Expected an empty request or empty JSON object'})
                return
            self.execute(trigger.submit)
    return Handler


def serve():
    token = os.environ.get('REPOKILN_TRIGGER_TOKEN', '')
    if len(token) < 16 or '\n' in token or '\r' in token:
        raise ValueError('Trigger Secret must contain a bearer token of at least 16 characters without newlines')
    namespace = os.environ['REPOKILN_NAMESPACE']
    name = os.environ['REPOKILN_CRONJOB']
    trigger = Trigger(Kubernetes(namespace), name,
                      int(os.environ.get('REPOKILN_TRIGGER_JOB_TTL', '3600')))
    server = ThreadingHTTPServer(('0.0.0.0', 8081), handler_for(trigger, token))
    signal.signal(signal.SIGTERM, lambda *_args: sys.exit(0))
    print('Trigger API listening on port 8081', flush=True)
    try:
        server.serve_forever()
    finally:
        server.server_close()
