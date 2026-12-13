"""Offline tests: no network connections or VM operations are performed."""

import io
import json
import ssl
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timezone
from types import SimpleNamespace as NS
from unittest.mock import Mock, patch

from pyVmomi import vim

import vmctl


def machine(name="database", moid="vm-1", ip="10.0.0.1", state="poweredOn"):
    ref = Mock()
    ref._moId = moid
    ref.runtime.powerState = state
    ref.guest.toolsRunningStatus = "guestToolsRunning"
    return vmctl.VM(moid, name, "/dc/vm/" + name, state, [ip], ref=ref)


class SelectionTests(unittest.TestCase):
    def test_exact_name_id_path_and_ip(self):
        vm = machine()
        for target in (vm.name, vm.id, vm.path, vm.ips[0]):
            with self.subTest(target=target):
                self.assertIs(vmctl.resolve([vm], target), vm)

    def test_substrings_and_globs_do_not_select_a_vm(self):
        for target in ("data", "*", "database*", "10.0.0"):
            with self.subTest(target=target):
                with self.assertRaisesRegex(vmctl.CliError, "No visible VM"):
                    vmctl.resolve([machine()], target)

    def test_duplicate_names_or_ips_are_rejected(self):
        a, b = machine(), machine(moid="vm-2")
        for target in (a.name, a.ips[0]):
            with self.subTest(target=target):
                with self.assertRaisesRegex(vmctl.CliError, "Ambiguous"):
                    vmctl.resolve([a, b], target)

    def test_ipv6_is_normalized(self):
        vm = machine(ip="2001:db8::1")
        self.assertIs(vmctl.resolve([vm], "2001:0db8:0:0:0:0:0:1"), vm)

    def test_missing_ip_suggests_name_for_powered_off_vm(self):
        with self.assertRaisesRegex(vmctl.CliError, "powered-off"):
            vmctl.resolve([], "10.0.0.1")


class ListingTests(unittest.TestCase):
    def test_related_principal_reports_inherited_and_direct_grants(self):
        a, b, c = (machine(name="unrelated-name", moid="vm-1"),
                   machine(name="other-name", moid="vm-2"),
                   machine(name="alice_misleading", moid="vm-3"))
        content = Mock()
        content.rootFolder._moId = "root"
        content.authorizationManager.roleList = [NS(roleId=-1, name="Administrator")]
        folder = NS(_moId="folder-1", name="SharedWindows")
        permission = NS(group=False, principal="LAB\\alice", roleId=-1,
                        entity=folder)
        wrong_domain = NS(group=False, principal="OTHER\\alice", roleId=-1,
                          entity=c.ref)
        content.authorizationManager.RetrieveEntityPermissions.side_effect = [
            [permission], [], [wrong_domain]]
        events = [{"vm_id": b.id, "username": "alice@LAB", "time": "test"}]
        with patch.object(vmctl, "creation_events", return_value=events):
            result = vmctl.related_to(content, [a, b, c], "LAB\\alice", "admin@LAB")
        self.assertEqual(result, [a, b])
        self.assertTrue(a.relations[0]["inherited"])
        self.assertEqual(a.relations[0]["defined_on_name"], "SharedWindows")
        self.assertEqual(b.relations[0]["kind"], "creation_event")
        self.assertEqual(c.relations, [])

    def test_related_root_permission_is_explicitly_labelled_shared(self):
        vm, content = machine(name="any-name"), Mock()
        content.rootFolder._moId = "root"
        content.authorizationManager.roleList = [NS(roleId=1, name="LabUser")]
        content.authorizationManager.RetrieveEntityPermissions.return_value = [
            NS(group=False, principal="LAB\\alice", roleId=1,
               entity=content.rootFolder)]
        with patch.object(vmctl, "creation_events", return_value=[]):
            result = vmctl.related_to(content, [vm], "alice", "admin@LAB")
        self.assertIn("vCenter root", result[0].relations[0]["defined_on_name"])
        self.assertTrue(result[0].relations[0]["inherited"])

    def test_account_aliases_preserve_domain(self):
        aliases = vmctl.account_aliases("alice", "admin@LAB")
        self.assertEqual(aliases, {"alice@lab", "lab\\alice"})
        self.assertNotIn("other\\alice", aliases)
        self.assertEqual(vmctl.account_aliases("LAB\\alice", "admin@OTHER"),
                         aliases)

    def test_empty_account_is_rejected(self):
        with self.assertRaises(vmctl.CliError):
            vmctl.account_aliases(" ", "admin@LAB")

    def test_created_by_uses_event_actor_and_id_not_vm_name(self):
        content = Mock()
        events = [
            {"vm_id": "vm-2", "username": "LAB\\alice"},
            {"vm_id": "vm-3", "username": "OTHER\\alice"},
            {"vm_id": "vm-deleted", "username": "alice@LAB"},
        ]
        a = machine(name="alice_misleading", moid="vm-1")
        b = machine(name="unrelated-name", moid="vm-2")
        c = machine(name="third", moid="vm-3")
        with patch.object(vmctl, "creation_events", return_value=events):
            self.assertEqual(vmctl.created_by(content, [a, b, c], "alice",
                                              "admin@LAB"), [b])

    def test_event_collector_reads_every_page_and_cleans_up(self):
        content = Mock()
        collector = content.eventManager.CreateCollectorForEvents.return_value
        date = datetime(2026, 1, 1, tzinfo=timezone.utc)
        first = NS(vm=NS(vm=NS(_moId="vm-1")), userName="LAB\\alice",
                   createdTime=date)
        second = NS(vm=NS(vm=NS(_moId="vm-2")), userName="LAB\\bob",
                    createdTime=date)
        collector.ReadNextEvents.side_effect = [[first], [second], []]
        result = vmctl.creation_events(content)
        self.assertEqual([event["vm_id"] for event in result], ["vm-1", "vm-2"])
        collector.RewindCollector.assert_called_once()
        collector.DestroyCollector.assert_called_once()
        spec = content.eventManager.CreateCollectorForEvents.call_args.kwargs["filter"]
        self.assertIn("VmClonedEvent", spec.eventTypeId)

    def test_event_collector_cleans_up_on_error(self):
        content = Mock()
        collector = content.eventManager.CreateCollectorForEvents.return_value
        collector.ReadNextEvents.side_effect = vim.fault.NoPermission()
        with self.assertRaises(vim.fault.NoPermission):
            vmctl.creation_events(content)
        collector.DestroyCollector.assert_called_once()

    def test_manageable_by_requires_both_effective_privileges(self):
        a, b = machine(moid="vm-1"), machine(moid="vm-2")
        content = Mock()
        required = ["VirtualMachine.Interact.PowerOn",
                    "VirtualMachine.Interact.PowerOff"]
        content.authorizationManager.HasUserPrivilegeOnEntities.return_value = [
            NS(entity=a.ref, privAvailability=[
                NS(privId=p, isGranted=True) for p in required]),
            NS(entity=b.ref, privAvailability=[
                NS(privId=required[0], isGranted=True),
                NS(privId=required[1], isGranted=False)]),
        ]
        self.assertEqual(vmctl.manageable_by(content, [a, b], "alice",
                                             "admin@LAB"), [a])
        call = content.authorizationManager.HasUserPrivilegeOnEntities.call_args
        self.assertEqual(call.kwargs["userName"], "alice@lab")
        self.assertEqual(set(call.kwargs["privId"]), set(required))

    def test_default_list_shows_all_visible_vms_without_name_filter(self):
        content = Mock()
        vm = machine(name="does-not-contain-login")
        connection = Mock()
        connection.__enter__ = Mock(return_value=(content, "alice@LAB"))
        connection.__exit__ = Mock(return_value=False)
        output = io.StringIO()
        with patch.object(vmctl, "connect", return_value=connection), \
                patch.object(vmctl, "inventory", return_value=[vm]), \
                redirect_stdout(output):
            self.assertEqual(vmctl.main(["list", "--json"]), 0)
        self.assertEqual(json.loads(output.getvalue())[0]["id"], vm.id)


class ControlTests(unittest.TestCase):
    def test_dry_run_does_not_touch_the_vm(self):
        vm = machine()
        vm.ref = Mock()
        self.assertIn("Would stop", vmctl.control(vm, "stop", 10, dry_run=True))
        self.assertEqual(vm.ref.mock_calls, [])

    def test_start_waits_for_task(self):
        vm = machine(state="poweredOff")
        with patch.object(vmctl, "wait_task") as wait:
            vmctl.control(vm, "start", 10)
        vm.ref.PowerOnVM_Task.assert_called_once_with()
        wait.assert_called_once_with(vm.ref.PowerOnVM_Task.return_value, 10)

    def test_already_started_does_not_submit_task(self):
        vm = machine()
        self.assertIn("Already powered on", vmctl.control(vm, "start", 10))
        vm.ref.PowerOnVM_Task.assert_not_called()

    def test_graceful_shutdown_never_forces_power_off(self):
        vm = machine()
        vm.ref.ShutdownGuest.side_effect = lambda: setattr(
            vm.ref.runtime, "powerState", "poweredOff")
        self.assertIn("Powered off", vmctl.control(vm, "stop", 10))
        vm.ref.ShutdownGuest.assert_called_once_with()
        vm.ref.PowerOffVM_Task.assert_not_called()

    def test_shutdown_timeout_does_not_fall_back_to_hard_stop(self):
        vm = machine()
        with patch.object(vmctl.time, "monotonic", side_effect=[0, 11]):
            with self.assertRaisesRegex(vmctl.CliError, "no forced shutdown"):
                vmctl.control(vm, "stop", 10)
        vm.ref.PowerOffVM_Task.assert_not_called()

    def test_missing_tools_does_not_send_shutdown(self):
        vm = machine()
        vm.ref.guest.toolsRunningStatus = "guestToolsNotRunning"
        with self.assertRaisesRegex(vmctl.CliError, "Tools is not running"):
            vmctl.control(vm, "stop", 10)
        vm.ref.ShutdownGuest.assert_not_called()
        vm.ref.PowerOffVM_Task.assert_not_called()

    def test_reboot_reports_request_without_claiming_completion(self):
        vm = machine()
        self.assertIn("completion not verified", vmctl.control(vm, "reboot", 10))
        vm.ref.RebootGuest.assert_called_once_with()
        vm.ref.ResetVM_Task.assert_not_called()

    def test_hard_operations_require_explicit_yes(self):
        vm = machine()
        for action in ("power-off", "reset"):
            with self.subTest(action=action):
                with self.assertRaisesRegex(vmctl.CliError, "--yes"):
                    vmctl.control(vm, action, 10)
        vm.ref.PowerOffVM_Task.assert_not_called()
        vm.ref.ResetVM_Task.assert_not_called()

    def test_confirmed_hard_stop_and_reset_dispatch_correctly(self):
        for action, method in (("power-off", "PowerOffVM_Task"),
                               ("reset", "ResetVM_Task"),
                               ("suspend", "SuspendVM_Task")):
            with self.subTest(action=action), patch.object(vmctl, "wait_task"):
                vm = machine()
                vmctl.control(vm, action, 10, yes=True)
                getattr(vm.ref, method).assert_called_once_with()

    def test_templates_are_rejected(self):
        vm = machine()
        vm.template = True
        with self.assertRaisesRegex(vmctl.CliError, "template"):
            vmctl.control(vm, "start", 10)

    def test_task_error_is_not_reported_as_success(self):
        task = NS(info=NS(state="error", error=NS(msg="Permission denied")))
        with self.assertRaisesRegex(vmctl.CliError, "Permission denied"):
            vmctl.wait_task(task, 10)

    def test_task_timeout_reports_operation_may_still_run(self):
        task = NS(info=NS(state="running"))
        with patch.object(vmctl.time, "monotonic", side_effect=[0, 11]):
            with self.assertRaisesRegex(vmctl.CliError, "may still be running"):
                vmctl.wait_task(task, 10)


class ConnectionTests(unittest.TestCase):
    def test_https_endpoint_validation(self):
        self.assertEqual(vmctl.endpoint("vcenter:8443"), ("vcenter", 8443))
        self.assertEqual(vmctl.endpoint("https://vcenter/sdk"), ("vcenter", 443))
        for url in ("http://vcenter", "https://user:pass@vcenter", "https://vcenter/ui",
                    "https://vcenter/?password=secret", "https://vcenter:bad"):
            with self.subTest(url=url), self.assertRaises(vmctl.CliError):
                vmctl.endpoint(url)

    def test_tls_verification_and_disconnect_on_failure(self):
        args = NS(server="https://vcenter", user="alice@LAB", ca_cert=None)
        with patch.dict(vmctl.os.environ, {"VCENTER_PASSWORD": "test-only"}), \
                patch.object(vmctl, "SmartConnect") as smart, \
                patch.object(vmctl, "Disconnect") as disconnect:
            with self.assertRaisesRegex(RuntimeError, "test"):
                with vmctl.connect(args):
                    raise RuntimeError("test")
        context = smart.call_args.kwargs["sslContext"]
        self.assertTrue(context.check_hostname)
        self.assertEqual(context.verify_mode, ssl.CERT_REQUIRED)
        disconnect.assert_called_once_with(smart.return_value)

    def test_noninteractive_missing_password_fails_without_connecting(self):
        args = NS(server="vcenter", user="alice@LAB", ca_cert=None)
        with patch.dict(vmctl.os.environ, {}, clear=True), \
                patch.object(vmctl.sys.stdin, "isatty", return_value=False), \
                patch.object(vmctl, "SmartConnect") as smart:
            with self.assertRaisesRegex(vmctl.CliError, "VCENTER_PASSWORD"):
                with vmctl.connect(args):
                    self.fail("should not connect")
        smart.assert_not_called()

    def test_invalid_timeouts_are_rejected(self):
        for value in ("0", "-1", "inf", "nan"):
            with self.subTest(value=value), redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit):
                    vmctl.parser().parse_args(["stop", "vm-1", "--timeout", value])


class InventoryTests(unittest.TestCase):
    def test_inspect_serializes_sdk_hardware_and_custom_attributes(self):
        vm, content = machine(), Mock()
        disk = vim.vm.device.VirtualDisk(
            deviceInfo=vim.Description(label="Disk 1", summary="disk"),
            capacityInKB=100 * 1024**2)
        nic = vim.vm.device.VirtualVmxnet3(
            deviceInfo=vim.Description(label="NIC 1", summary="lab-network"),
            macAddress="00:50:56:00:00:01",
            connectable=vim.vm.device.VirtualDevice.ConnectInfo(connected=True))
        vm.ref.config = vim.vm.ConfigInfo(
            guestFullName="Windows Server", uuid="test-uuid",
            instanceUuid="test-instance", version="vmx-21", annotation="test",
            hardware=vim.vm.VirtualHardware(numCPU=4, memoryMB=8192,
                                             device=[disk, nic]))
        vm.ref.guest = vim.vm.GuestInfo(hostName="windows-lab",
                                       toolsRunningStatus="guestToolsRunning")
        vm.ref.availableField = [NS(name="Owner", key=1)]
        vm.ref.customValue = [NS(key=1, value="LAB\\alice")]
        content.authorizationManager.roleList = []
        content.authorizationManager.RetrieveEntityPermissions.return_value = []
        with patch.object(vmctl, "creation_events", return_value=[]):
            data = vmctl.inspect_vm(content, vm)
        self.assertEqual(data["disks"][0]["capacity_gb"], 100)
        self.assertEqual(data["custom_attributes"], {"Owner": "LAB\\alice"})
        self.assertTrue(data["networks"][0]["connected"])
        self.assertEqual(data["cpus"], 4)
        self.assertNotIn("ref", json.loads(json.dumps(data)))

    def test_pagination_and_secondary_ip_lookup_use_sdk_property_specs(self):
        content = Mock()
        content.rootFolder = vim.Folder("root")
        view = vim.view.ContainerView("view-1")
        content.viewManager.CreateContainerView.return_value = view

        def record(moid, name):
            values = {"name": name, "parent": content.rootFolder,
                      "runtime.powerState": "poweredOn", "config.template": False,
                      "guest.ipAddress": "10.0.0.1",
                      "guest.net": [NS(ipAddress=["10.0.0.2", "2001:0db8::1"])]}
            return NS(obj=vim.VirtualMachine(moid), missingSet=[],
                      propSet=[NS(name=k, val=v) for k, v in values.items()])

        content.propertyCollector.RetrievePropertiesEx.return_value = NS(
            objects=[record("vm-1", "first")], token="next")
        content.propertyCollector.ContinueRetrievePropertiesEx.return_value = NS(
            objects=[record("vm-2", "second")], token="")
        with patch.object(vim.view.ContainerView, "Destroy") as destroy:
            result = vmctl.inventory(content)
        self.assertEqual(len(result), 2)
        self.assertEqual(result[0].ips, ["10.0.0.1", "10.0.0.2", "2001:db8::1"])
        self.assertEqual(result[0].path, "/first")
        content.propertyCollector.ContinueRetrievePropertiesEx.assert_called_once_with(
            token="next")
        destroy.assert_called_once()
        spec = content.propertyCollector.RetrievePropertiesEx.call_args.kwargs["specSet"][0]
        self.assertEqual(spec.propSet[0].type, vim.VirtualMachine)

    def test_inventory_failure_releases_view(self):
        content = Mock()
        content.rootFolder = vim.Folder("root")
        content.viewManager.CreateContainerView.return_value = vim.view.ContainerView("view-1")
        content.propertyCollector.RetrievePropertiesEx.side_effect = vim.fault.NoPermission()
        with patch.object(vim.view.ContainerView, "Destroy") as destroy:
            with self.assertRaises(vim.fault.NoPermission):
                vmctl.inventory(content)
        destroy.assert_called_once()


if __name__ == "__main__":
    unittest.main()
