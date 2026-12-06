from copy import deepcopy
import http.client
import json
from pathlib import Path
import sys
from concurrent.futures import ThreadPoolExecutor
from http.server import ThreadingHTTPServer
import threading
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'worker'))

from trigger_api import ApiError, Trigger, handler_for, job_state

TOKEN = 'test-token-with-at-least-16-characters'


class FakeKubernetes:
    def __init__(self):
        self.cron = {'spec': {'jobTemplate': {
            'metadata': {'labels': {'repokiln-repository': 'debian', 'app.kubernetes.io/instance': 'mirrors'}},
            'spec': {'backoffLimit': 2, 'template': {'spec': {
                'containers': [{'name': 'sync', 'image': 'repokiln:test',
                                'env': [{'name': 'https_proxy', 'value': 'http://squid:3128'}]}],
                'volumes': [{'name': 'data', 'nfs': {'server': 'nfs', 'path': '/repo'}}]}}}}}}
        self.jobs = {}
        self.calls = []

    def request(self, method, path, payload=None):
        self.calls.append((method, path, payload))
        if path == '/cronjobs/mirrors-debian':
            return deepcopy(self.cron)
        if path.startswith('/jobs?'):
            return {'items': deepcopy(list(self.jobs.values()))}
        if path == '/jobs' and method == 'POST':
            job = deepcopy(payload)
            job['metadata']['name'] = job['metadata'].pop('generateName') + str(len(self.jobs) + 1)
            self.jobs[job['metadata']['name']] = job
            return deepcopy(job)
        if path.startswith('/jobs/'):
            name = path.split('/')[-1]
            if name not in self.jobs:
                raise ApiError(404)
            return deepcopy(self.jobs[name])
        raise AssertionError((method, path))


class TriggerTests(unittest.TestCase):
    def setUp(self):
        self.client = FakeKubernetes()
        self.trigger = Trigger(self.client, 'mirrors-debian', ttl=3600)
        self.server = ThreadingHTTPServer(('127.0.0.1', 0), handler_for(self.trigger, TOKEN))
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()

    def request(self, method, path, body=None, token=TOKEN):
        connection = http.client.HTTPConnection('127.0.0.1', self.server.server_port, timeout=5)
        headers = {'Authorization': 'Bearer ' + token} if token is not None else {}
        connection.request(method, path, body=body, headers=headers)
        response = connection.getresponse()
        code, payload = response.status, json.loads(response.read())
        connection.close()
        return code, payload

    def test_auth_health_and_arbitrary_payload_rejection(self):
        self.assertEqual(self.request('GET', '/healthz', token=None)[0], 200)
        self.assertEqual(self.request('POST', '/sync', token=None)[0], 401)
        self.assertEqual(self.request('GET', '/sync/anything', token='bad')[0], 401)
        self.assertEqual(self.request('POST', '/sync', body='{"image":"attacker"}')[0], 400)
        self.assertEqual(self.client.calls, [])

    def test_job_template_status_and_failure(self):
        before = deepcopy(self.client.cron)
        code, payload = self.request('POST', '/sync', body='{}')
        self.assertEqual(code, 202)
        name = payload['job']
        job = self.client.jobs[name]
        original = before['spec']['jobTemplate']['spec']
        self.assertEqual(job['spec']['template'], original['template'])
        self.assertEqual(job['spec']['ttlSecondsAfterFinished'], 3600)
        self.assertEqual(self.client.cron, before)
        self.assertEqual(self.request('GET', payload['statusUrl'])[1]['status'], 'pending')
        job['status'] = {'active': 1}
        self.assertEqual(self.request('GET', payload['statusUrl'])[1]['status'], 'running')
        job['status'] = {'conditions': [{'type': 'Failed', 'status': 'True'}]}
        self.assertEqual(self.request('GET', payload['statusUrl'])[1]['status'], 'failed')
        self.assertEqual(self.request('POST', '/sync')[0], 202)
        self.assertEqual(self.request('GET', '/sync/other-repo-api-1')[0], 404)

    def test_parallel_requests_create_only_one_job_and_completed_can_run_again(self):
        with ThreadPoolExecutor(max_workers=5) as pool:
            codes = list(pool.map(lambda _: self.request('POST', '/sync')[0], range(5)))
        self.assertEqual(codes.count(202), 1)
        self.assertEqual(codes.count(409), 4)
        self.assertEqual(len(self.client.jobs), 1)
        job = next(iter(self.client.jobs.values()))
        job['status'] = {'conditions': [{'type': 'Complete', 'status': 'True'}]}
        self.assertEqual(job_state(job), 'succeeded')
        self.assertEqual(self.request('POST', '/sync')[0], 202)

    def test_active_schedule_blocks_trigger_and_api_errors_are_private(self):
        self.client.cron['status'] = {'active': [{'name': 'scheduled-sync'}]}
        self.assertEqual(self.request('POST', '/sync')[0], 409)
        self.client.cron.pop('status')
        self.client.request = lambda *args, **kwargs: (_ for _ in ()).throw(ApiError(403))
        code, payload = self.request('POST', '/sync')
        self.assertEqual(code, 503)
        self.assertEqual(payload, {'error': 'Kubernetes API request failed'})
