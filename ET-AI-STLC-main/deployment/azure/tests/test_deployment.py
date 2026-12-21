"""Offline checks for release boundaries and the ordered consumer handover."""
import copy
import json
import re
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from deployment.azure import deploy


class DeploymentTests(unittest.TestCase):
    def test_node_donors_pin_a_patched_version_and_digest_in_both_dockerfiles(self):
        root = Path(__file__).resolve().parents[3]
        references = []
        for filename in ("Dockerfile", "Dockerfile.azure"):
            with self.subTest(filename=filename):
                match = re.search(
                    r"^FROM (node:(\d+)\.(\d+)\.(\d+)-bookworm-slim@sha256:[0-9a-f]{64}) AS node$",
                    (root / filename).read_text(), re.MULTILINE,
                )
                self.assertIsNotNone(match)
                self.assertGreaterEqual(tuple(map(int, match.groups()[1:])), (22, 23, 4))
                references.append(match.group(1))
        self.assertEqual(references[0], references[1])

    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.root = Path(self.folder.name)
        self.config = json.loads((deploy.HERE / "config.example.json").read_text())
        self.infra = {
            "registryServer": "example.azurecr.io", "registryId": "/registry",
            "vaultId": "/vault", "vaultUrl": "https://example.vault.azure.net/",
            "identityId": "/identity", "identityClientId": "ingress-client",
            "identityPrincipalId": "ingress-principal", "projectPrincipalId": "project-principal",
            "projectId": "/project", "environmentId": "/environment",
            "intakeQueueId": "/bus/queues/stlc-events", "workQueueId": "/bus/queues/stlc-work-items",
            "busNamespace": "example.servicebus.windows.net",
        }
        self.images = {r: f'example.azurecr.io/stlc-{r}@sha256:{"a" * 64}' for r in ("worker", "webhook")}

    def write(self, name, value):
        path = self.root / name
        path.write_text(json.dumps(value))
        return path

    def test_example_loads_without_importing_runtime(self):
        with patch.dict("sys.modules", {"andromeda": None}):
            self.assertEqual(deploy.load_config(self.write("config.json", self.config)), self.config)

    def test_rejects_credentials_and_host_identity_in_all_environment_blocks(self):
        for block in ("commonEnvironment", "ingressEnvironment", "workerEnvironment"):
            for key in ("ADO_PAT", "AZURE_OPENAI_API_KEY", "LANGFUSE_SECRET_KEY", "LANGFUSE_PUBLIC_KEY", "AZURE_CLIENT_ID"):
                with self.subTest(block=block, key=key):
                    config = copy.deepcopy(self.config)
                    config[block][key] = "synthetic-value"
                    with self.assertRaises(ValueError):
                        deploy.load_config(self.write("config.json", config))

    def test_rejects_unknown_fields_and_credentialed_endpoint(self):
        for override in ({"credentials": {}}, {"projectEndpoint": "https://user:password@example.services.ai.azure.com/api/projects/stlc"}):
            with self.assertRaises(ValueError):
                deploy.load_config(self.write("config.json", {**self.config, **override}))

    def test_pat_fallback_requires_explicit_matching_policy(self):
        self.config["workerEnvironment"]["ADO_AUTH_MODE"] = "pat"
        with self.assertRaises(ValueError):
            deploy.load_config(self.write("config.json", self.config))
        self.config["workerEnvironment"]["STLC_ALLOWED_ADO_AUTH_MODES"] = "pat"
        deploy.load_config(self.write("config.json", self.config))

    def test_worker_and_ingress_have_separate_identity_and_secret_references(self):
        worker, ingress = deploy.release_environment(self.config, self.infra)
        self.assertNotIn("AZURE_CLIENT_ID", worker)
        self.assertNotIn("STLC_RUNTIME_AZURE_KEY_VAULT_URL", ingress)
        self.assertNotIn("STLC_SERVICE_BUS_NAMESPACE", worker)
        self.assertEqual(ingress["AZURE_CLIENT_ID"], "ingress-client")
        definition = deploy.ingress_definition(self.config, self.infra, self.images["webhook"], ingress)
        self.assertFalse(definition["properties"]["configuration"]["ingress"]["external"])
        env = definition["properties"]["template"]["containers"][0]["env"]
        self.assertIn({"name": "ADO_WEBHOOK_SHARED_SECRET", "secretRef": "ado-hook"}, env)
        self.assertEqual(definition["properties"]["template"]["scale"], {"minReplicas": 1, "maxReplicas": 1})

    def test_images_must_be_digests_in_the_target_registry_and_role_repository(self):
        deploy.validate_images(self.images, self.infra)
        for image in ("example.azurecr.io/stlc-worker:latest", self.images["webhook"],
                      'other.azurecr.io/stlc-worker@sha256:' + 'a' * 64):
            with self.assertRaises(ValueError):
                deploy.validate_images({**self.images, "worker": image}, self.infra)

    def test_release_preserves_explicit_ingress_reachability(self):
        for external in (True, False):
            with self.subTest(external=external):
                config = deploy.load_config(self.write("ingress-config.json", {
                    **self.config, "ingressExternal": external,
                }))
                _, environment = deploy.release_environment(config, self.infra)
                definition = deploy.ingress_definition(config, self.infra, self.images["webhook"], environment)
                self.assertIs(definition["properties"]["configuration"]["ingress"]["external"], external)
        config = {k: v for k, v in self.config.items() if k != "ingressExternal"}
        definition = deploy.ingress_definition(config, self.infra, self.images["webhook"], {})
        self.assertFalse(definition["properties"]["configuration"]["ingress"]["external"])

    def test_ingress_reachability_rejects_nonboolean_configuration(self):
        for value in ("false", "true", 0, 1, None):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, "ingressExternal"):
                deploy.load_config(self.write("invalid-ingress.json", {
                    **self.config, "ingressExternal": value,
                }))

    def test_broker_settings_and_inference_mode_are_allowed_nonsecret_configuration(self):
        self.config["commonEnvironment"]["ADO_TOKEN_BROKER_AUDIENCE"] = "api-client-id"
        self.config["ingressEnvironment"].update(
            ADO_TOKEN_BROKER_ENABLED="true", ADO_TOKEN_BROKER_TENANT_ID="tenant-id")
        self.config["workerEnvironment"].update(
            ADO_ENTRA_CREDENTIAL="broker", ADO_TOKEN_BROKER_URL="https://aca.example.test/auth/azure-devops/token",
            AZURE_OPENAI_AUTH_MODE="entra",
            AZURE_OPENAI_ENDPOINT="https://models.example.test/",
            AZURE_OPENAI_API_VERSION="2025-04-01-preview")
        config = deploy.load_config(self.write("broker-config.json", self.config))
        worker, ingress = deploy.release_environment(config, self.infra)
        self.assertEqual(ingress["ADO_TOKEN_BROKER_MANAGED_IDENTITY_CLIENT_ID"], "ingress-client")
        self.assertEqual(worker["ADO_ENTRA_CREDENTIAL"], "broker")
        self.assertEqual(worker["AZURE_OPENAI_AUTH_MODE"], "entra")
        self.assertEqual(worker["AZURE_OPENAI_ENDPOINT"], "https://models.example.test/")
        self.assertEqual(worker["AZURE_OPENAI_API_VERSION"], "2025-04-01-preview")
        self.assertNotIn("ADO_TOKEN_BROKER_ENABLED", worker)

    def test_broker_rollout_allows_the_deployed_worker_and_preserves_explicit_principals(self):
        self.config["ingressEnvironment"].update(
            ADO_TOKEN_BROKER_ENABLED="true", ADO_TOKEN_BROKER_ALLOWED_PRINCIPAL_IDS="old-worker")
        config = self.write("broker-config.json", self.config)
        infra = self.write("infra.json", self.infra)
        images = self.write("images.json", {"images": self.images})
        with patch.object(deploy, "grant"), \
             patch.object(deploy, "deploy_worker", return_value={"principalId": "new-worker"}), \
             patch.object(deploy, "deploy_ingress") as ingress:
            deploy.main(["release", "--apply", "--config", str(config), "--infrastructure", str(infra),
                         "--images", str(images), "--output", str(self.root / "release")])
        env = ingress.call_args.args[1]["properties"]["template"]["containers"][0]["env"]
        allowed = next(v["value"] for v in env if v["name"] == "ADO_TOKEN_BROKER_ALLOWED_PRINCIPAL_IDS")
        self.assertEqual(set(allowed.split(",")), {"old-worker", "new-worker"})

    def test_dedicated_broker_identity_is_attached_without_replacing_platform_identity(self):
        identity = "/subscriptions/00000000-0000-0000-0000-000000000000/resourceGroups/example/providers/Microsoft.ManagedIdentity/userAssignedIdentities/ado"
        client = "11111111-1111-1111-1111-111111111111"
        self.config["adoTokenBrokerManagedIdentityId"] = identity
        self.config["ingressEnvironment"].update(
            ADO_TOKEN_BROKER_ENABLED="true", ADO_TOKEN_BROKER_MANAGED_IDENTITY_CLIENT_ID=client)
        config = deploy.load_config(self.write("dedicated-broker.json", self.config))
        worker, ingress = deploy.release_environment(config, self.infra)
        definition = deploy.ingress_definition(config, self.infra, self.images["webhook"], ingress)
        self.assertEqual(set(definition["identity"]["userAssignedIdentities"]), {"/identity", identity})
        self.assertEqual(ingress["ADO_TOKEN_BROKER_MANAGED_IDENTITY_CLIENT_ID"], client)
        self.assertEqual(ingress["AZURE_CLIENT_ID"], "ingress-client")
        self.assertNotIn("AZURE_CLIENT_ID", worker)
        registry = definition["properties"]["configuration"]["registries"][0]
        self.assertEqual(registry["identity"], "/identity")

    def test_dedicated_broker_identity_requires_valid_attachment_and_explicit_client_selection(self):
        identity = "/subscriptions/00000000-0000-0000-0000-000000000000/resourceGroups/example/providers/Microsoft.ManagedIdentity/userAssignedIdentities/ado"
        for resource_id, enabled, client in (
            ("not-an-arm-identity", "true", "11111111-1111-1111-1111-111111111111"),
            (identity, "true", ""),
            (identity, "true", "not-a-client-id"),
        ):
            with self.subTest(resource_id=resource_id, enabled=enabled, client=client):
                config = copy.deepcopy(self.config)
                config["adoTokenBrokerManagedIdentityId"] = resource_id
                config["ingressEnvironment"].update(
                    ADO_TOKEN_BROKER_ENABLED=enabled, ADO_TOKEN_BROKER_MANAGED_IDENTITY_CLIENT_ID=client)
                with self.assertRaises(ValueError):
                    deploy.load_config(self.write("invalid-broker.json", config))

    def test_dedicated_identity_can_be_staged_before_enabling_the_endpoint(self):
        self.config["adoTokenBrokerManagedIdentityId"] = "/subscriptions/00000000-0000-0000-0000-000000000000/resourceGroups/example/providers/Microsoft.ManagedIdentity/userAssignedIdentities/ado"
        self.config["ingressEnvironment"].update(
            ADO_TOKEN_BROKER_ENABLED="false",
            ADO_TOKEN_BROKER_MANAGED_IDENTITY_CLIENT_ID="11111111-1111-1111-1111-111111111111")
        config = deploy.load_config(self.write("staged-broker.json", self.config))
        _, ingress = deploy.release_environment(config, self.infra)
        definition = deploy.ingress_definition(config, self.infra, self.images["webhook"], ingress)
        self.assertEqual(len(definition["identity"]["userAssignedIdentities"]), 2)
        self.assertEqual(ingress["ADO_TOKEN_BROKER_ENABLED"], "false")

    def test_release_plan_does_not_call_azure_or_deploy(self):
        config = self.write("config.json", self.config)
        infra = self.write("infra.json", self.infra)
        images = self.write("images.json", {"images": self.images})
        with patch.object(deploy, "az", side_effect=AssertionError("Plan called Azure")):
            deploy.main(["release", "--config", str(config), "--infrastructure", str(infra),
                         "--images", str(images), "--output", str(self.root / "plan")])
        plan = json.loads((self.root / "plan/release-plan.json").read_text())
        self.assertEqual(plan["images"], self.images)

    def test_failed_worker_readiness_does_not_stop_the_current_ingress(self):
        config = self.write("config.json", self.config)
        infra = self.write("infra.json", self.infra)
        images = self.write("images.json", {"images": self.images})
        with patch.object(deploy, "grant") as grants, \
             patch.object(deploy, "deploy_worker", side_effect=RuntimeError("readiness failed")), \
             patch.object(deploy, "deploy_ingress") as ingress:
            with self.assertRaises(RuntimeError):
                deploy.main(["release", "--apply", "--config", str(config), "--infrastructure", str(infra),
                             "--images", str(images), "--output", str(self.root / "release")])
            ingress.assert_not_called()
            scopes = [c.args[3] for c in grants.call_args_list]
            self.assertIn("/vault/secrets/stlc-ado-hook", scopes)
            self.assertNotIn("/vault", scopes)

    def test_rollout_waits_for_zero_old_replicas_and_expired_lock_before_update(self):
        calls = []
        replicas = iter([[{"name": "old-replica"}], []])
        def fake_az(config, *args):
            calls.append(args)
            if args[:2] == ("containerapp", "list"):
                return [{"name": "stlc-example-aca"}]
            if args[:2] == ("resource", "show"):
                return "PT3M"
            if args[:3] == ("containerapp", "revision", "list"):
                return [{"name": "old", "properties": {"active": True}}]
            if args[:3] == ("containerapp", "replica", "list"):
                return next(replicas)
            if args[:2] == ("containerapp", "show"):
                return {"properties": {"latestReadyRevisionName": "new", "latestRevisionName": "new"}}
            return {}
        def sleep(seconds):
            calls.append(("sleep", seconds))
        definition = deploy.ingress_definition(self.config, self.infra, self.images["webhook"], {})
        with patch.object(deploy, "az", side_effect=fake_az), patch.object(deploy.time, "sleep", side_effect=sleep):
            deploy.deploy_ingress(self.config, definition, self.root, intake_queue_id=self.infra["intakeQueueId"])
        deactivation = next(i for i,c in enumerate(calls) if c[:3] == ("containerapp", "revision", "deactivate"))
        expiry = calls.index(("sleep", 185))
        update = next(i for i,c in enumerate(calls) if c[:2] == ("containerapp", "update"))
        self.assertLess(deactivation, expiry)
        self.assertLess(expiry, update)
        self.assertEqual(sum(c[:3] == ("containerapp", "replica", "list") for c in calls[:expiry]), 2)

    def test_invalid_live_lock_duration_does_not_stop_existing_ingress(self):
        definition = deploy.ingress_definition(self.config, self.infra, self.images["webhook"], {})
        for value in ("unknown", "PT", "PT0S", "-PT1M"):
            with self.subTest(value=value), patch.object(deploy, "az", side_effect=[
                [{"name": definition["name"]}], value,
            ]) as cli:
                with self.assertRaises(ValueError):
                    deploy.deploy_ingress(self.config, definition, self.root, intake_queue_id=self.infra["intakeQueueId"])
                self.assertFalse(any(c.args[1:4] == ("containerapp", "revision", "deactivate") for c in cli.call_args_list))


if __name__ == "__main__":
    unittest.main()
