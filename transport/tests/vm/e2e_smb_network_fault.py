#!/usr/bin/env python3
"""Real SMB3 fault/reconnection in two disposable unprivileged QEMU guests.

No Docker image, fixed host data directory, production mount, or host Samba
configuration is used. A loopback-only high port forwards to the guest server.
"""
import argparse
import os
import pathlib
import shutil
import signal
import tempfile
import time

import pexpect
from e2e_alpine_btrfs import BIN
from e2e_nfs4_kernel_fault import make_guest, start_guest, guest_command, count_objects

SERVER_SCRIPT = r"""#!/bin/sh
set -eu
ip link set eth0 up
udhcpc -i eth0 -q
echo https://dl-cdn.alpinelinux.org/alpine/v3.23/main > /etc/apk/repositories
apk add --no-cache samba e2fsprogs coreutils >/tmp/apk.log
mkfs.ext4 -q -F /dev/vda
mkdir -p /srv/test-export
mount -t ext4 /dev/vda /srv/test-export
adduser -D -u 1000 lab
chown lab:lab /srv/test-export
printf '%s\n%s\n' harboronly123 harboronly123 | smbpasswd -a -s lab
cat > /etc/samba/smb.conf <<'CONF'
[global]
server role = standalone server
security = user
server min protocol = SMB3_00
smb ports = 445
map to guest = Never
[backup]
path = /srv/test-export
read only = no
valid users = lab
CONF
testparm -s >/tmp/testparm.log
smbd -D
(
 while :; do
  find /srv/test-export/cas/objects -type f -name '*.zst' 2>/dev/null | wc -l > /mnt/share/object-count.txt
  sleep 0.2
 done
) >/tmp/count.log 2>&1 &
echo SMB_SERVER_READY
"""

BOOT=r"""#!/bin/sh
set -eu
ip link set eth0 up
udhcpc -i eth0 -q
echo https://dl-cdn.alpinelinux.org/alpine/v3.23/main > /etc/apk/repositories
apk add --no-cache btrfs-progs coreutils cifs-utils attr iproute2 >/tmp/apk.log
# Host 9p share was mounted during VM bootstrap by the orchestrator.
test -f /mnt/share/harbor-transport
mkdir -p /mnt/smb
mount -t cifs //10.0.2.2/backup /mnt/smb -o username=lab,password=harboronly123,vers=3.1.1,port=1445,uid=1000,gid=1000,noperm,file_mode=0777,dir_mode=0777,cache=none,soft,echo_interval=1 || { dmesg | tail -40; exit 1; }
grep -qs " /mnt/smb cifs " /proc/mounts
mkdir -p /mnt/smb/cas
cp /mnt/share/harbor-transport /tmp/harbor-transport
chmod 700 /tmp/harbor-transport
adduser -D -u 1000 harborbackup
export PKEXEC_UID=1000
/tmp/harbor-transport init --repo /mnt/smb/cas
mkfs.btrfs -fq /dev/vda
mkdir -p /mnt/fs
mount -t btrfs /dev/vda /mnt/fs
btrfs subvolume create /mnt/fs/work
mkdir -p /mnt/fs/work/docs
echo original > /mnt/fs/work/docs/test.txt
dd if=/dev/urandom of=/mnt/fs/work/payload bs=1M count=8 status=none
sync
btrfs subvolume snapshot -r /mnt/fs/work /mnt/fs/base
/tmp/harbor-transport send --repo /mnt/smb/cas --name base --snapshot /mnt/fs/base --experimental --retries 2
test "$(stat -c %u /mnt/smb/cas/manifests/base.json)" = 1000
echo changed > /mnt/fs/work/docs/test.txt
dd if=/dev/urandom of=/mnt/fs/work/big bs=1M count=64 status=none
sync
btrfs subvolume snapshot -r /mnt/fs/work /mnt/fs/next
/tmp/harbor-transport verify-stream --repo /mnt/smb/cas --name base
echo SMB_BASELINE_OK
"""
RUN=r"""#!/bin/sh
set -eu
export PKEXEC_UID=1000
set +e
timeout 180 /tmp/harbor-transport send --repo /mnt/smb/cas --name next --snapshot /mnt/fs/next --parent /mnt/fs/base --parent-archive base --experimental --retries 7 > /mnt/share/smb-transfer-result.log 2>&1
result=$?
set -e
cat /mnt/share/smb-transfer-result.log
if [ "$result" -ne 0 ]; then echo SMB_FAULT_TRANSFER_FAILED_$result; exit "$result"; fi
/tmp/harbor-transport verify-stream --repo /mnt/smb/cas --name next
mkdir -p /mnt/fs/received
/tmp/harbor-transport receive --repo /mnt/smb/cas --name next --staging /mnt/fs/received --confirm
cmp /mnt/fs/work/docs/test.txt /mnt/fs/received/next/docs/test.txt
cmp /mnt/fs/work/big /mnt/fs/received/next/big
test "$(stat -c %u /mnt/smb/cas/manifests/next.json)" = 1000
echo SMB_RECOVERY_DATA_MATCH
"""

MID_PREPARE = r"""#!/bin/sh
set -eu
dd if=/dev/urandom of=/mnt/fs/work/payload-midstream bs=1M count=128 status=none
echo "third version for in-flight stop" > /mnt/fs/work/docs/test.txt
sync
btrfs subvolume snapshot -r /mnt/fs/work /mnt/fs/mid
echo MID_PREPARED
"""

MID_RUN = r"""#!/bin/sh
set -eu
export PKEXEC_UID=1000
mkdir -p /tmp/harbor-test-bin
export HARBOR_TEST_REAL_BTRFS="$(command -v btrfs)"
test -x "$HARBOR_TEST_REAL_BTRFS"
cat > /tmp/harbor-test-bin/btrfs <<'WRAPPER'
#!/bin/sh
if [ "$1" = send ]; then
    printf '%s\n' "$$" >> /mnt/share/mid-producer-pids
fi
exec "$HARBOR_TEST_REAL_BTRFS" "$@"
WRAPPER
chmod 700 /tmp/harbor-test-bin/btrfs
export PATH="/tmp/harbor-test-bin:$PATH"
set +e
timeout 240 /tmp/harbor-transport send --repo /mnt/smb/cas --name mid --snapshot /mnt/fs/mid --parent /mnt/fs/next --parent-archive next --experimental --retries 7 > /mnt/share/smb-mid-result.log 2>&1
status=$?
set -e
echo "$status" > /mnt/share/smb-mid-exit
cat /mnt/share/smb-mid-result.log
if [ "$status" -ne 0 ]; then echo SMB_MID_FAILED_$status; exit "$status"; fi
test "$(wc -l < /mnt/share/mid-producer-pids)" = 1
/tmp/harbor-transport verify-stream --repo /mnt/smb/cas --name mid
mkdir -p /mnt/fs/mid-received
/tmp/harbor-transport receive --repo /mnt/smb/cas --name mid --staging /mnt/fs/mid-received --confirm
cmp /mnt/fs/work/docs/test.txt /mnt/fs/mid-received/mid/docs/test.txt
cmp /mnt/fs/work/payload-midstream /mnt/fs/mid-received/mid/payload-midstream
test "$(stat -c %u /mnt/smb/cas/manifests/mid.json)" = 1000
echo SMB_MIDSTREAM_RECOVERED_AND_DATA_MATCH
"""


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--iso", required=True, type=pathlib.Path)
    parser.add_argument("--binary", default=BIN, type=pathlib.Path)
    parser.add_argument("--accel", choices=("tcg", "kvm"), default="tcg")
    args = parser.parse_args()
    def guest_args(*values, **kwargs):
        command = make_guest(*values, **kwargs)
        if args.accel == "kvm":
            command[command.index("q35,accel=tcg")] = "q35,accel=kvm"
            command[command.index("qemu64")] = "host"
        return command
    iso, binary = args.iso.resolve(), args.binary.resolve()
    assert iso.is_file() and binary.is_file()
    with tempfile.TemporaryDirectory(prefix="harbor-smb-fault-") as tmp:
        base = pathlib.Path(tmp)
        s, c = base / "server", base / "client"
        for root in (s, c):
            (root / "share").mkdir(parents=True)
        shutil.copy2(binary, c / "share/harbor-transport")
        (s / "share/server.sh").write_text(SERVER_SCRIPT)
        for name, script in (("boot", BOOT), ("fault", RUN), ("midprep", MID_PREPARE), ("midrun", MID_RUN)):
            (c / f"share/{name}.sh").write_text(script)
        server = client = None
        paused = False
        with (s / "console.log").open("wb") as sf, (c / "console.log").open("wb") as cf:
            try:
                server = start_guest(guest_args(s, iso, ",hostfwd=tcp:127.0.0.1:1445-:445", ram=768), sf)
                guest_command(server, "server.sh", "SMB_SERVER_READY", 180)
                client = start_guest(guest_args(c, iso, "", ram=1024), cf)
                guest_command(client, "boot.sh", "SMB_BASELINE_OK", 220)
                os.kill(server.pid, signal.SIGSTOP)
                paused = True
                client.sendline(b"sh /mnt/share/fault.sh; echo FIRST_DONE")
                print("FAULT SMB server frozen before send", flush=True)
                time.sleep(6)
                os.kill(server.pid, signal.SIGCONT)
                paused = False
                outcome = client.expect([b"SMB_RECOVERY_DATA_MATCH",
                                         rb"SMB_FAULT_TRANSFER_FAILED_[0-9]+", b"FIRST_DONE"], timeout=300)
                if outcome != 0:
                    raise RuntimeError("SMB pre-send recovery or verified restoration failed")
                client.expect(b"FIRST_DONE", timeout=40)
                client.expect(b"localhost:~#", timeout=20)
                print("PASS SMB3 PRE-SEND OUTAGE AND RESTORE", flush=True)
                guest_command(client, "midprep.sh", "MID_PREPARED", 130)
                client.sendline(b"modprobe sch_tbf || :; tc qdisc replace dev eth0 root tbf rate 25mbit burst 128kb latency 500ms && echo THROTTLED")
                client.expect(b"THROTTLED", timeout=35)
                client.expect(b"localhost:~#", timeout=20)
                before = count_objects(s / "share/object-count.txt")
                client.sendline(b"sh /mnt/share/midrun.sh; echo MID_DONE")
                deadline = time.monotonic() + 120
                while time.monotonic() < deadline:
                    if count_objects(s / "share/object-count.txt") >= before + 3:
                        break
                    if (c / "share/smb-mid-exit").exists():
                        raise RuntimeError("SMB mid-send exited before fault")
                    time.sleep(.2)
                else:
                    raise RuntimeError("SMB mid-send did not persist 3 new objects")
                os.kill(server.pid, signal.SIGSTOP)
                paused = True
                print("FAULT SMB3 MID-STREAM SERVER FROZEN", flush=True)
                time.sleep(6)
                os.kill(server.pid, signal.SIGCONT)
                paused = False
                outcome = client.expect([b"SMB_MIDSTREAM_RECOVERED_AND_DATA_MATCH",
                                         rb"SMB_MID_FAILED_[0-9]+", b"MID_DONE"], timeout=360)
                if outcome != 0:
                    raise RuntimeError("SMB midstream transfer or verified restoration failed")
                client.expect(b"MID_DONE", timeout=40)
                client.expect(b"localhost:~#", timeout=20)
                print("PASS SMB3 SINGLE BTRFS PRODUCER PID", (c / "share/mid-producer-pids").read_text().strip(), flush=True)
                print("SMB3 RESULT", (c / "share/smb-mid-result.log").read_text()[-2000:], flush=True)
                for guest in (client, server):
                    guest.sendline(b"poweroff")
                    guest.expect(pexpect.EOF, timeout=45)
            except BaseException:
                sf.flush()
                cf.flush()
                for path in (s / "console.log", c / "console.log", c / "share/smb-transfer-result.log", c / "share/smb-mid-result.log"):
                    if path.exists():
                        print(path.name, path.read_bytes()[-4000:].decode("utf8", "replace"), flush=True)
                raise
            finally:
                if paused and server is not None:
                    os.kill(server.pid, signal.SIGCONT)
                for guest in (client, server):
                    if guest is not None and guest.isalive():
                        guest.terminate(force=True)

if __name__ == "__main__":
    main()
