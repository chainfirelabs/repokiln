import json
import unittest
import yaml
import test_chart as original
CHART = original.CHART


class ReplicationChartTests(unittest.TestCase):
    render=original.ChartTests.render

    def values(self):
        v=yaml.safe_load((CHART/'values.yaml').read_text())
        v['webapp'].update(enabled=True, publicURL='https://repo.example.com',database={'existingSecret':'db'})
        return v

    def test_primary_gateway_is_private_and_snapshot_jobs_do_not_get_peer_or_signing_secrets(self):
        v=self.values();v['replication']['role']='primary'
        v['repositories'][0]['replication']={'export':True,'existingSecret':'gateway-secret'}
        docs=self.render(v)
        gateway=next(d for d in docs if d['kind']=='Deployment' and d['metadata']['name'].endswith('-replication'))
        pod=gateway['spec']['template']['spec']
        self.assertFalse(pod['automountServiceAccountToken'])
        self.assertTrue(pod['containers'][0]['volumeMounts'][0]['readOnly'])
        self.assertTrue(any(d['kind']=='NetworkPolicy' and d['metadata']['name']==gateway['metadata']['name'] for d in docs))
        job=next(d for d in docs if d['kind']=='CronJob' and d['metadata']['name'].endswith('-replicate'))
        self.assertTrue(job['spec']['suspend'])
        self.assertNotIn('REPLICATION_TOKEN',json.dumps(job))
        self.assertNotIn('signingSecret',json.dumps(job))
        catalog=next(d for d in docs if d['kind']=='ConfigMap' and d['metadata']['name'].endswith('-catalog'))
        self.assertTrue(json.loads(catalog['data']['repositories.json'])['repositories'][0]['replication']['export'])
        v['webapp']['enabled']=False;self.render(v,success=False)

    def test_replica_has_only_approved_transfer_job_and_protected_downloads(self):
        v=self.values();v['replication'].update(role='replica',primaryURL='https://primary.example.com',peerID='peer',existingSecret='peer-secret')
        r=v['repositories'][0];r['mode']='replica';r.pop('schedule',None)
        r['replication']={'source':'debian-13'};r['storage']['subPath']='replica-debian'
        r['access']={'enabled':True,'mode':'basic','existingSecret':'readers','externalTLS':True}
        docs=self.render(v)
        crons=[d for d in docs if d['kind']=='CronJob']
        self.assertFalse(any(d['metadata']['name']=='test-debian-13' for d in crons))
        transfer=next(d for d in crons if d['metadata']['name'].endswith('-replicate'))
        self.assertIn('peer-secret',json.dumps(transfer))
        self.assertNotIn('readers',json.dumps(transfer))
        web=next(d for d in docs if d['kind']=='Deployment' and d['metadata']['name']=='test-debian-13-web')
        self.assertNotIn('peer-secret',json.dumps(web))
        api=next(d for d in docs if d['kind']=='Deployment' and d['metadata']['name']=='test-app-api')
        self.assertNotIn('REPLICATION_TOKEN',json.dumps(api))
        controller=next(d for d in docs if d['kind']=='Deployment' and d['metadata']['name']=='test-app-controller')
        self.assertIn('peer-secret',json.dumps(controller))
        self.assertIn('replica',json.dumps(web['spec']['template']['spec']['initContainers']))
        r['trigger']={'enabled':True};self.render(v,success=False)
