#!/usr/bin/env python3
"""A real root-squashed kernel NFS server in an isolated Alpine VM.

The client remains the disposable native systemd runner, so actual Qt,
systemd, Snapper, native filesystem and package code are exercised. No
Ganesha VFS handles, host export configuration or host NFS server needed.
"""
import argparse
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "transport/tests/vm"))
from e2e_nfs4_kernel_fault import SERVER_SCRIPT, make_guest, start_guest, guest_command

def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--iso", required=True, type=Path)
    args = parser.parse_args()
    if (os.environ.get("GITHUB_ACTIONS") != "true" or
            os.environ.get("RUNNER_ENVIRONMENT") != "github-hosted"):
        parser.error("Disposable GitHub-hosted runner required")
    uid, gid = os.getuid(), os.getgid()
    if not 1000 <= uid <= 60000 or not 1 <= gid <= 65534:
        parser.error("Expected a non-root runner identity")
    # Reserve a loopback-only high port. QEMU will fail closed if another
    # process takes this port before it is bound.
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    with tempfile.TemporaryDirectory(prefix="harbor-native-nfs-server-") as tmp:
        root = Path(tmp)
        share = root / "share"
        share.mkdir()
        script = SERVER_SCRIPT.replace("chown 1000:1000 /srv/test-export",
                                       f"chown {uid}:{gid} /srv/test-export")
        (share / "server.sh").write_text(script)
        qemu = make_guest(root, args.iso.resolve(), f",hostfwd=tcp:127.0.0.1:{port}-:2049")
        # A 384 MiB incompressible source plus temporary objects needs headroom.
        subprocess.run(["truncate", "-s", "1536M", root / "disk.raw"], check=True)
        guest = None
        with (root / "console.log").open("wb") as console:
            try:
                guest = start_guest(qemu, console)
                guest_command(guest, "server.sh", "KERNEL_NFSV4_SERVER_READY", 180)
                subprocess.run(["bash", ROOT / "tests/qa_detached_systemd_btrfs_nfs.sh"],
                               check=True, env={**os.environ, "HARBOR_QA_NFS_PORT": str(port)})
                guest.sendline(b"poweroff")
                import pexpect
                guest.expect(pexpect.EOF, timeout=60)
                print("PASS_NATIVE_SYSTEMD_WITH_ROOT_SQUASHED_KERNEL_NFS", flush=True)
            except BaseException:
                console.flush()
                print((root / "console.log").read_bytes()[-5000:].decode("utf8", "replace"),
                      flush=True)
                raise
            finally:
                if guest is not None and guest.isalive():
                    guest.terminate(force=True)

if __name__ == "__main__":
    main()
