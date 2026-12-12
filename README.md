# Jellyfin on the existing Debian server

Use the server and disks you already have. This profile runs **Jellyfin first**, beside
Project NOMAD and your existing services, with optional media automation in Kubernetes.
It does not turn NOMAD into a separate NAS, move your library, or require a Pi.

**Nothing here has been deployed to your server.** Actual mount paths, filesystem UUIDs,
permissions, and Kubernetes networking must be checked on that machine first.

## Start with a read-only inventory

```bash
git clone https://github.com/DelaneyMotorsports/Plex-Kubernetes-Server-Setup.git
cd Plex-Kubernetes-Server-Setup
./install.sh
```

With no arguments, `install.sh` only reports drives, mounts, free space, listening ports,
and accessible Docker containers. It never installs packages, Kubernetes, GPU drivers,
or controllers; never restarts Docker; and never edits mounts, firewall rules, or existing
NOMAD configuration. Run from a clone, not `curl | bash`.

The old provisioner is retained as `scripts/install-legacy-nas.sh` for the separate
Pi/NAS topology. **Do not use it on this existing server.** Legacy documentation is in
[docs/legacy-nas.md](docs/legacy-nas.md).

## Storage layout

The inventory supplied for `projectharpo` shows:

| Device | Filesystem and size reported | Existing mounts |
|---|---|---|
| `sda1` | ext4, 10.9 TiB | `/srv/nomad-data` and `/opt/project-nomad/storage/zim` |
| `sdb2` | ext4, 1.8 TiB | Debian system root `/` |
| Separate 4 TB SSD | Not present in this inventory | Must not be assumed available |

The two `sda1` mount paths refer to the same partition, not two independent disks.
`lsblk` does not establish the exact bind-mount source subtree, free space, or whether the
system disk is an SSD. Check those before selecting paths. Nothing changes existing mounts.

Media, application state, and caches may share the HDD filesystem. Use three dedicated,
non-overlapping directory trees, for example **after checking the real layout**:

```text
/srv/nomad-data/media-stack/data/media/movies
/srv/nomad-data/media-stack/data/media/tv
/srv/nomad-data/media-stack/data/downloads
/srv/nomad-data/media-stack/config/jellyfin
/srv/nomad-data/media-stack/cache/jellyfin
```

`media_mount` and `state_mount` may both be `/srv/nomad-data`, with the same filesystem
UUID. A separate state disk is optional. NOMAD's `/opt/project-nomad` tree and its bind-mount
path are protected from this profile. It does not remount, format, partition, pool disks,
edit `/etc/fstab`, or recursively change existing ownership.

These examples do not move your existing collection. Set `data_root` and `library_subdir`
to match the actual media tree, while keeping config/cache outside the tree passed to
media apps. Never expose the whole shared NOMAD disk as `/data`. Sonarr and Radarr get
one common `/data` mount for their library and downloads, preserving hardlink support
when both are on one filesystem. Downloaders must report matching `/data/downloads/...` paths.

The system filesystem is intentionally excluded from this profile. Supporting one shared
data disk is different from putting uncontrolled transcode caches on Debian's root disk.
Old draft configs using `ssd_mount`, `ssd_uuid`, and `ssd_min_free_gib` remain accepted as
aliases for the new `state_*` keys; conflicting old/new values are refused.

## Configure and review

```bash
cp local-server.example.json local-server.json
# Edit local-server.json using the actual output of lsblk/findmnt.
# Use the existing media user's UID/GID; do not change ownership of the whole disks.
./install.sh render --config local-server.json > /tmp/media-local.json
```

`render` is offline and only prints the proposed Kubernetes manifest. It does not
validate the host's mounts or deploy anything. Placeholders and floating image tags
are rejected. Only Jellyfin is enabled in the example; the official image is pinned to
`12.4` and its registry digest, verified when this profile was prepared.

For each media disk, enter its **existing mount point and filesystem UUID**, the server's
LAN address/CIDR, and its exact Kubernetes node name. `appdata_root` and `cache_root`
must be new dedicated sibling trees under `state_mount`, not another application's folders.
Jellyfin can read existing files only if the configured UID/GID already has access.
No recursive `chown`, permission broadening, or automatic migration is performed.

### Prepare only the dedicated folders

After reviewing the paths:

```bash
./install.sh prepare --config local-server.json
# Use sudo for this command only if creating these new folders requires it.
./install.sh check --config local-server.json
```

`prepare` verifies the configured mounted filesystem UUIDs and both starting free-space reserves,
then creates missing dedicated folders and `.media-stack-volume` marker files. If run as
root, it assigns ownership only to folders/files it creates. Existing permissions stay
unchanged. Existing media is never renamed, deleted, transcoded, or copied.

At each pod startup, a read-only init container checks all three disk markers. All host
volumes use `Directory`, never `DirectoryOrCreate`. A missing disk or missing directory
blocks startup rather than creating a replacement directory on the system disk. These
checks do not repair failed drives or replace storage monitoring/backups.

### Kubernetes prerequisite

This targets an **existing, explicitly selected Kubernetes context on this host**. If
K3s is not installed, stop after inventory and storage planning. Before installing it,
check current Docker networks and host routes, choose nonoverlapping pod/service CIDRs,
reserve CPU/RAM for NOMAD, and review host firewall rules. K3s necessarily adds networking
and host services; it is not a zero-impact installation.

For a new K3s setup on this server, disable bundled Traefik and ServiceLB so they do not
claim 80/443. Do not install the legacy ingress-nginx/Argo stack merely to run Jellyfin.
Review [K3s networking](https://docs.k3s.io/networking/networking-services) before installation.
No Kubernetes provisioner is executed by the new entry point.

### Explicit deployment

```bash
kubectl config get-contexts
./install.sh check --config local-server.json --context YOUR_CONTEXT
./install.sh apply --config local-server.json --context YOUR_CONTEXT
```

`apply` refuses an unspecified context, wrong node/IP, unready node, conflicting NodePort,
unmanaged existing namespace, wrong disk UUID, or missing prepared folders. It uses a new
`media-local` namespace and applies only objects in the rendered manifest. It never prunes
unrelated resources. Existing clusters without working CNI NetworkPolicy enforcement need
host firewall controls before access is considered LAN-restricted.

A new managed namespace is created before namespaced server-side validation. If validation
fails, that empty namespace can remain. Applying multiple Kubernetes resources is not
transactional. Re-running apply does not remove apps you removed from the configuration;
scale/remove only the specifically named app after preserving its configuration.

Open `http://SERVER_IP:30096`, finish Jellyfin setup, and add libraries under
`/data/YOUR_LIBRARY_SUBDIR`. Jellyfin uses the official container's non-root UID/GID,
read-only library access, writable dedicated configuration/cache, resource limits, and no host
network or GPU access. Direct playback comes first. See the
[official container documentation](https://jellyfin.org/docs/general/installation/container/).

NodePorts are cluster-wide, not bound only to the configured LAN IP. The generated ingress
policy allows your LAN CIDR and pods in the dedicated namespace; it requires an enforcing
CNI. Do not forward these ports on your router. This profile does not change your firewall.

## Add services one at a time

Add the app to `apps` and set a verified versioned image/digest in `images` before rendering
and preparing again. Existing known-good image versions should be retained. Floating
`latest`, `stable`, and development tags are refused.

| Optional app | Expected image family | LAN NodePort | Initial use |
|---|---|---|---|
| Sonarr | `lscr.io/linuxserver/sonarr` | 30989 | TV organization; manual imports first |
| Radarr | `lscr.io/linuxserver/radarr` | 30787 | Movie organization; manual imports first |
| Prowlarr | `lscr.io/linuxserver/prowlarr` | 30696 | Indexer configuration |
| Bazarr | `lscr.io/linuxserver/bazarr` | 30676 | Subtitles |
| ErsatzTV | `jasongdove/ersatztv` | 30409 | Nostalgia channels; library is read-only |
| Tdarr | `ghcr.io/haveagitgat/tdarr` | 30265 | Server only; no built-in processing node |

Sonarr/Radarr/download-client API connections still need configuring in their UIs. Reuse a
working downloader if you have one; the legacy VPN/downloader manifests are not silently
installed. A new downloader needs its own reviewed VPN, paths, and credentials setup.
Plex-specific extras, automatic deletion/Janitorr, and request portals are not part of this
profile. The legacy apps remain available for deliberate adaptation later.

For ErsatzTV, use `/data/YOUR_LIBRARY_SUBDIR` as the media source and connect its generated
M3U/XMLTV URLs to Jellyfin Live TV. Verify actual channel playback before adding schedules.

Tdarr's server state, configuration, logs, and working cache use the configured state filesystem.
`internalNode=false` intentionally prevents automatic processing. Test copies using one
explicitly configured node before granting it a real-library workload. No NVIDIA drivers,
GPU runtime, or device plugin is installed. Verify the actual GPU and existing driver
before selecting hardware acceleration. Ordinary host directories do not enforce per-app quotas.
The default media reserve is 100 GiB and state reserve is 20 GiB; on one shared disk the
larger reserve applies. These are preflight checks, not runtime limits or a guaranteed
NOMAD allocation. Check actual free space, monitor usage, and configure filesystem quotas
before running large transcoding/download batches on a disk shared with NOMAD.

## Backups and restore

Back up the dedicated appdata tree to another device using app-supported exports or with
the corresponding deployments stopped and their pods terminated. Copying live SQLite
folders into a tar archive is not a verified database backup. Verify a restore before
starting destructive processing. Cache is disposable; your media and app settings are not.
No automatic-recovery claim is made by this profile.

If you later use Sealed Secrets, securely back up its controller keys separately. Encrypted
Git files alone cannot recover secrets after the cluster's keys are lost.

## Optional GitOps

After the local configuration has passed preflight, render a deployable manifest:

```bash
./install.sh render --config local-server.json > k8s/overlays/debian-local/stack.json
kubectl kustomize k8s/overlays/debian-local
```

The checked-in `stack.json` is intentionally empty until configured. Review any host paths
before committing the rendered manifest to a public repository. With an existing Argo CD,
`argocd/local-server.yaml` targets this overlay with **manual sync**, no pruning, and no
cascading-delete finalizer. Set its repository, revision, and namespace to match your branch
and config first. Do not apply the legacy `argocd/root.yaml` or `ansible/site.yml`.
Argo sync bypasses host preflight: keep the disk markers and perform `check` yourself first.

## Validation

```bash
python3 -m unittest discover -s tests -v
bash -n install.sh
```

CI renders all optional apps using test-only pinned image references, schema-checks the
result, and checks the legacy overlays too. Offline checks cannot prove your disk mounts,
image availability, GPU drivers, actual hardlinks, playback, or CNI policy enforcement.
