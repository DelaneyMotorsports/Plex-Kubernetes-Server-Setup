"""Safety checks for the existing-host deployment path; no real host changes."""
import copy
import importlib.util
import json
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("local_server", ROOT / "scripts/local-server.py")
local = importlib.util.module_from_spec(spec)
spec.loader.exec_module(local)


def config():
    return {
        "namespace": "media-local", "node_name": "projectharpo",
        "media_mount": "/mnt/hdd", "media_uuid": "hdd-1234", "data_root": "/mnt/hdd/data",
        "library_subdir": "media", "state_mount": "/mnt/ssd", "state_uuid": "ssd-5678",
        "appdata_root": "/mnt/ssd/media-stack/config", "cache_root": "/mnt/ssd/media-stack/cache",
        "lan_ip": "192.168.1.80", "lan_cidr": "192.168.1.0/24", "uid": 1000, "gid": 1000,
        "timezone": "America/New_York", "state_min_free_gib": 20,
        "apps": ["jellyfin"], "images": {"jellyfin": "jellyfin/jellyfin:12.4"},
    }


def all_apps():
    c = config()
    c["apps"] = list(local.APPS)
    # Schema-test references only; these images are never pulled or deployed.
    c["images"] = {app: f"example.invalid/{app}:1.2.3" for app in c["apps"]}
    return c


def shared_config():
    c = config()
    c.update(media_mount="/srv/nomad-data", state_mount="/srv/nomad-data",
             media_uuid="hdd-1234", state_uuid="hdd-1234",
             data_root="/srv/nomad-data/media-stack/data",
             appdata_root="/srv/nomad-data/media-stack/config",
             cache_root="/srv/nomad-data/media-stack/cache")
    return c


class ConfigurationTests(unittest.TestCase):
    def test_example_fails_until_actual_paths_are_supplied(self):
        with self.assertRaisesRegex(local.Refusal, "CHANGE-ME"):
            local.load(ROOT / "local-server.example.json")

    def test_all_optional_apps_have_a_valid_configuration(self):
        local.validate(all_apps())

    def test_existing_library_at_hdd_mount_root_needs_no_reorganization(self):
        c = config()
        c["data_root"] = c["media_mount"]
        local.validate(c)

    def test_projectharpo_shared_hdd_does_not_require_a_second_disk(self):
        local.validate(shared_config())

    def test_old_ssd_configs_remain_readable(self):
        c = config()
        c["ssd_mount"] = c.pop("state_mount")
        c["ssd_uuid"] = c.pop("state_uuid")
        c["ssd_min_free_gib"] = c.pop("state_min_free_gib")
        normalized = local.validate(c)
        self.assertEqual(normalized["state_mount"], "/mnt/ssd")
        self.assertNotIn("ssd_mount", normalized)
        c["state_mount"] = "/conflicting/path"
        with self.assertRaisesRegex(local.Refusal, "Conflicting"):
            local.validate(c)

    def test_nomad_bind_mount_is_protected(self):
        c = shared_config()
        c.update(media_mount="/opt/project-nomad/storage/zim",
                 data_root="/opt/project-nomad/storage/zim/media-stack/data")
        with self.assertRaisesRegex(local.Refusal, "NOMAD"):
            local.validate(c)

    def test_shared_disk_cannot_expose_config_or_cache_as_media(self):
        c = shared_config()
        c["data_root"] = c["media_mount"]
        with self.assertRaisesRegex(local.Refusal, "non-overlapping"):
            local.validate(c)

    def test_paths_and_namespace_cannot_target_existing_services(self):
        for key, value in [("namespace", "media"), ("namespace", "kube-system"),
                           ("data_root", "/"), ("data_root", "/opt/project-nomad"),
                           ("appdata_root", "/var/lib/docker"), ("cache_root", "/mnt/ssd/media-stack/config/cache"),
                           ("data_root", "/mnt/hdd/data/../other"), ("library_subdir", "../private"),
                           ("media_uuid", ""), ("uid", 0), ("lan_cidr", "0.0.0.0/0")]:
            with self.subTest(key=key, value=value):
                c = config()
                c[key] = value
                with self.assertRaises(local.Refusal):
                    local.validate(c)

    def test_symlink_storage_paths_are_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "real").mkdir()
            (root / "link").symlink_to(root / "real", target_is_directory=True)
            c = config()
            c["media_mount"] = str(root / "link")
            with self.assertRaisesRegex(local.Refusal, "real path"):
                local.validate(c)

    def test_floating_and_missing_image_versions_are_refused(self):
        for image in ["jellyfin/jellyfin", "jellyfin/jellyfin:latest", "jellyfin/jellyfin:stable", ""]:
            c = config()
            c["images"]["jellyfin"] = image
            with self.subTest(image=image), self.assertRaises(local.Refusal):
                local.validate(c)
        c["images"]["jellyfin"] = "jellyfin/jellyfin@sha256:" + "a" * 64
        local.validate(c)

    def test_inventory_and_render_never_run_install_commands(self):
        with patch.object(local, "run", return_value="") as run, patch("builtins.print"):
            local.main([])
            self.assertTrue(run.call_args_list)
            self.assertTrue(all(x.args[0][0] in {"lsblk", "findmnt", "df", "free", "ss", "docker"}
                                for x in run.call_args_list))
        with patch.object(local, "run", side_effect=AssertionError("render must be offline")):
            local.render(local.validate(config()))


class ManifestTests(unittest.TestCase):
    def deployments(self, c):
        return {item["metadata"]["name"]: item for item in local.render(c)["items"] if item["kind"] == "Deployment"}

    def test_default_is_jellyfin_only_and_media_is_read_only(self):
        deployments = self.deployments(config())
        self.assertEqual(set(deployments), {"jellyfin"})
        pod = deployments["jellyfin"]["spec"]["template"]["spec"]
        self.assertNotIn("hostNetwork", pod)
        self.assertFalse(pod["automountServiceAccountToken"])
        container = pod["containers"][0]
        data = next(m for m in container["volumeMounts"] if m["mountPath"] == "/data")
        self.assertTrue(data["readOnly"])
        self.assertEqual(container["securityContext"]["runAsUser"], 1000)

    def test_hardlinks_have_one_common_mount_inside_each_arr(self):
        for name in ("sonarr", "radarr"):
            pod = self.deployments(all_apps())[name]["spec"]["template"]["spec"]
            mounts = pod["containers"][0]["volumeMounts"]
            self.assertEqual([m["mountPath"] for m in mounts if m["name"] == "data"], ["/data"])
            self.assertFalse(any("subPath" in m for m in mounts))

    def test_missing_drive_cannot_be_replaced_with_a_system_disk_directory(self):
        for deployment in self.deployments(all_apps()).values():
            pod = deployment["spec"]["template"]["spec"]
            self.assertTrue(all(v["hostPath"]["type"] == "Directory" for v in pod["volumes"]))
            guard = pod["initContainers"][0]
            self.assertTrue(all(m["readOnly"] for m in guard["volumeMounts"]))
            self.assertIn("MEDIA_UUID", guard["command"][-1])
            self.assertIn("STATE_UUID", guard["command"][-1])
            self.assertFalse(any("emptyDir" in v or "nfs" in v for v in pod["volumes"]))

    def test_tdarr_persists_database_logs_and_uses_ssd_cache(self):
        pod = self.deployments(all_apps())["tdarr"]["spec"]["template"]["spec"]
        container = pod["containers"][0]
        mounts = {m["mountPath"] for m in container["volumeMounts"]}
        self.assertTrue({"/app/server", "/app/configs", "/app/logs", "/temp"} <= mounts)
        self.assertIn({"name": "internalNode", "value": "false"}, container["env"])
        cache = next(v for v in pod["volumes"] if v["name"] == "cache")
        self.assertEqual(cache["hostPath"]["path"], "/mnt/ssd/media-stack/cache/tdarr")

    def test_no_legacy_workloads_or_privileged_host_resources(self):
        items = local.render(all_apps())["items"]
        self.assertFalse(any(i["kind"] in {"CronJob", "PersistentVolume", "ClusterRole", "Ingress"} for i in items))
        self.assertTrue(all(i["metadata"].get("namespace", "media-local") == "media-local" for i in items))
        ports = [p.get("nodePort") for i in items if i["kind"] == "Service" for p in i["spec"]["ports"] if "nodePort" in p]
        self.assertEqual(len(ports), len(set(ports)))
        self.assertTrue(all(30000 <= p <= 32767 for p in ports))
        self.assertNotIn(80, ports)
        self.assertNotIn(443, ports)


class DiskTests(unittest.TestCase):
    def shared_mount(self, root):
        c = shared_config()
        c.update(media_mount=str(root), state_mount=str(root), data_root=str(root / "media-stack/data"),
                 appdata_root=str(root / "media-stack/config"), cache_root=str(root / "media-stack/cache"))
        return c

    def fake_stat(self):
        real_stat = os.stat
        def stat(path, *args, **kwargs):
            result = real_stat(path, *args, **kwargs)
            if str(path) == "/":
                fields = list(result)
                fields[2] += 1000  # Model a boot filesystem separate from the test data filesystem.
                return os.stat_result(fields)
            return result
        return stat

    def test_prepare_shared_hdd_preserves_existing_nomad_data(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            c = self.shared_mount(root)
            existing = root / "wikipedia.zim"
            existing.write_text("existing NOMAD data")
            before = existing.stat()
            with patch.object(Path, "is_mount", return_value=True), \
                 patch.object(local.os, "stat", side_effect=self.fake_stat()), \
                 patch.object(local, "run", return_value="hdd-1234"), \
                 patch.object(local.shutil, "disk_usage", return_value=SimpleNamespace(free=1000 * 1024**3)), \
                 patch("builtins.print"):
                local.validate(c)
                local.prepare(c)
                local.check_disks(c, prepared=True)
            self.assertEqual(existing.read_text(), "existing NOMAD data")
            self.assertEqual(existing.stat().st_mode, before.st_mode)
            self.assertFalse((root / local.MARKER).exists())
            self.assertTrue((Path(c["data_root"]) / local.MARKER).is_file())

    def test_low_space_shared_hdd_blocks_before_any_directory_creation(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            c = self.shared_mount(root)
            with patch.object(Path, "is_mount", return_value=True), \
                 patch.object(local.os, "stat", side_effect=self.fake_stat()), \
                 patch.object(local, "run", return_value="hdd-1234"), \
                 patch.object(local.shutil, "disk_usage", return_value=SimpleNamespace(free=30 * 1024**3)):
                with self.assertRaisesRegex(local.Refusal, "media starting reserve"):
                    local.prepare(c)
            self.assertFalse((root / "media-stack").exists())

    def test_nested_mount_on_a_different_filesystem_is_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            c = self.shared_mount(root)
            nested = Path(c["data_root"])
            nested.mkdir(parents=True)
            ordinary_stat = self.fake_stat()
            def stat(path, *args, **kwargs):
                result = ordinary_stat(path, *args, **kwargs)
                if str(path) == str(nested):
                    fields = list(result)
                    fields[2] += 2000
                    return os.stat_result(fields)
                return result
            with patch.object(Path, "is_mount", return_value=True), \
                 patch.object(local.os, "stat", side_effect=stat), \
                 patch.object(local, "run", return_value="hdd-1234"), \
                 patch.object(local.shutil, "disk_usage", return_value=SimpleNamespace(free=1000 * 1024**3)):
                with self.assertRaisesRegex(local.Refusal, "nested filesystem"):
                    local.check_disks(c)

    def test_missing_mount_refuses_before_any_command_or_directory_creation(self):
        with patch.object(Path, "is_mount", return_value=False), patch.object(local, "run") as run:
            with self.assertRaisesRegex(local.Refusal, "mounted data filesystem"):
                local.check_disks(config())
            run.assert_not_called()

    def test_wrong_disk_uuid_is_refused(self):
        with patch.object(Path, "is_mount", return_value=True), \
             patch.object(Path, "stat", return_value=SimpleNamespace(st_dev=2)), \
             patch.object(local.os, "stat", return_value=SimpleNamespace(st_dev=1)), \
             patch.object(local, "run", return_value="wrong-uuid"):
            with self.assertRaisesRegex(local.Refusal, "UUID"):
                local.check_disks(config())

    def test_prepare_is_idempotent_and_preserves_existing_files_and_permissions(self):
        with tempfile.TemporaryDirectory() as tmp:
            c = config()
            c.update(data_root=tmp + "/hdd/data", appdata_root=tmp + "/ssd/config", cache_root=tmp + "/ssd/cache")
            library = Path(c["data_root"]) / "media"
            library.mkdir(parents=True, mode=0o700)
            movie = library / "keep.mkv"
            movie.write_text("untouched")
            mode = library.stat().st_mode
            with patch.object(local, "check_disks"), patch("builtins.print"):
                local.prepare(c)
                local.prepare(c)
            self.assertEqual(movie.read_text(), "untouched")
            self.assertEqual(library.stat().st_mode, mode)
            for root, identity in local.marker_roots(c):
                self.assertEqual((root / local.MARKER).read_text().strip(), identity)


class ClusterTests(unittest.TestCase):
    def fake_run(self, argv):
        if argv[0] == "ip":
            return '[{"addr_info": [{"local": "192.168.1.80"}]}]'
        if "node" in argv:
            return json.dumps({"metadata": {"labels": {"kubernetes.io/hostname": "projectharpo"}},
                               "status": {"addresses": [{"type": "InternalIP", "address": "192.168.1.80"}],
                                          "conditions": [{"type": "Ready", "status": "True"}]}})
        if "services" in argv:
            return '{"items": []}'
        return ""

    def test_context_is_always_explicit(self):
        with patch.object(local, "run") as run:
            with self.assertRaisesRegex(local.Refusal, "explicit --context"):
                local.check_cluster(config(), None)
            run.assert_not_called()

    def test_wrong_node_ip_is_refused(self):
        c = config()
        c["lan_ip"] = "192.168.1.99"
        with patch.object(local, "run", side_effect=self.fake_run):
            with self.assertRaisesRegex(local.Refusal, "IP"):
                local.check_cluster(c, "home")

    def test_unmanaged_namespace_is_refused(self):
        def run(argv):
            return '{"metadata": {"labels": {}}}' if "namespace" in argv else self.fake_run(argv)
        with patch.object(local, "run", side_effect=run):
            with self.assertRaisesRegex(local.Refusal, "adopt"):
                local.check_cluster(config(), "home")

    def test_existing_nodeport_or_host_port_is_refused(self):
        for conflict in ("cluster", "host"):
            def run(argv):
                if conflict == "cluster" and "services" in argv:
                    return json.dumps({"items": [{"metadata": {"name": "other", "namespace": "nomad"},
                                                   "spec": {"ports": [{"nodePort": 30096}]}}]})
                if conflict == "host" and argv[0] == "ss":
                    return "LISTEN 0 4096 0.0.0.0:30096 0.0.0.0:*"
                return self.fake_run(argv)
            with self.subTest(conflict=conflict), patch.object(local, "run", side_effect=run):
                with self.assertRaises(local.Refusal):
                    local.check_cluster(config(), "home")

    def test_cluster_preflight_has_no_mutating_commands(self):
        with patch.object(local, "run", side_effect=self.fake_run) as run:
            local.check_cluster(config(), "home")
            self.assertTrue(all(x.args[0][0] in {"ss", "ip"} or "get" in x.args[0] for x in run.call_args_list))

    def test_preflight_failure_prevents_any_apply(self):
        with patch.object(local, "load", return_value=config()), \
             patch.object(local, "check_disks", side_effect=local.Refusal("missing disk")), \
             patch.object(local.subprocess, "run") as run:
            with self.assertRaisesRegex(local.Refusal, "missing disk"):
                local.main(["apply", "--context", "home"])
            run.assert_not_called()

    def test_server_validation_failure_prevents_workload_apply(self):
        with patch.object(local, "load", return_value=config()), patch.object(local, "check_disks"), \
             patch.object(local, "check_cluster", return_value=["kubectl", "--context", "home"]), \
             patch.object(local.subprocess, "run", side_effect=[SimpleNamespace(returncode=0),
                       SimpleNamespace(returncode=0), SimpleNamespace(returncode=1)]) as run:
            with self.assertRaisesRegex(local.Refusal, "apply failed"):
                local.main(["apply", "--context", "home"])
            self.assertEqual(run.call_count, 3)
            actual = [x for x in run.call_args_list if "--dry-run=server" not in x.args[0]]
            self.assertEqual(len(actual), 1)
            self.assertEqual(json.loads(actual[0].kwargs["input"])["kind"], "Namespace")


if __name__ == "__main__":
    unittest.main()
