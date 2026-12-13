# vmctl

Simple terminal control of vCenter VMs by exact VM name, IPv4/IPv6 address,
inventory path, or managed ID. Uses VMware's [pyVmomi SDK](https://github.com/vmware/pyvmomi);
`govc` is not required. Requires Python 3.10 or newer and access to the lab network.

## Install and connect

From the `Tools` repository, create an isolated environment for this tool:

```bash
cd /Users/hyaish/Documents/Git/Tools/vmctl
python3 -m venv .venv                  # only needed on first setup
.venv/bin/pip install -e .
source .venv/bin/activate
export VCENTER_USER='hyaish@ECOSYSTEM.CONTENT.VSPHERE'
vmctl list hyaish
```

For later terminal sessions, activate the existing environment:

```bash
source /Users/hyaish/Documents/Git/Tools/vmctl/.venv/bin/activate
export VCENTER_USER='hyaish@ECOSYSTEM.CONTENT.VSPHERE'
vmctl list hyaish
```

The server defaults to `eco-vcenter-server.lab.eng.tlv2.redhat.com`.
The password is prompted silently for each invocation and is not saved.
For repeated commands, optionally read it into the current shell environment:

```bash
read -rs VCENTER_PASSWORD
export VCENTER_PASSWORD
echo
# Run commands, then clear it when finished:
unset VCENTER_PASSWORD
```

You can use `.venv/bin/vmctl` directly instead of activating the environment.
Connection options go **before** the subcommand:

```bash
vmctl --user 'ECOSYSTEM.CONTENT.VSPHERE\hyaish' status 10.46.83.10
vmctl --server another-vcenter.example.com list
```

`VCENTER_SERVER`, `VCENTER_USER`, `VCENTER_PASSWORD`, and `VCENTER_CA_CERT`
configure the connection. `GOVC_URL`, `GOVC_USERNAME`, and `GOVC_PASSWORD`
are accepted as fallback values. Supply credentials separately from the URL.
TLS certificate verification is enabled. If the lab CA is not trusted by Python,
set `VCENTER_CA_CERT=/path/to/lab-ca.pem` or pass `--ca-cert /path/to/lab-ca.pem`.

## What it does

`vmctl` connects to the vCenter API using your account. It lists inventory,
finds VMs associated with a vCenter user, shows VM metadata, and submits power
operations for one selected VM. A local IP identifies the VM in vCenter;
commands do not require SSH or WinRM access to the guest OS.

The tool is standalone and has no dependency on `windows_ops` or Ansible.
Source is in `vmctl.py`; `pyproject.toml` installs the `vmctl` terminal command.
The `.venv` directory contains the isolated Python runtime and dependency.
Local inspection exports can be kept in `local/`, which is ignored by Git.

## Control a VM

Run the command for the operation you intend:

| Action | Command |
| --- | --- |
| Show power state and reported IPs | `vmctl status hyaish_winserver2019` |
| Start | `vmctl start hyaish_winserver2019` |
| Graceful shutdown | `vmctl stop 10.46.83.10` |
| Guest reboot | `vmctl reboot hyaish_winserver2019` |
| Suspend | `vmctl suspend hyaish_winserver2019` |
| Abrupt power off | `vmctl power-off hyaish_winserver2019 --yes` |
| Abrupt reset | `vmctl reset hyaish_winserver2019 --yes` |
| Preview an operation | `vmctl stop hyaish_winserver2019 --dry-run` |
| Inspect configuration and account associations | `vmctl inspect hyaish_winserver2019` |

Targets are exact and case-sensitive for VM names. No wildcards, fuzzy matches,
or bulk power commands are supported. Duplicate names or IPs fail with a list
of paths and IDs; select one explicitly. For example:

```bash
vmctl status '/Eco-Datacenter/vm/AnsibleWindows/hyaish_winserver2019'
vmctl status vm-60528
```

VMware Tools must report the IP address for IP lookup to work. Addresses can be
missing or stale when a VM is off; use its name, path, or ID to start it.
Graceful stop/reboot requires VMware Tools. A graceful stop waits up to 120
seconds and never falls back to a hard power off. Set `--timeout 300` if needed.
Reboot reports that the request was accepted; it does not claim to verify the
guest reboot completed. Hard reset/power off can lose unsaved guest data.

## List VMs related to an account

```bash
vmctl list hyaish
vmctl list --related-to hyaish --json
# Fully qualified principals also work:
vmctl list 'ECOSYSTEM.CONTENT.VSPHERE\hyaish'
vmctl list --related-to 'hyaish@ECOSYSTEM.CONTENT.VSPHERE'
```

This matches the actual vCenter principal, never the VM name. A VM is included
when vCenter reports a permission assigned to that user directly or inherited
from a parent, or a retained creation/clone/deployment event by that user.
Each result includes the relationship: role and source of permission, or event
actor and timestamp in JSON. Permission queries include inherited assignments
and take one request per VM, so this is slower than a plain inventory listing.

An inherited root/datacenter grant can associate an account with most of the
lab. This is access, **not ownership**. Creator records can expire and do not
establish current ownership either. If a service account provisioned a VM, its
creation event identifies that service account. Group membership is not inferred
from individual permission names; use `--manageable-by` for effective power
permissions, which vCenter evaluates including group membership and overrides.
If the account cannot read history or permissions, the related listing fails
instead of silently presenting an incomplete result as complete.

Additional listings:

```bash
vmctl list                              # all VMs visible to the login account
vmctl list --all --json
vmctl list --created-by hyaish
vmctl list --manageable-by hyaish
```

`--manageable-by` requires both `VirtualMachine.Interact.PowerOn` and
`VirtualMachine.Interact.PowerOff` on each VM. It only considers VMs visible
to the authenticated account. Short usernames use the login account's domain,
or `ECOSYSTEM.CONTENT.VSPHERE` if the login name is unqualified. Explicit domains
are preserved so identically named users in other domains are not conflated.

`inspect` prints JSON containing configuration, disks, NICs, custom attributes,
permissions, and retained creation events. It does not dump guest passwords,
the connection/session, or arbitrary advanced configuration. vSphere tags use
a separate API and are not included in this command.

## Validation

```bash
cd /Users/hyaish/Documents/Git/Tools/vmctl
.venv/bin/python -m unittest discover -s . -p 'test_*.py' -v
```

The tests run offline with simulated SDK results and never control lab VMs.
The sample VM's configuration and inherited account permissions were inspected
through the signed-in vSphere Client. A terminal API login needs your password;
no live VM power commands were executed during development.


## Common problems

- **`vmctl: command not found`:** activate this tool's `.venv`, or run
  `/Users/hyaish/Documents/Git/Tools/vmctl/.venv/bin/vmctl` directly.
- **Login failure:** use your full vCenter login in `VCENTER_USER`. The short
  username in `vmctl list hyaish` is the account being searched, independently
  of the credentials used to connect.
- **Certificate verification error:** provide the lab CA certificate with
  `VCENTER_CA_CERT` or `--ca-cert`; the CLI keeps TLS verification enabled.
- **VM not found by IP:** use the exact inventory name or ID. VMware Tools
  may not have reported the address, particularly while the VM is powered off.
- **Many related VMs:** inspect the `RELATION` column. Permissions inherited
  from the vCenter root or a shared folder can apply to many VMs.
- **Permission/history error:** the login account needs access to the metadata
  being queried. `vmctl list` lists visible inventory without the extra history
  and permission queries; `vmctl list --manageable-by hyaish` checks effective
  power privileges.

For command-specific options, run `vmctl --help`, `vmctl list --help`, or
`vmctl stop --help`.
