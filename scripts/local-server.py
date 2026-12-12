#!/usr/bin/env python3
"""Jellyfin on an existing Linux host. Inventory/check/render never change the host.

prepare creates only dedicated directories and disk identity markers. apply uses an
explicit existing Kubernetes context; it never provisions Kubernetes or edits Docker.
"""
import argparse
import ipaddress
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys

OWNER = "delaney-local-media"
MARKER = ".media-stack-volume"
# App: container port, optional NodePort, CPU limit, memory limit.
APPS = {
    "jellyfin": (8096, 30096, "1000m", "1536Mi"),
    "sonarr": (8989, 30989, "500m", "512Mi"),
    "radarr": (7878, 30787, "500m", "512Mi"),
    "prowlarr": (9696, 30696, "300m", "384Mi"),
    "bazarr": (6767, 30676, "300m", "384Mi"),
    "ersatztv": (8409, 30409, "1000m", "1024Mi"),
    "tdarr": (8265, 30265, "1000m", "1536Mi"),
}


class Refusal(Exception):
    """An unmet prerequisite. Do not change anything."""


def run(argv):
    try:
        result = subprocess.run(argv, capture_output=True, text=True, check=False, timeout=30)
    except FileNotFoundError as exc:
        raise Refusal(f"Required command is missing: {argv[0]}. Nothing installed.") from exc
    except subprocess.TimeoutExpired as exc:
        raise Refusal(f"Read/check command timed out: {argv[0]}. No changes made.") from exc
    if result.returncode:
        raise Refusal(f"Read/check command failed: {' '.join(argv)}\n{result.stderr.strip()}")
    return result.stdout.strip()


def below(child, parent):
    return Path(parent) in Path(child).parents


def validate(c):
    # Accept configurations written before state storage was decoupled from SSDs.
    if isinstance(c, dict):
        c = dict(c)
        for old, new in (("ssd_mount", "state_mount"), ("ssd_uuid", "state_uuid"),
                         ("ssd_min_free_gib", "state_min_free_gib")):
            if old in c:
                if new in c and c[new] != c[old]:
                    raise Refusal(f"Conflicting {old}/{new} settings.")
                c[new] = c.pop(old)
    required = ["namespace", "node_name", "media_mount", "media_uuid", "data_root",
                "library_subdir", "state_mount", "state_uuid", "appdata_root", "cache_root",
                "lan_ip", "lan_cidr", "uid", "gid", "timezone", "apps", "images"]
    if not isinstance(c, dict) or any(k not in c for k in required):
        raise Refusal("Configuration is incomplete; start from local-server.example.json.")
    if "CHANGE-ME" in json.dumps(c):
        raise Refusal("Replace all CHANGE-ME placeholders with the existing server's values.")
    if not re.fullmatch(r"[a-z0-9](?:[-a-z0-9]{0,61}[a-z0-9])?", c["namespace"]):
        raise Refusal("Invalid namespace.")
    if c["namespace"] in {"default", "media", "argocd"} or c["namespace"].startswith("kube-"):
        raise Refusal("Use a dedicated namespace, e.g. media-local; existing namespaces are protected.")
    if not re.fullmatch(r"[a-z0-9][a-z0-9.-]{0,252}", c["node_name"]):
        raise Refusal("Invalid Kubernetes node name.")
    for key in ("media_mount", "state_mount", "data_root", "appdata_root", "cache_root"):
        p = Path(c[key])
        if not p.is_absolute() or str(p) != c[key] or ".." in p.parts or p == Path("/"):
            raise Refusal(f"{key} must be a canonical absolute path, never the system root.")
        if p.resolve() != p:
            raise Refusal(f"{key}: use the real path rather than a symlink.")
        protected = Path("/opt/project-nomad")
        if p == protected or protected in p.parents or p in protected.parents:
            raise Refusal("NOMAD's application and bind-mount paths are protected; use its data disk's primary mount.")
    if c["data_root"] != c["media_mount"] and not below(c["data_root"], c["media_mount"]):
        raise Refusal("data_root must be on the configured media_mount.")
    if not all(below(c[k], c["state_mount"]) for k in ("appdata_root", "cache_root")):
        raise Refusal("App data and caches must be below the configured state mount.")
    roots = [c[key] for key in ("data_root", "appdata_root", "cache_root")]
    for index, left in enumerate(roots):
        for right in roots[index + 1:]:
            if left == right or below(left, right) or below(right, left):
                raise Refusal("Media, application data, and cache roots must be separate non-overlapping trees.")
    for key in ("media_uuid", "state_uuid"):
        if not re.fullmatch(r"[A-Za-z0-9-]+", c[key]):
            raise Refusal(f"{key} must be the nonempty filesystem UUID reported by findmnt.")
    sub = Path(c["library_subdir"])
    if sub.is_absolute() or ".." in sub.parts or str(sub) in {".", "downloads"}:
        raise Refusal("library_subdir must be a relative library folder below data_root.")
    try:
        ip = ipaddress.ip_address(c["lan_ip"])
        net = ipaddress.ip_network(c["lan_cidr"], strict=False)
        if ip.version != 4 or net.version != 4 or not net.is_private or ip not in net:
            raise ValueError
    except ValueError as exc:
        raise Refusal("Configure the server's IPv4 address and its private LAN CIDR.") from exc
    for key in ("uid", "gid"):
        if type(c[key]) is not int or c[key] < 1:
            raise Refusal("Use the existing non-root media user's numeric UID/GID.")
    for key, default in (("state_min_free_gib", 20), ("media_min_free_gib", 100)):
        reserve = c.get(key, default)
        if type(reserve) is not int or reserve < 1:
            raise Refusal(f"{key} must be a positive integer.")
    if not isinstance(c["apps"], list) or not c["apps"] or len(set(c["apps"])) != len(c["apps"]):
        raise Refusal("Select a nonempty list of unique apps.")
    for app in c["apps"]:
        if app not in APPS:
            raise Refusal(f"Unsupported app: {app}")
        image = c["images"].get(app, "")
        version = image.rsplit(":", 1)[-1]
        pinned = re.fullmatch(r"[^\s]+@sha256:[a-f0-9]{64}", image)
        tagged = re.fullmatch(r"[^\s]+:[A-Za-z0-9_][A-Za-z0-9_.-]*", image)
        if not pinned and (not tagged or version in {"latest", "stable", "nightly", "develop", "main"}):
            raise Refusal(f"Set a verified versioned image or digest for {app}; no floating tags.")
    return c


def load(path):
    with open(path, encoding="utf-8") as stream:
        return validate(json.load(stream))


def marker_roots(c):
    return [(Path(c["data_root"]), c["media_uuid"]),
            (Path(c["appdata_root"]), c["state_uuid"]),
            (Path(c["cache_root"]), c["state_uuid"])]


def directories(c):
    paths = [Path(c["data_root"]) / c["library_subdir"], Path(c["data_root"]) / "downloads"]
    for app in c["apps"]:
        paths.extend([Path(c["appdata_root"]) / app, Path(c["cache_root"]) / app])
        if app == "tdarr":
            paths.extend(Path(c["appdata_root"]) / app / part for part in ("server", "configs", "logs"))
    return [root for root, _ in marker_roots(c)] + paths


def check_disks(c, prepared=False):
    # A missing mount must NEVER fall through to an ordinary system-disk directory.
    system_device = os.stat("/").st_dev
    devices = {}
    for prefix in ("media", "state"):
        mount = Path(c[f"{prefix}_mount"])
        if not mount.is_mount() or mount.stat().st_dev == system_device:
            raise Refusal(f"{mount} must be a mounted data filesystem, separate from Debian's root.")
        uuid = run(["findmnt", "-rn", "--mountpoint", str(mount), "-o", "UUID"])
        if uuid != c[f"{prefix}_uuid"]:
            raise Refusal(f"Wrong filesystem at {mount}; UUID does not match configuration.")
        devices[prefix] = mount.stat().st_dev
        reserve = c.get(f"{prefix}_min_free_gib", 100 if prefix == "media" else 20)
        if shutil.disk_usage(mount).free < reserve * 1024**3:
            raise Refusal(f"Free space at {mount} is below the {prefix} starting reserve ({reserve} GiB).")
    for path in directories(c):
        # Check existing ancestors too: never create app directories through symlinks.
        if path.resolve() != path or (path.exists() and not path.is_dir()):
            raise Refusal(f"Unsafe directory: {path}")
        ancestor = path
        while not ancestor.exists():
            ancestor = ancestor.parent
        prefix = "media" if path == Path(c["data_root"]) or below(path, c["data_root"]) else "state"
        if ancestor.stat().st_dev != devices[prefix]:
            raise Refusal(f"Unexpected nested filesystem under {path}; refusing to write to the wrong disk.")
        if prepared and not path.is_dir():
            raise Refusal(f"Missing directory: {path}. Review and run prepare first.")
    for root, identity in marker_roots(c):
        marker = root / MARKER
        if marker.is_symlink():
            raise Refusal(f"Refusing symlink marker: {marker}")
        if marker.exists() and marker.read_text().strip() != identity:
            raise Refusal(f"Disk marker mismatch at {root}.")
        if prepared and not marker.is_file():
            raise Refusal(f"Missing disk marker: {marker}. Review and run prepare first.")
        if root != Path(c["data_root"]) and root.is_dir() and not marker.exists() and any(root.iterdir()):
            raise Refusal(f"Refusing to adopt a nonempty unmanaged application/cache directory: {root}")


def prepare(c):
    check_disks(c)
    # Existing directories and existing media permissions are never chowned or chmodded.
    def mkdir(path):
        if path.is_dir():
            return
        if not path.parent.is_dir():
            mkdir(path.parent)
        path.mkdir(mode=0o750)
        if os.geteuid() == 0:
            os.chown(path, c["uid"], c["gid"])

    for path in directories(c):
        mkdir(path)
    for root, identity in marker_roots(c):
        marker = root / MARKER
        if not marker.exists():
            with marker.open("x", encoding="utf-8") as stream:
                stream.write(identity + "\n")
            marker.chmod(0o640)
            if os.geteuid() == 0:
                os.chown(marker, c["uid"], c["gid"])
    print("Prepared dedicated directories and disk markers. No media moved or existing permissions changed.")


def object_(kind, name, c, **fields):
    api = "apps/v1" if kind == "Deployment" else "networking.k8s.io/v1" if kind == "NetworkPolicy" else "v1"
    metadata = {"name": name, "labels": {"app.kubernetes.io/part-of": OWNER}}
    if kind != "Namespace":
        metadata["namespace"] = c["namespace"]
    return {"apiVersion": api, "kind": kind, "metadata": metadata, **fields}


def deployment(app, c):
    port, _, cpu, memory = APPS[app]
    app_root = str(Path(c["appdata_root"]) / app)
    volumes = [
        {"name": "data", "hostPath": {"path": c["data_root"], "type": "Directory"}},
        {"name": "config", "hostPath": {"path": app_root, "type": "Directory"}},
        {"name": "cache", "hostPath": {"path": str(Path(c["cache_root"]) / app), "type": "Directory"}},
        {"name": "config-guard", "hostPath": {"path": c["appdata_root"], "type": "Directory"}},
        {"name": "cache-guard", "hostPath": {"path": c["cache_root"], "type": "Directory"}},
    ]
    mounts = [{"name": "data", "mountPath": "/data", "readOnly": app in {"jellyfin", "ersatztv"}},
              {"name": "config", "mountPath": "/config"},
              {"name": "cache", "mountPath": "/cache"}]
    if app == "ersatztv":
        mounts[1]["mountPath"] = "/root/.local/share/ersatztv"
    if app == "tdarr":
        mounts = [mounts[0], {"name": "cache", "mountPath": "/temp"}]
        for part in ("server", "configs", "logs"):
            volumes.append({"name": f"tdarr-{part}", "hostPath": {"path": f"{app_root}/{part}", "type": "Directory"}})
            mounts.append({"name": f"tdarr-{part}", "mountPath": f"/app/{part}"})
    env = [{"name": "TZ", "value": c["timezone"]}, {"name": "PUID", "value": str(c["uid"])},
           {"name": "PGID", "value": str(c["gid"])}]
    if app == "tdarr":
        # Server only at first: attach/enable one node after testing copies.
        env.extend({"name": k, "value": v} for k, v in {"serverIP": "0.0.0.0", "serverPort": "8266",
                   "webUIPort": "8265", "internalNode": "false", "inContainer": "true"}.items())
    container = {"name": app, "image": c["images"][app], "imagePullPolicy": "IfNotPresent",
                 "env": env, "ports": [{"name": "http", "containerPort": port}], "volumeMounts": mounts,
                 "resources": {"requests": {"cpu": "100m", "memory": "256Mi"},
                               "limits": {"cpu": cpu, "memory": memory}},
                 "startupProbe": {"tcpSocket": {"port": "http"}, "periodSeconds": 10, "failureThreshold": 60},
                 "readinessProbe": {"tcpSocket": {"port": "http"}, "periodSeconds": 10}}
    if app == "jellyfin":
        container["securityContext"] = {"runAsUser": c["uid"], "runAsGroup": c["gid"],
                                         "allowPrivilegeEscalation": False, "capabilities": {"drop": ["ALL"]}}
    guard = {"name": "verify-disks", "image": "busybox:1.36.1", "command": ["sh", "-ec",
             f'test "$(cat /guard/data/{MARKER})" = "$MEDIA_UUID"; '
             f'test "$(cat /guard/config/{MARKER})" = "$STATE_UUID"; '
             f'test "$(cat /guard/cache/{MARKER})" = "$STATE_UUID"'],
             "env": [{"name": "MEDIA_UUID", "value": c["media_uuid"]}, {"name": "STATE_UUID", "value": c["state_uuid"]}],
             "securityContext": {"runAsUser": c["uid"], "runAsGroup": c["gid"], "allowPrivilegeEscalation": False},
             "volumeMounts": [{"name": name, "mountPath": path, "readOnly": True} for name, path in
                              [("data", "/guard/data"), ("config-guard", "/guard/config"), ("cache-guard", "/guard/cache")]]}
    pod = {"nodeSelector": {"kubernetes.io/hostname": c["node_name"]}, "automountServiceAccountToken": False,
           "initContainers": [guard], "containers": [container], "volumes": volumes}
    return object_("Deployment", app, c, spec={"replicas": 1, "strategy": {"type": "Recreate"},
                   "selector": {"matchLabels": {"app": app}},
                   "template": {"metadata": {"labels": {"app": app, "app.kubernetes.io/part-of": OWNER}}, "spec": pod}})


def render(c):
    items = [object_("Namespace", c["namespace"], c)]
    for app in c["apps"]:
        port, node_port, _, _ = APPS[app]
        items.append(deployment(app, c))
        ports = [{"name": "http", "port": port, "targetPort": "http", "nodePort": node_port}]
        if app == "tdarr":
            # The node connection is cluster-internal; no public 8266 NodePort.
            items.append(object_("Service", "tdarr-node", c,
                         spec={"selector": {"app": app}, "ports": [{"port": 8266, "targetPort": 8266}]}))
        items.append(object_("Service", app, c, spec={"selector": {"app": app}, "type": "NodePort",
                      "externalTrafficPolicy": "Local", "ports": ports}))
    items.append(object_("NetworkPolicy", "lan-and-media-ingress", c,
                 spec={"podSelector": {}, "policyTypes": ["Ingress"], "ingress": [{"from": [
                     {"ipBlock": {"cidr": c["lan_cidr"]}}, {"podSelector": {}}]}]}))
    return {"apiVersion": "v1", "kind": "List", "items": items}


def check_cluster(c, context):
    if not context:
        raise Refusal("An explicit --context is required; the current kubectl context is never assumed.")
    interfaces = json.loads(run(["ip", "-j", "address", "show"]))
    if not any(a.get("local") == c["lan_ip"] for i in interfaces for a in i.get("addr_info", [])):
        raise Refusal("Configured LAN IP is not assigned to this host; refusing a remote-server apply.")
    kubectl = ["kubectl", "--context", context]
    node = json.loads(run(kubectl + ["get", "node", c["node_name"], "-o", "json"]))
    addresses = node.get("status", {}).get("addresses", [])
    if not any(a["type"] == "InternalIP" and a["address"] == c["lan_ip"] for a in addresses):
        raise Refusal("Kubernetes node IP does not match this server's configured LAN IP.")
    if node.get("metadata", {}).get("labels", {}).get("kubernetes.io/hostname") != c["node_name"]:
        raise Refusal("Node hostname label does not match node_name.")
    if not any(x["type"] == "Ready" and x["status"] == "True" for x in node.get("status", {}).get("conditions", [])):
        raise Refusal("The target node is not Ready.")
    existing = run(kubectl + ["get", "namespace", c["namespace"], "--ignore-not-found", "-o", "json"])
    if existing and json.loads(existing).get("metadata", {}).get("labels", {}).get("app.kubernetes.io/part-of") != OWNER:
        raise Refusal("Refusing to adopt an existing namespace owned by another application.")
    # NodePort reservations are not reliably visible in ss, so check cluster Services too.
    services = json.loads(run(kubectl + ["get", "services", "-A", "-o", "json"]))
    desired = {APPS[app][1] for app in c["apps"]}
    for svc in services.get("items", []):
        ours = (svc["metadata"].get("namespace") == c["namespace"] and
                svc["metadata"].get("labels", {}).get("app.kubernetes.io/part-of") == OWNER)
        if not ours and any(p.get("nodePort") in desired for p in svc.get("spec", {}).get("ports", [])):
            raise Refusal(f"NodePort conflict with {svc['metadata']['name']}.")
    # Also reject a port already used by an ordinary host service.
    sockets = run(["ss", "-H", "-lnt"])
    for line in sockets.splitlines():
        fields = line.split()
        if len(fields) > 3 and fields[3].rsplit(":", 1)[-1] in {str(p) for p in desired}:
            raise Refusal(f"A host service is already listening on a requested NodePort: {fields[3]}")
    return kubectl


def inventory():
    print("READ ONLY inventory. No packages, services, mounts, permissions, or firewall rules changed.")
    commands = [["lsblk", "-o", "NAME,SIZE,MODEL,FSTYPE,UUID,MOUNTPOINTS"], ["findmnt", "-rn", "-o", "TARGET,SOURCE,FSTYPE"],
                ["df", "-hT"], ["free", "-h"], ["ss", "-lnt"],
                ["docker", "ps", "--format", "table {{.Names}}\t{{.Ports}}\t{{.Status}}"]]
    for command in commands:
        print("\n$ " + " ".join(command))
        try:
            print(run(command))
        except Refusal as exc:
            print(str(exc))
    print("\nNext: copy local-server.example.json to local-server.json and enter actual disk paths/UUIDs.")
    print("No Kubernetes installed automatically. See README.md before any apply.")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", nargs="?", default="inventory", choices=["inventory", "check", "render", "prepare", "apply"])
    parser.add_argument("--config", default="local-server.json")
    parser.add_argument("--context", help="Explicit existing Kubernetes context (required for apply)")
    args = parser.parse_args(argv)
    if args.command == "inventory":
        inventory()
        return 0
    c = load(args.config)
    if args.command == "render":
        print(json.dumps(render(c), indent=2))
    elif args.command == "prepare":
        prepare(c)
    elif args.command == "check":
        check_disks(c, prepared=True)
        if args.context:
            check_cluster(c, args.context)
        print("Preflight passed. No changes made.")
    elif args.command == "apply":
        check_disks(c, prepared=True)
        kubectl = check_cluster(c, args.context)
        manifest = json.dumps(render(c))
        # A new namespace must exist before namespaced server-side dry-runs work.
        # On a validation failure only an empty managed namespace may have been created.
        namespace = json.dumps(render(c)["items"][0])
        for payload, flags in ((namespace, ["--dry-run=server"]), (namespace, []),
                               (manifest, ["--dry-run=server"]), (manifest, [])):
            result = subprocess.run(kubectl + ["apply", *flags, "-f", "-"], input=payload, text=True, check=False)
            if result.returncode:
                raise Refusal("Kubernetes apply failed. Inspect the cluster; no unrelated resources were pruned.")
        print(f"Applied only namespace {c['namespace']}. Existing Docker/NOMAD services were not managed.")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (Refusal, OSError, ValueError, TypeError, KeyError) as error:
        print(f"STOP: {error}", file=sys.stderr)
        sys.exit(1)
