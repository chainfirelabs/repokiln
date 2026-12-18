import copy
import json
import tempfile
from pathlib import Path
import subprocess
import unittest
import yaml
import test_chart as original


class PrivateChartTests(unittest.TestCase):
    render=original.ChartTests.render

    def values(self):
        return yaml.safe_load((original.CHART/'values.yaml').read_text())

    def enabled(self):
        values=self.values()
        values.update(yaml.safe_load((original.CHART.parents[1]/'webapp/examples/values.yaml').read_text()))
        return values

    def test_authentication_is_explicitly_optional(self):
        values=self.values();values['repositories'][0]['access']={'enabled':False,'mode':'managedTokens','existingSecret':'unused','authorizationSecret':'unused'}
        docs=self.render(values)
        self.assertFalse(any('download-auth' in doc['metadata']['name'] for doc in docs))
        conf=next(doc for doc in docs if doc['kind']=='ConfigMap')['data']['nginx.conf']
        self.assertNotIn('auth_basic_user_file',conf)
        self.assertNotIn('auth_request /',conf)
        web=next(doc for doc in docs if doc['kind']=='Deployment')['spec']['template']['spec']
        self.assertFalse(any(volume['name']=='credentials' for volume in web['volumes']))
        values['repositories'][0]['access']['enabled']=True
        self.render(values,success=False)

    def test_basic_auth_requires_tls_and_secret_and_runs_headless(self):
        values=self.values();repo=values['repositories'][0]
        repo['access']={'enabled':True,'mode':'basic','existingSecret':'readers'}
        self.render(values,success=False)
        repo['ingress']['tls']=[{'hosts':['debian.example.com'],'secretName':'tls'}]
        docs=self.render(values)
        conf=next(doc for doc in docs if doc['kind']=='ConfigMap')['data']['nginx.conf']
        self.assertIn('auth_basic_user_file /auth-runtime/htpasswd',conf)
        self.assertIn('disable_symlinks on from=/mirror/repository',conf)
        web=next(doc for doc in docs if doc['kind']=='Deployment')['spec']['template']['spec']
        self.assertEqual(web['initContainers'][0]['name'],'init-access')
        self.assertEqual(next(v for v in web['volumes'] if v['name']=='credentials')['secret']['secretName'],'readers')
        self.assertFalse(any(m['name']=='credentials' for m in web['containers'][0]['volumeMounts']))
        del repo['access']['existingSecret'];self.render(values,success=False)

    def test_managed_auth_is_internal_and_caller_scoped(self):
        values=self.enabled();values['repositories'][0]['access']={'enabled':True,'mode':'managedTokens','authorizationSecret':'caller','externalTLS':True}
        docs=self.render(values)
        auth=next(doc for doc in docs if doc['kind']=='Deployment' and doc['metadata']['name']=='test-download-auth')['spec']['template']['spec']
        self.assertFalse(auth['automountServiceAccountToken'])
        self.assertNotIn('OIDC_CLIENT_SECRET',json.dumps(auth))
        self.assertEqual(auth['volumes'][0]['projected']['sources'][0]['secret']['name'],'caller')
        conf=next(doc for doc in docs if doc['kind']=='ConfigMap' and doc['metadata']['name']=='test-debian-13')['data']['nginx.conf']
        self.assertIn('auth_request /__repo_authorization',conf)
        self.assertIn('internal;',conf)
        self.assertTrue(any(doc['kind']=='NetworkPolicy' and doc['metadata']['name']=='test-download-auth' for doc in docs))

    def test_hosted_publishing_is_suspended_and_secrets_are_isolated(self):
        values=self.enabled();repo=values['repositories'][0];repo['mode']='hosted'
        repo['publishing']={'enabled':True,'signingSecret':'signer','intakeSecret':'intake-caller'}
        repo['access']={'enabled':False}
        docs=self.render(values)
        cron=next(doc for doc in docs if doc['kind']=='CronJob' and doc['metadata']['name']=='test-debian-13')
        self.assertTrue(cron['spec']['suspend'])
        self.assertEqual(cron['spec']['jobTemplate']['spec']['template']['spec']['containers'][0]['args'],['--publish'])
        pod=cron['spec']['jobTemplate']['spec']['template']['spec']
        self.assertEqual(next(v for v in pod['volumes'] if v['name']=='signing')['secret']['secretName'],'signer')
        for doc in docs:
            if doc['kind']=='Deployment':
                self.assertNotIn('signer',json.dumps(doc))
        intake=next(doc for doc in docs if doc['kind']=='Deployment' and doc['metadata']['name'].endswith('-intake'))
        mount=next(m for m in intake['spec']['template']['spec']['containers'][0]['volumeMounts'] if m['name']=='data')
        self.assertEqual(mount['mountPath'],'/incoming')
        self.assertTrue(mount['subPath'].endswith('.incoming'))
        catalog=next(doc for doc in docs if doc['kind']=='ConfigMap' and doc['metadata']['name'].endswith('-catalog'))
        self.assertNotIn('signer',json.dumps(catalog))
        self.assertNotIn('intake-caller',json.dumps(catalog))

    def test_hosted_read_only_can_remain_headless(self):
        values=self.values();repo=values['repositories'][0];repo['mode']='hosted';repo['publishing']={'enabled':False}
        docs=self.render(values)
        self.assertFalse(any(doc['kind']=='CronJob' for doc in docs))
        self.assertFalse(any(doc['metadata']['name'].endswith('-intake') for doc in docs))

    def test_hosted_repositories_reject_package_filters(self):
        for key in ('includePackages', 'excludePackages'):
            values=self.values();repo=values['repositories'][0];repo['mode']='hosted';repo['publishing']={'enabled':False}
            repo['apt'][key]=['vault']
            self.render(values,success=False)

    def test_spool_readers_are_read_only_and_cleanup_is_scoped(self):
        values=self.enabled();values['webapp'].setdefault('logSpool',{})['enabled']=True
        values['repositories'][0]['logSpool']={'existingSecret':'spool-reader'}
        docs=self.render(values)
        reader=next(doc for doc in docs if doc['kind']=='Deployment' and doc['metadata']['name'].endswith('-spool'))['spec']['template']['spec']
        mount=next(m for m in reader['containers'][0]['volumeMounts'] if m['name']=='data')
        self.assertTrue(mount['readOnly']);self.assertTrue(mount['subPath'].endswith('.log-spool'))
        cleanup=next(doc for doc in docs if doc['kind']=='CronJob' and doc['metadata']['name'].endswith('-spool-gc'))
        self.assertTrue(cleanup['spec']['suspend'])
        self.assertEqual(cleanup['spec']['jobTemplate']['metadata']['labels']['repokiln-kind'],'maintenance')
