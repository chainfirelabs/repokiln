import subprocess
import tempfile
import unittest
from copy import deepcopy
from functools import lru_cache
from pathlib import Path

import yaml

try:
    from celpy import Environment, celtypes, json_to_cel
except ImportError:
    Environment = None

CHART = Path(__file__).resolve().parents[1] / "charts/repokiln"


@lru_cache(maxsize=64)
def program(expression):
    env = Environment()
    return env.program(env.compile(expression))


@unittest.skipUnless(
    Environment, "Install webapp/requirements-test.lock for CEL regression checks"
)
class JobAdmissionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        values = yaml.safe_load((CHART / "values.yaml").read_text())
        values["webapp"].update(enabled=True, publicURL="https://review.example.com")
        values["webapp"]["database"]["existingSecret"] = "database"
        values["webapp"]["auth"]["existingSecret"] = "authentication"
        values["webapp"]["validation"]["enabled"] = True
        values["webapp"]["logSpool"]["enabled"] = True
        values["repositories"][0]["logSpool"] = {"existingSecret": "spool-reader"}
        values["replication"]["role"] = "primary"
        values["repositories"][0]["replication"] = {
            "export": True,
            "existingSecret": "gateway",
        }
        hosted=deepcopy(values['repositories'][0])
        hosted.update(name='hosted-fixture', mode='hosted', publishing={'enabled':True,'signingSecret':'signer','intakeSecret':'intake'})
        hosted.pop('replication',None)
        hosted['storage']['subPath']='hosted-fixture'
        hosted['ingress']['host']='hosted.example.com'  # Two repositories cannot both own / on one host.
        values['repositories'].append(hosted)
        cls.values=deepcopy(values)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "values.yaml"
            path.write_text(yaml.safe_dump(values))
            out = subprocess.check_output(
                ["helm", "template", "review", str(CHART), "-f", str(path)], text=True
            )
        cls.documents = [d for d in yaml.safe_load_all(out) if d]
        cls.crons = {
            d["metadata"]["name"]: d for d in cls.documents if d["kind"] == "CronJob"
        }
        cls.policies = [
            d for d in cls.documents if d["kind"] == "ValidatingAdmissionPolicy"
        ]
        cls.bindings = {
            d["spec"]["policyName"]: d
            for d in cls.documents
            if d["kind"] == "ValidatingAdmissionPolicyBinding"
        }

    def allowed(self, job):
        context = {
            "object": json_to_cel(job),
            "request": json_to_cel(
                {
                    "namespace": "default",
                    "userInfo": {
                        "username": "system:serviceaccount:default:review-app-controller"
                    },
                }
            ),
        }
        try:
            for policy in self.policies:
                spec = policy["spec"]
                if spec["matchConstraints"]["resourceRules"][0]["resources"] != [
                    "jobs"
                ]:
                    continue
                if not all(
                    program(m["expression"]).evaluate(context)
                    for m in spec.get("matchConditions", [])
                ):
                    continue
                current = dict(context)
                if "paramKind" in spec:
                    name = self.bindings[policy["metadata"]["name"]]["spec"][
                        "paramRef"
                    ]["name"]
                    current["params"] = json_to_cel(self.crons[name])
                variables = {}
                for variable in spec.get("variables", []):
                    current["variables"] = celtypes.MapType(
                        {celtypes.StringType(k): v for k, v in variables.items()}
                    )
                    variables[variable["name"]] = program(
                        variable["expression"]
                    ).evaluate(current)
                current["variables"] = celtypes.MapType(
                    {celtypes.StringType(k): v for k, v in variables.items()}
                )
                for validation in spec["validations"]:
                    if not program(validation["expression"]).evaluate(current):
                        self.last_error = validation["message"]
                        return False
            return True
        except Exception as error:
            self.last_error = str(error)
            return False

    def job(self, cron):
        return {
            "metadata": {
                "name": "repokiln-00000000-0000-0000-0000-000000000001",
                "labels": deepcopy(cron["spec"]["jobTemplate"]["metadata"]["labels"]),
            },
            "spec": deepcopy(cron["spec"]["jobTemplate"]["spec"]),
        }

    def test_legitimate_templates_and_snapshot_argument_changes(self):
        for cron in self.crons.values():
            job = self.job(cron)
            container = job["spec"]["template"]["spec"]["containers"][0]
            if container.get("args") == ["snapshot"]:
                container["args"] += [
                    "--generation",
                    "00000000-0000-0000-0000-000000000001",
                ]
            if container.get('args')==['--publish']:
                pod=job['spec']['template']['spec']
                pod['volumes'].append({'name':'publication','configMap':{'name':job['metadata']['name']+'-manifest'}})
                container['volumeMounts'].append({'name':'publication','mountPath':'/publication','readOnly':True})
            self.assertTrue(
                self.allowed(job),
                cron["metadata"]["name"] + ": " + getattr(self, "last_error", ""),
            )

    def test_images_commands_secrets_tokens_and_missing_labels_are_denied(self):
        cron = self.crons["review-debian-13"]
        for mutation in [
            "image",
            "command",
            "env",
            "secret",
            "token",
            "label",
            "init",
            "host",
            "parallelism",
            "resources",
        ]:
            job = self.job(cron)
            pod = job["spec"]["template"]["spec"]
            container = pod["containers"][0]
            if mutation == "image":
                container["image"] = "attacker/image:latest"
            if mutation == "command":
                container["command"] = ["python", "-c", "print(1)"]
            if mutation == "env":
                container.setdefault("env", []).append(
                    {"name": "PYTHONPATH", "value": "/mirror"}
                )
            if mutation == "secret":
                pod["volumes"].append(
                    {"name": "stolen", "secret": {"secretName": "database"}}
                )
            if mutation == "token":
                pod["automountServiceAccountToken"] = True
            if mutation == "label":
                job["metadata"]["labels"].pop("repokiln-admission-template")
            if mutation == "init":
                pod.setdefault("initContainers", []).append(
                    {"name": "steal", "image": "attacker/image"}
                )
            if mutation == "host":
                pod["hostNetwork"] = True
            if mutation == "parallelism":
                job["spec"]["parallelism"] = 100
            if mutation == "resources":
                container["resources"] = {}
            self.assertFalse(self.allowed(job), mutation)

    def test_replica_arguments_allow_only_scoped_uuid_arguments(self):
        values=deepcopy(self.values)
        repo=values['repositories'][0]
        values['repositories']=[repo]
        values['replication']={'role':'replica','primaryURL':'https://primary.example.com','peerID':'00000000-0000-0000-0000-000000000001','existingSecret':'peer','maxConcurrent':2}
        repo['mode']='replica';repo['replication']={'source':'debian-13'}
        with tempfile.TemporaryDirectory() as directory:
            path=Path(directory)/'values.yaml';path.write_text(yaml.safe_dump(values))
            out=subprocess.check_output(['helm','template','review',str(CHART),'-f',str(path)],text=True)
        docs=[d for d in yaml.safe_load_all(out) if d]
        self.crons={d['metadata']['name']:d for d in docs if d['kind']=='CronJob'}
        self.policies=[d for d in docs if d['kind']=='ValidatingAdmissionPolicy']
        self.bindings={d['spec']['policyName']:d for d in docs if d['kind']=='ValidatingAdmissionPolicyBinding'}
        job=self.job(self.crons['review-debian-13-replicate'])
        container=job['spec']['template']['spec']['containers'][0]
        container['args']+=['--generation','00000000-0000-0000-0000-000000000001','--repository','00000000-0000-0000-0000-000000000002']
        self.assertTrue(self.allowed(job),getattr(self,'last_error',''))
        container['args'][-1]='../../other'
        self.assertFalse(self.allowed(job))
