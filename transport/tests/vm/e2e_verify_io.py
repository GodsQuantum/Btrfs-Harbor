#!/usr/bin/env python3
"""Measure verified CAS object reads on the same real Btrfs full+delta chain.

All disks and the shared CAS are disposable; can use --temp-root /dev/shm.
The host only runs native receive --dump, never a restore to host storage.
Logical object payload bytes are not a physical disk/network measurement.
"""
import argparse
import hashlib
import json
from pathlib import Path
import re
import resource
import shutil
import statistics
import subprocess
import tempfile
import time

import pexpect
from e2e_alpine_btrfs import BIN
from e2e_nfs4_kernel_fault import make_guest, start_guest, guest_command

GUEST = r"""#!/bin/sh
set -eu
ip link set eth0 up
udhcpc -i eth0 -q
echo https://dl-cdn.alpinelinux.org/alpine/v3.23/main > /etc/apk/repositories
apk add --no-cache btrfs-progs coreutils >/tmp/apk.log
mkfs.btrfs -fq /dev/vda
mkdir -p /mnt/fs
mount -t btrfs /dev/vda /mnt/fs
btrfs subvolume create /mnt/fs/work
dd if=/dev/urandom of=/mnt/fs/work/base.bin bs=1M count=64 status=none
sync
btrfs subvolume snapshot -r /mnt/fs/work /mnt/fs/base
dd if=/dev/urandom of=/mnt/fs/work/delta.bin bs=1M count=8 status=none
sync
btrfs subvolume snapshot -r /mnt/fs/work /mnt/fs/delta
cp /mnt/share/harbor-transport /tmp/harbor-transport
chmod 700 /tmp/harbor-transport
share_uid="$(stat -c %u /mnt/share)"
test "$share_uid" -ge 1000 && test "$share_uid" -le 60000
adduser -D -u "$share_uid" harborbackup
export PKEXEC_UID="$share_uid"
mkdir /mnt/share/cas
/tmp/harbor-transport init --repo /mnt/share/cas --allow-local
/tmp/harbor-transport send --repo /mnt/share/cas --name base --snapshot /mnt/fs/base --allow-local --experimental --retries 0
/tmp/harbor-transport send --repo /mnt/share/cas --name delta --snapshot /mnt/fs/delta --parent /mnt/fs/base --parent-archive base --allow-local --experimental --retries 0
/tmp/harbor-transport verify-stream --repo /mnt/share/cas --name delta
mkdir /mnt/fs/staging
/tmp/harbor-transport receive --repo /mnt/share/cas --name delta --staging /mnt/fs/staging --confirm
cmp /mnt/fs/work/base.bin /mnt/fs/staging/delta/base.bin
cmp /mnt/fs/work/delta.bin /mnt/fs/staging/delta/delta.bin
awk '/^MemTotal:/{print $2}' /proc/meminfo > /mnt/share/memory-kib
echo BTRFS_REAL_CHAIN_RESTORED
"""

def verify(binary, repo, trace=None):
    cmd = [str(binary), "verify-stream", "--repo", str(repo), "--name", "delta"]
    if trace is not None:
        cmd = ["strace", "-f", "-qq", "-e", "trace=openat,openat2", "-o", str(trace), *cmd]
    before = resource.getrusage(resource.RUSAGE_CHILDREN)
    start = time.monotonic()
    subprocess.run(cmd, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=90)
    after = resource.getrusage(resource.RUSAGE_CHILDREN)
    return time.monotonic() - start, after.ru_utime + after.ru_stime - before.ru_utime - before.ru_stime

def compare(repo, baseline, current, scratch):
    manifests = [json.loads((repo / "manifests" / (name + ".json")).read_text())
                 for name in ("base", "delta")]
    entries = [entry for manifest in manifests for entry in manifest["objects"]]
    reads, logical = len(entries), sum(e["zstd_size"] for e in entries)
    times = {"baseline": [], "current": []}
    binaries = {"baseline": baseline, "current": current}
    hashes = {k: hashlib.sha256(p.read_bytes()).hexdigest() for k, p in binaries.items()}
    assert hashes["baseline"] != hashes["current"], "identical binaries do not constitute a benchmark"
    for r in range(3):
        for label in (("baseline", "current") if r % 2 == 0 else ("current", "baseline")):
            times[label].append(verify(binaries[label], repo))
    observed = {}
    for label, binary in binaries.items():
        trace = scratch / (label + ".strace")
        verify(binary, repo, trace)
        observed[label] = sum(bool(re.search(r'\.zst".*\)\s+=\s+\d+\b', line))
                              for line in trace.read_text().splitlines())
    assert observed["current"] == reads, (observed, reads)
    assert observed["baseline"] == 3 * reads, (observed, reads)
    result = {
        "source": "real Btrfs protocol-2 full plus incremental, native receive verified",
        "raw_chain_bytes": sum(m["raw_size"] for m in manifests),
        "object_entries": reads,
        "baseline_sha256": hashes["baseline"],
        "current_sha256": hashes["current"],
        "baseline": {"object_opens": observed["baseline"], "logical_compressed_bytes": logical*3,
                     "median_wall_s": statistics.median(x[0] for x in times["baseline"]),
                     "median_cpu_s": statistics.median(x[1] for x in times["baseline"])},
        "current": {"object_opens": observed["current"], "logical_compressed_bytes": logical,
                    "median_wall_s": statistics.median(x[0] for x in times["current"]),
                    "median_cpu_s": statistics.median(x[1] for x in times["current"])},
        "guest_mem_kib": int((repo.parent/"memory-kib").read_text()),
    }
    print("PASS_NATIVE_VERIFY_SINGLE_PASS " + json.dumps(result, sort_keys=True), flush=True)

def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--iso", required=True, type=Path)
    parser.add_argument("--baseline", required=True, type=Path)
    parser.add_argument("--binary", default=BIN, type=Path)
    parser.add_argument("--temp-root", default=Path(tempfile.gettempdir()), type=Path)
    parser.add_argument("--accel", choices=("tcg", "kvm"), default="tcg")
    args = parser.parse_args()
    iso, baseline, binary = (p.resolve(strict=True) for p in (args.iso,args.baseline,args.binary))
    with tempfile.TemporaryDirectory(prefix="harbor-native-verify-io-", dir=args.temp_root) as tmp:
        root = Path(tmp)
        share = root/"share"
        share.mkdir()
        shutil.copy2(binary, share/"harbor-transport")
        (share/"bench.sh").write_text(GUEST)
        qemu = make_guest(root, iso, "", ram=768)
        if args.accel == "kvm":
            qemu[qemu.index("q35,accel=tcg")] = "q35,accel=kvm"
            qemu[qemu.index("qemu64")] = "host"
        guest = None
        with (root/"console.log").open("wb") as console:
            try:
                guest = start_guest(qemu, console)
                guest_command(guest, "bench.sh", "BTRFS_REAL_CHAIN_RESTORED", 200)
                guest.sendline(b"poweroff")
                guest.expect(pexpect.EOF, timeout=45)
                compare(share/"cas", baseline, binary, root)
            except BaseException:
                console.flush()
                print((root/"console.log").read_bytes()[-5000:].decode("utf8","replace"), flush=True)
                raise
            finally:
                if guest is not None and guest.isalive():
                    guest.terminate(force=True)

if __name__ == "__main__":
    main()
