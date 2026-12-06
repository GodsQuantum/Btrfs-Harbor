#!/usr/bin/env python3
"""Read-only Harbor job observer publishing minimal, non-secret status to /run.

This separate process never signals/restarts Btrfs send jobs. It can attach to
a job started before this monitor was installed. Progress comes only from job counters; never traverse a source to estimate size.
"""
from __future__ import annotations
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time

try:
    from backend.manual_jobs import ROOT, all_jobs, RUNNING, active_job_ids
except ImportError:
    # Installed /usr/bin CLI has no .py suffix; never spawn a subprocess
    # or parse sensitive job state in the unprivileged Qt process.
    import runpy
    legacy = runpy.run_path("/usr/bin/btrfs-assistant-harbor-job",
                            run_name="harbor_progress_import")
    ROOT = legacy["ROOT"]
    all_jobs = legacy["all_jobs"]
    RUNNING = legacy["RUNNING"]
    active_job_ids = legacy["active_job_ids"]

PUBLIC = Path("/run/btrfs-assistant-harbor")
UNIT = "btrfs-assistant-harbor-job@{}.service"
MAX_JOBS = 30
GIB = 1024 ** 3
MACHINE_UNIT = re.compile(
    r"^harbor-machine-backup-[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-"
    r"[0-9a-f]{4}-[0-9a-f]{12}\.service$"
)
MACHINE_FIELDS = (
    "completed_members", "total_members", "bytes_written",
    "estimated_total_bytes", "estimated_percent", "eta_seconds",
    "bytes_per_second", "eta_stalled", "phase",
)


def machine_live_status() -> dict[int, dict]:
    """Read sanitized in-flight checkpoint-v2 machine metrics via journald.

    The actual backup stays in its existing systemd unit. No extra stream,
    filesystem traversal or mutable per-job lock is needed for the UI.
    """
    try:
        result = subprocess.run(
            ["systemctl", "list-units", "--no-legend", "--no-pager",
             "--plain", "--type=service", "--state=running",
             "harbor-machine-backup-*.service"],
            capture_output=True, text=True, timeout=5, check=False)
    except (OSError, subprocess.SubprocessError):
        return {}
    if result.returncode:
        return {}
    users: dict[int, dict] = {}
    for line in result.stdout.splitlines()[:8]:
        unit = line.strip().split(maxsplit=1)[0] if line.strip() else ""
        if not MACHINE_UNIT.fullmatch(unit):
            continue
        try:
            env = subprocess.run(
                ["systemctl", "show", unit, "--property=Environment", "--value"],
                capture_output=True, text=True, timeout=4, check=False)
            owner = re.search(r"(?:^|\s)HARBOR_OWNER_UID=(\d{1,10})(?:\s|$)",
                              env.stdout)
            if env.returncode or not owner:
                continue
            uid = int(owner.group(1))
            if uid < 1 or uid > 4294967294:
                continue
            logs = subprocess.run(
                ["journalctl", "--unit", unit, "--output=cat",
                 "--no-pager", "-n", "80"],
                capture_output=True, text=True, timeout=5, check=False)
            if logs.returncode:
                continue
        except (OSError, subprocess.SubprocessError):
            continue
        sample = None
        for raw in logs.stdout.splitlines()[-80:]:
            if len(raw) > 8192 or not raw.startswith("{"):
                continue
            try:
                candidate = json.loads(raw)
            except (ValueError, TypeError):
                continue
            if isinstance(candidate, dict) and candidate.get("event") == "machine_progress":
                sample = candidate
        status = {"state": "running"}
        if sample:
            for key in MACHINE_FIELDS:
                val = sample.get(key)
                if key == "eta_stalled" and isinstance(val, bool):
                    status[key] = val
                elif key == "phase" and val in ("verifying_archive", "transferring"):
                    status[key] = val
                elif type(val) in (int, float) and 0 <= val < 2**62:
                    status[key] = val
        users[uid] = status
    return users


def safe_active_jobs() -> set[str]:
    try:
        return active_job_ids()
    except (OSError, subprocess.SubprocessError):
        return set()


def nfs_write_counter(repo: str, mountstats: Path = Path("/proc/self/mountstats")) -> int | None:
    """Read kernel NFS mount WRITE payload bytes, not Btrfs-stream bytes.

    Shared mount write traffic from other apps may be included. Measurements
    start when the monitor attaches, not retrospectively.
    """
    try:
        contents = mountstats.read_text()
    except OSError:
        return None
    selected = (-1, None)
    path = ""
    nfs = False
    for line in contents.splitlines():
        if line.startswith("device ") and " mounted on " in line and " with fstype " in line:
            path = line.split(" mounted on ", 1)[1].split(" with fstype ", 1)[0]
            nfs = " with fstype nfs" in line
        elif nfs and line.lstrip().startswith("bytes:"):
            tokens = line.partition("bytes:")[2].split()
            if len(tokens) >= 6 and (repo == path or repo.startswith(path.rstrip("/") + "/")):
                try:
                    candidate = int(tokens[5])  # serverwritebytes (NFS RPC payload)
                except ValueError:
                    continue
                if len(path) > selected[0]:
                    selected = (len(path), candidate)
    return selected[1]

def synthesize(job: dict, now: float, last: dict | None, source_size: int | None,
               active: bool, network_observed: int | None = None,
               network_rate_ratio: float | None = None) -> dict:
    read = max(0, int(job.get("bytes_read", 0)))
    uploaded = max(0, int(job.get("uploaded_bytes", 0)))
    reused = max(0, int(job.get("reused_bytes", 0)))
    upload_available = bool(job.get("upload_metrics_available", False))
    started = float(job.get("last_started", job.get("created", now)))
    attempt = int(job.get("attempts", 0))
    prior = last if last and last.get("attempt") == attempt else None
    speed = 0.0
    if prior and now > prior["timestamp"]:
        delta = read - prior["bytes_read"]
        dt = now - prior["timestamp"]
        if delta >= 0 and dt >= 1:
            instantaneous = delta / dt
            speed = 0.55 * instantaneous + 0.45 * max(0, float(prior.get("speed_bytes_s", 0)))
    elif started < now - 25 and read > 0:
        # Historical average on attach to an existing job; labelled approximate.
        speed = read / max(1.0, now - started)
    # The raw btrfs stream includes send protocol metadata; its total is
    # not computable from snapshot FIEMAP alone. Add a conservative margin.
    total = None
    if source_size and "--parent" not in job.get("command", []):
        total = max(int(source_size * 1.12), int(read * 1.03))
    remains = max(0, total - read) if total else None
    eta = int(remains / speed) if remains is not None and speed >= 128 * 1024 else None
    # For future jobs Rust emits exact compressed new-object bytes and reused
    # stream bytes. Extrapolation is a forecast, never report it as transferred.
    estimated_network_remains = (int(remains * uploaded / max(1, read))
                                 if upload_available and remains is not None and read >= 16 * 1024 * 1024
                                 else (int(remains * network_rate_ratio) if remains is not None
                                       and network_rate_ratio is not None else None))
    state = job.get("state", "unknown")
    if state in RUNNING and not active:
        state = "interrupted"
    return dict(version=1, id=job["id"], machine=job.get("machine", ""),
                state=state, attempt=attempt, timestamp=now, started=started,
                bytes_read=read, uploaded_bytes=uploaded if upload_available else None,
                reused_bytes=reused if upload_available else None,
                nfs_observed_bytes=network_observed,
                nfs_observation_is_shared=True,
                upload_metrics_available=upload_available,
                snapshot_bytes_estimate=source_size,
                stream_total_estimate=total,
                stream_remaining_estimate=remains,
                network_remaining_estimate=estimated_network_remains,
                speed_bytes_s=int(speed), eta_seconds=eta,
                progress_percent_estimate=round(100 * read / total, 1) if total else None,
                estimate_is_approximate=True)


def publish(uid: int, jobs: list[dict], dest: Path = PUBLIC,
            machine: dict | None = None) -> None:
    # /run/btrfs-assistant-harbor is always root-owned, no user-writable dirs.
    if dest.is_symlink():
        raise RuntimeError("Unsafe status directory")
    dest.mkdir(mode=0o755, parents=True, exist_ok=True)
    if dest.stat().st_uid != os.geteuid() or dest.stat().st_mode & 0o022:
        raise RuntimeError("Status directory must be root-owned and not writable by users")
    destfile = dest / f"{uid}.json"
    tmp = dest / f".{uid}.{os.getpid()}.tmp"
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o644)
        with os.fdopen(fd, "w") as f:
            payload = dict(version=1, updated=time.time(), jobs=jobs)
            if machine:
                payload["machine_backup"] = machine
            json.dump(payload, f)
            f.write("\n")
        os.replace(tmp, destfile)
    finally:
        tmp.unlink(missing_ok=True)


def observe(once=False, *, registry=ROOT, dest=PUBLIC, interval=5,
            service=None):
    history: dict[str, dict] = {}
    network_samples: dict[str, tuple[int, int, float]] = {}
    while True:
        now = time.time()
        jobs = all_jobs(registry)
        pending = [doc for doc in jobs if doc["state"] in RUNNING]
        active_ids = (safe_active_jobs() if service is None else
                      {doc["id"] for doc in pending if service(doc["id"])}) if pending else set()
        # Keep older active transfers visible even if recent completed jobs fill
        # the bounded status history. No process spawn per historical job.
        jobs = sorted(jobs, key=lambda doc: (doc["id"] in active_ids, doc.get("created", 0)))[-MAX_JOBS:]
        live_ids = {doc["id"] for doc in jobs}
        history = {key: value for key, value in history.items() if key in live_ids}
        network_samples = {key: value for key, value in network_samples.items() if key in live_ids}
        visible: dict[int, list[dict]] = {}
        for doc in jobs:
            job_id = doc["id"]
            active = doc["state"] in RUNNING and job_id in active_ids
            observed = None
            if active:
                counter = nfs_write_counter(doc.get("repository", ""))
                sample = network_samples.get(job_id)
                if counter is not None and sample is None:
                    network_samples[job_id] = (counter, int(doc.get("bytes_read", 0)), now)
                elif counter is not None and sample is not None:
                    observed = max(0, counter - sample[0])
            # The exact send size is unknown without expensive traversal.
            current = synthesize(doc, now, history.get(job_id), None, active,
                                 network_observed=observed)
            history[job_id] = current
            visible.setdefault(doc["owner_uid"], []).append(current)
        machines = machine_live_status()
        for uid in machines:
            visible.setdefault(uid, [])
        for uid, records in visible.items():
            publish(uid, records, dest, machine=machines.get(uid))
        if once:
            break
        time.sleep(interval)


if __name__ == "__main__":
    if os.geteuid() != 0:
        sys.exit("Harbor progress observer requires root for protected job metadata")
    observe(once="--once" in sys.argv)
