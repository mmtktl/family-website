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

    def test_restricted_single_replica_with_persistent_sqlite(self):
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
        self.assertEqual(self.resource("PersistentVolumeClaim")["spec"]["storageClassName"], "lvms-vg1")

    def test_no_outbound_access_and_only_router_inbound(self):
        policy = self.resource("NetworkPolicy")["spec"]
        self.assertEqual(policy["egress"], [])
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
            self.assertTrue(all(name in {"Dockerfile", "requirements.txt", "app.py"} or name.startswith(("templates/", "static/")) for name in copied))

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
