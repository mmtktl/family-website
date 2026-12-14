import importlib.util
import json
from pathlib import Path
import tempfile
import unittest

from jinja2 import Environment, StrictUndefined
import yaml


ROOT = Path(__file__).resolve().parents[1]


class DeploymentTests(unittest.TestCase):
    def setUp(self):
        self.values = yaml.safe_load((ROOT / "config.yml").read_text())
        self.values.update(family_image="internal-registry/family@sha256:example", family_credentials_checksum="example")
        env = Environment(undefined=StrictUndefined)
        env.filters["to_json"] = json.dumps
        self.resources = []
        for path in sorted((ROOT / "openshift").glob("*.j2")):
            self.resources.extend(yaml.safe_load_all(env.from_string(path.read_text()).render(**self.values)))

    def resource(self, kind):
        return next(r for r in self.resources if r["kind"] == kind)

    def test_exact_https_hostname_and_no_copied_private_key(self):
        route = self.resource("Route")["spec"]
        self.assertEqual(route["host"], "family.apps.ocp4.thekutlu.de")
        self.assertEqual(route["tls"], dict(termination="edge", insecureEdgeTerminationPolicy="Redirect"))
        self.assertEqual(self.resource("Service")["spec"]["type"], "ClusterIP")

    def test_restricted_single_replica_with_external_postgres(self):
        spec = self.resource("Deployment")["spec"]
        self.assertEqual(spec["replicas"], 1)
        self.assertEqual(spec["strategy"]["type"], "Recreate")
        pod = spec["template"]["spec"]
        self.assertFalse(pod["automountServiceAccountToken"])
        self.assertTrue(pod["securityContext"]["runAsNonRoot"])
        container = pod["containers"][0]
        self.assertTrue(container["securityContext"]["readOnlyRootFilesystem"])
        self.assertEqual(container["securityContext"]["capabilities"]["drop"], ["ALL"])
        self.assertIn("@sha256:", container["image"])
        self.assertFalse(any(r['kind'] == 'PersistentVolumeClaim' for r in self.resources))
        self.assertIn('FAMILY_DATABASE_URL', str(container['env']))
        self.assertFalse(any(v.get('persistentVolumeClaim') for v in pod['volumes']))

    def test_database_and_dns_egress_and_only_router_inbound(self):
        policy = self.resource("NetworkPolicy")["spec"]
        self.assertEqual(policy['egress'][0]['ports'][0]['port'], 5432)
        self.assertFalse(any(p['port'] == 443 for rule in policy['egress'] for p in rule['ports']))
        self.assertEqual(policy["ingress"][0]["from"][0]["namespaceSelector"]["matchLabels"], {"kubernetes.io/metadata.name": "openshift-ingress"})

    def test_manifests_have_no_secret_data_and_standalone_build_is_allowlisted(self):
        self.assertFalse(any(r["kind"] == "Secret" for r in self.resources))
        spec = importlib.util.spec_from_file_location("family_build", ROOT / "scripts/build.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        with tempfile.TemporaryDirectory() as temporary:
            module.copy_sources(temporary)
            copied = {str(p.relative_to(temporary)) for p in Path(temporary).rglob("*") if p.is_file()}
            self.assertIn("app.py", copied)
            self.assertIn("templates/login.html", copied)
            self.assertNotIn("deploy.yml", copied)
            self.assertNotIn("config.yml", copied)
            self.assertIn('football.py', copied)
            self.assertNotIn('Unknown.jpeg', copied)
            self.assertIn('library.py', copied)
            self.assertTrue(all(name in {"Dockerfile", "requirements.txt", "app.py", "storage.py", "portfolio.py", "prices.py", "football.py", "library.py"} or name.startswith(("templates/", "static/")) for name in copied))

    def test_library_worker_has_separate_egress_and_database_ingress(self):
        cron = next(r for r in self.resources if r['kind'] == 'CronJob' and r['metadata']['name'] == 'family-library')
        self.assertIn('refresh-library', cron['spec']['jobTemplate']['spec']['template']['spec']['containers'][0]['command'])
        self.assertEqual(cron['spec']['concurrencyPolicy'], 'Forbid')
        for name in ('family-library', 'family-library-database'):
            policy = next(r for r in self.resources if r['kind'] == 'NetworkPolicy' and r['metadata']['name'] == name)
            self.assertIn('library', str(policy['spec']))

    def test_google_books_key_is_optional_and_only_available_to_library_worker(self):
        sync = yaml.safe_load((ROOT/'docs/platform/book-metadata-vault-sync.yml').read_text())
        self.assertEqual(sync['spec']['destination']['name'],'family-book-metadata')
        self.assertEqual(sync['spec']['destination']['transformation'],dict(excludeRaw=True,includes=['^FAMILY_GOOGLE_BOOKS_API_KEY$']))
        self.assertNotIn('rolloutRestartTargets',sync['spec'])
        for resource in self.resources:
            if resource['kind'] == 'Deployment':
                containers = resource['spec']['template']['spec']['containers']
            elif resource['kind'] == 'CronJob':
                containers = resource['spec']['jobTemplate']['spec']['template']['spec']['containers']
            else:
                continue
            env = {entry['name']:entry for entry in containers[0].get('env',[])}
            if resource['metadata']['name'] == 'family-library':
                self.assertEqual(env['FAMILY_GOOGLE_BOOKS_API_KEY']['valueFrom']['secretKeyRef'],
                    dict(name='family-book-metadata',key='FAMILY_GOOGLE_BOOKS_API_KEY',optional=True))
            else:
                self.assertNotIn('FAMILY_GOOGLE_BOOKS_API_KEY',env)

    def test_football_refresh_has_worker_egress_and_schedule(self):
        cron = next(r for r in self.resources if r['kind'] == 'CronJob' and r['metadata']['name'] == 'family-football')
        self.assertEqual(cron['spec']['schedule'], '*/5 * * * *')
        self.assertEqual(cron['spec']['timeZone'], 'Europe/Berlin')
        self.assertEqual(cron['spec']['concurrencyPolicy'], 'Forbid')
        pod = cron['spec']['jobTemplate']['spec']['template']['spec']
        self.assertIn('refresh-football', pod['containers'][0]['command'])
        self.assertFalse(pod['automountServiceAccountToken'])
        policy = next(r for r in self.resources if r['kind'] == 'NetworkPolicy' and r['metadata']['name'] == 'family-football')
        self.assertEqual(policy['spec']['podSelector'], {'matchLabels': {'family.thekutlu.de/component': 'football'}})
        self.assertTrue(any(p['port'] == 443 for rule in policy['spec']['egress'] for p in rule['ports']))
        ingress = next(r for r in self.resources if r['kind'] == 'NetworkPolicy' and r['metadata']['name'] == 'family-football-database')['spec']
        self.assertEqual(ingress['podSelector']['matchLabels'], {'cnpg.io/cluster': 'family-postgres'})
        self.assertEqual(ingress['policyTypes'], ['Ingress'])
        self.assertEqual(ingress['ingress'][0]['from'], [{'podSelector': {'matchLabels': {'family.thekutlu.de/component': 'football'}}}])
        self.assertEqual(ingress['ingress'][0]['ports'], [{'protocol': 'TCP', 'port': 5432}])

    def test_refresh_is_scheduled_nonoverlapping_and_bounded(self):
        cron = self.resource('CronJob')['spec']
        self.assertEqual(cron['schedule'], '*/15 * * * *')
        self.assertEqual(cron['concurrencyPolicy'], 'Forbid')
        self.assertEqual(cron['jobTemplate']['spec']['activeDeadlineSeconds'], 600)
        self.assertIn('refresh-prices', cron['jobTemplate']['spec']['template']['spec']['containers'][0]['command'])

    def test_only_public_database_ca_is_mounted(self):
        pods = [self.resource('Deployment')['spec']['template']['spec'],
                self.resource('Job')['spec']['template']['spec'],
                self.resource('CronJob')['spec']['jobTemplate']['spec']['template']['spec']]
        for pod in pods:
            ca = next(v for v in pod['volumes'] if v['name'] == 'postgres-ca')
            self.assertEqual(ca['secret']['items'], [{'key': 'ca.crt', 'path': 'ca.crt'}])

    def test_registry_bootstrap_is_separate_and_confirmation_gated(self):
        deploy = (ROOT / 'deploy.yml').read_text()
        registry = yaml.safe_load((ROOT / 'registry.yml').read_text())[0]
        self.assertNotIn('import_playbook', deploy)
        self.assertNotIn('registry.yml', deploy)
        first_assertions = registry['tasks'][0]['ansible.builtin.assert']['that']
        self.assertIn("registry_confirmation == 'ENABLE'", first_assertions)
        patch = next(task['kubernetes.core.k8s']['definition'] for task in registry['tasks'] if task.get('kubernetes.core.k8s', {}).get('definition', {}).get('kind') == 'Config')
        self.assertEqual(patch['spec']['replicas'], 1)
        self.assertEqual(patch['spec']['rolloutStrategy'], 'Recreate')
        self.assertEqual(patch['spec']['storage']['pvc']['claim'], 'family-registry-data')


if __name__ == "__main__":
    unittest.main()
