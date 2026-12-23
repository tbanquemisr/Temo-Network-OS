# Added by the Temo project, 2026, in the Netrex 0.6.2 derivative (Apache-2.0).
"""Guarded host configuration for Temo's routed Ubuntu deployment."""

from __future__ import annotations

import argparse
import base64
from contextlib import contextmanager
import ctypes
from dataclasses import dataclass
import difflib
import fcntl
import fnmatch
import ipaddress
import json
import os
from pathlib import Path
import re
import shutil
import signal
import sqlite3
import stat
import subprocess
import sys
from tempfile import TemporaryDirectory, mkstemp
import time
from urllib.parse import urlsplit
import uuid

import yaml

from temo.routed import LinuxSwitch, Plan, RoutedError


NETPLAN = "etc/netplan/90-temo.yaml"
MANIFEST = "etc/temo/routed.json"
CONFIG = "etc/temo/config.yaml"
GUARD = "etc/temo/routed.nft"
DNSMASQ = "etc/temo/dnsmasq.conf"
ACTIVE_WAN = "var/lib/temo/active-wan"
FILES = {NETPLAN, MANIFEST, CONFIG, GUARD, DNSMASQ, ACTIVE_WAN}
NETPLAN_DIRS = ("lib/netplan", "etc/netplan", "run/netplan")
STATE = "var/lib/temo/network-transaction"
GATEWAY = "temo-gateway.service"
DNS_SERVICE = "temo-dnsmasq.service"
GUARD_SERVICE = "temo-routed-guard.service"
SERVICES = (GATEWAY, DNS_SERVICE, GUARD_SERVICE)
RECOVER = "temo-network-recover.service"
TIMER = "temo-network-watchdog.timer"
GUARD_TABLE = ("inet", "temo_routed")
OWNED_TABLES = {("inet", name) for name in (
    "temo_routed", "temo_accounting", "temo_accounting_hold",
    "temo_infrastructure", "quota_firewall", "quota_schedule", "temo_path", "temo_vpn_path",
)}
ACTIVE_PHASES = {"applying", "pending", "reverting"}
IFB = "temoifb0"
DEFAULT_PROBE = "https://1.1.1.1/cdn-cgi/trace"
NETPLAN_GENERATOR = "/usr/libexec/netplan/generate"


def dump(value):
    return (json.dumps(value, indent=2, sort_keys=True) + "\n").encode()


def netplan_yaml(value):
    return yaml.safe_dump(value, sort_keys=False).encode()


def fsync_directory(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


@dataclass(frozen=True)
class File:
    data: bytes
    mode: int = 0o600
    uid: int = 0
    gid: int = 0

    @classmethod
    def read(cls, path):
        try:
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        except FileNotFoundError:
            return None
        with os.fdopen(fd, "rb") as fh:
            info = os.fstat(fh.fileno())
            if not stat.S_ISREG(info.st_mode):
                raise RoutedError(f"expected a regular file: {path}")
            return cls(fh.read(), stat.S_IMODE(info.st_mode), info.st_uid, info.st_gid)

    def serialized(self):
        return {"data": base64.b64encode(self.data).decode(),
                "mode": self.mode, "uid": self.uid, "gid": self.gid}

    @classmethod
    def deserialize(cls, value):
        if value is None:
            return None
        return cls(base64.b64decode(value["data"], validate=True),
                   value["mode"], value["uid"], value["gid"])


def replace_file(path, image):
    if image is None:
        path.unlink(missing_ok=True)
        fsync_directory(path.parent)
        return
    fd, tmp = mkstemp(prefix=".temo-", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as fh:
            current = os.fstat(fh.fileno())
            if (current.st_uid, current.st_gid) != (image.uid, image.gid):
                os.fchown(fh.fileno(), image.uid, image.gid)
            os.fchmod(fh.fileno(), image.mode)
            fh.write(image.data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
        fsync_directory(path.parent)
    finally:
        Path(tmp).unlink(missing_ok=True)


class Profile:
    def __init__(self, manifest):
        try:
            self.plan = Plan(manifest)
            self.manifest = manifest
            self.probe_url = manifest.get("health_probe_url", DEFAULT_PROBE)
            endpoint = urlsplit(self.probe_url)
            self.probe_ip = ipaddress.IPv4Address(endpoint.hostname)
            if (endpoint.scheme not in {"http", "https"} or endpoint.username is not None
                    or endpoint.password is not None or endpoint.fragment
                    or endpoint.port == 0
                    or any(ord(c) < 33 or ord(c) == 127 for c in self.probe_url)):
                raise ValueError("invalid probe URL")
            self.expected_macs = {
                port: mac.lower()
                for port, mac in manifest.get("interface_macs", {}).items()
            }
        except (TypeError, ValueError, KeyError, AttributeError) as exc:
            raise RoutedError(f"invalid manifest: {exc}") from exc
        target = self.probe_ip
        if (target.is_loopback or target.is_multicast or target.is_link_local
                or target.is_unspecified or any(target in net for net in (
                    *self.plan.lan_networks, *(wan.net for wan in self.plan.wans)))):
            raise RoutedError("WAN probe must be outside all managed subnets")
        if (self.expected_macs.keys() - self.ports
                or any(not re.fullmatch(r"(?:[0-9a-f]{2}:){5}[0-9a-f]{2}", mac)
                       for mac in self.expected_macs.values())):
            raise RoutedError("invalid interface_macs mapping")

    @property
    def ports(self):
        return set(self.plan.physical_lan_ports) | {wan.interface for wan in self.plan.wans}


def match_netplan(config, device, identity):
    match = config.get("match", {})
    if "name" in match and not fnmatch.fnmatchcase(device, match["name"]):
        return False
    if "macaddress" in match and identity["mac"] != match["macaddress"].lower():
        return False
    if "driver" in match:
        choices = match["driver"]
        if isinstance(choices, str):
            choices = choices.split()
        if not any(fnmatch.fnmatchcase(identity["driver"], item) for item in choices):
            return False
    return True


def plan_netplan(documents, identities, bridges):
    """Remove only exact ethernet definitions for the selected physical NICs."""
    effective = {}
    for filename in documents:
        effective[Path(filename).name] = filename
    edits = {}
    declared = set()
    for filename in effective.values():
        if filename == NETPLAN:
            continue
        contents = documents[filename]
        try:
            doc = yaml.safe_load(contents.data) or {}
            if not isinstance(doc, dict):
                raise ValueError("expected a mapping")
            config = doc.get("network", {})
            edit = False
            for kind, definitions in config.items():
                if not isinstance(definitions, dict):
                    continue
                for device, attrs in tuple(definitions.items()):
                    if device in bridges or (device in identities and kind != "ethernets"):
                        raise RoutedError(f"{filename} already defines {device} under {kind}")
                    if not isinstance(attrs, dict):
                        raise ValueError(f"{device} is not a device mapping")
                    uses = set(attrs.get("interfaces", [])) | {attrs.get("link")}
                    if (identities.keys() | bridges) & (uses - {None}):
                        raise RoutedError(f"{filename} attaches managed NICs to {device}")
                    if "match" in attrs or "set-name" in attrs:
                        for port, identity in identities.items():
                            if attrs.get("set-name") == port or (
                                    "match" in attrs and match_netplan(attrs, port, identity)):
                                raise RoutedError(f"{filename} matches managed NIC {port} via {device}")
                    if kind == "ethernets" and device in identities:
                        if not filename.startswith("etc/netplan/"):
                            raise RoutedError(f"{filename} defines managed NIC {device} outside /etc/netplan")
                        declared.add(device)
                        del definitions[device]
                        edit = True
            if edit:
                edits[filename] = File(netplan_yaml(doc), contents.mode, contents.uid, contents.gid)
        except (TypeError, ValueError, AttributeError, yaml.YAMLError) as exc:
            raise RoutedError(f"invalid Netplan file {filename}: {exc}") from exc
    return edits, declared


class Journal:
    def __init__(self, root):
        self.path = root / STATE
        self.file = self.path / "journal.json"

    @contextmanager
    def lock(self, wait=False):
        self.path.mkdir(mode=0o700, exist_ok=True)
        owner = self.path.lstat()
        if (not stat.S_ISDIR(owner.st_mode) or owner.st_uid != os.geteuid()
                or stat.S_IMODE(owner.st_mode) != 0o700):
            raise RoutedError(f"insecure transaction directory: {self.path}")
        fsync_directory(self.path.parent)
        fd = os.open(self.path / "lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "rb") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | (0 if wait else fcntl.LOCK_NB))
            except BlockingIOError as exc:
                raise Busy("another network operation is running") from exc
            yield

    def read(self):
        image = File.read(self.file)
        if image is None:
            return {}
        data = json.loads(image.data)
        if data.get("version") != 1:
            raise RoutedError("unsupported network transaction journal version")
        return data

    def write(self, data):
        replace_file(self.file, File(dump(data), uid=os.geteuid(), gid=os.getegid()))


class Busy(RoutedError):
    """The network lock is held by another live process."""


@contextmanager
def wan_switch_lock(root=Path("/")):
    journal = Journal(Path(root))
    with journal.lock():
        if journal.read().get("phase") in ACTIVE_PHASES:
            raise RoutedError("a network transaction is pending; confirm or revert it before switching WAN")
        yield


def configuration_frozen(root=Path("/")):
    """Report whether the installed API must defer configuration writes."""
    return Journal(Path(root)).read().get("phase") in ACTIVE_PHASES


class Transaction:
    def __init__(self, root=Path("/"), linux=None, *, elapsed=None,
                 wall_clock=time.time, boot_id=None, render_config=None):
        self.root = Path(root)
        self.linux = linux if linux is not None else Linux(self.root)
        self.journal = Journal(self.root)
        clock = getattr(time, "CLOCK_BOOTTIME", time.CLOCK_MONOTONIC)
        self.elapsed = elapsed or (lambda: time.clock_gettime(clock))
        self.wall_clock = wall_clock
        self.boot_id = boot_id or (lambda: (self.root / "proc/sys/kernel/random/boot_id").read_text().strip())
        self.render_config = render_config

    def read(self, path):
        return File.read(self.root / path)

    def new_file(self, data):
        return File(data, uid=os.geteuid(), gid=os.getegid())

    def identities(self, profile):
        observed = {dev: self.linux.identity(dev) for dev in sorted(profile.ports)}
        for port, expected in profile.expected_macs.items():
            if observed[port]["mac"] != expected:
                raise RoutedError(f"MAC mismatch for {port}")
        if len({identity["mac"] for identity in observed.values()}) != len(observed):
            raise RoutedError("managed NICs must have distinct MAC addresses")
        return observed

    def netplan(self):
        paths = [path for dirname in NETPLAN_DIRS
                 for path in sorted((self.root / dirname).glob("*.yaml"))]
        result = {}
        for path in paths:
            result[str(path.relative_to(self.root))] = File.read(path)
        return result

    def previous(self, record):
        if record.get("phase") == "confirmed" or record.get("installed"):
            current = self.read(MANIFEST)
            if current is None:
                raise RoutedError("the installed Temo manifest is missing")
            return Profile(json.loads(current.data))
        return None

    def prepare(self, profile, previous):
        documents = self.netplan()
        identities = self.identities(profile)
        shadows = {path for path in documents if Path(path).name == "90-temo.yaml"} - {NETPLAN}
        if shadows:
            raise RoutedError("foreign Netplan file shadows the Temo filename")
        original = {path: self.read(path) for path in FILES}
        if previous is None and any(original.values()):
            raise RoutedError("a Temo configuration filename already exists without a managed journal")
        previous_bridges = previous.plan.bridges if previous else set()
        for bridge in profile.plan.bridges - previous_bridges:
            if self.linux.link_kind(bridge) is not None:
                raise RoutedError(f"bridge name {bridge} already exists")
        staged, declared = plan_netplan(documents, identities, profile.plan.bridges)
        original.update({path: documents[path] for path in staged})
        if previous:
            if original[CONFIG] is None:
                raise RoutedError("the installed Temo configuration is missing")
            base = original[CONFIG].data
        else:
            base = (Path(__file__).resolve().parent.parent / "config.yaml").read_bytes()
        config = yaml.safe_load(base)
        if self.render_config is None:
            from temo.deployment import installed_config
            config = installed_config(profile.plan, config)
        else:
            config = self.render_config(profile.plan, config)
        if config["web"].get("tls_certfile") or config["web"].get("tls_keyfile"):
            raise RoutedError("network transactions require a supported local management probe; HTTPS is not supported yet")
        dnsmasq = profile.plan.dnsmasq().replace(
            "# Temo staged config; review with existing dnsmasq fragments", "# Managed by Temo")
        dnsmasq += "conf-dir=/etc/temo/dnsmasq.d,*.conf\n"
        manifest = dict(profile.manifest, interface_macs={
            device: identity["mac"] for device, identity in identities.items()
        })
        netplan = profile.plan.netplan()
        network = netplan["network"]
        # Select the backend per managed device. A global renderer would
        # also change how unrelated files configure their interfaces.
        renderer = network.pop("renderer")
        for device, identity in identities.items():
            definition = network["ethernets"][device]
            definition["renderer"] = renderer
            if identity.get("permanent_mac"):
                # Bind by hardware address only, and restore the role name on
                # top of it: a NIC that comes back under a different kernel
                # name (USB replug, slot change) still gets its configuration,
                # and every route, rule and dnsmasq line that names the role
                # keeps working. Matching on "name" as well would pin the
                # kernel name and lose the device exactly when it is renamed.
                definition["match"] = {"macaddress": identity["mac"]}
                definition["set-name"] = device
        for bridge in profile.plan.bridges:
            network["bridges"][bridge]["renderer"] = renderer
        staged.update({
            MANIFEST: self.new_file(dump(manifest)),
            CONFIG: self.new_file(netplan_yaml(config)),
            DNSMASQ: self.new_file(dnsmasq.encode()),
            GUARD: self.new_file(profile.plan.guard().encode()),
            NETPLAN: self.new_file(netplan_yaml(netplan)),
            ACTIVE_WAN: self.new_file((profile.plan.initial + "\n").encode()),
        })
        return documents, original, staged, identities, declared

    def preview(self, profile):
        record = self.journal.read()
        if record.get("phase") in ACTIVE_PHASES:
            raise RoutedError("a network transaction is pending")
        _, original, staged, _, _ = self.prepare(profile, self.previous(record))
        result = []
        for path, new in sorted(staged.items()):
            old = original[path]
            if old and old.data == new.data:
                continue
            # An installed config can contain administrator credentials.
            if path == CONFIG:
                result.append(f"/{path} will be generated from the Temo deployment defaults.\n")
                continue
            result.extend(difflib.unified_diff(
                old.data.decode().splitlines(keepends=True) if old else [],
                new.data.decode().splitlines(keepends=True),
                fromfile=f"/{path}" if old else "/dev/null", tofile=f"/{path}"))
        return "".join(result) or "No changes.\n"

    def preflight(self, profile, previous, documents, staged, declared):
        self.linux.inspect(profile, previous, declared)
        if previous is None and self.linux.forwarding() != 0:
            raise RoutedError("first apply requires IPv4 forwarding to be off")
        tables = self.linux.tables()
        if previous is None and tables & OWNED_TABLES:
            raise RoutedError("an existing Temo or Netrex firewall table conflicts with first apply")
        with TemporaryDirectory(prefix="netplan-", dir=self.journal.path) as directory:
            scratch = Path(directory)
            netplan = documents | {path: image for path, image in staged.items()
                                   if path.startswith("etc/netplan/")}
            for path, image in (netplan | {DNSMASQ: staged[DNSMASQ]}).items():
                stage = scratch / path
                stage.parent.mkdir(parents=True, exist_ok=True)
                stage.write_bytes(image.data)
                stage.chmod(0o600)
            self.linux.validate(scratch, staged[GUARD].data)
        return tables

    def save(self, record, phase, reason=None):
        record["phase"] = phase
        if reason is not None:
            record["reason"] = reason
        self.journal.write(record)
        return self.summary(record)

    def summary(self, record):
        status = {"phase": record.get("phase", "idle")}
        for key in ("id", "reason", "deadline_unix"):
            if key in record:
                status[key] = record[key]
        if record.get("phase") == "pending":
            status["seconds_remaining"] = max(0, int(record["deadline"] - self.elapsed()))
        return status

    def status(self):
        return self.summary(self.journal.read())

    def expired(self, record):
        return record["boot_id"] != self.boot_id() or self.elapsed() >= record["deadline"]

    def apply(self, profile, seconds):
        if not 1 <= seconds <= 3600:
            raise RoutedError("confirmation window must be 1–3600 seconds")
        with self.journal.lock():
            prior = self.journal.read()
            if prior.get("phase") in ACTIVE_PHASES:
                raise RoutedError("a network transaction is pending; confirm or revert it first")
            previous = self.previous(prior)
            documents, original, staged, identities, declared = self.prepare(profile, previous)
            tables = self.preflight(profile, previous, documents, staged, declared)
            services = self.linux.services()
            if previous is None and any(services.values()):
                raise RoutedError("an existing Temo service conflicts with first apply")
            self.linux.arm()
            record = {
                "version": 1,
                "id": uuid.uuid4().hex,
                "boot_id": self.boot_id(),
                "deadline": self.elapsed() + seconds,
                "deadline_unix": int(self.wall_clock()) + seconds,
                "baseline": {path: image.serialized() if image else None
                             for path, image in original.items()},
                "candidate": {path: image.serialized() for path, image in staged.items()},
                "interfaces": identities,
                "forward": self.linux.forwarding(),
                "tables": sorted(tables & OWNED_TABLES),
                "services": services,
                "installed": previous is not None,
            }
            self.save(record, "applying")
            try:
                self.apply_live(record, profile, previous, staged)
                if self.expired(record):
                    raise RoutedError("confirmation window expired while applying")
                return self.save(record, "pending")
            except (Exception, KeyboardInterrupt) as exc:
                try:
                    self.rollback(record, "apply failed")
                except Exception as rollback:
                    raise RoutedError(f"apply failed ({exc}); rollback will retry: {rollback}") from rollback
                raise RoutedError(f"apply reverted: {exc}") from exc

    def apply_live(self, record, profile, previous, staged):
        self.linux.stop_services()
        self.linux.verify_accounting_stopped()
        record["touched"] = True
        self.save(record, "applying")
        self.linux.set_forwarding(0)
        self.linux.set_guard(staged[GUARD].data, set())
        if previous:
            self.remove_lan_links(previous, profile)
            self.linux.clear_profile(previous)
        self.replace(record, staged)
        self.linux.apply_netplan()
        if self.identities(profile) != record["interfaces"]:
            raise RoutedError("managed NIC identities changed during apply")
        # A failed uplink should roll back before the subscriber database and
        # metering process are started, especially on a first application.
        self.linux.verify_uplinks(profile)
        if self.expired(record):
            raise RoutedError("confirmation window expired while checking uplinks")
        self.linux.start_services(dict.fromkeys(SERVICES, True))
        self.linux.verify_management(profile.plan, timeout=record["deadline"] - self.elapsed())
        if self.expired(record):
            raise RoutedError("confirmation window expired while checking management")
        self.linux.set_forwarding(1)

    def remove_lan_links(self, old, new):
        keep = set(new.plan.lan_interfaces) if new else set()
        shared_old = len(old.plan.lans) > 1
        shared_new = new is not None and len(new.plan.lans) > 1
        old_interfaces = set(old.plan.lan_interfaces)
        for interface in sorted(old_interfaces if shared_old != shared_new else old_interfaces - keep):
            self.linux.clean_shaping(interface)
        if shared_old and not shared_new:
            self.linux.clean_link("temoifbd0", "ifb")
        keep_bridges = new.plan.bridges if new else set()
        for bridge in sorted(old.plan.bridges - keep_bridges):
            self.linux.clean_link(bridge, "bridge")

    def replace(self, record, images, restoring=False):
        changes = []
        for path, image in images.items():
            if not re.fullmatch(r"etc/netplan/[^/]+\.yaml", path) and path not in FILES:
                raise RoutedError("invalid path in network transaction")
            before = File.deserialize(record["baseline"][path])
            after = File.deserialize(record["candidate"][path])
            current = self.read(path)
            # A confirmed WAN switch or a dashboard setting may change an
            # owned file. Never replace a foreign Netplan file that changed.
            if current not in (before, after) and not (restoring and path in FILES):
                raise RoutedError(f"/{path} changed outside the network transaction")
            if current != image:
                changes.append((path, image))
        for path, image in changes:
            replace_file(self.root / path, image)

    def rollback(self, record, reason, early=False):
        self.save(record, "reverting", reason)
        if not record.get("touched"):
            if not early:
                self.linux.start_services(record["services"])
            return self.save(record, "reverted")
        previous = (Profile(json.loads(File.deserialize(record["baseline"][MANIFEST]).data))
                    if record["installed"] else None)
        candidate = Profile(json.loads(File.deserialize(record["candidate"][MANIFEST]).data))
        self.linux.set_forwarding(0)
        if not early:
            self.linux.stop_services()
        self.replace(record, {path: File.deserialize(image) for path, image in record["baseline"].items()},
                     restoring=True)
        if not early:
            self.remove_lan_links(candidate, previous)
            if previous is None:
                self.linux.clean_link(IFB, "ifb")
            self.linux.clear_profile(candidate)
        self.linux.apply_netplan(early)
        guard = self.read(GUARD)
        remove = OWNED_TABLES - {tuple(item) for item in record["tables"]}
        self.linux.set_guard(guard.data if guard is not None else None, remove)
        if not early and previous:
            selection = self.read(ACTIVE_WAN)
            self.linux.restore_wan(previous, selection.data.decode().strip() if selection else previous.plan.initial)
        if not early or previous is None:
            self.linux.set_forwarding(record["forward"])
        if not early:
            self.linux.start_services(record["services"])
        record["installed"] = previous is not None
        return self.save(record, "reverted")

    def confirm(self):
        with self.journal.lock():
            record = self.journal.read()
            if record.get("phase") != "pending":
                raise RoutedError("there is no network transaction to confirm")
            if self.expired(record):
                self.rollback(record, "confirmation expired")
                raise RoutedError("confirmation expired; network reverted")
            try:
                for path, image in record["candidate"].items():
                    if self.read(path) != File.deserialize(image):
                        raise RoutedError(f"/{path} changed during the confirmation window")
                installed = self.read(MANIFEST)
                profile = Profile(json.loads(installed.data))
                if self.identities(profile) != record["interfaces"]:
                    raise RoutedError("managed NIC identities changed during confirmation")
                self.linux.verify_services()
                self.linux.healthy(profile, timeout=record["deadline"] - self.elapsed())
                if self.expired(record):
                    raise RoutedError("confirmation expired")
            except Exception as exc:
                self.rollback(record, "confirmation health check failed")
                raise RoutedError(f"confirmation reverted: {exc}") from exc
            return self.save(record, "confirmed")

    def revert(self):
        with self.journal.lock():
            record = self.journal.read()
            if record.get("phase") not in ACTIVE_PHASES | {"confirmed"}:
                raise RoutedError("there is no network transaction to revert")
            return self.rollback(record, "manual revert")

    def watchdog(self):
        try:
            with self.journal.lock():
                record = self.journal.read()
                phase = record.get("phase")
                if phase in {"applying", "reverting"}:
                    return self.rollback(record, record.get("reason", "interrupted apply"))
                if phase == "pending" and self.expired(record):
                    return self.rollback(record, "confirmation expired")
                return self.summary(record)
        except Busy:
            return {"phase": "busy"}

    def boot(self):
        with self.journal.lock(wait=True):
            record = self.journal.read()
            if record.get("phase") in ACTIVE_PHASES:
                if record["boot_id"] != self.boot_id():
                    return self.rollback(record, "recovered before networking at boot", early=True)
                return self.summary(record)
            if self.previous(record):
                if GUARD_TABLE in self.linux.tables() and self.linux.forwarding() == 1:
                    return self.summary(record)
                # Fail closed during boot even if an administrator enabled
                # forwarding in sysctl.d. Authorization is rebuilt by Temo.
                self.linux.set_forwarding(0)
                self.linux.set_guard(self.read(GUARD).data, set())
            return self.summary(record)

    def boot_wan(self):
        with self.journal.lock():
            record = self.journal.read()
            if record.get("phase") in ACTIVE_PHASES:
                return
            previous = self.previous(record)
            if previous is not None:
                self.identities(previous)
                if GUARD_TABLE not in self.linux.tables():
                    raise RoutedError("forwarding remains off because the routed guard is missing")
                from temo.wan_policy import load
                state = self.root / ACTIVE_WAN
                policy = load(state.with_name("wan-policy.json"), previous.plan, state)
                if policy.mode == "manual":
                    self.linux.restore_wan(previous, policy.preferred)
                # Automatic modes start closed in the gateway and install
                # their main route only after source-bound probes succeed.
                forwarding = record["forward"] if record["phase"] == "reverted" else 1
                self.linux.set_forwarding(forwarding)


def execute(argv, *, data=None, timeout=15, check=True):
    """Bound both the command and any subprocesses it starts."""
    parent = os.getpid()

    def die_with_transaction():
        # The CLI is single-threaded. If it is killed by the operator or the
        # login session dies, don't let a live netplan process race rollback.
        if sys.platform == "linux":
            if ctypes.CDLL(None).prctl(1, signal.SIGKILL, 0, 0, 0) != 0:
                os._exit(125)
            if os.getppid() != parent:
                os._exit(125)

    with subprocess.Popen(argv, stdin=subprocess.PIPE if data is not None else subprocess.DEVNULL,
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                          start_new_session=True, preexec_fn=die_with_transaction) as process:
        try:
            out, err = process.communicate(data, timeout=timeout)
        except (subprocess.TimeoutExpired, KeyboardInterrupt):
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            process.communicate()
            raise RoutedError(f"{argv[0]} did not complete")
        if check and process.returncode != 0:
            raise RoutedError(f"{argv[0]} failed: {(err or out).decode(errors='replace').strip()}")
        return process.returncode, out.decode(errors="replace")


class Linux:
    def __init__(self, root=Path("/")):
        self.root = root

    def run(self, argv, **kwargs):
        return execute(argv, **kwargs)[1]

    def ip(self, *args):
        numeric = ["-N"] if len(args) > 1 and args[0] == "-4" and args[1] in {"route", "rule"} else []
        return json.loads(self.run(["ip", "-j", *numeric, *args]))

    def identity(self, device):
        sysfs = self.root / "sys/class/net" / device
        try:
            driver = sysfs / "device/driver"
            if ((sysfs / "type").read_text().strip() != "1"
                    or (sysfs / "wireless").exists() or (sysfs / "phy80211").exists()
                    or (driver.is_symlink() and driver.resolve().name == "mac80211_hwsim")):
                raise RoutedError(f"{device} is not a supported wired NIC")
            kind = self.link_kind(device)
            if kind not in {"ether", "veth"}:
                raise RoutedError(f"{device} is not a supported wired NIC ({kind})")
            return {"mac": (sysfs / "address").read_text().strip().lower(),
                    "ifindex": int((sysfs / "ifindex").read_text()),
                    "driver": driver.resolve().name if driver.is_symlink() else kind,
                    "permanent_mac": kind == "ether" and (sysfs / "addr_assign_type").read_text().strip() == "0"}
        except FileNotFoundError as exc:
            raise RoutedError(f"missing wired NIC: {device}") from exc

    def link_kind(self, device):
        for row in self.ip("-d", "link", "show"):
            if row["ifname"] == device:
                return row.get("linkinfo", {}).get("info_kind") or row.get("link_type")
        return None

    def inspect(self, profile, previous, declared):
        for executable in ("ip", "tc", "curl", "netplan", "dnsmasq", "nft", "systemctl", "ss"):
            if shutil.which(executable) is None:
                raise RoutedError(f"missing prerequisite: {executable}")
        for unit in ("NetworkManager.service", "dnsmasq.service", "kea-dhcp4-server.service",
                     "isc-dhcp-server.service", "netrex.service", "quota-gateway.service"):
            if self.active(unit):
                raise RoutedError(f"conflicting service: {unit}")
        if not self.active("systemd-networkd.service"):
            raise RoutedError("Temo requires active systemd-networkd")
        if self.active("nftables.service"):
            raise RoutedError("active nftables.service may replace the routed guard on boot or reload")
        if not (self.root / "etc/temo/dnsmasq.d").is_dir():
            raise RoutedError("the installed /etc/temo/dnsmasq.d directory is missing")

        former = previous.ports if previous else set()
        formerly_managed = former | previous.plan.bridges if previous else set()
        defaults = self.ip("-4", "route", "show", "table", "main", "default")
        if len(defaults) > 1 or any(
                row.get("dev") not in profile.ports | formerly_managed or row.get("nexthops")
                for row in defaults):
            raise RoutedError("an unrelated or ambiguous IPv4 default route exists")
        managed = profile.ports | formerly_managed | profile.plan.bridges
        for row in self.ip("-4", "address", "show"):
            device = row["ifname"]
            for address in row.get("addr_info", []):
                value = ipaddress.IPv4Interface(f"{address['local']}/{address['prefixlen']}")
                if address["scope"] != "global":
                    continue
                if device in profile.ports - declared - former:
                    raise RoutedError(f"{device} has an IPv4 address outside Netplan")
                if device not in managed and any(value.network.overlaps(net) for net in (
                        *profile.plan.lan_networks, *(wan.net for wan in profile.plan.wans))):
                    raise RoutedError(f"address on {device} overlaps a managed subnet")
        links = {row["ifname"]: row for row in self.ip("-d", "link", "show")}
        known_masters = {port: lan.bridge for lan in previous.plan.lans for port in lan.ports} if previous else {}
        for device in profile.ports:
            master = links[device].get("master")
            if master is not None and master != known_masters.get(device):
                raise RoutedError(f"{device} is attached to another bridge or bond")
        old_lans = set(previous.plan.lan_interfaces) if previous else set()
        for interface in profile.plan.lan_interfaces:
            self.check_qdiscs(interface, previously_owned=interface in old_lans)
        if not previous and self.link_kind(IFB) is not None:
            raise RoutedError(f"interface name {IFB} already exists")
        if len(profile.plan.lans) > 1 and (previous is None or len(previous.plan.lans) == 1):
            if self.link_kind("temoifbd0") is not None:
                raise RoutedError("interface name temoifbd0 already exists")
        self.check_policy_routes(previous)
        self.check_sockets(profile, previous)

    def check_policy_routes(self, previous):
        from temo.wan_policy import LOOKUP_PRIORITY, MASK, WanController, mark

        prior = {wan.table: wan for wan in previous.plan.wans} if previous else {}
        for row in self.ip("-4", "rule", "show"):
            table = str(row.get("table", ""))
            priority = row.get("priority", -1)
            if table not in {str(t) for t in range(3000, 3016)} and not 12000 <= priority <= 12015:
                continue
            wan = prior.get(int(table)) if table.isdecimal() else None
            if wan and priority == LOOKUP_PRIORITY + wan.table - 3000:
                key = f'{mark(wan.table - 3000):#x}/{MASK:#x}'
                if WanController._matches_rule(row, ['fwmark', key, 'table', table]):
                    continue
            if not wan or row.get("src", "").removesuffix("/32") != wan.ip or priority != 12000 + wan.table - 3000:
                raise RoutedError(f"conflicting policy-routing rule at priority {priority}")
        for row in self.ip("-4", "route", "show", "table", "all"):
            table = str(row.get("table", ""))
            if table not in {str(t) for t in range(3000, 3016)}:
                continue
            wan = prior.get(int(table))
            if not wan or row.get("dev") != wan.interface or row.get("dst") not in ("default", str(wan.net)):
                raise RoutedError(f"conflicting IPv4 route table {table}")

    def check_sockets(self, profile, previous):
        old_host = str(previous.plan.lan_address.ip) if previous else None
        active = self.services()
        ports = {"53", "67", "8080"}
        listen = self.run(["ss", "-H", "-4", "-lntu"])
        for line in listen.splitlines():
            _, _, _, _, local, *_ = line.split()
            host, _, port = local.rpartition(":")
            if port not in ports:
                continue
            if port == "8080" and host == old_host and active[GATEWAY]:
                continue
            if port in {"53", "67"} and active[DNS_SERVICE]:
                continue
            if port == "67" or host in {"0.0.0.0", "*", *(str(lan.address.ip) for lan in profile.plan.lans)}:
                raise RoutedError(f"existing socket conflicts with Temo: {local}")

    def qdiscs(self, device):
        if self.link_kind(device) is None:
            return []
        return json.loads(self.run(["tc", "-j", "qdisc", "show", "dev", device]))

    def check_qdiscs(self, device, previously_owned):
        from quota.shaping import owns_lan_clsact

        def probe(command):
            return 0, self.run(command)

        allowed_defaults = {"noqueue", "pfifo_fast", "mq", "fq_codel", "fq", "pfifo"}
        for row in self.qdiscs(device):
            kind, handle = row.get("kind"), row.get("handle")
            if previously_owned and (kind, handle) in {("htb", "1:"), ("ingress", "ffff:")}:
                continue
            if previously_owned and kind == "clsact" and owns_lan_clsact(probe, device):
                continue
            if previously_owned and str(row.get("parent", "")).startswith("1:"):
                continue
            if handle != "0:" or kind not in allowed_defaults:
                raise RoutedError(f"{device} has a conflicting traffic-control configuration")

    def clean_shaping(self, device):
        from quota.shaping import owns_lan_clsact

        def probe(command):
            return 0, self.run(command)

        for row in self.qdiscs(device):
            if row.get("handle") == "1:" and row.get("kind") == "htb" and row.get("root"):
                self.run(["tc", "qdisc", "del", "dev", device, "root", "handle", "1:"])
            if row.get("handle") == "ffff:" and row.get("kind") == "ingress":
                self.run(["tc", "qdisc", "del", "dev", device, "ingress"])
            if row.get("kind") == "clsact" and owns_lan_clsact(probe, device):
                self.run(["tc", "qdisc", "del", "dev", device, "clsact"])

    def clear_profile(self, profile):
        # networkd can leave settings on a NIC that becomes unmanaged.
        # Remove only the exact rules, routes and addresses Temo configured.
        plan = profile.plan
        addresses = [(lan.interface, str(lan.address)) for lan in plan.lans]
        addresses.extend((wan.interface, wan.address) for wan in plan.wans)
        rules = self.ip("-4", "rule", "show")
        routes = self.ip("-4", "route", "show", "table", "all")
        for wan in plan.wans:
            table, priority = str(wan.table), str(12000 + wan.table - 3000)
            for rule in rules:
                source=rule.get("src", "").removesuffix("/32")
                if (str(rule.get("table")) == table and str(rule.get("priority")) == priority
                        and source and source!='all' and (wan.dhcp or source==wan.ip)):
                    # DHCP state is process-local; clear owned source rules by
                    # exact reserved table/priority even after a fresh process.
                    try: source=str(ipaddress.IPv4Address(source))
                    except ValueError: continue
                    self.run(["ip", "-4", "rule", "del", "priority", priority,
                              "from", f"{source}/32", "table", table])
            for route in routes:
                if route.get("dev") != wan.interface or str(route.get("protocol")) not in {"static", "4"}:
                    continue
                route_table = str(route.get("table", "254"))
                dst = route.get("dst")
                if (route_table == table and dst == "default" and route.get("gateway") == wan.gateway
                        or route_table in {"254", "main"} and dst == "default"
                        and route.get("metric") == 10 and route.get("gateway") == wan.gateway):
                    command = ["ip", "-4", "route", "del", "default", "via", wan.gateway,
                               "dev", wan.interface, "table", route_table, "proto", "static"]
                    if "metric" in route:
                        command.extend(["metric", str(route["metric"])])
                    self.run(command)
                if route_table == table and dst == str(wan.net) and "gateway" not in route:
                    self.run(["ip", "-4", "route", "del", dst,
                              "dev", wan.interface, "table", table, "proto", "static"])
        for device, expected in addresses:
            if self.link_kind(device) is None:
                continue
            rows = self.ip("-4", "address", "show", "dev", device)
            for addr in rows[0].get("addr_info", []):
                if f"{addr['local']}/{addr['prefixlen']}" == expected and not addr.get("dynamic"):
                    self.run(["ip", "-4", "address", "del", expected, "dev", device])

    def clean_link(self, device, expected_kind):
        kind = self.link_kind(device)
        if kind is None:
            return
        if kind != expected_kind:
            raise RoutedError(f"unexpected link type for {device}; manual review required")
        self.run(["ip", "link", "delete", "dev", device])

    def tables(self):
        rows = json.loads(self.run(["nft", "-j", "list", "tables"]))["nftables"]
        return {(row["table"]["family"], row["table"]["name"]) for row in rows if "table" in row}

    def guard_batch(self, guard, cleanup):
        exists = self.tables()
        remove = (cleanup | {GUARD_TABLE}) & exists
        prefix = "".join(f"delete table {family} {name}\n" for family, name in sorted(remove))
        return prefix.encode() + (guard or b"")

    def set_guard(self, guard, cleanup):
        batch = self.guard_batch(guard, cleanup)
        if batch:
            self.run(["nft", "-f", "-"], data=batch)

    def validate(self, root, guard):
        self.run([NETPLAN_GENERATOR, "--root-dir", str(root)], timeout=20)
        self.run(["dnsmasq", "--test", "--conf-file=" + str(root / DNSMASQ)])
        self.run(["nft", "-c", "-f", "-"], data=self.guard_batch(guard, set()))
        rows = json.loads(self.run(["nft", "-j", "list", "ruleset"]))["nftables"]
        if any("flowtable" in row for row in rows):
            raise RoutedError("nftables flowtables can bypass routed accounting")

    def active(self, unit):
        rc, output = execute(["systemctl", "is-active", unit], check=False)
        if rc not in {0, 3, 4}:
            raise RoutedError(f"cannot determine service state: {unit}")
        return output.strip() in {"active", "activating", "reloading", "deactivating"}

    def services(self):
        return {unit: self.active(unit) for unit in SERVICES}

    def verify_services(self):
        if not all(self.services().values()):
            raise RoutedError("Temo services are not active")

    def arm(self):
        self.run(["systemctl", "enable", RECOVER])
        self.run(["systemctl", "enable", "--now", TIMER])
        if not self.active(TIMER):
            raise RoutedError("independent network watchdog did not start")

    def start_services(self, services):
        units = [unit for unit in SERVICES if services[unit]]
        if units:
            self.run(["systemctl", "start", *units], timeout=45)

    def stop_services(self):
        # Separate stops ensure the gateway drains its accounting before the
        # DNS and guard dependencies are stopped or the guard is rebuilt.
        # Stopping an inactive unit also cancels a start queued by a process
        # that died before systemd could activate the unit.
        for unit in SERVICES:
            self.run(["systemctl", "stop", unit], timeout=45)

    def verify_accounting_stopped(self):
        path = self.root / "var/lib/temo/quota.db"
        if path.exists():
            db = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=3)
            try:
                if db.execute("SELECT 1 FROM settings WHERE key='temo_metering_active'").fetchone() is not None:
                    raise RoutedError("gateway accounting requires recovery before network apply")
            finally:
                db.close()

    def apply_netplan(self, early=False):
        if early:
            self.run([NETPLAN_GENERATOR], timeout=20)
        else:
            self.run(["netplan", "apply"], timeout=30)

    def forwarding(self):
        return int((self.root / "proc/sys/net/ipv4/ip_forward").read_text().strip())

    def set_forwarding(self, value):
        if value not in (0, 1):
            raise RoutedError("invalid saved IPv4 forwarding value")
        if self.forwarding() != value:
            (self.root / "proc/sys/net/ipv4/ip_forward").write_text(f"{value}\n")

    def restore_wan(self, profile, name):
        plan = profile.plan
        switch = LinuxSwitch(plan, self.root / ACTIVE_WAN, run=self.run)
        selected = plan.wan(name)
        for attempt in range(20):
            try:
                if switch.current() != selected:
                    switch.activate(selected)
                if switch.current() != selected:
                    raise RoutedError("saved WAN route did not take effect")
                return
            except RoutedError:
                if attempt == 19:
                    raise
                time.sleep(0.5)

    def probe(self, url, source=None, *, timeout=6):
        options = ["--interface", source] if source else []
        output = self.run(["curl", "--disable", "-4", "--silent", "--show-error", "--fail", "--noproxy", "*",
                           "--user-agent", "TemoHealthCheck/1.0",
                           "--connect-timeout", "3", "--max-time", str(timeout),
                           "--output", "/dev/null", "--write-out", "%{http_code} %{local_ip}",
                           *options, "--", url], timeout=timeout + 2)
        status, local = output.strip().split()
        if not status.startswith("2") or (source and local != source):
            raise RoutedError("HTTP health probe returned the wrong status or local address")

    def verify_wan_routes(self, profile):
        plan = profile.plan
        selected = LinuxSwitch(plan, self.root / ACTIVE_WAN, run=self.run).current()
        if selected.name != plan.initial:
            raise RoutedError("the manifest's initial WAN is not the active default")
        main = self.ip("-4", "route", "get", str(profile.probe_ip))
        if len(main) != 1 or main[0].get("dev") != selected.interface or main[0].get("gateway") != selected.gateway:
            raise RoutedError("the active WAN does not route the probe destination")
        rules = self.ip("-4", "rule", "show")
        for wan in plan.wans:
            table = self.ip("-4", "route", "show", "table", str(wan.table), "default")
            route = self.ip("-4", "route", "get", str(profile.probe_ip), "from", wan.ip)
            if (len(table) != 1 or len(route) != 1
                    or not any(str(rule.get("table")) == str(wan.table)
                               and rule.get("src", "").removesuffix("/32") == wan.ip for rule in rules)
                    or any(row.get("dev") != wan.interface or row.get("gateway") != wan.gateway
                           for row in (table[0], route[0]))):
                raise RoutedError(f"source policy routing did not select WAN {wan.name}")

    def verify_management(self, plan, *, timeout=75):
        host = plan.lan_address.ip
        for lan in plan.lans:
            rows = self.ip("-4", "address", "show", "dev", lan.interface)
            if not rows or not any(r.get("local") == str(lan.address.ip) and r.get("prefixlen") == lan.net.prefixlen
                                   for r in rows[0].get("addr_info", [])):
                raise RoutedError(f"the configured LAN address is missing on {lan.interface}")
        config = yaml.safe_load((self.root / CONFIG).read_bytes())
        port = int(config["web"]["port"])
        deadline = time.monotonic() + min(75, max(0, timeout))
        while True:
            try:
                self.verify_services()
                tables = self.tables()
                if (("inet", "temo_accounting") not in tables
                        or ("inet", "temo_accounting_hold") in tables or GUARD_TABLE not in tables):
                    raise RoutedError("Temo accounting is not ready")
                self.run(["nft", "list", "chain", "inet", "temo_accounting", "output"])
                self.probe(f"http://{host}:{port}/", timeout=2)
                return
            except (OSError, RoutedError) as exc:
                if time.monotonic() >= deadline:
                    raise RoutedError(f"management health check failed: {exc}") from exc
                time.sleep(0.5)

    def healthy(self, profile, *, timeout=75):
        self.verify_management(profile.plan, timeout=timeout)
        self.verify_uplinks(profile)

    def verify_uplinks(self, profile):
        # Netplan can return while networkd is still publishing its routes and
        # rules. Keep forwarding closed until the full source-routing check passes.
        dhcp_wans=any(wan.dhcp for wan in profile.plan.wans)
        deadline = time.monotonic() + (30 if dhcp_wans else 5)
        while True:
            try:
                if dhcp_wans:
                    # The gateway process has not started during apply. Learn
                    # leases and install source rules in this process first.
                    from temo import wan_dhcp
                    statuses=wan_dhcp.sync(profile.plan, lambda argv: execute(argv, check=False))
                    if any(row['status']!='ok' for row in statuses):
                        raise RoutedError('DHCP uplink lease not ready or outside declared subnet')
                self.verify_wan_routes(profile)
                break
            except RoutedError:
                if time.monotonic() >= deadline:
                    raise
                time.sleep(0.2)
        for wan in profile.plan.wans:
            try:
                self.probe(profile.probe_url, wan.ip)
            except RoutedError as exc:
                raise RoutedError(f"WAN {wan.name} health probe failed: {exc}") from exc


def console():
    if not os.isatty(sys.stdin.fileno()):
        return False
    terminal = os.environ.get("SUDO_TTY") or os.ttyname(sys.stdin.fileno())
    return re.fullmatch(r"/dev/(?:console|tty(?:[0-9]+|S[0-9]+|AMA[0-9]+|USB[0-9]+|ACM[0-9]+)|hvc[0-9]+)", terminal) is not None


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_subparsers(dest="action", required=True)
    modes.add_parser("preview").add_argument("manifest", type=Path)
    apply = modes.add_parser("apply")
    apply.add_argument("manifest", type=Path)
    apply.add_argument("--confirm-within", type=int, default=120, metavar="SECONDS")
    for action in ("confirm", "revert", "status", "watchdog", "boot", "boot-wan"):
        modes.add_parser(action)
    args = parser.parse_args()
    if os.geteuid() != 0:
        parser.error("run this command as root")
    if args.action == "confirm" and not console():
        parser.error("confirm from a local physical or hypervisor console")
    tx = Transaction()
    try:
        if args.action in {"preview", "apply"}:
            profile = Profile(json.loads(args.manifest.read_text()))
            if args.action == "preview":
                print(tx.preview(profile), end="")
                return
            result = tx.apply(profile, args.confirm_within)
        else:
            actions = {"confirm": tx.confirm, "revert": tx.revert, "status": tx.status,
                       "watchdog": tx.watchdog, "boot": tx.boot, "boot-wan": tx.boot_wan}
            result = actions[args.action]()
        if result is not None:
            print(json.dumps(result, indent=2))
    except (RoutedError, OSError, ValueError, yaml.YAMLError) as exc:
        parser.exit(1, f"Network transaction failed: {exc}\n")


if __name__ == "__main__":
    main()
