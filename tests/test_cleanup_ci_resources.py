import importlib.machinery
import importlib.util
import io
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from openstack import exceptions
from openstack.block_storage.v3.volume import Volume
from openstack.compute.v2.server import Server

SCRIPT = Path(__file__).parents[1] / ".github" / "ci-cleanup" / "cleanup-ci-resources"
MODULE_NAME = "cleanup_ci_resources_test_module"
LOADER = importlib.machinery.SourceFileLoader(MODULE_NAME, str(SCRIPT))
SPEC = importlib.util.spec_from_loader(MODULE_NAME, LOADER)
MODULE = importlib.util.module_from_spec(SPEC)
sys.modules[MODULE_NAME] = MODULE
LOADER.exec_module(MODULE)

PROJECT_ID = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
SERVER_ID = "11111111-1111-1111-1111-111111111111"
VOLUME_ID = "22222222-2222-2222-2222-222222222222"
FIP_ID = "33333333-3333-3333-3333-333333333333"
PORT_ID = "44444444-4444-4444-4444-444444444444"
NOW = datetime(2026, 10, 9, 12, tzinfo=timezone.utc)
OLD_TIME = (NOW - timedelta(hours=48)).isoformat()


def resource(kind, **changes):
    fields = {
        "id": {"server": SERVER_ID, "volume": VOLUME_ID, "floating_ip": FIP_ID, "port": PORT_ID}.get(kind, kind),
        "name": f"test-{kind}",
        "project_id": PROJECT_ID,
        "created_at": OLD_TIME,
        "updated_at": OLD_TIME,
    }
    fields.update(
        {
            "server": {
                "status": "ACTIVE",
                "is_locked": False,
                "task_state": None,
                "attached_volumes": [],
                "key_name": None,
                "user_id": "ci-user",
            },
            "volume": {"status": "available", "attachments": []},
            "floating_ip": {
                "status": "DOWN",
                "port_id": None,
                "router_id": None,
                "fixed_ip_address": None,
                "revision_number": 5,
            },
            "port": {
                "status": "DOWN",
                "device_id": "",
                "device_owner": "",
                "binding_host_id": "",
                "binding_profile": {},
                "binding_vif_type": "unbound",
                "fixed_ips": [],
                "security_group_ids": [],
                "network_id": "test-network",
                "revision_number": 5,
            },
            "security_group": {"security_group_rules": [], "is_shared": False, "revision_number": 5},
            "network": {"is_shared": False, "is_router_external": False, "revision_number": 5},
            "subnet": {"network_id": "test-network", "revision_number": 5},
            "router": {"routes": [], "external_gateway_info": {}, "revision_number": 5},
            "keypair": {"user_id": "ci-user", "fingerprint": "known-fingerprint"},
            "load_balancer": {
                "provisioning_status": "ACTIVE",
                "vip_port_id": "vip-port",
                "vip_subnet_id": "vip-subnet",
                "vip_network_id": "vip-network",
            },
        }.get(kind, {})
    )
    return SimpleNamespace(**{**fields, **changes})


def detach_floating_ip(floating_ip):
    floating_ip.status = "DOWN"
    floating_ip.port_id = None
    floating_ip.router_id = None
    floating_ip.fixed_ip_address = None
    floating_ip.updated_at = NOW.isoformat()
    floating_ip.revision_number += 1


def http_error(status_code):
    error = exceptions.HttpException()
    error.status_code = status_code
    return error


class CleanupTestCase(unittest.TestCase):
    def setUp(self):
        logger = mock.patch.object(MODULE, "LOGGER")
        self.logger_mock = logger.start()
        self.addCleanup(logger.stop)
        self.reset_cloud()

    def reset_cloud(self):
        self.connection = SimpleNamespace(
            current_project_id=PROJECT_ID,
            compute=mock.Mock(),
            block_storage=mock.Mock(),
            network=mock.Mock(),
            load_balancer=mock.Mock(),
        )
        self.items = {}
        self.events = []
        methods = {
            "compute": {"server": "servers", "keypair": "keypairs"},
            "block_storage": {"volume": "volumes", "snapshot": "snapshots", "backup": "backups"},
            "network": {
                "floating_ip": "ips",
                "port": "ports",
                "security_group": "security_groups",
                "router": "routers",
                "subnet": "subnets",
                "network": "networks",
            },
            "load_balancer": {
                "load_balancer": "load_balancers",
                "pool": "pools",
                "member": "members",
            },
        }
        for proxy_name, kinds in methods.items():
            proxy = getattr(self.connection, proxy_name)
            for kind, plural in kinds.items():
                self.items[kind] = {}
                getattr(proxy, plural).side_effect = lambda *args, kind=kind, **kwargs: self.listed(kind, kwargs)
                singular = "ip" if kind == "floating_ip" else kind
                getattr(proxy, f"get_{singular}").side_effect = lambda identifier, kind=kind, **kwargs: self.get(
                    kind, identifier
                )
                getattr(proxy, f"delete_{singular}").side_effect = lambda item, kind=kind, **kwargs: self.events.append(
                    f"delete:{kind}"
                )
            proxy.wait_for_delete.side_effect = self.disappears
        self.connection.network.find_extension.return_value = SimpleNamespace(alias="revision-if-match")
        self.connection.compute.server_interfaces.return_value = []
        self.connection.compute.volume_attachments.side_effect = lambda server, **kwargs: [
            SimpleNamespace(id=attachment["id"], volume_id=attachment["id"], server_id=server.id)
            for attachment in self.get("server", server).attached_volumes
        ]

    def make_runner(self, **changes):
        options = {"now": NOW, "delete_resources": True, "sleep": mock.Mock()}
        return MODULE.CleanupRunner(self.connection, **{**options, **changes})

    def add(self, kind, item=None, **changes):
        item = item or resource(kind, **changes)
        self.items[kind][item.name if kind == "keypair" else item.id] = item
        return item

    def server_with_volume(self, *, volume_updated_at=OLD_TIME):
        server = self.add("server", attached_volumes=[{"id": VOLUME_ID}])
        volume = self.add(
            "volume", status="in-use", attachments=[{"server_id": server.id}], updated_at=volume_updated_at
        )
        return server, volume

    def get(self, kind, identifier):
        if not isinstance(identifier, str):
            identifier = getattr(identifier, "id", None) or identifier.name
        if identifier not in self.items[kind]:
            raise exceptions.ResourceNotFound()
        return self.items[kind][identifier]

    def listed(self, kind, query):
        selected = list(self.items[kind].values())
        for field in ("device_id", "port_id", "volume_id", "network_id", "router_id"):
            if field in query:
                selected = [item for item in selected if getattr(item, field, None) == query[field]]
        return selected

    def disappears(self, item, **kwargs):
        del kwargs
        for kind, items in self.items.items():
            for identifier, candidate in list(items.items()):
                if candidate is item:
                    self.events.append(f"wait:{kind}")
                    del items[identifier]
                    if kind == "server":
                        for attachment in item.attached_volumes:
                            volume = self.items["volume"].get(attachment["id"])
                            if volume:
                                volume.status = "available"
                                volume.attachments = []
                    return

    def assert_no_mutations(self):
        for name in ("compute", "block_storage", "network", "load_balancer"):
            calls = getattr(self.connection, name).method_calls
            self.assertEqual([call for call in calls if call[0].startswith(("delete_", "remove_", "update_"))], [])


class CompletedKeypairRunTests(unittest.TestCase):
    run_id = "52320417357"
    url = "https://api.github.com/repos/azimuth-cloud/azimuth-config/actions/runs/52320417357"

    def github_response(self, **changes):
        run = {
            "id": int(self.run_id),
            "repository": {"full_name": "azimuth-cloud/azimuth-config"},
            "path": ".github/workflows/pr.yml",
            "event": "pull_request",
            "status": "completed",
            "run_attempt": 4,
        }
        response = io.BytesIO(json.dumps(run | changes).encode())
        response.geturl = lambda: self.url
        return response

    def test_accepts_completed_single_node_runs(self):
        for path, event in (
            (".github/workflows/pr.yml", "pull_request"),
            (".github/workflows/pr.yml", "workflow_dispatch"),
            (".github/workflows/test-singlenode.yml", "workflow_dispatch"),
        ):
            response = self.github_response(path=path, event=event)
            with self.subTest(path=path, event=event):
                with mock.patch.object(MODULE, "urlopen", return_value=response) as get:
                    self.assertEqual(MODULE.completed_keypair_run_attempt(self.run_id), 4)
                    self.assertEqual(get.call_args.args[0].full_url, self.url)

    def test_rejects_active_runs_or_unexpected_run_metadata(self):
        for changes in (
            {"status": "in_progress"},
            {"status": "queued"},
            {"repository": {"full_name": "another/azimuth-config"}},
            {"id": int(self.run_id) + 1},
            {"path": ".github/workflows/test-upgrade.yml"},
            {"run_attempt": None},
        ):
            with self.subTest(changes=changes):
                with mock.patch.object(MODULE, "urlopen", return_value=self.github_response(**changes)):
                    with self.assertRaises(MODULE.ConfigurationError):
                        MODULE.completed_keypair_run_attempt(self.run_id)

    def test_failed_requests_block_run_cleanup(self):
        with mock.patch.object(MODULE, "urlopen", side_effect=TimeoutError()):
            with self.assertRaises(MODULE.ConfigurationError):
                MODULE.completed_keypair_run_attempt(self.run_id)


class CiExecutionTests(CleanupTestCase):
    def test_ci_keep_list_overrides_disposable_scope(self):
        self.add("network", id="test-network", name="portal-internal")
        self.add("subnet", id="portal-subnet")
        self.add("router", id="portal-router", name="portal-router")
        for name in ("SSH", "Default", "default"):
            self.add("security_group", id=f"group-{name}", name=name)
        self.add("keypair", name="azimuth-stackhpc-large-deploy")
        self.add("keypair", name="azimuth-disposable")
        self.make_runner(delete_all_keypairs=True).run()
        self.connection.network.delete_network.assert_not_called()
        self.connection.network.delete_subnet.assert_not_called()
        self.connection.network.delete_router.assert_not_called()
        self.connection.network.delete_security_group.assert_not_called()
        self.connection.compute.delete_keypair.assert_called_once()
        self.assertEqual(self.connection.compute.delete_keypair.call_args.args[0].name, "azimuth-disposable")

    def test_copied_script_has_no_sibling_module_requirement(self):
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "standalone-cleanup"
            shutil.copyfile(SCRIPT, target)
            result = subprocess.run(
                [sys.executable, str(target), "--help"], cwd=target.parent, check=False, capture_output=True, text=True
            )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("--delete-resources", result.stdout)
        self.assertIn("--delete-all-keypairs", result.stdout)

    def test_missing_authenticated_project_prevents_cloud_mutations(self):
        self.connection.current_project_id = None
        with self.assertRaises(MODULE.ConfigurationError):
            self.make_runner().run()
        self.assert_no_mutations()

    def test_resource_from_another_project_is_not_deleted(self):
        self.add("server", project_id="another-project")
        runner = self.make_runner()
        runner.run()
        self.assertIn(MODULE.ErrorRecord("list", "server", SERVER_ID, "project_mismatch"), runner.errors)
        self.assert_no_mutations()

    def test_dry_run_issues_no_cloud_mutations(self):
        for kind in ("server", "volume", "port"):
            self.add(kind)
        self.make_runner(delete_resources=False).run()
        self.assert_no_mutations()

    def test_empty_project_is_not_repeatedly_fully_scanned(self):
        runner = self.make_runner()
        runner.run()
        for name, method in (("compute", "servers"), ("block_storage", "volumes"), ("network", "ports")):
            self.assertLessEqual(getattr(getattr(self.connection, name), method).call_count, 2)
        self.connection.compute.keypairs.assert_not_called()
        self.assert_no_mutations()

    def test_main_releases_eligible_fip(self):
        ip = self.add("floating_ip")
        runner = self.make_runner()
        with (
            mock.patch.object(MODULE.openstack, "connect", return_value=self.connection),
            mock.patch.object(MODULE, "CleanupRunner", return_value=runner),
            mock.patch.object(sys, "argv", [str(SCRIPT), "--delete-resources"]),
            mock.patch.dict(MODULE.os.environ, {"OS_CLOUD": "unit-test"}, clear=True),
        ):
            self.assertEqual(MODULE.main(), 0)
        self.connection.network.delete_ip.assert_called_once_with(ip, ignore_missing=True, if_revision=5)
        self.assertEqual(runner.errors, [])

    def test_octavia_list_failure_blocks_dependent_ports_but_not_servers_or_volumes(self):
        self.add("server")
        self.add("volume")
        self.add("port")
        self.connection.load_balancer.load_balancers.side_effect = http_error(503)
        runner = self.make_runner()
        runner.run()
        self.connection.compute.delete_server.assert_called_once()
        self.connection.block_storage.delete_volume.assert_called_once()
        self.connection.network.delete_port.assert_not_called()
        self.connection.load_balancer.load_balancers.assert_called()
        self.assertEqual(
            {error.resource_id for error in runner.errors if error.resource_type == "load_balancer"},
            {f"project:{PROJECT_ID}", f"port:{PORT_ID}"},
        )

    def test_failed_dependency_get_reports_volume_being_checked_for_server(self):
        self.add("server", attached_volumes=[{"id": VOLUME_ID}])
        self.connection.block_storage.get_volume.side_effect = http_error(503)
        runner = self.make_runner()
        runner.run()
        self.assertEqual(runner.errors, [MODULE.ErrorRecord("get", "volume", VOLUME_ID, "http_503")])
        self.assert_no_mutations()

    def test_filtered_list_error_reports_filter_id(self):
        self.add("volume")
        self.connection.block_storage.snapshots.side_effect = http_error(503)
        runner = self.make_runner()
        runner.run()
        self.assertEqual(runner.errors, [MODULE.ErrorRecord("list", "snapshot", f"volume_id:{VOLUME_ID}", "http_503")])
        self.assert_no_mutations()

    def test_router_interface_wait_error_identifies_router_and_port(self):
        self.add("network", id="test-network")
        self.add("subnet", id="test-subnet")
        router = self.add("router", id="55555555-5555-5555-5555-555555555555")
        self.add(
            "port",
            device_id=router.id,
            device_owner="network:router_interface",
            fixed_ips=[{"subnet_id": "test-subnet"}],
        )
        self.connection.network.wait_for_delete.side_effect = http_error(503)
        runner = self.make_runner()
        runner.run()
        self.connection.network.delete_router.assert_not_called()
        self.assertIn(
            MODULE.ErrorRecord("wait", "router_interface", f"router:{router.id}:port:{PORT_ID}", "http_503"),
            runner.errors,
        )

    def test_keypair_get_error_identifies_key_name_and_authenticated_project(self):
        key = self.add("keypair", name="azimuth-test")
        self.connection.compute.get_keypair.side_effect = http_error(403)
        runner = self.make_runner(delete_resources=False, delete_all_keypairs=True)
        runner.run()
        scope = f"keypair:{key.name}:authenticated_project:{PROJECT_ID}"
        self.assertEqual(runner.errors, [MODULE.ErrorRecord("get", "keypair", scope, "http_403")])
        self.assert_no_mutations()

    def test_detail_lookup_treats_only_not_found_as_absence(self):
        runner = self.make_runner()
        for kind, proxy, method in (
            ("server", self.connection.compute, "get_server"),
            ("volume", self.connection.block_storage, "get_volume"),
            ("floating_ip", self.connection.network, "get_ip"),
        ):
            with self.subTest(resource=kind):
                lookup = getattr(proxy, method)
                lookup.side_effect = exceptions.ResourceNotFound()
                self.assertIsNone(runner.get_resource(kind, "missing-resource"))
                forbidden = http_error(403)
                lookup.side_effect = forbidden
                with self.assertRaises(exceptions.HttpException) as raised:
                    runner.get_resource(kind, "hidden-resource")
                self.assertIs(raised.exception, forbidden)


class ServerCleanupTests(CleanupTestCase):
    def test_servers_older_than_six_hours_are_selected(self):
        selected = self.add("server", updated_at=(NOW - timedelta(hours=7)).isoformat())
        self.add("server", id="young-server", updated_at=(NOW - timedelta(hours=5)).isoformat())
        runner = self.make_runner()
        runner.run()
        self.connection.compute.delete_server.assert_called_once_with(selected, ignore_missing=True)
        self.assertEqual(runner.stats["server.deleted"], 1)

    def test_error_server_age_uses_creation_time(self):
        self.add("server", status="ERROR", updated_at=NOW.isoformat())
        self.make_runner().run()
        self.connection.compute.delete_server.assert_called_once()

    def test_list_detail_404_is_idempotent(self):
        self.add("server")
        self.connection.compute.get_server.side_effect = exceptions.ResourceNotFound()
        runner = self.make_runner()
        runner.run()
        self.connection.compute.delete_server.assert_not_called()
        self.assertEqual(runner.errors, [])

    def test_locked_server_is_preserved(self):
        self.add("server", is_locked=True)
        self.make_runner().run()
        self.connection.compute.delete_server.assert_not_called()

    def test_server_changes_are_rechecked_before_delete(self):
        for changes in ({"is_locked": True}, {"updated_at": NOW.isoformat()}):
            with self.subTest(changes=changes):
                self.reset_cloud()
                old = self.add("server")
                self.connection.compute.get_server.side_effect = [old, resource("server", **changes)]
                self.make_runner().run()
                self.connection.compute.delete_server.assert_not_called()
                self.connection.compute.wait_for_delete.assert_not_called()

    def test_confirmed_server_deletion_precedes_volume_delete(self):
        self.server_with_volume()
        self.make_runner().run()
        self.assertIn("wait:server", self.events)
        self.assertIn("delete:volume", self.events)
        self.assertLess(self.events.index("wait:server"), self.events.index("delete:volume"))

    def test_failed_server_delete_preserves_dependants(self):
        self.server_with_volume()
        self.connection.compute.delete_server.side_effect = http_error(500)
        runner = self.make_runner()
        runner.run()
        self.connection.compute.wait_for_delete.assert_not_called()
        self.connection.block_storage.delete_volume.assert_not_called()
        self.assertTrue(runner.errors)

    def test_final_server_timeout_is_bounded_and_preserves_volume(self):
        self.server_with_volume()
        self.connection.compute.wait_for_delete.side_effect = exceptions.ResourceTimeout()
        runner = self.make_runner()
        runner.run()
        self.assertEqual(self.connection.compute.delete_server.call_count, 2)
        self.connection.block_storage.delete_volume.assert_not_called()
        self.assertTrue(runner.errors)

    def test_retry_keeps_volumes_seen_before_attachments_change(self):
        server, first = self.server_with_volume(volume_updated_at=NOW.isoformat())
        second = self.add(
            "volume",
            id="second-volume",
            status="in-use",
            attachments=[{"server_id": SERVER_ID}],
            updated_at=NOW.isoformat(),
        )
        attempts = 0

        def wait(item, **kwargs):
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                first.status, first.attachments = "available", []
                server.attached_volumes = [{"id": second.id}]
                server.updated_at = NOW.isoformat()
                raise exceptions.ResourceTimeout()
            self.disappears(item, **kwargs)

        self.connection.compute.wait_for_delete.side_effect = wait
        runner = self.make_runner()
        runner.run()
        self.assertEqual(self.connection.compute.delete_server.call_count, 2)
        self.assertEqual(
            {call.args[0].id for call in self.connection.block_storage.delete_volume.call_args_list},
            {first.id, second.id},
        )
        self.assertEqual(runner.errors, [])

    def test_failed_server_followups_do_not_leak_into_the_next_server_cleanup(self):
        failed, preserved = self.server_with_volume(volume_updated_at=NOW.isoformat())
        completed = self.add("server", id="second-server", attached_volumes=[{"id": "second-volume"}])
        removed = self.add(
            "volume",
            id="second-volume",
            status="in-use",
            attachments=[{"server_id": completed.id}],
            updated_at=NOW.isoformat(),
        )

        def wait(item, **kwargs):
            if item is failed:
                preserved.status, preserved.attachments = "available", []
                failed.attached_volumes = []
                failed.updated_at = NOW.isoformat()
                raise exceptions.ResourceTimeout()
            self.disappears(item, **kwargs)

        self.connection.compute.wait_for_delete.side_effect = wait
        runner = self.make_runner()
        runner.run()
        self.connection.block_storage.delete_volume.assert_called_once_with(removed, ignore_missing=True)
        self.assertIn(failed.id, self.items["server"])
        self.assertIn(preserved.id, self.items["volume"])
        self.assertTrue(runner.errors)

    def test_server_disappearing_between_retries_still_releases_its_dependants(self):
        server, volume = self.server_with_volume(volume_updated_at=NOW.isoformat())
        port = self.add("port", status="ACTIVE", device_owner="compute:nova", device_id=server.id)
        ip = self.add("floating_ip", status="ACTIVE", port_id=port.id, fixed_ip_address="192.0.2.5")
        self.connection.compute.wait_for_delete.side_effect = exceptions.ResourceTimeout()
        runner = self.make_runner()

        def concurrent_teardown(_delay):
            self.disappears(server)
            detach_floating_ip(ip)

        runner.sleep.side_effect = concurrent_teardown
        runner.run()
        self.connection.compute.delete_server.assert_called_once()
        self.connection.block_storage.delete_volume.assert_called_once_with(volume, ignore_missing=True)
        self.connection.network.delete_ip.assert_called_once_with(ip, ignore_missing=True, if_revision=6)
        self.assertEqual(runner.stats["server.absent"], 1)
        self.assertEqual(runner.errors, [])

    def test_server_disappearing_at_retry_final_recheck_still_releases_its_dependants(self):
        server, volume = self.server_with_volume(volume_updated_at=NOW.isoformat())
        port = self.add("port", status="ACTIVE", device_owner="compute:nova", device_id=server.id)
        ip = self.add("floating_ip", status="ACTIVE", port_id=port.id, fixed_ip_address="192.0.2.5")
        self.connection.compute.wait_for_delete.side_effect = exceptions.ResourceTimeout()
        reads = 0

        def get_server(identifier):
            nonlocal reads
            reads += 1
            if reads == 5:
                self.disappears(server)
                detach_floating_ip(ip)
            return self.get("server", identifier)

        self.connection.compute.get_server.side_effect = get_server
        runner = self.make_runner()
        runner.run()
        self.connection.compute.delete_server.assert_called_once()
        self.connection.block_storage.delete_volume.assert_called_once_with(volume, ignore_missing=True)
        self.connection.network.delete_ip.assert_called_once_with(ip, ignore_missing=True, if_revision=6)
        self.assertEqual(runner.stats["server.absent"], 1)
        self.assertEqual(runner.stats["server.deleted"], 0)
        self.assertEqual(runner.errors, [])

    def test_accepted_delete_retries_after_timestamp_change_but_stops_for_new_lock(self):
        for locked in (False, True):
            with self.subTest(newly_locked=locked):
                self.reset_cloud()
                server, _ = self.server_with_volume(volume_updated_at=NOW.isoformat())
                server.fault = {"code": 500, "message": "MessagingTimeout", "details": "secret-token"}
                attempts = 0

                def wait(item, server=server, locked=locked, **kwargs):
                    nonlocal attempts
                    attempts += 1
                    if attempts == 1:
                        server.updated_at = NOW.isoformat()
                        server.is_locked = locked
                        raise exceptions.ResourceTimeout("secret-token")
                    self.disappears(item, **kwargs)

                self.connection.compute.wait_for_delete.side_effect = wait
                runner = self.make_runner()
                runner.run()
                self.assertEqual(self.connection.compute.delete_server.call_count, 1 if locked else 2)
                self.assertEqual(self.connection.block_storage.delete_volume.call_count, 0 if locked else 1)
                self.assertEqual(runner.stats["server.deleted"], int(not locked))
                self.assertTrue(
                    all("force" not in call.kwargs for call in self.connection.compute.delete_server.call_args_list)
                )
                self.assertNotIn("secret-token", " ".join(str(call) for call in self.logger_mock.method_calls))


class DependencyTests(CleanupTestCase):
    def test_available_volume_with_nova_reference_is_not_deleted(self):
        self.add("server", updated_at=NOW.isoformat(), attached_volumes=[{"id": VOLUME_ID}])
        self.add("volume")
        self.make_runner().run()
        self.connection.block_storage.delete_volume.assert_not_called()

    def test_volume_snapshot_reference_prevents_delete(self):
        self.add("volume")
        self.add("snapshot", volume_id=VOLUME_ID)
        self.make_runner().run()
        self.connection.block_storage.delete_volume.assert_not_called()

    def test_unknown_cinder_attachments_are_not_treated_as_empty(self):
        item = Volume.existing(
            id=VOLUME_ID,
            status="available",
            created_at=OLD_TIME,
            updated_at=OLD_TIME,
            **{"os-vol-tenant-attr:tenant_id": PROJECT_ID},
        )
        self.add("volume", item)
        self.make_runner().run()
        self.connection.block_storage.delete_volume.assert_not_called()

    def test_backup_api_failure_blocks_volume_but_not_server(self):
        self.add("server")
        self.add("volume")
        self.connection.block_storage.backups.side_effect = http_error(403)
        runner = self.make_runner()
        runner.run()
        self.connection.compute.delete_server.assert_called_once()
        self.connection.block_storage.delete_volume.assert_not_called()
        self.assertTrue(runner.errors)

    def test_fip_referenced_port_without_conditional_delete_support_is_preserved(self):
        self.add("port")
        self.add("floating_ip", status="ACTIVE", port_id=PORT_ID, fixed_ip_address="192.0.2.1")
        self.connection.network.find_extension.return_value = None
        self.make_runner().run()
        self.connection.network.delete_port.assert_not_called()
        self.connection.network.delete_ip.assert_not_called()

    def test_service_owned_port_is_not_deleted_as_an_orphan(self):
        self.add("port", device_owner="network:ha_router_replicated_interface", device_id="router-id")
        self.make_runner().run()
        self.connection.network.delete_port.assert_not_called()

    def test_old_unassociated_floating_ip_is_released(self):
        for status in ("DOWN", "ERROR"):
            with self.subTest(status=status):
                self.reset_cloud()
                ip = self.add("floating_ip", status=status)
                self.make_runner().run()
                self.connection.network.delete_ip.assert_called_once_with(ip, ignore_missing=True, if_revision=5)

    def test_neutron_resources_without_integer_revision_are_preserved(self):
        for kind in ("floating_ip", "port", "security_group", "router", "subnet", "network"):
            for revision in (None, "5", True, 5.0):
                with self.subTest(resource=kind, revision=revision):
                    self.reset_cloud()
                    item = self.add(kind, revision_number=revision)
                    if kind == "subnet":
                        self.add("network", id=item.network_id)
                    self.make_runner().cleanup_one(kind, item)
                    self.assert_no_mutations()

    def test_neutron_deletion_requires_conditional_delete_support(self):
        self.add("floating_ip")
        self.add("port")
        self.connection.network.find_extension.return_value = None
        self.make_runner().run()
        self.assert_no_mutations()

    def test_failed_revision_support_lookup_for_fip_on_port_is_reported_without_deleting(self):
        self.add("floating_ip", port_id=PORT_ID)
        self.add("port")
        self.connection.network.find_extension.side_effect = http_error(403)
        runner = self.make_runner()
        runner.run()
        self.assert_no_mutations()
        self.assertEqual(
            runner.errors, [MODULE.ErrorRecord("check_revision_support", "floating_ip", FIP_ID, "http_403")]
        )

    def test_idle_unreferenced_port_can_be_deleted(self):
        for fields in (
            {},
            {"allowed_address_pairs": [{"ip_address": "192.0.2.10"}]},
            {"resource_request": {"resources": {"NET_BW_EGR_KILOBIT_PER_SEC": 1000}}},
            {"fixed_ips": None},
        ):
            with self.subTest(fields=fields):
                self.reset_cloud()
                port = self.add("port", **fields)
                self.make_runner().run()
                self.connection.network.delete_port.assert_called_once_with(port, ignore_missing=True, if_revision=5)

    def test_port_binding_or_trunk_membership_prevents_orphan_deletion(self):
        for fields in (
            {"binding_host_id": "compute-host"},
            {"binding_profile": {"allocation": "placement-resource-provider"}},
            {"binding_vif_type": "ovs"},
            {"trunk_details": {"trunk_id": "trunk-id"}},
        ):
            with self.subTest(fields=fields):
                self.reset_cloud()
                self.add("port", allowed_address_pairs=[{"ip_address": "192.0.2.10"}], **fields)
                self.make_runner().run()
                self.connection.network.delete_port.assert_not_called()

    def test_nova_interface_reference_blocks_ownerless_port_deletion(self):
        self.add("port")
        self.add("server", updated_at=NOW.isoformat())
        self.connection.compute.server_interfaces.return_value = [SimpleNamespace(port_id=PORT_ID)]
        self.make_runner().run()
        self.connection.network.delete_port.assert_not_called()

    def test_interface_lookup_retries_a_paginated_404(self):
        server = self.add("server")

        def interrupted_page():
            yield SimpleNamespace(port_id="stale-port")
            raise exceptions.ResourceNotFound()

        interfaces = self.connection.compute.server_interfaces
        interfaces.side_effect = [interrupted_page(), [SimpleNamespace(port_id=PORT_ID)]]
        runner = self.make_runner()
        self.assertEqual(runner.nova_port_ids(), {PORT_ID})
        self.assertEqual(interfaces.call_args_list, [mock.call(server), mock.call(server)])
        self.connection.compute.get_server.assert_not_called()
        self.assertFalse(runner.errors)

    def test_interface_404_for_a_deleted_server_does_not_hide_other_servers_ports(self):
        missing = resource("server")
        live = self.add("server", id="55555555-5555-5555-5555-555555555555")
        self.connection.compute.servers.side_effect = lambda **kwargs: [missing, live]
        interfaces = self.connection.compute.server_interfaces
        interfaces.side_effect = [
            exceptions.ResourceNotFound(),
            exceptions.ResourceNotFound(),
            [SimpleNamespace(port_id=PORT_ID)],
        ]
        runner = self.make_runner()
        self.assertEqual(runner.nova_port_ids(), {PORT_ID})
        self.assertEqual(interfaces.call_args_list, [mock.call(missing), mock.call(missing), mock.call(live)])
        self.connection.compute.get_server.assert_called_once_with(missing.id)
        self.assertFalse(runner.errors)

    def test_unreadable_server_interfaces_block_port_deletion_and_scan_the_next_server(self):
        for lookup_errors, parent_error in (
            ([exceptions.ResourceNotFound(), exceptions.ResourceNotFound()], None),
            ([exceptions.ResourceNotFound(), exceptions.ResourceNotFound()], http_error(503)),
            ([http_error(403)], None),
        ):
            with self.subTest(lookup_errors=lookup_errors, parent_error=parent_error):
                self.reset_cloud()
                port = self.add("port")
                server = self.add("server")
                other = self.add("server", id="55555555-5555-5555-5555-555555555555")
                interfaces = self.connection.compute.server_interfaces
                interfaces.side_effect = [*lookup_errors, []]
                if parent_error:
                    self.connection.compute.get_server.side_effect = parent_error
                runner = self.make_runner()
                runner.cleanup_one("port", port)
                self.assertEqual(
                    interfaces.call_args_list, [mock.call(server)] * len(lookup_errors) + [mock.call(other)]
                )
                self.assertIn(f"server:{SERVER_ID}", runner.summary_markdown())
                if parent_error:
                    self.assertIn(f"`get` `server` `{SERVER_ID}`: `http_503`", runner.summary_markdown())
                self.connection.network.delete_port.assert_not_called()

    def test_freshly_detached_old_floating_ip_is_preserved(self):
        self.add("floating_ip", updated_at=NOW.isoformat())
        self.make_runner().run()
        self.connection.network.delete_ip.assert_not_called()

    def test_security_group_referenced_by_port_is_preserved(self):
        self.add("security_group", id="group-id")
        self.add(
            "port", status="ACTIVE", device_owner="compute:nova", device_id="server-id", security_group_ids=["group-id"]
        )
        self.make_runner().run()
        self.connection.network.delete_security_group.assert_not_called()

    def test_security_group_rules_only_block_deletion_for_other_groups(self):
        for own_rules, other_rules, delete in (
            (None, [], True),
            ([{"remote_group_id": "group-id"}], [], True),
            ([], None, False),
            ([], [{"remote_group_id": "group-id"}], False),
        ):
            with self.subTest(own_rules=own_rules, other_rules=other_rules):
                self.reset_cloud()
                group = self.add("security_group", id="group-id", security_group_rules=own_rules)
                self.add(
                    "security_group", id="other-group", security_group_rules=other_rules, created_at=NOW.isoformat()
                )
                self.make_runner().run()
                self.assertEqual(self.connection.network.delete_security_group.call_count, int(delete))
                if delete:
                    self.connection.network.delete_security_group.assert_called_once_with(
                        group, ignore_missing=True, if_revision=5
                    )

    def test_shared_network_is_preserved(self):
        self.add("network", is_shared=True)
        self.make_runner().run()
        self.connection.network.delete_network.assert_not_called()

    def test_router_interface_removed_before_router_subnet_and_network(self):
        self.add("network", id="test-network")
        self.add("subnet", id="test-subnet")
        self.add("router", id="test-router")
        self.add(
            "port",
            device_owner="network:ha_router_replicated_interface",
            device_id="test-router",
            fixed_ips=[{"ip_address": "192.0.2.1", "subnet_id": "test-subnet"}],
        )
        self.make_runner().run()
        self.connection.network.remove_interface_from_router.assert_called_once()
        self.connection.network.update_router.assert_not_called()
        self.connection.network.delete_port.assert_not_called()
        self.connection.network.delete_router.assert_called_once()
        self.connection.network.delete_subnet.assert_called_once()
        self.connection.network.delete_network.assert_called_once()
        self.assertLess(self.events.index("delete:router"), self.events.index("delete:subnet"))
        self.assertLess(self.events.index("delete:subnet"), self.events.index("delete:network"))

    def test_router_gateway_update_precedes_deletion_with_fresh_revision(self):
        for apply, remove_port in ((False, False), (True, True), (True, False)):
            with self.subTest(apply=apply, remove_port=remove_port):
                self.reset_cloud()
                router = self.add("router", external_gateway_info={"network_id": "external-network"})
                port = self.add("port", device_owner="network:router_gateway", device_id=router.id)

                def update(item, **attrs):
                    self.events.append("update:router")
                    item.external_gateway_info = attrs["external_gateway_info"]
                    item.updated_at = NOW.isoformat()
                    item.revision_number += 1
                    if remove_port:
                        self.disappears(port)
                    return item

                self.connection.network.update_router.side_effect = update
                self.make_runner(delete_resources=apply).run()
                self.connection.network.remove_gateway_from_router.assert_not_called()
                if not apply:
                    self.assert_no_mutations()
                    continue
                self.connection.network.update_router.assert_called_once_with(router, external_gateway_info={})
                if remove_port:
                    self.connection.network.delete_router.assert_called_once_with(
                        router, ignore_missing=True, if_revision=6
                    )
                    self.assertLess(self.events.index("update:router"), self.events.index("delete:router"))
                    self.assertLess(self.events.index("wait:port"), self.events.index("delete:router"))
                else:
                    self.connection.network.delete_router.assert_not_called()

    def test_failed_gateway_update_keeps_router_and_reports_error(self):
        for status in (403, 503):
            with self.subTest(status=status):
                self.reset_cloud()
                router = self.add("router", external_gateway_info={"network_id": "external-network"})
                port = self.add("port", device_owner="network:router_gateway", device_id=router.id)
                self.connection.network.update_router.side_effect = http_error(status)
                runner = self.make_runner()
                runner.run()
                self.connection.network.update_router.assert_called_once_with(router, external_gateway_info={})
                self.connection.network.delete_router.assert_not_called()
                self.connection.network.delete_port.assert_not_called()
                self.assertIn(port.id, self.items["port"])
                self.assertTrue(
                    any(
                        error.resource_type == "router" and error.error_code == f"http_{status}"
                        for error in runner.errors
                    )
                )

    def test_protected_subnet_blocks_router_interface_removal(self):
        self.add("network", id="test-network", name="portal-internal")
        self.add("subnet", id="test-subnet")
        self.add("router", id="test-router")
        self.add(
            "port",
            device_owner="network:ha_router_replicated_interface",
            device_id="test-router",
            fixed_ips=[{"ip_address": "192.0.2.1", "subnet_id": "test-subnet"}],
        )
        self.make_runner().run()
        self.connection.network.remove_interface_from_router.assert_not_called()
        self.connection.network.delete_router.assert_not_called()

    def test_router_interface_without_subnet_identity_is_preserved(self):
        for fixed_ips in (None, [], [{"ip_address": "192.0.2.1"}]):
            with self.subTest(fixed_ips=fixed_ips):
                self.reset_cloud()
                self.add("router", id="test-router")
                self.add(
                    "port",
                    device_owner="network:ha_router_replicated_interface",
                    device_id="test-router",
                    fixed_ips=fixed_ips,
                )
                self.make_runner().run()
                self.connection.network.remove_interface_from_router.assert_not_called()
                self.connection.network.delete_router.assert_not_called()


class SecurityGroupCleanupTests(CleanupTestCase):
    def reset_cloud(self):
        super().reset_cloud()
        self.network = self.connection.network
        self.network.get_security_group_rule.side_effect = self.get_rule
        self.network.delete_security_group_rule.side_effect = self.delete_rule
        self.network.delete_security_group.side_effect = self.delete_group

    def add_rule(self, owner, remote):
        rule = {
            "id": f"{owner.id}-to-{remote.id}",
            "security_group_id": owner.id,
            "remote_group_id": remote.id,
            "project_id": PROJECT_ID,
            "revision_number": 1,
        }
        owner.security_group_rules.append(rule)
        return rule

    def get_rule(self, identifier):
        rule_id = identifier if isinstance(identifier, str) else MODULE.get_field(identifier, "id")
        for group in self.items["security_group"].values():
            for rule in group.security_group_rules:
                if rule["id"] == rule_id:
                    return rule
        raise exceptions.ResourceNotFound()

    def delete_rule(self, identifier, *, ignore_missing=True, if_revision):
        rule = self.get_rule(identifier)
        self.assertEqual(if_revision, rule["revision_number"])
        owner = self.get("security_group", rule["security_group_id"])
        owner.security_group_rules.remove(rule)
        owner.revision_number += 1

    def delete_group(self, group, *, ignore_missing=True, if_revision):
        self.assertEqual(if_revision, group.revision_number)
        for other in self.items["security_group"].values():
            if other.id != group.id:
                self.assertFalse(any(rule["remote_group_id"] == group.id for rule in other.security_group_rules))

    def test_kept_group_preserves_both_ends_of_its_reference(self):
        for fields, attached in (
            ({"name": "SSH"}, False),
            ({"name": "default"}, False),
            ({"is_shared": True}, False),
            ({"created_at": NOW.isoformat()}, False),
            ({}, True),
        ):
            for reciprocal in (False, True):
                with self.subTest(fields=fields, attached=attached, reciprocal=reciprocal):
                    self.reset_cloud()
                    group = self.add("security_group", id="target")
                    kept = self.add("security_group", id="kept", **fields)
                    self.add_rule(kept, group)
                    if reciprocal:
                        self.add_rule(group, kept)
                    if attached:
                        self.add("port", status="ACTIVE", security_group_ids=[kept.id])
                    self.make_runner().run()
                    self.assert_no_mutations()

    def test_outside_reference_preserves_a_pair_with_circular_rules(self):
        first = self.add("security_group", id="first")
        second = self.add("security_group", id="second")
        ssh = self.add("security_group", id="ssh", name="SSH")
        self.add_rule(first, second)
        self.add_rule(second, first)
        self.add_rule(ssh, first)
        self.make_runner().run()
        self.assert_no_mutations()

    def test_two_unused_groups_with_circular_rules_can_be_deleted(self):
        first = self.add("security_group", id="first")
        second = self.add("security_group", id="second")
        self.add_rule(first, second)
        self.add_rule(second, first)
        self.make_runner(delete_resources=False).run()
        self.assert_no_mutations()
        runner = self.make_runner()
        runner.run()
        self.assertFalse(runner.errors)
        self.assertEqual(runner.stats["security_group.deleted"], 2)
        self.assertEqual(self.items["security_group"], {})
        self.assertTrue(self.network.get_security_group_rule.called)
        self.assertTrue(self.network.delete_security_group_rule.called)

    def test_three_group_cycle_needs_only_one_rule_removed(self):
        first = self.add("security_group", id="first")
        second = self.add("security_group", id="second")
        third = self.add("security_group", id="third")
        self.add_rule(first, second)
        self.add_rule(second, third)
        self.add_rule(third, first)
        runner = self.make_runner()
        runner.run()
        self.assertFalse(runner.errors)
        self.assertEqual(runner.stats["security_group.deleted"], 3)
        self.network.delete_security_group_rule.assert_called_once()

    def test_new_port_on_rule_owner_preserves_both_groups_before_rule_delete(self):
        first = self.add("security_group", id="first")
        second = self.add("security_group", id="second")
        self.add_rule(first, second)
        self.add_rule(second, first)

        def attach_port(identifier):
            rule = self.get_rule(identifier)
            self.add("port", status="ACTIVE", security_group_ids=[rule["security_group_id"]])
            return rule

        self.network.get_security_group_rule.side_effect = attach_port
        self.make_runner().run()
        self.assertTrue(self.network.get_security_group_rule.called)
        self.assert_no_mutations()

    def test_one_way_reference_disappears_with_its_unused_owner(self):
        target = self.add("security_group", id="target")
        owner = self.add("security_group", id="owner")
        self.add_rule(owner, target)
        # The target may have been visited before its owner in the first sweep.
        for _ in range(2):
            runner = self.make_runner()
            runner.run()
            self.assertFalse(runner.errors)
        self.assertEqual(self.items["security_group"], {})
        self.network.delete_security_group_rule.assert_not_called()

    def test_rule_revision_conflict_preserves_both_groups(self):
        first = self.add("security_group", id="first")
        second = self.add("security_group", id="second")
        rules = [self.add_rule(first, second), self.add_rule(second, first)]
        self.network.delete_security_group_rule.side_effect = http_error(412)
        runner = self.make_runner()
        runner.run()
        self.network.delete_security_group.assert_not_called()
        self.assertTrue(runner.errors)
        self.assertTrue(all(error.resource_id in {rule["id"] for rule in rules} for error in runner.errors))


class LoadBalancerTests(CleanupTestCase):
    def load_balancer_with_member(self, **changes):
        lb = self.add("load_balancer")
        self.add("pool", loadbalancers=[{"id": lb.id}])
        self.add("member", **{"address": "192.0.2.5", "subnet_id": None, **changes})
        return lb

    def test_empty_load_balancer_uses_parent_cascade(self):
        self.add("load_balancer")
        self.make_runner().run()
        self.connection.load_balancer.delete_load_balancer.assert_called_once()
        self.assertTrue(self.connection.load_balancer.delete_load_balancer.call_args.kwargs.get("cascade"))
        self.connection.load_balancer.delete_pool.assert_not_called()
        self.connection.load_balancer.delete_listener.assert_not_called()
        self.connection.load_balancer.listeners.assert_not_called()
        self.connection.load_balancer.get_health_monitor.assert_not_called()

    def test_load_balancer_with_active_backend_is_preserved(self):
        self.load_balancer_with_member(subnet_id="backend-subnet")
        self.add(
            "port",
            status="ACTIVE",
            device_owner="compute:nova",
            device_id="live-server",
            fixed_ips=[{"ip_address": "192.0.2.5", "subnet_id": "backend-subnet"}],
        )
        self.make_runner().run()
        self.connection.load_balancer.delete_load_balancer.assert_not_called()

    def test_missing_member_subnet_does_not_block_unrelated_port(self):
        self.load_balancer_with_member()
        self.add("port", fixed_ips=[{"ip_address": "192.0.2.8", "subnet_id": "other-subnet"}])

        self.make_runner().run()

        self.connection.network.delete_port.assert_called_once()
        self.connection.load_balancer.delete_load_balancer.assert_not_called()

    def test_backend_port_reference_does_not_require_matching_member_subnet(self):
        for member_subnet in (None, "different-access-subnet"):
            with self.subTest(member_subnet=member_subnet):
                self.reset_cloud()
                self.load_balancer_with_member(subnet_id=member_subnet)
                port = self.add("port", fixed_ips=[{"ip_address": "192.0.2.5", "subnet_id": "backend-subnet"}])

                self.make_runner().cleanup_one("port", port)

                self.connection.network.delete_port.assert_not_called()

    def test_idle_backend_without_member_subnet_allows_cascade(self):
        lb = self.load_balancer_with_member()
        self.add("port", fixed_ips=[{"ip_address": "192.0.2.5", "subnet_id": "backend-subnet"}])

        self.make_runner().cleanup_one("load_balancer", lb)

        self.connection.load_balancer.delete_load_balancer.assert_called_once_with(
            lb, ignore_missing=True, cascade=True
        )

    def test_nova_reference_prevents_cascade_for_idle_backend(self):
        lb = self.load_balancer_with_member()
        self.add("port", fixed_ips=[{"ip_address": "192.0.2.5", "subnet_id": "backend-subnet"}])
        self.add("server", updated_at=NOW.isoformat())
        self.connection.compute.server_interfaces.return_value = [SimpleNamespace(port_id=PORT_ID)]

        self.make_runner().cleanup_one("load_balancer", lb)

        self.connection.load_balancer.delete_load_balancer.assert_not_called()

    def test_unmatched_member_endpoint_preserves_load_balancer(self):
        for field in ("address", "monitor_address"):
            with self.subTest(field=field):
                self.reset_cloud()
                lb = self.load_balancer_with_member(**{field: "203.0.113.5", "subnet_id": "access-subnet"})
                if field == "monitor_address":
                    self.add("port", fixed_ips=[{"ip_address": "192.0.2.5", "subnet_id": "backend-subnet"}])
                self.make_runner().cleanup_one("load_balancer", lb)
                self.connection.load_balancer.delete_load_balancer.assert_not_called()

    def test_duplicate_address_on_active_port_in_other_network_blocks_cascade(self):
        lb = self.load_balancer_with_member()
        self.add("port", fixed_ips=[{"ip_address": "192.0.2.5", "subnet_id": "backend-subnet"}])
        self.add(
            "port",
            id="other-port",
            network_id="other-network",
            status="ACTIVE",
            device_owner="compute:nova",
            device_id="other-server",
            fixed_ips=[{"ip_address": "192.0.2.5", "subnet_id": "other-subnet"}],
        )

        self.make_runner().cleanup_one("load_balancer", lb)

        self.connection.load_balancer.delete_load_balancer.assert_not_called()

    def test_missing_member_address_keeps_port_and_load_balancer(self):
        self.load_balancer_with_member(address=None)
        self.add("port", fixed_ips=[{"ip_address": "192.0.2.8", "subnet_id": "backend-subnet"}])

        self.make_runner().run()

        self.connection.network.delete_port.assert_not_called()
        self.connection.load_balancer.delete_load_balancer.assert_not_called()

    def test_monitor_address_reference_is_protected_and_normalized(self):
        self.load_balancer_with_member(monitor_address="2001:0db8:0:0:0:0:0:5")
        port = self.add("port", fixed_ips=[{"ip_address": "2001:db8::5", "subnet_id": "monitor-subnet"}])

        self.make_runner().cleanup_one("port", port)

        self.connection.network.delete_port.assert_not_called()

    def test_unknown_port_addresses_cannot_establish_unused_backend(self):
        lb = self.load_balancer_with_member()
        self.add("port", fixed_ips=None)

        self.make_runner().cleanup_one("load_balancer", lb)

        self.connection.load_balancer.delete_load_balancer.assert_not_called()

    def test_malformed_addresses_preserve_load_balancer_and_port(self):
        # ipaddress accepts integers and booleans, but OpenStack address fields must be strings.
        for field in ("address", "monitor_address", "fixed_ip"):
            for value, valid_address in (
                (3221225989, "192.0.2.5"),
                (True, "0.0.0.1"),
                (False, "0.0.0.0"),
                ("not-an-ip", "192.0.2.5"),
            ):
                with self.subTest(field=field, value=value):
                    self.reset_cloud()
                    member_fields = {"address": valid_address}
                    if field != "fixed_ip":
                        member_fields[field] = value
                    self.load_balancer_with_member(**member_fields)
                    self.add(
                        "port",
                        fixed_ips=[
                            {
                                "ip_address": value if field == "fixed_ip" else valid_address,
                                "subnet_id": "backend-subnet",
                            }
                        ],
                    )

                    self.make_runner().run()

                    self.connection.load_balancer.delete_load_balancer.assert_not_called()
                    self.connection.network.delete_port.assert_not_called()

    def test_subnet_clearance_uses_access_subnet_and_backend_address(self):
        cases = (
            ("unrelated subnet", {}, "other-subnet", "198.51.100.0/24", True),
            (
                "routed access subnet",
                {"address": "203.0.113.5", "subnet_id": "access-subnet"},
                "access-subnet",
                "192.0.2.0/24",
                False,
            ),
            ("default VIP access subnet", {}, "vip-subnet", "198.51.100.0/24", False),
            ("backend subnet without port", {"subnet_id": "access-subnet"}, "backend-subnet", "192.0.2.0/24", False),
            ("unknown subnet CIDR", {}, "other-subnet", None, False),
            ("unknown member address", {"address": None}, "other-subnet", "198.51.100.0/24", False),
        )
        for name, member_fields, subnet_id, cidr, expected in cases:
            with self.subTest(case=name):
                self.reset_cloud()
                self.load_balancer_with_member(**member_fields)
                subnet = resource("subnet", id=subnet_id, cidr=cidr)

                self.assertEqual(self.make_runner().subnet_clear(subnet), expected)


class FloatingIpReleaseTests(CleanupTestCase):
    def test_fip_summary_distinguishes_no_candidates_from_a_failed_list(self):
        self.add("floating_ip", updated_at=NOW.isoformat())
        runner = self.make_runner()
        runner.run()
        self.assertIn("floating_ip: 0 deleted, 1 listed, 0 selected", runner.summary_markdown())
        self.connection.network.ips.side_effect = http_error(503)
        runner = self.make_runner()
        runner.run()
        self.assertIn("floating_ip: 0 deleted, 1 list_failed, 0 selected", runner.summary_markdown())
        self.assertIn(PROJECT_ID, runner.errors[0].resource_id)
        self.assert_no_mutations()

    def test_fip_deletion_is_reported_only_after_wait_succeeds(self):
        ip = self.add("floating_ip")
        self.connection.network.wait_for_delete.side_effect = exceptions.ResourceTimeout()
        runner = self.make_runner()
        runner.run()
        self.connection.network.delete_ip.assert_called_once_with(ip, ignore_missing=True, if_revision=5)
        self.assertIn("floating_ip: 0 deleted, 1 listed, 1 selected", runner.summary_markdown())
        self.assertEqual(runner.errors[0].resource_id, ip.id)

    def parent_with_fip(self, kind):
        parent = self.add(kind)
        port_id = PORT_ID if kind == "server" else parent.vip_port_id
        self.add(
            "port",
            id=port_id,
            status="ACTIVE",
            device_id=parent.id if kind == "server" else f"lb-{parent.id}",
            device_owner="compute:nova" if kind == "server" else "Octavia",
        )
        floating_ip = self.add(
            "floating_ip", status="ACTIVE", port_id=port_id, router_id="router-id", fixed_ip_address="192.0.2.5"
        )
        return parent, floating_ip

    def test_parent_fip_is_released_after_confirmed_deletion(self):
        for kind in ("server", "load_balancer"):
            with self.subTest(parent=kind):
                self.reset_cloud()
                parent, floating_ip = self.parent_with_fip(kind)
                self.add("floating_ip", id="unrelated-new-allocation", updated_at=NOW.isoformat())
                proxy = self.connection.compute if kind == "server" else self.connection.load_balancer

                def wait(item, floating_ip=floating_ip, **kwargs):
                    self.connection.network.delete_ip.assert_not_called()
                    self.disappears(item, **kwargs)
                    detach_floating_ip(floating_ip)

                proxy.wait_for_delete.side_effect = wait
                self.make_runner().run()
                self.connection.network.delete_ip.assert_called_once_with(
                    floating_ip, ignore_missing=True, if_revision=6
                )
                self.assertLess(self.events.index(f"wait:{kind}"), self.events.index("delete:floating_ip"))
                self.assertNotIn(parent.id, self.items[kind])
                if kind == "load_balancer":
                    proxy.delete_load_balancer.assert_called_once_with(parent, ignore_missing=True, cascade=True)

    def test_timed_out_parent_does_not_authorize_immediate_fip_release(self):
        _, floating_ip = self.parent_with_fip("server")

        def wait(item, **kwargs):
            detach_floating_ip(floating_ip)
            raise exceptions.ResourceTimeout()

        self.connection.compute.wait_for_delete.side_effect = wait
        runner = self.make_runner(server_attempts=1)
        runner.run()
        self.assertTrue(runner.errors)
        self.connection.network.delete_ip.assert_not_called()

    def test_parent_fip_reattached_elsewhere_is_preserved(self):
        _, floating_ip = self.parent_with_fip("server")

        def wait(item, **kwargs):
            self.disappears(item, **kwargs)
            floating_ip.port_id = "another-live-port"
            floating_ip.updated_at = NOW.isoformat()
            floating_ip.revision_number += 1

        self.connection.compute.wait_for_delete.side_effect = wait
        self.make_runner().run()
        self.connection.network.delete_ip.assert_not_called()


class OrphanPortFloatingIpTests(CleanupTestCase):
    def orphan_with_fip(self, **port_changes):
        port = self.add("port", fixed_ips=[{"ip_address": "192.0.2.5", "subnet_id": "test-subnet"}], **port_changes)
        ip = self.add(
            "floating_ip", status="ACTIVE", port_id=port.id, router_id="router-id", fixed_ip_address="192.0.2.5"
        )

        def wait(item, **kwargs):
            self.disappears(item, **kwargs)
            if item is port:
                detach_floating_ip(ip)

        self.connection.network.wait_for_delete.side_effect = wait
        return port, ip

    def test_orphan_port_is_conditionally_deleted_before_its_fip_is_released(self):
        for status in ("ACTIVE", "ERROR"):
            with self.subTest(status=status):
                self.reset_cloud()
                _, ip = self.orphan_with_fip()
                ip.status = status
                self.make_runner().run()
                self.connection.network.delete_port.assert_called_once()
                self.assertEqual(self.connection.network.delete_port.call_args.kwargs["if_revision"], 5)
                self.connection.network.delete_ip.assert_called_once_with(ip, ignore_missing=True, if_revision=6)
                self.assertLess(self.events.index("wait:port"), self.events.index("delete:floating_ip"))

    def test_recent_allocation_preserves_port_and_all_allocations(self):
        self.orphan_with_fip()
        self.add("floating_ip", id="second-allocation", port_id=PORT_ID, updated_at=NOW.isoformat())
        self.make_runner().run()
        self.assert_no_mutations()

    def test_ineligible_port_preserves_attached_fip(self):
        for changes in (
            {"updated_at": NOW.isoformat()},
            {"device_owner": "compute:nova", "device_id": "live-server"},
            {"revision_number": None},
        ):
            with self.subTest(changes=changes):
                self.reset_cloud()
                self.orphan_with_fip(**changes)
                self.make_runner().run()
                self.assert_no_mutations()

    def test_nova_reference_appearing_before_port_delete_preserves_both(self):
        self.orphan_with_fip()
        self.add("server", updated_at=NOW.isoformat())
        self.connection.compute.server_interfaces.side_effect = [[], [SimpleNamespace(port_id=PORT_ID)]]
        self.make_runner().run()
        self.assert_no_mutations()

    def test_port_revision_conflict_does_not_release_fip(self):
        self.orphan_with_fip()
        self.connection.network.delete_port.side_effect = http_error(412)
        runner = self.make_runner()
        runner.run()
        self.assertTrue(runner.errors)
        self.connection.network.delete_ip.assert_not_called()

    def test_fip_updated_during_final_reference_check_preserves_port(self):
        port, ip = self.orphan_with_fip()
        reads = 0

        def ips(**query):
            nonlocal reads
            if "port_id" not in query:
                reads += 1
                if reads == 2:
                    ip.updated_at = NOW.isoformat()
            return self.listed("floating_ip", query)

        self.connection.network.ips.side_effect = ips
        self.make_runner().cleanup_one("port", port)
        self.assert_no_mutations()

    def test_port_delete_timeout_does_not_release_fip(self):
        self.orphan_with_fip()
        self.connection.network.wait_for_delete.side_effect = exceptions.ResourceTimeout()
        runner = self.make_runner()
        runner.run()
        self.assertTrue(runner.errors)
        self.connection.network.delete_ip.assert_not_called()

    def test_reassigned_fip_is_preserved_after_port_deletion(self):
        port, ip = self.orphan_with_fip()

        def wait(item, **kwargs):
            self.disappears(item, **kwargs)
            if item is port:
                ip.port_id = "another-port"
                ip.revision_number += 1

        self.connection.network.wait_for_delete.side_effect = wait
        self.make_runner().run()
        self.connection.network.delete_port.assert_called_once()
        self.connection.network.delete_ip.assert_not_called()

    def test_port_on_protected_portal_network_remains_eligible(self):
        self.orphan_with_fip()
        self.add("network", id="test-network", name="portal-internal")
        self.make_runner().run()
        self.connection.network.delete_port.assert_called_once()
        self.connection.network.delete_ip.assert_called_once()
        self.connection.network.delete_network.assert_not_called()

    def test_dry_run_does_not_detach_or_release(self):
        self.orphan_with_fip()
        self.make_runner(delete_resources=False).run()
        self.assert_no_mutations()


class VolumeRetryTests(CleanupTestCase):
    def test_newly_updated_standalone_volume_is_preserved_before_delete(self):
        old = self.add("volume")
        fresh = resource("volume", updated_at=NOW.isoformat())
        self.connection.block_storage.get_volume.side_effect = [old, fresh]
        self.make_runner().run()
        self.connection.block_storage.delete_volume.assert_not_called()
        self.connection.block_storage.wait_for_delete.assert_not_called()

    def test_async_detach_is_retried_after_confirmed_server_deletion(self):
        available = self.add("volume")
        detaching = resource("volume", status="detaching", attachments=[{"server_id": SERVER_ID}])
        responses = iter([detaching, available])
        self.connection.block_storage.get_volume.side_effect = lambda identifier: next(responses, available)
        runner = self.make_runner()
        runner.cleanup_volume(VOLUME_ID, followup=True)
        self.connection.block_storage.delete_volume.assert_called_once()
        runner.sleep.assert_called_once_with(2)
        self.assertEqual(runner.stats["volume.deleted"], 1)

    def test_transient_volume_delete_400_is_retried(self):
        self.add("volume")
        self.connection.block_storage.delete_volume.side_effect = [http_error(400), None]
        runner = self.make_runner()
        runner.run()
        self.assertEqual(self.connection.block_storage.delete_volume.call_count, 2)
        runner.sleep.assert_called_once_with(2)
        self.assertEqual(runner.errors, [])

    def test_volume_delete_404_is_idempotent(self):
        self.add("volume")
        self.connection.block_storage.delete_volume.side_effect = exceptions.ResourceNotFound()
        runner = self.make_runner()
        runner.run()
        self.assertEqual(runner.errors, [])
        self.assertEqual(runner.stats["volume.absent"], 1)


class KeypairTests(CleanupTestCase):
    def test_manual_keypair_only_mode_does_not_delete_workloads(self):
        self.add("server")
        self.add("keypair", name="azimuth-key")
        runner = self.make_runner(delete_resources=False, delete_all_keypairs=True)
        runner.run()
        self.connection.compute.delete_keypair.assert_called_once()
        self.connection.compute.servers.assert_called_once_with(details=True, all_projects=True)
        self.connection.compute.delete_server.assert_not_called()
        self.assertIn("Resource cleanup: skipped", runner.summary_markdown())
        self.assertIn("Keypair cleanup: apply", runner.summary_markdown())

    def test_manual_keypair_cleanup_requires_allowed_prefix(self):
        for name in ("azimuth-test", "packer_test", "customer old", "default", "customer-keep"):
            self.add("keypair", name=name)
        self.make_runner(delete_all_keypairs=True).run()
        deleted = {call.args[0].name for call in self.connection.compute.delete_keypair.call_args_list}
        self.assertEqual(deleted, {"azimuth-test", "packer_test"})

    def test_keypair_reference_depends_on_matching_name_and_user(self):
        for key_name, user_id, delete in (
            ("azimuth-key", "ci-user", False),
            ("azimuth-key", None, False),
            ("unrelated-key", None, True),
            ("azimuth-key", "another-user", True),
        ):
            with self.subTest(server_key=key_name, server_user=user_id):
                self.reset_cloud()
                key = self.add("keypair", name="azimuth-key")
                self.add("server", key_name=key_name, user_id=user_id, updated_at=NOW.isoformat())
                self.make_runner(delete_all_keypairs=True).run()
                self.assertEqual(self.connection.compute.delete_keypair.call_count, int(delete))
                if delete:
                    self.assertIs(self.connection.compute.delete_keypair.call_args.args[0], key)

    def test_cross_project_permissions_are_needed_only_for_candidate_keys(self):
        for name, candidate in (("customer-key", False), ("azimuth-test", True)):
            with self.subTest(key=name):
                self.reset_cloud()
                self.add("server")
                self.add("keypair", name=name)
                self.add("keypair", name="azimuth-stackhpc-large-deploy")

                def servers(**query):
                    if query.get("all_projects"):
                        raise http_error(403)
                    return self.listed("server", query)

                self.connection.compute.servers.side_effect = servers
                runner = self.make_runner(delete_all_keypairs=True)
                runner.run()
                self.connection.compute.delete_server.assert_called_once()
                self.connection.compute.delete_keypair.assert_not_called()
                self.assertEqual(
                    any(call.kwargs.get("all_projects") for call in self.connection.compute.servers.call_args_list),
                    candidate,
                )
                self.assertEqual(bool(runner.errors), candidate)


class RunKeypairTests(CleanupTestCase):
    run_id = "52320417357"
    key_name = "azimuth-ci-52320417357-deploy"

    def setUp(self):
        super().setUp()
        self.connection.current_user_id = "ci-user"
        self.compute = self.connection.compute
        self.key = self.add("keypair", name=self.key_name)
        self.add("keypair", name="azimuth-ci-52320417358-deploy")
        self.run_attempt = self.enterContext(mock.patch.object(MODULE, "completed_keypair_run_attempt", return_value=4))

    def target_runner(self, apply=True):
        return self.make_runner(delete_resources=False, keypair_run_id=self.run_id, delete_run_keypair=apply)

    def test_preview_only_checks_the_named_key_and_project_servers(self):
        self.add("server")
        runner = self.target_runner(apply=False)
        runner.run()
        self.run_attempt.assert_called_once_with(self.run_id)
        self.assertEqual(self.compute.get_keypair.call_args.args[0], self.key_name)
        self.compute.servers.assert_called_once_with(details=True)
        self.compute.keypairs.assert_not_called()
        self.assertFalse(self.connection.network.method_calls)
        self.assertFalse(self.connection.block_storage.method_calls)
        self.assertFalse(self.connection.load_balancer.method_calls)
        self.assert_no_mutations()
        self.assertEqual(runner.errors, [])
        summary = runner.summary_markdown()
        self.assertIn("Resource cleanup: skipped", summary)
        self.assertIn(f"Keypair cleanup: dry-run (`{self.key_name}`)", summary)
        self.assertIn("keypair: 1 selected", summary)

    def test_deletes_only_run_key_after_rechecking_attempt_and_key(self):
        self.add("server")
        runner = self.target_runner()
        runner.run()
        self.assertEqual(self.run_attempt.call_args_list, [mock.call(self.run_id)] * 2)
        self.assertEqual([call.args[0] for call in self.compute.get_keypair.call_args_list], [self.key_name] * 2)
        self.assertEqual(self.compute.servers.call_args_list, [mock.call(details=True)] * 2)
        self.compute.keypairs.assert_not_called()
        self.assertEqual(self.events, ["delete:keypair"])
        self.compute.delete_keypair.assert_called_once_with(self.key_name, ignore_missing=False, user_id="ci-user")
        self.assertIn("keypair: 1 deleted, 1 selected", runner.summary_markdown())
        self.assertEqual(runner.errors, [])

    def test_unsafe_server_results_preserve_key(self):
        missing_key_name = resource("server")
        del missing_key_name.key_name
        for server in (
            resource("server", key_name=self.key_name, user_id="another-user"),
            resource("server", project_id=None),
            resource("server", project_id="another-project"),
            missing_key_name,
        ):
            with self.subTest(server=server):
                self.compute.servers.side_effect = lambda **kwargs: iter([resource("server"), server])
                self.target_runner().run()
                self.assert_no_mutations()

    def test_sdk_server_with_explicit_null_key_name_differs_from_missing_field(self):
        for fields, selected in (({}, False), ({"key_name": None}, True)):
            with self.subTest(fields=fields):
                server = Server.existing(id=SERVER_ID, project_id=PROJECT_ID, **fields)
                self.compute.servers.side_effect = lambda **kwargs: [server]
                runner = self.target_runner(apply=False)
                runner.run()
                self.assertEqual(bool(runner.stats["keypair.selected"]), selected)
                self.assertEqual(bool(runner.errors), not selected)

    def test_reference_appearing_before_delete_preserves_key(self):
        self.compute.servers.side_effect = [[], [resource("server", key_name=self.key_name)]]
        runner = self.target_runner()
        runner.run()
        self.assertEqual(self.compute.servers.call_args_list, [mock.call(details=True)] * 2)
        self.assertIn("1 in_use", runner.summary_markdown())
        self.assert_no_mutations()

    def test_incomplete_server_list_preserves_key(self):
        def servers(**kwargs):
            yield resource("server")
            raise http_error(503)

        self.compute.servers.side_effect = servers
        runner = self.target_runner()
        runner.run()
        self.assertTrue(runner.errors)
        self.assert_no_mutations()

    def test_missing_or_replaced_key_is_not_deleted(self):
        for changes in ({"name": "another-key"}, {"user_id": "another-user"}, {"fingerprint": "new-fingerprint"}):
            with self.subTest(changes=changes):
                fresh = resource("keypair", **({"name": self.key_name} | changes))
                self.compute.get_keypair.side_effect = [self.key, fresh]
                self.target_runner().run()
                self.assert_no_mutations()
        self.compute.get_keypair.side_effect = exceptions.ResourceNotFound()
        runner = self.target_runner()
        runner.run()
        self.assertEqual(runner.errors, [])
        self.assertIn("keypair: 1 absent", runner.summary_markdown())
        self.assert_no_mutations()

    def test_target_owner_must_be_authenticated_user(self):
        self.connection.current_user_id = "another-user"
        self.target_runner().run()
        self.assert_no_mutations()

    def test_run_must_be_complete_before_key_lookup(self):
        self.run_attempt.side_effect = MODULE.ConfigurationError("Run in progress")
        with self.assertRaises(MODULE.ConfigurationError):
            self.target_runner().run()
        self.assertFalse(self.compute.method_calls)

    def test_rerun_between_checks_prevents_deletion(self):
        self.run_attempt.side_effect = [4, 5]
        with self.assertRaises(MODULE.ConfigurationError):
            self.target_runner().run()
        self.assert_no_mutations()

    def test_invalid_inputs_never_fall_back_to_general_cleanup(self):
        for run_id, flags in (
            ("0", {}),
            ("07", {}),
            (" ", {}),
            ("1/2", {}),
            ("", {}),
            (None, {"delete_run_keypair": True}),
            (self.run_id, {"delete_resources": True}),
            (self.run_id, {"delete_all_keypairs": True}),
        ):
            with self.subTest(run_id=run_id, flags=flags), self.assertRaises(MODULE.ConfigurationError):
                options = {"delete_resources": False, "keypair_run_id": run_id, **flags}
                self.make_runner(**options).run()
        self.assertFalse(self.compute.method_calls)


class SafeLoggingTests(CleanupTestCase):
    def test_exception_response_body_is_not_logged(self):
        self.add("server")
        self.connection.compute.servers.side_effect = exceptions.SDKException("sensitive-response-body")
        runner = self.make_runner()
        runner.run()
        self.assertTrue(runner.errors)
        self.assertNotIn("sensitive-response-body", " ".join(str(call) for call in self.logger_mock.method_calls))


class ResourceParsingTests(unittest.TestCase):
    def test_openstack_timestamps_normalize_to_utc_and_preserve_fractional_seconds(self):
        expected = datetime(2026, 10, 1, 12, tzinfo=timezone.utc)
        fractional = expected.replace(microsecond=123456)
        cases = (
            ("2026-10-01T12:00:00Z", expected),
            ("2026-10-01T14:00:00+02:00", expected),
            ("2026-10-01T12:00:00.123456Z", fractional),
            ("2026-10-01T14:00:00.123456+02:00", fractional),
            ("2026-10-01T12:00:00.123456", fractional),
            (datetime(2026, 10, 1, 12), expected),
            (datetime(2026, 10, 1, 14, tzinfo=timezone(timedelta(hours=2))), expected),
        )
        for value, normalized in cases:
            with self.subTest(value=value):
                self.assertEqual(MODULE.resource_datetime(value), normalized)

    def test_missing_or_invalid_timestamps_cannot_establish_retention_age(self):
        for value in (None, "", "not-a-time", "2026-10-01", "2026-02-30T12:00:00Z", 123456, True):
            with self.subTest(value=value):
                self.assertIsNone(MODULE.resource_datetime(value))


if __name__ == "__main__":
    unittest.main()
