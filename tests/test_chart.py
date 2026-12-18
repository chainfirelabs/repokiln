import copy
import json
from pathlib import Path
import subprocess
import tempfile
import unittest

import yaml

CHART = Path(__file__).resolve().parents[1] / 'charts/repokiln'


class ChartTests(unittest.TestCase):
    def render(self, values=None, success=True):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'values.yaml'
            path.write_text(yaml.safe_dump(values or {}))
            result = subprocess.run(['helm', 'template', 'test', str(CHART), '-f', str(path)],
                                    capture_output=True, text=True)
        if success:
            self.assertEqual(result.returncode, 0, result.stderr)
            return [d for d in yaml.safe_load_all(result.stdout) if d]
        self.assertNotEqual(result.returncode, 0)

    def test_default_shared_volume_and_service_wiring(self):
        docs = self.render()
        by_kind = {d['kind']: d for d in docs}
        self.assertEqual(set(by_kind), {'ConfigMap', 'CronJob', 'Deployment', 'Service', 'Ingress'})
        cron = by_kind['CronJob']['spec']
        self.assertEqual(cron['concurrencyPolicy'], 'Forbid')
        writer = cron['jobTemplate']['spec']['template']['spec']
        web = by_kind['Deployment']['spec']['template']['spec']
        self.assertFalse(writer['volumes'][0]['nfs']['readOnly'])
        self.assertTrue(web['volumes'][0]['nfs']['readOnly'])
        self.assertEqual(writer['volumes'][0]['nfs']['path'], web['volumes'][0]['nfs']['path'])
        self.assertEqual(by_kind['Service']['spec']['selector'], by_kind['Deployment']['spec']['selector']['matchLabels'])
        self.assertNotIn('command', writer['containers'][0])
        self.assertNotIn('args', writer['containers'][0])

    def test_retention_configmap_and_schema(self):
        values = yaml.safe_load((CHART / 'values.yaml').read_text())
        values['repositories'][0]['retention'] = {'enabled': True, 'days': 14}
        docs = self.render(values)
        config = next(d for d in docs if d['kind'] == 'ConfigMap')
        self.assertEqual(json.loads(config['data']['repository.json'])['retention'],
                         {'enabled': True, 'days': 14})
        for days in (0, -1, '7', True):
            values['repositories'][0]['retention']['days'] = days
            self.render(values, success=False)

    def test_suspended_mirror_schedule_is_optional(self):
        values = yaml.safe_load((CHART / 'values.yaml').read_text())
        repo = values['repositories'][0]
        repo.pop('schedule')
        self.render(values, success=False)
        repo['suspend'] = False
        self.render(values, success=False)
        repo['suspend'] = True
        docs = self.render(values)
        cron = next(d for d in docs if d['kind'] == 'CronJob')['spec']
        self.assertTrue(cron['suspend'])
        self.assertEqual(cron['schedule'], '0 0 1 1 *')
        config = next(d for d in docs if d['kind'] == 'ConfigMap')
        self.assertNotIn('schedule', json.loads(config['data']['repository.json']))

    def test_apt_diff_reaches_worker_config_and_is_validated(self):
        values = yaml.safe_load((CHART / 'values.yaml').read_text())
        values['repositories'][0]['apt']['diff'] = 'mirror'
        docs = self.render(values)
        config = next(d for d in docs if d['kind'] == 'ConfigMap')
        self.assertEqual(json.loads(config['data']['repository.json'])['apt']['diff'], 'mirror')
        for diff in ('keep', True, ''):
            values['repositories'][0]['apt']['diff'] = diff
            self.render(values, success=False)

    def test_apt_package_filter_reaches_worker_config_and_is_validated(self):
        values = yaml.safe_load((CHART / 'values.yaml').read_text())
        apt = values['repositories'][0]['apt']
        apt.update(includePackages=['terraform', 'vault', r'consul(-esm)?'],
                   excludePackages=[r'.*-enterprise'])
        docs = self.render(values)
        config = next(d for d in docs if d['kind'] == 'ConfigMap')
        rendered = json.loads(config['data']['repository.json'])['apt']
        self.assertEqual(rendered['includePackages'], ['terraform', 'vault', r'consul(-esm)?'])
        self.assertEqual(rendered['excludePackages'], [r'.*-enterprise'])
        for key, bad in (('includePackages', 'vault'), ('includePackages', ['']),
                         ('includePackages', ['(?!x)vault']), ('excludePackages', ['a b']),
                         ('excludePackages', ['x\\d']), ('excludePackages', [3])):
            with self.subTest(key=key, bad=bad):
                broken = copy.deepcopy(values)
                broken['repositories'][0]['apt'][key] = bad
                self.render(broken, success=False)

    def test_hashicorp_example_renders_a_filtered_top_level_archive(self):
        values = yaml.safe_load((CHART / 'examples/hashicorp.yaml').read_text())
        docs = self.render(values)
        config = next(d for d in docs if d['kind'] == 'ConfigMap')
        apt = json.loads(config['data']['repository.json'])['apt']
        self.assertEqual(apt['root'], '/')
        self.assertIn('vault', apt['includePackages'])
        self.assertIn('BEGIN PGP PUBLIC KEY BLOCK', apt['signingKeys'])

    def test_shared_storage_subdirectory_creation_and_isolation(self):
        values = yaml.safe_load((CHART / 'values.yaml').read_text())
        values['repositories'][0]['storage']['subPath'] = 'debian-13'
        docs = self.render(values)
        cron = next(d for d in docs if d['kind'] == 'CronJob')
        writer = cron['spec']['jobTemplate']['spec']['template']['spec']
        web = next(d for d in docs if d['kind'] == 'Deployment')['spec']['template']['spec']
        for pod in (writer, web):
            mount = next(m for m in pod['containers'][0]['volumeMounts'] if m['name'] == 'data')
            self.assertEqual(mount['subPath'], 'debian-13')
            init = pod['initContainers'][0]
            self.assertEqual(init['args'][1], 'debian-13')
            self.assertTrue(init['securityContext']['readOnlyRootFilesystem'])
        self.assertTrue(next(v for v in web['volumes'] if v['name'] == 'data')['nfs']['readOnly'])
        self.assertFalse(next(v for v in web['volumes'] if v['name'] == 'init-data')['nfs']['readOnly'])
        init = writer['initContainers'][0]
        with tempfile.TemporaryDirectory() as directory:
            script = init['args'][0].replace("Path('/storage')", 'Path(' + repr(directory) + ')')
            for _ in range(2):
                subprocess.run(['python3', '-c', script, 'debian-13'], check=True)
            self.assertTrue((Path(directory) / 'debian-13/repository').is_dir())
            (Path(directory) / 'linked').symlink_to(Path(directory) / 'debian-13')
            result = subprocess.run(['python3', '-c', script, 'linked'], capture_output=True)
            self.assertNotEqual(result.returncode, 0)
        for invalid in ('../other', '/absolute', '.', 'nested/path', ''):
            values['repositories'][0]['storage']['subPath'] = invalid
            self.render(values, success=False)

    def test_controller_may_delete_jobs_for_cancellation(self):
        values = yaml.safe_load((CHART.parents[1] / 'webapp/examples/values.yaml').read_text())
        docs = self.render(values)
        role = next(d for d in docs if d['kind'] == 'Role' and d['metadata']['name'].endswith('-controller'))
        jobs = next(r for r in role['rules'] if r['resources'] == ['jobs'])
        self.assertEqual(jobs['verbs'], ['get', 'list', 'watch', 'create', 'delete'])
        # Still namespaced and never extended to CronJobs or other kinds.
        cron = next(r for r in role['rules'] if r['resources'] == ['cronjobs'])
        self.assertEqual(cron['verbs'], ['get', 'list', 'watch'])

    def test_optional_management_app_catalog_and_privileges(self):
        values = yaml.safe_load((CHART.parents[1] / 'webapp/examples/values.yaml').read_text())
        defaults = yaml.safe_load((CHART / 'values.yaml').read_text())
        repo = defaults['repositories'][0]
        repo['trigger'] = {'enabled': True}
        values['proxy'] = {'existingSecret': 'private-proxy'}
        repo['apt']['signingKeys'] = 'PUBLIC-KEY-PLACEHOLDER'
        values['repositories'] = [repo]
        docs = self.render(values)
        catalog = next(d for d in docs if d['kind'] == 'ConfigMap' and d['metadata']['name'].endswith('-catalog'))
        content = catalog['data']['repositories.json']
        self.assertNotIn('private-proxy', content)
        self.assertNotIn('PUBLIC-KEY-PLACEHOLDER', content)
        item = json.loads(content)['repositories'][0]
        self.assertTrue(item['manualTriggerEnabled'])
        self.assertEqual(item['id'], 'debian-13')
        self.assertFalse(any(d['metadata']['name'].endswith('-trigger') for d in docs))
        api = next(d for d in docs if d['kind'] == 'Deployment' and d['metadata']['name']=='test-app-api')['spec']['template']['spec']
        controller = next(d for d in docs if d['kind'] == 'Deployment' and d['metadata']['name']=='test-app-controller')['spec']['template']['spec']
        self.assertFalse(api['automountServiceAccountToken'])
        self.assertTrue(controller['automountServiceAccountToken'])
        self.assertNotIn('serviceAccountName', api)
        role = next(d for d in docs if d['kind']=='Role')
        self.assertFalse(any('secrets' in rule['resources'] for rule in role['rules']))
        for cron in (d for d in docs if d['kind']=='CronJob' and d['metadata']['name'].endswith(('-usage','-capacity'))):
            spec = cron['spec']['jobTemplate']['spec']['template']['spec']
            self.assertFalse(spec['automountServiceAccountToken'])
            self.assertTrue(spec['containers'][0]['volumeMounts'][0]['readOnly'])
            self.assertEqual(cron['spec']['jobTemplate']['metadata']['labels']['repokiln-kind'], 'measurement')
        migration = next(d for d in docs if d['kind']=='Job' and d['metadata']['name'].endswith('-migrate'))
        self.assertEqual(migration['metadata']['annotations']['helm.sh/hook'], 'pre-install,pre-upgrade')

    def test_mixed_backends_and_claims(self):
        values = yaml.safe_load((CHART / 'examples/multiple-repositories.yaml').read_text())
        docs = self.render(values)
        for kind in ['CronJob', 'ConfigMap', 'Deployment', 'Service', 'Ingress']:
            self.assertEqual(sum(d['kind'] == kind for d in docs), 4)
        claims = [d for d in docs if d['kind'] == 'PersistentVolumeClaim']
        self.assertEqual(len(claims), 1)  # Existing claims must never be created.
        self.assertEqual(claims[0]['metadata']['name'], 'test-ubuntu-2404')
        self.assertEqual(claims[0]['spec']['accessModes'], ['ReadWriteMany'])
        for d in docs:
            if d['kind'] == 'ConfigMap':
                cfg = json.loads(d['data']['repository.json'])
                self.assertNotIn('storage', cfg)
                self.assertEqual(cfg['name'], d['metadata']['name'].removeprefix('test-'))
        fedora = next(d for d in docs if d['kind'] == 'CronJob' and d['metadata']['name'] == 'test-fedora')
        self.assertEqual(fedora['spec']['jobTemplate']['spec']['template']['spec']['volumes'][0]['persistentVolumeClaim']['claimName'], 'fedora-mirror-rwx')

    def test_rejects_invalid_configuration(self):
        original = yaml.safe_load((CHART / 'values.yaml').read_text())
        mutations = [
            lambda r: r['storage'].update(type='unknown'),
            lambda r: r['storage'].update(pvc={'existingClaim': 'bad'}),
            lambda r: r.update(type='rpm'),
            lambda r: r['ingress'].pop('host'),
            lambda r: r['apt'].update(suites=[]),
        ]
        for mutate in mutations:
            with self.subTest(mutate=mutate):
                values = copy.deepcopy(original)
                mutate(values['repositories'][0])
                self.render(values, success=False)
        values = copy.deepcopy(original)
        values['repositories'] *= 2
        self.render(values, success=False)

    def test_upstream_method_requires_matching_url_scheme(self):
        values = yaml.safe_load((CHART / 'examples/multiple-repositories.yaml').read_text())
        values['repositories'] += [
            yaml.safe_load((CHART / f'examples/{name}.yaml').read_text())['repositories'][0]
            for name in ('alpine', 'archlinux')
        ]
        for repo in values['repositories']:
            settings = repo[repo['type']]
            settings['method'] = 'http'
            if 'baseurl' in settings:
                settings['baseurl'] = settings['baseurl'].replace('https://', 'http://', 1)
        docs = self.render(values)
        configs = [json.loads(d['data']['repository.json']) for d in docs
                   if d['kind'] == 'ConfigMap' and 'repository.json' in d['data']]
        self.assertEqual({c['type'] for c in configs}, {'apt', 'rpm', 'apk', 'pacman'})
        self.assertTrue(all(c[c['type']]['method'] == 'http' for c in configs))

        def apt_ftp(settings):
            settings['method'] = 'ftp'

        def implicit_http(settings):
            # A plain HTTP base URL needs an explicit method: http.
            settings.pop('method')

        def https_with_http_method(settings):
            settings['baseurl'] = settings['baseurl'].replace('http://', 'https://', 1)

        for index, repo in enumerate(values['repositories']):
            mutations = [apt_ftp] if repo['type'] == 'apt' else [implicit_http, https_with_http_method]
            for mutate in mutations:
                with self.subTest(repository=repo['name'], mutation=mutate.__name__):
                    invalid = copy.deepcopy(values)
                    mutate(invalid['repositories'][index][repo['type']])
                    self.render(invalid, success=False)

    def path_values(self):
        values = yaml.safe_load((CHART / 'values.yaml').read_text())
        values['webapp'].update(enabled=True, publicURL='https://repokiln.example.com',
                                database={'existingSecret': 'db'})
        debian = values['repositories'][0]
        debian['name'] = 'debian'
        debian['ingress'].update(host='mirror.example.com', path='/debian/')
        security = copy.deepcopy(debian)
        security['name'] = 'debian-security'
        security['apt'].update(host='security.debian.org', root='debian-security', suites=['trixie-security'])
        security['ingress']['path'] = '/debian-security'
        values['repositories'].append(security)
        return values

    def test_ingress_path_defaults_to_root(self):
        values = yaml.safe_load((CHART / 'values.yaml').read_text())
        docs = self.render(values)
        ingress = next(d for d in docs if d['kind'] == 'Ingress')
        self.assertEqual(ingress['spec']['rules'][0]['http']['paths'][0]['path'], '/')
        nginx = next(d for d in docs if d['kind'] == 'ConfigMap' and 'nginx.conf' in d['data'])['data']['nginx.conf']
        self.assertIn('location / {', nginx)
        self.assertNotIn('alias', nginx)
        explicit = copy.deepcopy(values)
        explicit['repositories'][0]['ingress']['path'] = '/'
        def web(docs):
            return next(d for d in docs if d['kind'] == 'Deployment' and d['metadata']['name'].endswith('-web'))
        # An explicit "/" renders exactly as the default and does not restart web pods.
        self.assertEqual(web(self.render(explicit))['spec']['template']['metadata']['annotations'],
                         web(docs)['spec']['template']['metadata']['annotations'])

    def test_ingress_path_serves_repositories_under_a_prefix(self):
        docs = self.render(self.path_values())
        paths = {d['metadata']['name']: d['spec']['rules'][0]['http']['paths'][0]['path']
                 for d in docs if d['kind'] == 'Ingress' and d['metadata']['name'].startswith('test-debian')}
        self.assertEqual(paths, {'test-debian': '/debian', 'test-debian-security': '/debian-security'})
        nginx = next(d for d in docs if d['kind'] == 'ConfigMap' and d['metadata']['name'] == 'test-debian')['data']['nginx.conf']
        self.assertRegex(nginx, r'location /debian/ \{\s+alias /mirror/repository/;')
        self.assertIn('location = /debian { return 301 /debian/; }', nginx)
        self.assertIn('location = /debian/healthz', nginx)
        self.assertIn('location = /healthz', nginx)  # Kubelet probes stay at the root.
        self.assertIn('location / { return 404; }', nginx)
        catalog = next(d for d in docs if d['kind'] == 'ConfigMap' and 'repositories.json' in d['data'])
        urls = {r['name']: (r['url'], r['ingress']['path'])
                for r in json.loads(catalog['data']['repositories.json'])['repositories']}
        self.assertEqual(urls['debian'], ('http://mirror.example.com/debian', '/debian'))
        self.assertEqual(urls['debian-security'], ('http://mirror.example.com/debian-security', '/debian-security'))

    def test_ingress_path_rejects_invalid_and_overlapping_routes(self):
        for path in ['debian', '/../debian', '/debian//x', '/.hidden', '/debian?x', '/_internal']:
            with self.subTest(path=path):
                values = self.path_values()
                values['repositories'][0]['ingress']['path'] = path
                self.render(values, success=False)
        for first, second in [('/debian', '/debian/'), ('/', '/debian'), ('/debian', '/debian/sub')]:
            with self.subTest(first=first, second=second):
                values = self.path_values()
                values['repositories'][0]['ingress']['path'] = first
                values['repositories'][1]['ingress']['path'] = second
                self.render(values, success=False)
        values = self.path_values()
        values['repositories'][1]['ingress'].update(host='other.example.com', path='/debian')
        self.render(values)  # The same path on different hosts does not overlap.

    def test_service_without_ingress_and_no_repositories(self):
        values = yaml.safe_load((CHART / 'values.yaml').read_text())
        values['repositories'][0]['ingress'] = {'enabled': False}
        self.assertFalse(any(d['kind'] == 'Ingress' for d in self.render(values)))
        self.assertEqual(self.render({'repositories': []}), [])

    def test_proxy_secrets_only_reach_sync_pod(self):
        values = yaml.safe_load((CHART / 'values.yaml').read_text())
        values['proxy'] = {'existingSecret': 'squid-auth', 'noProxy': 'localhost,.internal'}
        docs = self.render(values)
        cron = next(d for d in docs if d['kind'] == 'CronJob')
        pod = cron['spec']['jobTemplate']['spec']['template']['spec']
        env = {e['name']: e for e in pod['containers'][0]['env']}
        self.assertEqual(env['https_proxy']['valueFrom']['secretKeyRef'], {'name': 'squid-auth', 'key': 'https_proxy'})
        self.assertEqual(env['http_proxy']['valueFrom']['secretKeyRef']['key'], 'http_proxy')
        self.assertEqual(env['HTTPS_PROXY']['value'], '$(https_proxy)')
        self.assertEqual(env['no_proxy']['value'], 'localhost,.internal')
        web = next(d for d in docs if d['kind'] == 'Deployment')['spec']['template']['spec']
        self.assertNotIn('env', web['containers'][0])
        config = json.loads(next(d for d in docs if d['kind'] == 'ConfigMap')['data']['repository.json'])
        self.assertNotIn('proxy', config)
        values['proxy']['httpProxy'] = 'http://squid:3128'
        self.render(values, success=False)
        values['proxy'] = {'httpProxy': 'http://user:password@squid'}
        self.render(values, success=False)

    def test_public_proxy_environment(self):
        values = yaml.safe_load((CHART / 'values.yaml').read_text())
        values['proxy'] = {'httpProxy': 'http://squid:3128', 'httpsProxy': 'http://squid:3128'}
        docs = self.render(values)
        pod = next(d for d in docs if d['kind'] == 'CronJob')['spec']['jobTemplate']['spec']['template']['spec']
        env = {e['name']: e for e in pod['containers'][0]['env']}
        self.assertEqual(env['https_proxy']['value'], 'http://squid:3128')
        self.assertEqual(env['http_proxy']['value'], 'http://squid:3128')

    def test_global_proxy_applies_to_every_repository_and_rejects_overrides(self):
        values = yaml.safe_load((CHART / 'examples/multiple-repositories.yaml').read_text())
        values['proxy'] = {'httpProxy': 'http://squid:3128', 'httpsProxy': 'http://squid:3128',
                           'noProxy': 'localhost,.svc'}
        docs = self.render(values)
        crons = [doc for doc in docs if doc['kind'] == 'CronJob']
        self.assertEqual(len(crons), 4)
        for cron in crons:
            spec = cron['spec']['jobTemplate']['spec']['template']['spec']
            env = {entry['name']: entry for entry in spec['containers'][0]['env']}
            self.assertEqual(env['https_proxy']['value'], 'http://squid:3128')
            self.assertEqual(env['NO_PROXY']['value'], '$(no_proxy)')
        values['repositories'][0]['proxy'] = {'httpProxy': 'http://different:3128'}
        self.render(values, success=False)

    def test_global_proxy_does_not_leak_into_management_or_measurements(self):
        values = yaml.safe_load((CHART.parents[1] / 'webapp/examples/values.yaml').read_text())
        values['proxy'] = {'existingSecret': 'global-proxy-credentials'}
        docs = self.render(values)
        for doc in docs:
            if doc['kind'] == 'Deployment':
                pod = doc['spec']['template']['spec']
            elif doc['kind'] in ('Job', 'CronJob'):
                job = doc['spec']['jobTemplate'] if doc['kind'] == 'CronJob' else doc
                pod = job['spec']['template']['spec']
                if any(container['name'] == 'sync' for container in pod['containers']):
                    continue
            else:
                continue
            for container in pod.get('initContainers', []) + pod['containers']:
                self.assertFalse(any(entry['name'].lower().endswith('_proxy') for entry in container.get('env', [])))
                self.assertNotIn('global-proxy-credentials', json.dumps(container))
        cron = next(doc for doc in docs if doc['kind'] == 'CronJob' and doc['metadata']['name']=='test-debian-13')
        catalog = next(doc for doc in docs if doc['kind'] == 'ConfigMap' and doc['metadata']['name'].endswith('-catalog'))
        entry = json.loads(catalog['data']['repositories.json'])['repositories'][0]
        self.assertEqual(entry['configHash'], cron['metadata']['annotations']['repokiln-config-hash'])
        self.assertNotIn('global-proxy-credentials', json.dumps(catalog))
        old_hash = entry['configHash']
        values['proxy'] = {}
        direct = self.render(values)
        direct_cron = next(doc for doc in direct if doc['kind'] == 'CronJob' and doc['metadata']['name']=='test-debian-13')
        self.assertNotEqual(old_hash, direct_cron['metadata']['annotations']['repokiln-config-hash'])
        self.assertNotIn('env', direct_cron['spec']['jobTemplate']['spec']['template']['spec']['containers'][0])

    def test_optional_trigger_is_scoped_and_reuses_cronjob(self):
        values = yaml.safe_load((CHART / 'values.yaml').read_text())
        values['repositories'][0]['trigger'] = {
            'enabled': True, 'existingSecret': 'sync-token',
            'ingress': {'enabled': True, 'host': 'sync.example.com', 'className': 'nginx'}}
        self.render(values, success=False)
        values['repositories'][0]['trigger']['ingress']['tls'] = [{'hosts': ['sync.example.com']}]
        docs = self.render(values)
        trigger = next(d for d in docs if d['kind'] == 'Deployment' and d['metadata']['name'].endswith('-trigger'))
        pod = trigger['spec']['template']['spec']
        container = pod['containers'][0]
        self.assertEqual(container['args'], ['--serve-trigger'])
        self.assertTrue(pod['automountServiceAccountToken'])
        self.assertNotIn('volumes', pod)
        token = next(e for e in container['env'] if e['name'] == 'REPOKILN_TRIGGER_TOKEN')
        self.assertEqual(token['valueFrom']['secretKeyRef'], {'name': 'sync-token', 'key': 'token'})
        role = next(d for d in docs if d['kind'] == 'Role')
        self.assertEqual(role['rules'][0]['resourceNames'], ['test-debian-13'])
        self.assertEqual(role['rules'][1]['verbs'], ['get', 'list', 'create'])
        cron = next(d for d in docs if d['kind'] == 'CronJob')
        self.assertIn('repokiln-repository', cron['spec']['jobTemplate']['metadata']['labels'])
        self.assertFalse(cron['spec']['jobTemplate']['spec']['template']['spec']['automountServiceAccountToken'])
        config = json.loads(next(d for d in docs if d['kind'] == 'ConfigMap')['data']['repository.json'])
        self.assertNotIn('trigger', config)
        values['repositories'][0]['trigger'].pop('existingSecret')
        self.render(values, success=False)
