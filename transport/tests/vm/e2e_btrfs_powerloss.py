#!/usr/bin/env python3
"""Abrupt power loss at three source-stream positions, on disposable QEMU disks.

The guest kernel is really killed and booted again. The repository persists on
the isolated 9p lab share. No production disk, mount, service or host job is
modified. This tests explicit source regeneration, NOT source-offset resume.
"""
import argparse
import json
import pathlib
import re
import shutil
import signal
import tempfile
import time

import pexpect
from e2e_alpine_btrfs import BIN
from e2e_nfs4_kernel_fault import make_guest, start_guest, guest_command

BOOT = r"""#!/bin/sh
set -eu
ip link set eth0 up
udhcpc -i eth0 -q
echo https://dl-cdn.alpinelinux.org/alpine/v3.23/main > /etc/apk/repositories
echo https://dl-cdn.alpinelinux.org/alpine/v3.23/community >> /etc/apk/repositories
apk add --no-cache btrfs-progs coreutils pv >/tmp/apk.log
share_uid="$(stat -c %u /mnt/share)"
test "$share_uid" -ge 1000 && test "$share_uid" -le 60000
adduser -D -u "$share_uid" harborbackup
echo "QA_SHARED_UID=$share_uid"
cp /mnt/share/harbor-transport /tmp/harbor-transport
chmod 700 /tmp/harbor-transport
mkdir -p /mnt/fs
echo POWERLOSS_BOOT_READY
"""

SETUP = r"""#!/bin/sh
set -eu
mkfs.btrfs -fq /dev/vda
mount -t btrfs /dev/vda /mnt/fs
btrfs subvolume create /mnt/fs/work
echo baseline > /mnt/fs/work/metadata.txt
sync
btrfs subvolume snapshot -r /mnt/fs/work /mnt/fs/base
dd if=/dev/urandom of=/mnt/fs/work/data.bin bs=1M count=96 status=none
echo updated > /mnt/fs/work/metadata.txt
sync
btrfs subvolume snapshot -r /mnt/fs/work /mnt/fs/next
sync
btrfs send --proto 2 -p /mnt/fs/base /mnt/fs/next | wc -c > /mnt/share/fixture-stream-size
echo POWERLOSS_SOURCE_READY
"""

PREPARE = r"""#!/bin/sh
set -eu
case "$1" in 10|50|90) ;; *) exit 2 ;; esac
export PKEXEC_UID="$(stat -c %u /mnt/share)"
repo="/mnt/share/cas-$1"
mkdir "$repo"
/tmp/harbor-transport init --repo "$repo" --allow-local
/tmp/harbor-transport send --repo "$repo" --name base --snapshot /mnt/fs/base --allow-local --experimental --retries 0
mkdir -p /tmp/harbor-test-bin
export HARBOR_TEST_REAL_BTRFS="$(command -v btrfs)"
cat > /tmp/harbor-test-bin/btrfs <<'WRAPPER'
#!/bin/sh
set -o pipefail
if [ "$1" = send ]; then
    "$HARBOR_TEST_REAL_BTRFS" "$@" | pv -q -L 4m
else
    exec "$HARBOR_TEST_REAL_BTRFS" "$@"
fi
WRAPPER
chmod 700 /tmp/harbor-test-bin/btrfs
export PATH="/tmp/harbor-test-bin:$PATH"
echo POWERLOSS_SEND_READY
/tmp/harbor-transport send --repo "$repo" --name next --snapshot /mnt/fs/next --parent /mnt/fs/base --parent-archive base --allow-local --experimental --retries 0 > "/mnt/share/cut-$1.log" 2>&1
echo UNEXPECTED_SEND_COMPLETION > "/mnt/share/cut-$1.finished"
"""

RECOVER = r"""#!/bin/sh
set -eu
case "$1" in 10|50|90) ;; *) exit 2 ;; esac
export PKEXEC_UID="$(stat -c %u /mnt/share)"
repo="/mnt/share/cas-$1"
mount -t btrfs /dev/vda /mnt/fs
test ! -e "$repo/manifests/next.json"
/tmp/harbor-transport verify-stream --repo "$repo" --name base
/tmp/harbor-transport send --repo "$repo" --name next --snapshot /mnt/fs/next --parent /mnt/fs/base --parent-archive base --allow-local --experimental --retries 0 > "/mnt/share/resume-$1.log" 2>&1
cat "/mnt/share/resume-$1.log"
/tmp/harbor-transport verify-stream --repo "$repo" --name next
mkdir "/mnt/fs/recovery-$1"
/tmp/harbor-transport receive --repo "$repo" --name next --staging "/mnt/fs/recovery-$1" --confirm
cmp /mnt/fs/next/data.bin "/mnt/fs/recovery-$1/next/data.bin"
cmp /mnt/fs/next/metadata.txt "/mnt/fs/recovery-$1/next/metadata.txt"
/tmp/harbor-transport verify-stream --repo "$repo" --name base
echo POWERLOSS_EXPLICIT_RETRY_VERIFIED
"""

def guest_with_argument(guest, name, percent, marker, timeout):
    guest.sendline(f"sh /mnt/share/{name}.sh {percent}; echo CASE_RETURNED".encode())
    outcome = guest.expect([marker.encode(), b"CASE_RETURNED"], timeout=timeout)
    if outcome != 0:
        raise RuntimeError(f"case {percent} failed: {name}")
    guest.expect(b"CASE_RETURNED", timeout=30)
    guest.expect(b"localhost:~#", timeout=20)

def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--iso", required=True, type=pathlib.Path)
    parser.add_argument("--binary", default=BIN, type=pathlib.Path)
    args = parser.parse_args()
    iso, binary = args.iso.resolve(), args.binary.resolve()
    with tempfile.TemporaryDirectory(prefix="harbor-powerloss-") as temp:
        root = pathlib.Path(temp)
        share = root / "share"
        share.mkdir()
        shutil.copy2(binary, share / "harbor-transport")
        for name, script in (("boot", BOOT), ("setup", SETUP), ("prepare", PREPARE), ("recover", RECOVER)):
            (share / f"{name}.sh").write_text(script)
        # One disk is created here. All later boots use exactly the same disk.
        qemu = make_guest(root, iso, "", ram=768)
        guest = None
        with (root / "console.log").open("wb") as console:
            try:
                guest = start_guest(qemu, console)
                guest_command(guest, "boot.sh", "POWERLOSS_BOOT_READY", 120)
                guest_command(guest, "setup.sh", "POWERLOSS_SOURCE_READY", 120)
                expected = int((share / "fixture-stream-size").read_text())
                for percent in (10, 50, 90):
                    guest.sendline(f"sh /mnt/share/prepare.sh {percent}".encode())
                    guest.expect(b"POWERLOSS_SEND_READY", timeout=70)
                    progress = share / f"cut-{percent}.log"
                    deadline = time.monotonic() + 100
                    consumed = 0
                    while time.monotonic() < deadline:
                        if (share / f"cut-{percent}.finished").exists():
                            raise RuntimeError("Producer completed before the intended power cut")
                        if progress.exists():
                            matches = re.findall(r"HARBOR_PROGRESS_BYTES=(\d+)", progress.read_text())
                            if matches:
                                consumed = int(matches[-1])
                        if consumed >= expected * percent / 100:
                            break
                        time.sleep(.1)
                    else:
                        raise RuntimeError("Source progress did not reach power-cut threshold")
                    archive = share / f"cas-{percent}/manifests/next.json"
                    if archive.exists() or consumed >= expected:
                        raise RuntimeError("Cannot claim interruption before completed stream")
                    guest.kill(signal.SIGKILL)
                    guest.expect(pexpect.EOF, timeout=30)
                    guest.close()
                    print(f"FAULT power loss at target={percent}% observed={consumed}/{expected} bytes", flush=True)
                    if archive.exists():
                        raise RuntimeError("Partial stream unexpectedly committed")
                    guest = start_guest(qemu, console)
                    guest_command(guest, "boot.sh", "POWERLOSS_BOOT_READY", 120)
                    guest_with_argument(guest, "recover", percent, "POWERLOSS_EXPLICIT_RETRY_VERIFIED", 160)
                    lines = (share / f"resume-{percent}.log").read_text().splitlines()
                    result = json.loads(next(line for line in reversed(lines) if line.startswith("{")))
                    reads = max(int(match) for line in lines for match in re.findall(r"HARBOR_PROGRESS_BYTES=(\d+)", line))
                    print(json.dumps({"target_percent": percent, "bytes_before_powerloss": consumed,
                                      "bytes_read_after_explicit_retry": reads, "result": result}), flush=True)
                    print(f"PASS POWERLOSS_{percent}_NATIVE_RESTORE", flush=True)
                guest.sendline(b"poweroff")
                guest.expect(pexpect.EOF, timeout=45)
                print("PASS THREE_REAL_GUEST_POWER_LOSSES", flush=True)
            except BaseException:
                console.flush()
                print((root / "console.log").read_bytes()[-5000:].decode("utf8", "replace"), flush=True)
                for path in sorted(share.glob("cut-*.log")) + sorted(share.glob("resume-*.log")):
                    print(path.name, path.read_text()[-2000:], flush=True)
                raise
            finally:
                if guest is not None and guest.isalive():
                    guest.terminate(force=True)

if __name__ == "__main__":
    main()
