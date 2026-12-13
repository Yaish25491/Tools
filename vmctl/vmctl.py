"""Control one vSphere VM by exact name, inventory path, managed ID, or IP."""

import argparse
import getpass
import ipaddress
import json
import math
import os
import ssl
import sys
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from urllib.parse import urlsplit

from pyVim.connect import Disconnect, SmartConnect
from pyVmomi import vim, vmodl


DEFAULT_SERVER = "eco-vcenter-server.lab.eng.tlv2.redhat.com"
DEFAULT_DOMAIN = "ECOSYSTEM.CONTENT.VSPHERE"


class CliError(Exception):
    """An actionable error displayed without a traceback."""


def normalized_ip(value):
    try:
        return str(ipaddress.ip_address(value))
    except ValueError:
        return None


def account_aliases(username, login):
    """Keep the identity domain when matching event actors."""
    username = username.strip()
    if not username:
        raise CliError("Username must not be empty.")
    if "\\" in username:
        domain, user = username.split("\\", 1)
    elif "@" in username:
        user, domain = username.rsplit("@", 1)
    else:
        user = username
        domain = DEFAULT_DOMAIN
        if "\\" in login:
            domain = login.split("\\", 1)[0]
        elif "@" in login:
            domain = login.rsplit("@", 1)[1]
    if not user or not domain:
        raise CliError("Use a username, user@domain, or DOMAIN\\user.")
    return {f"{domain}\\{user}".casefold(), f"{user}@{domain}".casefold()}


def endpoint(server):
    parsed = urlsplit(server if "://" in server else "https://" + server)
    if (parsed.scheme != "https" or not parsed.hostname
            or parsed.username is not None or parsed.password is not None
            or parsed.path not in ("", "/", "/sdk")
            or parsed.query or parsed.fragment):
        raise CliError("Server must be an HTTPS host or URL without credentials.")
    try:
        return parsed.hostname, parsed.port or 443
    except ValueError as error:
        raise CliError("Invalid server port.") from error


def positive_seconds(value):
    number = float(value)
    if not math.isfinite(number) or number <= 0:
        raise argparse.ArgumentTypeError("must be a positive finite number")
    return number


@dataclass
class VM:
    id: str
    name: str
    path: str
    state: str
    ips: list
    template: bool = False
    ref: object = field(default=None, repr=False)
    relations: list = field(default_factory=list)

    def public(self):
        # Avoid copying SDK objects (and their authenticated connection).
        return {key: getattr(self, key) for key in
                ("id", "name", "path", "state", "ips", "template", "relations")}


def resolve(vms, target):
    target_ip = normalized_ip(target)
    if target_ip:
        matches = [vm for vm in vms if target_ip in vm.ips]
    else:
        matches = [vm for vm in vms if target in (vm.name, vm.path, vm.id)]
    if not matches:
        raise CliError(
            f"No visible VM matches {target!r}. Use 'vmctl list --all'. "
            "IP lookup requires an address reported by VMware Tools; "
            "use the VM name for powered-off VMs.")
    if len(matches) != 1:
        choices = "\n".join(f"  {vm.path} ({vm.id})" for vm in matches)
        raise CliError(f"Ambiguous VM {target!r}; use an exact path or ID:\n"
                       + choices)
    return matches[0]


@contextmanager
def connect(args):
    host, port = endpoint(args.server)
    username = args.user
    if not username:
        if not sys.stdin.isatty():
            raise CliError("Set VCENTER_USER or pass --user.")
        username = input("vCenter username: ").strip()
    if not username:
        raise CliError("A vCenter username is required.")
    password = os.environ.get("VCENTER_PASSWORD")
    if password is None:
        password = os.environ.get("GOVC_PASSWORD")
    if password is None:
        if not sys.stdin.isatty():
            raise CliError("Set VCENTER_PASSWORD for non-interactive use.")
        password = getpass.getpass(f"vCenter password for {username}: ")
    context = ssl.create_default_context(cafile=args.ca_cert)
    service = SmartConnect(host=host, port=port, user=username, pwd=password,
                           sslContext=context, httpConnectionTimeout=20)
    try:
        yield service.RetrieveContent(), username
    finally:
        Disconnect(service)


def inventory(content):
    """Retrieve VM properties in paginated batches rather than per-VM calls."""
    pc = vmodl.query.PropertyCollector
    view = content.viewManager.CreateContainerView(
        content.rootFolder, [vim.VirtualMachine], True)
    properties = ["name", "parent", "runtime.powerState", "config.template",
                  "guest.ipAddress", "guest.net"]
    spec = pc.FilterSpec(
        objectSet=[pc.ObjectSpec(obj=view, skip=True, selectSet=[
            pc.TraversalSpec(name="vms", type=vim.view.ContainerView,
                             path="view", skip=False)])],
        propSet=[pc.PropertySpec(type=vim.VirtualMachine, all=False,
                                 pathSet=properties)])
    objects = []
    try:
        page = content.propertyCollector.RetrievePropertiesEx(
            specSet=[spec], options=pc.RetrieveOptions(maxObjects=250))
        while page:
            objects.extend(page.objects or [])
            if not page.token:
                break
            page = content.propertyCollector.ContinueRetrievePropertiesEx(
                token=page.token)
    finally:
        view.Destroy()

    paths = {content.rootFolder._moId: ""}

    def parent_path(parent):
        if parent is None:
            return ""
        if parent._moId not in paths:
            paths[parent._moId] = (parent_path(parent.parent) + "/"
                                   + parent.name)
        return paths[parent._moId]

    result = []
    for obj in objects:
        if obj.missingSet:
            # Never resolve a power target from an incomplete inventory.
            raise CliError("vCenter could not read all VM properties: "
                           + str(obj.missingSet[0].fault.localizedMessage))
        data = {prop.name: prop.val for prop in obj.propSet}
        addresses = [data.get("guest.ipAddress")]
        for nic in data.get("guest.net", []):
            addresses.extend(nic.ipAddress or [])
        ips = sorted({normalized_ip(ip) for ip in addresses if ip
                      and normalized_ip(ip)})
        name = data["name"]
        result.append(VM(
            obj.obj._moId, name, parent_path(data.get("parent")) + "/" + name,
            str(data.get("runtime.powerState", "unknown")), ips,
            bool(data.get("config.template", False)), obj.obj))
    return sorted(result, key=lambda vm: (vm.name.casefold(), vm.path))


def inspect_vm(content, vm):
    ref = vm.ref
    config, guest = ref.config, ref.guest
    if config is None:
        raise CliError("VM configuration is unavailable.")
    result = vm.public()
    result.update({
        "guest_os": config.guestFullName,
        "hostname": guest.hostName if guest else None,
        "tools_status": str(guest.toolsRunningStatus) if guest else None,
        "cpus": config.hardware.numCPU,
        "memory_mb": config.hardware.memoryMB,
        "uuid": config.uuid,
        "instance_uuid": config.instanceUuid,
        "hardware_version": config.version,
        "created": str(config.createDate) if config.createDate else None,
        "notes": config.annotation,
        "custom_attributes": {
            field.name: next((value.value for value in ref.customValue
                              if value.key == field.key), None)
            for field in ref.availableField},
        "disks": [{"name": dev.deviceInfo.label,
                   "capacity_gb": round(dev.capacityInKB / 1024**2, 2)}
                  for dev in config.hardware.device
                  if isinstance(dev, vim.vm.device.VirtualDisk)],
        "networks": [{"name": dev.deviceInfo.label,
                      "network": dev.deviceInfo.summary,
                      "mac": dev.macAddress,
                      "connected": bool(dev.connectable
                                        and dev.connectable.connected)}
                     for dev in config.hardware.device
                     if isinstance(dev, vim.vm.device.VirtualEthernetCard)],
    })
    try:
        roles = {role.roleId: role.name
                 for role in content.authorizationManager.roleList}
        result["permissions"] = [
            {"principal": perm.principal, "group": perm.group,
             "role": roles.get(perm.roleId, str(perm.roleId)),
             "propagate": perm.propagate,
             "defined_on": perm.entity._moId}
            for perm in content.authorizationManager.RetrieveEntityPermissions(
                entity=ref, inherited=True)]
    except vim.fault.NoPermission:
        result["permissions"] = None
        result["permissions_note"] = "Account cannot read permissions."
    try:
        result["creation_events"] = creation_events(content, ref)
        result["creation_note"] = (
            "Retained creation/clone/deployment events identify the actor, "
            "not current ownership. An empty result does not prove absence.")
    except vim.fault.NoPermission:
        result["creation_events"] = None
        result["creation_note"] = "Account cannot read VM event history."
    return result


def creation_events(content, entity=None):
    spec = vim.event.EventFilterSpec(
        eventTypeId=["VmCreatedEvent", "VmClonedEvent", "VmDeployedEvent"],
        disableFullMessage=True)
    if entity is not None:
        spec.entity = vim.event.EventFilterSpec.ByEntity(
            entity=entity, recursion="self")
    collector = content.eventManager.CreateCollectorForEvents(filter=spec)
    records = []
    try:
        collector.RewindCollector()
        while True:
            page = collector.ReadNextEvents(maxCount=250)
            if not page:
                break
            for event in page:
                if event.vm and event.vm.vm:
                    records.append({
                        "vm_id": event.vm.vm._moId,
                        "username": event.userName,
                        "time": event.createdTime.isoformat(),
                        "event": type(event).__name__})
    finally:
        collector.DestroyCollector()
    return records


def created_by(content, vms, username, login):
    aliases = account_aliases(username, login)
    ids = {event["vm_id"] for event in creation_events(content)
           if event["username"].casefold() in aliases}
    return [vm for vm in vms if vm.id in ids]


def related_to(content, vms, username, login):
    """Report API evidence of association, without assigning VM ownership."""
    aliases = account_aliases(username, login)
    roles = {role.roleId: role.name
             for role in content.authorizationManager.roleList}
    sources = {content.rootFolder._moId: "/ (vCenter root)"}
    creation = {}
    for event in creation_events(content):
        if event["username"].casefold() in aliases:
            creation.setdefault(event["vm_id"], []).append(
                {"kind": "creation_event", **event})
    matches = []
    for vm in vms:
        relations = list(creation.get(vm.id, []))
        permissions = content.authorizationManager.RetrieveEntityPermissions(
            entity=vm.ref, inherited=True)
        for perm in permissions:
            if perm.group or perm.principal.casefold() not in aliases:
                continue
            source = perm.entity._moId
            if source not in sources:
                sources[source] = perm.entity.name
            relations.append({
                "kind": "permission", "principal": perm.principal,
                "role": roles.get(perm.roleId, str(perm.roleId)),
                "defined_on": source, "defined_on_name": sources[source],
                "inherited": source != vm.id})
        if relations:
            vm.relations = relations
            matches.append(vm)
    return matches


def manageable_by(content, vms, username, login):
    """Let vCenter evaluate inherited, direct, and group privileges."""
    principal = next(alias for alias in account_aliases(username, login)
                     if "@" in alias)
    required = {"VirtualMachine.Interact.PowerOn",
                "VirtualMachine.Interact.PowerOff"}
    allowed = set()
    for start in range(0, len(vms), 250):
        results = content.authorizationManager.HasUserPrivilegeOnEntities(
            entities=[vm.ref for vm in vms[start:start + 250]],
            userName=principal, privId=sorted(required))
        for result in results:
            granted = {priv.privId for priv in result.privAvailability
                       if priv.isGranted}
            if required <= granted:
                allowed.add(result.entity._moId)
    return [vm for vm in vms if vm.id in allowed and not vm.template]


def wait_task(task, timeout):
    deadline = time.monotonic() + timeout
    while True:
        info = task.info
        if info.state == vim.TaskInfo.State.success:
            return
        if info.state == vim.TaskInfo.State.error:
            raise CliError(getattr(info.error, "msg", "VM operation failed."))
        if time.monotonic() >= deadline:
            raise CliError("Timed out waiting. The vCenter task may still be "
                           "running; check status before retrying.")
        time.sleep(0.5)


def control(vm, action, timeout, dry_run=False, yes=False):
    if vm.template:
        raise CliError("Cannot run power commands on a VM template.")
    if dry_run:
        return f"Would {action}: {vm.name} ({vm.id}), {vm.path}"
    if action in ("power-off", "reset") and not yes:
        raise CliError(f"'{action}' abruptly interrupts the guest. "
                       "Pass --yes to confirm, or use stop/reboot.")
    ref = vm.ref
    state = str(ref.runtime.powerState)
    if action == "start" and state == "poweredOn":
        return f"Already powered on: {vm.name}"
    if action in ("stop", "power-off") and state == "poweredOff":
        return f"Already powered off: {vm.name}"
    if action != "start" and state != "poweredOn":
        raise CliError(f"Cannot {action} a VM in state {state}.")
    if action in ("stop", "reboot"):
        if not ref.guest or ref.guest.toolsRunningStatus != "guestToolsRunning":
            raise CliError("VMware Tools is not running. Graceful stop/reboot "
                           "is unavailable; use power-off/reset --yes only "
                           "if an abrupt interruption is intended.")
        if action == "reboot":
            ref.RebootGuest()
            return f"Guest reboot requested: {vm.name} (completion not verified)"
        ref.ShutdownGuest()
        deadline = time.monotonic() + timeout
        while str(ref.runtime.powerState) != "poweredOff":
            if time.monotonic() >= deadline:
                raise CliError("Shutdown requested but VM is still powered on. "
                               "Check status; no forced shutdown was sent.")
            time.sleep(0.5)
        return f"Powered off: {vm.name}"
    methods = {"start": ref.PowerOnVM_Task,
               "power-off": ref.PowerOffVM_Task,
               "reset": ref.ResetVM_Task,
               "suspend": ref.SuspendVM_Task}
    wait_task(methods[action](), timeout)
    return f"{action} completed: {vm.name}"


def show_table(vms):
    rows = [("NAME", "STATE", "IP", "ID", "PATH", "RELATION")]
    for vm in vms:
        reasons = []
        for relation in vm.relations:
            if relation["kind"] == "permission":
                inherited = "inherited" if relation["inherited"] else "direct"
                reasons.append(f"{inherited} {relation['role']} on "
                               + relation["defined_on_name"])
            else:
                reasons.append("creation event: " + relation["username"])
        rows.append((vm.name, vm.state, ",".join(vm.ips) or "-", vm.id, vm.path,
                     "; ".join(reasons) or "-"))
    # Escape control characters from inventory names before terminal display.
    rows = [[str(value).encode("unicode_escape").decode("ascii")
             for value in row] for row in rows]
    widths = [max(len(row[i]) for row in rows) for i in range(len(rows[0]))]
    for row in rows:
        print("  ".join(value.ljust(widths[i])
                        for i, value in enumerate(row)).rstrip())


def parser():
    root = argparse.ArgumentParser(
        description="Control lab VMs by exact name, IP, path, or VM ID.")
    root.add_argument("--server", default=os.getenv("VCENTER_SERVER",
                      os.getenv("GOVC_URL", DEFAULT_SERVER)))
    root.add_argument("--user", default=os.getenv("VCENTER_USER",
                      os.getenv("GOVC_USERNAME")), help="vCenter login name")
    root.add_argument("--ca-cert", default=os.getenv("VCENTER_CA_CERT"),
                      help="CA certificate PEM file; TLS verification is enabled")
    commands = root.add_subparsers(dest="command", required=True)
    listing = commands.add_parser("list", help="list visible VMs or filter by API records")
    listing.add_argument("username", nargs="?", help="vCenter principal to find associations for")
    filters = listing.add_mutually_exclusive_group()
    filters.add_argument("--all", action="store_true", help="all visible VMs (default)")
    filters.add_argument("--created-by", metavar="USERNAME",
                         help="actor in retained creation/clone/deployment events")
    filters.add_argument("--manageable-by", metavar="USERNAME",
                         help="account with effective power-on and power-off privileges")
    filters.add_argument("--related-to", metavar="USERNAME",
                         help="user permission assignments and retained creation events")
    listing.add_argument("--json", action="store_true")
    for name in ("status", "inspect", "start", "stop", "reboot", "power-off",
                 "reset", "suspend"):
        cmd = commands.add_parser(name)
        cmd.add_argument("vm", help="exact VM name, IP, inventory path, or ID")
        if name in ("status", "inspect"):
            cmd.add_argument("--json", action="store_true")
        else:
            cmd.add_argument("--dry-run", action="store_true")
            cmd.add_argument("--timeout", type=positive_seconds, default=120)
            if name in ("power-off", "reset"):
                cmd.add_argument("--yes", action="store_true")
    return root


def main(argv=None):
    args = parser().parse_args(argv)
    try:
        if args.command == "list" and args.username is not None and any(
                (args.all, args.created_by is not None,
                 args.manageable_by is not None, args.related_to is not None)):
            raise CliError("Use a positional username or one listing filter.")
        with connect(args) as (content, username):
            vms = inventory(content)
            if args.command == "list":
                related_user = (args.username if args.username is not None
                                else args.related_to)
                if related_user is not None:
                    print("Reading user permission assignments and retained "
                          "creation events. Inherited/shared permissions are "
                          "associations, not ownership.", file=sys.stderr)
                    vms = related_to(content, vms, related_user, username)
                elif args.created_by is not None:
                    vms = created_by(content, vms, args.created_by, username)
                    print("Matching retained creation/clone/deployment events. "
                          "History may have expired; this is not current ownership.",
                          file=sys.stderr)
                elif args.manageable_by is not None:
                    vms = manageable_by(content, vms, args.manageable_by, username)
                    print("Effective power-on/off privileges; access does not "
                          "identify ownership.", file=sys.stderr)
                if args.json:
                    print(json.dumps([vm.public() for vm in vms], indent=2))
                else:
                    show_table(vms)
                    print(f"{len(vms)} VM(s)")
                return 0
            vm = resolve(vms, args.vm)
            if args.command == "inspect":
                print(json.dumps(inspect_vm(content, vm), indent=2))
            elif args.command == "status":
                if args.json:
                    print(json.dumps(vm.public(), indent=2))
                else:
                    show_table([vm])
            else:
                print(control(vm, args.command, args.timeout, args.dry_run,
                              getattr(args, "yes", False)))
        return 0
    except ssl.SSLCertVerificationError:
        print("Error: vCenter certificate is not trusted. Set VCENTER_CA_CERT "
              "or use --ca-cert with your lab CA PEM file.", file=sys.stderr)
    except (CliError, OSError, ValueError, vmodl.MethodFault) as error:
        print(f"Error: {getattr(error, 'msg', str(error))}", file=sys.stderr)
    except (KeyboardInterrupt, EOFError):
        print("Cancelled. Any operation already submitted may still run.",
              file=sys.stderr)
        return 130
    return 1


if __name__ == "__main__":
    sys.exit(main())
