"""No NAS, live systemd, or physical workstation touched; offline unit fixture only."""
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from backend import manual_jobs as job
from backend import cas_schedule as cas

GOOD = dict(config="root", repo="/mnt/NFS/Workstations", machine="Pegasus",
            number=21, owner_uid=1000)
SEND = ["harbor-transport", "send", "--repo", "/mnt/NFS/Workstations",
        "--name", "snap-root-21-20261022-uuid", "--machine", "Pegasus",
        "--snapshot", "/test/readonly/21", "--experimental", "--retries", "8"]


class DurableJobTests(unittest.TestCase):
    def fixture(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        base = Path(temp.name)
        root = base / "jobs"
        root.mkdir()
        return root

    def test_active_job_inventory_uses_single_systemd_query_and_validates_ids(self):
        from subprocess import CompletedProcess
        valid = "e9ae1ccd-36e6-4cdd-81e5-9341eefbe020"
        lines = (f"btrfs-assistant-harbor-job@{valid}.service loaded active running\n"
                 "btrfs-assistant-harbor-job@bad.service loaded active running\n"
                 "unrelated.service loaded active running\n")
        with patch.object(job.subprocess, "run", return_value=CompletedProcess([], 0, lines, "")) as run:
            self.assertEqual(job.active_job_ids(), {valid})
            run.assert_called_once()

    def test_rejects_invalid_id_and_source(self):
        for bad in ("../a", "c", "a" * 36, "abc\n"):
            with self.assertRaises(ValueError):
                job.check_id(bad)
        with self.assertRaises(ValueError):
            job.recorded_archive({"command": SEND[:SEND.index("--machine")] +
                                  ["--machine", "Malicious;touch"] + SEND[SEND.index("--machine")+2:]})

    def test_atomic_registry_no_real_service(self):
        root = self.fixture()
        with patch.object(job, "check_store"), patch.object(job, "require_network_repo"), \
             patch.object(job, "snapshot_uuid", return_value="1234"):
            x = job.register(**GOOD, root=root, activate=False,
                             command_builder=lambda profile, selected_number: list(SEND))
            self.assertIn("id", x)
            self.assertEqual(job.load(x["id"], root)["state"], "queued")
            self.assertEqual((root / (x["id"]+".json")).stat().st_mode & 0o777, 0o600)
            with self.assertRaises(RuntimeError):
                job.register(**GOOD, root=root, activate=False,
                             command_builder=lambda profile, selected_number: list(SEND))
            self.assertEqual(len(job.all_jobs(root)), 1)

    def test_independent_job_persists_after_ui_disappears(self):
        root = self.fixture()
        with patch.object(job, "check_store"), patch.object(job, "require_network_repo"), \
             patch.object(job, "snapshot_uuid", return_value="1234"):
            first = job.register(**GOOD, root=root, activate=False,
                                 command_builder=lambda profile, selected_number: list(SEND))
        # New process is able to read the durable manifest; no QProcess is referenced.
        data = json.loads((root / (first["id"]+".json")).read_text())
        self.assertEqual(data["command"], SEND)
        self.assertEqual(data["state"], "queued")

    def test_manual_cancel_disables_only_job_without_deleting_archive(self):
        root = self.fixture()
        with patch.object(job, "check_store"), patch.object(job, "require_network_repo"), \
             patch.object(job, "snapshot_uuid", return_value="1234"):
            first = job.register(**GOOD, root=root, activate=False,
                                 command_builder=lambda profile, selected_number: list(SEND))
        cancelled = job.cancel(first["id"], root=root, perform_systemd=False)
        self.assertEqual(cancelled["state"], "cancelled")
        self.assertEqual(job.load(first["id"], root)["state"], "cancelled")
        self.assertTrue((root / (first["id"]+".json")).is_file())

    def test_replay_reuses_archive_name(self):
        root = self.fixture()
        with patch.object(job, "check_store"), patch.object(job, "require_network_repo"), \
             patch.object(job, "snapshot_uuid", return_value="1234"):
            first = job.register(**GOOD, root=root, activate=False,
                                 command_builder=lambda profile, selected_number: list(SEND))
        old = job.load(first["id"], root)["command"]
        new = job.load(first["id"], root)["command"]
        self.assertEqual(old, new)
        self.assertEqual(job.recorded_archive(job.load(first["id"], root)),
                         "m@Pegasus@snap-root-21-20261022-uuid")

    def test_verify_uses_original_uid_under_root_squash(self):
        root = self.fixture()
        with patch.object(job, "check_store"), patch.object(job, "require_network_repo"), \
             patch.object(job, "snapshot_uuid", return_value="1234"):
            job_doc = job.register(**GOOD, root=root, activate=False,
                                   command_builder=lambda profile, selected_number: list(SEND))
        doc = job.load(job_doc["id"], root)
        response = type("Result", (), {"stdout": "[]"})()
        with patch.object(job.subprocess, "run", return_value=response) as run:
            self.assertFalse(job.verify_committed(doc))
            self.assertEqual(run.call_args.kwargs["env"]["PKEXEC_UID"], "1000")

    def test_migration_disables_only_valid_manual_boot_links_without_stopping(self):
        import shutil
        if not shutil.which("systemctl"):
            self.skipTest("Offline systemctl required")
        root = self.fixture()
        units = root / "usr/lib/systemd/system"
        units.mkdir(parents=True)
        template = units / job.UNIT.format("")
        shipping = (Path(__file__).resolve().parents[1] / "packaging/systemd" / template.name).read_text()
        template.write_text(shipping + "\n[Install]\nWantedBy=multi-user.target\n")
        (units / "multi-user.target").write_text("[Unit]\nDescription=Offline fixture\n")
        name = job.UNIT.format("e9ae1ccd-36e6-4cdd-81e5-9341eefbe020")
        ctl = ["systemctl", "--root=" + str(root)]
        subprocess.run(ctl + ["enable", name], check=True, capture_output=True)
        runtime_name = job.UNIT.format("b9ae1ccd-36e6-4cdd-81e5-9341eefbe020")
        subprocess.run(ctl + ["--runtime", "enable", runtime_name], check=True, capture_output=True)
        runtime_link = root / "run/systemd/system/multi-user.target.wants" / runtime_name
        self.assertTrue(runtime_link.is_symlink())
        wants = root / "etc/systemd/system/multi-user.target.wants"
        link = wants / name
        self.assertTrue(link.is_symlink())
        custom = wants / job.UNIT.format("a9ae1ccd-36e6-4cdd-81e5-9341eefbe020")
        custom.symlink_to("/opt/custom/manual-instance.service")
        invalid = wants / "btrfs-assistant-harbor-job@invalid.service"
        invalid.symlink_to("/usr/lib/systemd/system/" + template.name)
        template.write_text(shipping)
        # Exact failure seen on a real systemd 261 offline root: static
        # template instances can be absent from list-unit-files.
        self.assertEqual(job.migrate_boot_links(root=root), [name, runtime_name])
        self.assertFalse(runtime_link.is_symlink())
        self.assertFalse(link.is_symlink())
        self.assertTrue(custom.is_symlink())
        self.assertTrue(invalid.is_symlink())
        self.assertEqual(job.migrate_boot_links(root=root), [])

    def test_interruption_preserves_old_registry_enum_and_new_ui_state(self):
        doc = {"state": "running", "launch_boot": "old"}
        job.mark_interrupted(doc, "NFS disconnected")
        self.assertEqual(doc["state"], "failed")
        self.assertTrue(doc["interrupted"])
        self.assertNotIn("launch_boot", doc)
        self.assertEqual(job.reported_state(doc, False), "interrupted")
        self.assertEqual(job.reported_state({"state": "failed"}, False), "failed")
        self.assertEqual(job.reported_state({"state": "running"}, True), "running")

    def test_wrong_committed_source_is_not_accepted(self):
        doc = {"command": SEND, "owner_uid": 1000, "source_uuid": "expected",
               "repository": GOOD["repo"]}
        response = subprocess.CompletedProcess([], 0, json.dumps([{
            "name": job.recorded_archive(doc), "source_uuid": "other",
            "parent_archive": None}]), "")
        with patch.object(job.subprocess, "run", return_value=response) as run:
            with self.assertRaises(RuntimeError):
                job.verify_committed(doc)
            run.assert_called_once()

    def test_existing_verified_archive_skips_replaying_transfer(self):
        root = self.fixture()
        with patch.object(job, "check_store"), patch.object(job, "require_network_repo"), \
             patch.object(job, "snapshot_uuid", return_value="1234"):
            first = job.register(**GOOD, root=root, activate=False,
                                 command_builder=lambda profile, selected_number: list(SEND))
        with patch.object(job, "require_network_repo"), patch.object(job, "verify_committed", return_value=True), \
             patch.object(job, "disable_completed") as disabled, \
             patch.object(job.subprocess, "Popen") as backend:
            self.assertEqual(job.runner(first["id"], root=root), 0)
            backend.assert_not_called()
            disabled.assert_called_once_with(first["id"])
            self.assertEqual(job.load(first["id"], root)["state"], "completed")

    def test_network_mount_loss_fails_closed_and_same_job_can_recover(self):
        root = self.fixture()
        with patch.object(job, "check_store"), patch.object(job, "require_network_repo"), \
             patch.object(job, "snapshot_uuid", return_value="1234"):
            initial = job.register(**GOOD, root=root, activate=False,
                                   command_builder=lambda profile, selected_number: list(SEND))
        original = job.load(initial["id"], root)["command"]
        with patch.object(job, "require_network_repo", side_effect=RuntimeError("NFS disappeared")), \
             patch.object(job.subprocess, "Popen") as transport:
            self.assertEqual(job.runner(initial["id"], root=root), 1)
            transport.assert_not_called()
        persisted = job.load(initial["id"], root)
        self.assertEqual(persisted["state"], "failed")
        self.assertTrue(persisted["interrupted"])
        self.assertEqual(job.reported_state(persisted, False), "interrupted")
        self.assertEqual(persisted["command"], original)
        with patch.object(job, "require_network_repo"), \
             patch.object(job, "verify_committed", return_value=True), \
             patch.object(job, "disable_completed") as disable, \
             patch.object(job.subprocess, "Popen") as transport:
            with patch.object(job, "unit_active", return_value=False), patch.object(job, "check_store"):
                job.resume(initial["id"], root=root, activate=False)
            self.assertEqual(job.runner(initial["id"], root=root), 0)
            transport.assert_not_called()
            disable.assert_called_once_with(initial["id"])
        self.assertEqual(job.load(initial["id"], root)["state"], "completed")

    def test_explicit_cancellation_is_not_restarted(self):
        root = self.fixture()
        with patch.object(job, "check_store"), patch.object(job, "require_network_repo"), \
             patch.object(job, "snapshot_uuid", return_value="1234"):
            initial = job.register(**GOOD, root=root, activate=False,
                                   command_builder=lambda profile, selected_number: list(SEND))
        job.cancel(initial["id"], root=root, perform_systemd=False)
        with patch.object(job.subprocess, "Popen") as transport, \
             patch.object(job, "disable_completed"):
            self.assertEqual(job.runner(initial["id"], root=root), job.NOT_AUTHORIZED)
            transport.assert_not_called()
        self.assertEqual(job.load(initial["id"], root)["state"], "cancelled")

    def test_legacy_or_previous_boot_job_cannot_start_producer(self):
        for old_boot in (None, "previous-boot"):
            root = self.fixture()
            with patch.object(job, "check_store"), patch.object(job, "require_network_repo"), \
                 patch.object(job, "snapshot_uuid", return_value="1234"):
                first = job.register(**GOOD, root=root, activate=False,
                                     command_builder=lambda profile, selected_number: list(SEND))
            doc = job.load(first["id"], root)
            if old_boot is None:
                doc.pop("launch_boot", None)
            else:
                doc["launch_boot"] = old_boot
            doc["state"] = "retrying"
            job.save(root / (doc["id"] + ".json"), doc)
            with patch.object(job, "require_network_repo") as network, \
                 patch.object(job.subprocess, "Popen") as producer, \
                 patch.object(job, "disable_completed"):
                self.assertEqual(job.runner(doc["id"], root=root), job.NOT_AUTHORIZED)
                network.assert_not_called()
                producer.assert_not_called()
            self.assertEqual(job.load(doc["id"], root)["state"], "failed")
            self.assertEqual(job.reported_state(job.load(doc["id"], root), False), "interrupted")

    def test_completed_record_never_triggers_success_hooks_again(self):
        root = self.fixture()
        with patch.object(job, "check_store"), patch.object(job, "require_network_repo"), \
             patch.object(job, "snapshot_uuid", return_value="1234"):
            first = job.register(**GOOD, root=root, activate=False,
                                 command_builder=lambda profile, selected_number: list(SEND))
        doc = job.load(first["id"], root)
        doc["state"] = "completed"
        doc.pop("launch_boot", None)
        job.save(root / (doc["id"] + ".json"), doc)
        with patch.object(job, "require_network_repo") as network, \
             patch.object(job, "disable_completed") as disable:
            self.assertEqual(job.runner(doc["id"], root=root), job.NOT_AUTHORIZED)
            network.assert_not_called()
            disable.assert_called_once_with(doc["id"])
        self.assertEqual(job.load(doc["id"], root), doc)

    def test_large_manual_archive_verification_has_no_arbitrary_timeout(self):
        doc = {"command": SEND, "owner_uid": 1000, "source_uuid": "expected",
               "repository": GOOD["repo"]}
        response = subprocess.CompletedProcess([], 0, json.dumps([{
            "name": job.recorded_archive(doc), "source_uuid": "expected",
            "parent_archive": None}]), "")
        with patch.object(job.subprocess, "run", side_effect=[response, subprocess.CompletedProcess([], 0)]) as run:
            self.assertTrue(job.verify_committed(doc))
            self.assertEqual(run.call_count, 2)
            self.assertNotIn("timeout", run.call_args.kwargs)
            self.assertIn("verify-stream", run.call_args.args[0])

    def test_manual_start_never_enables_at_boot(self):
        root = self.fixture()
        with patch.object(job, "check_store"), patch.object(job, "require_network_repo"), \
             patch.object(job, "snapshot_uuid", return_value="1234"), \
             patch.object(job.subprocess, "run") as systemctl:
            first = job.register(**GOOD, root=root,
                                 command_builder=lambda profile, selected_number: list(SEND))
        self.assertEqual(systemctl.call_args.args[0],
                         ["systemctl", "start", job.UNIT.format(first["id"])])

    def test_explicit_resume_does_not_change_archive_or_relaunch_active_job(self):
        root = self.fixture()
        with patch.object(job, "check_store"), patch.object(job, "require_network_repo"), \
             patch.object(job, "snapshot_uuid", return_value="1234"):
            first = job.register(**GOOD, root=root, activate=False,
                                 command_builder=lambda profile, selected_number: list(SEND))
        doc = job.load(first["id"], root)
        doc["state"] = "interrupted"
        doc["attempts"] = 7
        job.save(root / (doc["id"] + ".json"), doc)
        with patch.object(job, "unit_active", return_value=True), patch.object(job, "check_store"), self.assertRaises(RuntimeError):
            job.resume(doc["id"], root=root, activate=False)
        with patch.object(job, "unit_active", return_value=False), patch.object(job, "check_store"):
            job.resume(doc["id"], root=root, activate=False)
        resumed = job.load(doc["id"], root)
        self.assertEqual(resumed["command"], SEND)
        self.assertEqual(resumed["attempts"], 7)
        self.assertEqual(resumed["state"], "queued")
        self.assertEqual(resumed["launch_boot"], job.boot_id())

    def test_old_scheduled_profiles_are_not_activated_by_manual_package(self):
        unit = Path(__file__).resolve().parents[1] / "packaging/systemd/btrfs-assistant-harbor-job@.service"
        content = unit.read_text()
        self.assertIn("Restart=no", content)
        self.assertNotIn("WantedBy=multi-user.target", content)
        self.assertIn("KillMode=control-group", content)
        self.assertIn("run --id %i", content)
        self.assertNotIn("OnCalendar=", content)


class SelectedSnapshotTests(unittest.TestCase):
    def test_selected_snapshot_must_be_readonly_and_present(self):
        profile = type("P", (), dict(config="root", target="/tmp/repo",
                                      machine="Pegasus", allow_local=False))()
        snaps = {"root": [
            {"number": 10, "subvolume": "/"},
            {"number": 11, "subvolume": "/"},
            {"number": 12, "subvolume": "/"},
        ]}
        fake = type("Result", (), {"stdout": json.dumps(snaps)})()
        import unittest.mock as mock
        empty_inventory = type("Result", (), {"stdout": "[]"})()
        with patch.object(cas.subprocess, "run", side_effect=[fake, empty_inventory, fake, empty_inventory]), \
             patch.object(cas, "is_readonly_snapshot", return_value=True), \
             patch.object(cas, "snapshot_uuid", return_value="11111111-1111-4111-8111-111111111111"), \
             patch.object(cas, "build_machine_send") as builder:
            builder.return_value = ["harbor-transport", "send"]
            cas.build_send(profile, selected_number=11)
            available = builder.call_args.args[1]
            self.assertEqual([number for number, _ in available], [11, 10])
            with self.assertRaises(RuntimeError):
                cas.build_send(profile, selected_number=13)
            with self.assertRaises(ValueError):
                cas.build_send(profile, selected_number=-1)


if __name__ == "__main__":
    unittest.main()
