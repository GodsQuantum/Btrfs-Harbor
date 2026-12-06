#!/usr/bin/env python3
"""Real two-boot systemd guard test; NoCloud/serial, no SSH or network access.

Use a disposable QEMU snapshot of a Linux cloud image with cloud-init,
systemd and Python 3. No host files, devices, mounts or services are installed.
The test refuses an existing Harbor registry or binary inside the guest.
"""
import argparse
import base64
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import tarfile
import tempfile
import time
import uuid

PROJECT = Path(__file__).resolve().parents[3]
STAGE = r'''#!/bin/bash
set -Eeuo pipefail
exec >/dev/ttyS0 2>&1
trap 'rc=$?; echo "HARBOR_BOOT_QA_ERROR rc=$rc line=$LINENO"; exit "$rc"' ERR
test "$(systemd-detect-virt)" = kvm || test "$(systemd-detect-virt)" = qemu
QA=/var/lib/harbor-native-qa
test -f "$QA/.fixture"
cd "$QA"
old=e9ae1ccd-36e6-4cdd-81e5-9341eefbe020
modern=a9ae1ccd-36e6-4cdd-81e5-9341eefbe020
doneid=b9ae1ccd-36e6-4cdd-81e5-9341eefbe020
unit() { printf 'btrfs-assistant-harbor-job@%s.service' "$1"; }
if [[ ! -f "$QA/first-boot" ]]; then
    test ! -e /var/lib/btrfs-assistant-harbor/manual-jobs
    test ! -e /usr/bin/harbor-transport
    test ! -e /usr/bin/btrfs-assistant-harbor-job
    install -m755 manual_jobs.py /usr/bin/btrfs-assistant-harbor-job
    install -m644 cas_schedule.py /usr/bin/cas_schedule.py
    install -m755 progress_status.py /usr/bin/btrfs-assistant-harbor-progress
    install -m644 btrfs-assistant-harbor-job@.service btrfs-assistant-harbor-progress.service /etc/systemd/system/
    printf '#!/bin/sh\necho unexpected > /var/lib/harbor-native-qa/producer-executed\nexit 97\n' >/usr/bin/harbor-transport
    chmod 755 /usr/bin/harbor-transport
    python3 - <<'GUEST_FIXTURE_PY'
import runpy, sys, time
sys.path.insert(0,"/usr/bin")
j=runpy.run_path("/usr/bin/btrfs-assistant-harbor-job",run_name="qa")
j["check_store"]()
for i,state in [("e9ae1ccd-36e6-4cdd-81e5-9341eefbe020","queued"),
                ("a9ae1ccd-36e6-4cdd-81e5-9341eefbe020","queued"),
                ("b9ae1ccd-36e6-4cdd-81e5-9341eefbe020","completed")]:
    doc=dict(version=1,id=i,state=state,created=time.time(),owner_uid=1000,
             repository="/mnt/harbor-qa-absent",machine="QA",
             source_uuid="10e91316-632c-435f-9275-acfb760017db",parent_uuid=None,
             bytes_read=0,attempts=0,launch_boot=j["boot_id"](),
             command=["harbor-transport","send","--repo","/mnt/harbor-qa-absent",
                      "--name","qa-boot-guard","--machine","QA","--snapshot","/qa/absent",
                      "--experimental","--retries","8"])
    if state=="completed": doc.pop("launch_boot")
    j["save"](j["ROOT"]/(i+".json"),doc)
GUEST_FIXTURE_PY
    # Deliberately retain one pre-upgrade boot link. Real boot, not a
    # simulated boot_id. An old OnSuccess hook is represented by a marker.
    printf '[Service]\nType=oneshot\nExecStart=/usr/bin/touch /var/lib/harbor-native-qa/success-hook-ran\n' > /etc/systemd/system/harbor-qa-success-marker.service
    for id in "$old" "$modern" "$doneid"; do
        mkdir -p "/etc/systemd/system/$(unit "$id").d"
        printf '[Unit]\nOnSuccess=harbor-qa-success-marker.service\n' > "/etc/systemd/system/$(unit "$id").d/90-qa-hook.conf"
    done
    # Even a locally retained on-failure override must not restart a refusal.
    printf '[Service]\nRestart=on-failure\nRestartSec=1s\n' > "/etc/systemd/system/$(unit "$old").d/91-qa-restart.conf"
    # Load the new unit definitions before adding the legacy link. Do not
    # reload after linking: it is intended to be read by the next real boot.
    systemctl daemon-reload
    mkdir -p /etc/systemd/system/multi-user.target.wants
    ln -s /etc/systemd/system/btrfs-assistant-harbor-job@.service "/etc/systemd/system/multi-user.target.wants/$(unit "$old")"
    test "$(systemctl is-enabled "$(unit "$old")")" = enabled
    test "$(systemctl show "$(unit "$modern")" -p ActiveState --value)" = inactive
    cat /proc/sys/kernel/random/boot_id > "$QA/first-boot"
    sync
    echo "PASS_NATIVE_FIRST_BOOT $(cat "$QA/first-boot")"
    systemctl reboot --no-block
    exit 0
fi
test "$(cat /proc/sys/kernel/random/boot_id)" != "$(cat "$QA/first-boot")"
echo "PASS_NATIVE_SECOND_BOOT $(cat /proc/sys/kernel/random/boot_id)"
check_refused() {
    local u="$1"
    for _ in $(seq 1 60); do
        if [[ "$(systemctl show "$u" -p ActiveState --value)" == failed ]] && [[ "$(systemctl show "$u" -p ExecMainStatus --value)" == 75 ]]; then
            break
        fi
        sleep 1
    done
    test "$(systemctl show "$u" -p ActiveState --value)" = failed
    test "$(systemctl show "$u" -p Result --value)" = exit-code
    test "$(systemctl show "$u" -p ExecMainStatus --value)" = 75
    test "$(systemctl show "$u" -p NRestarts --value)" = 0
    test ! -e "$QA/success-hook-ran"
    test ! -e "$QA/producer-executed"
}
check_refused "$(unit "$old")"
test ! -L "/etc/systemd/system/multi-user.target.wants/$(unit "$old")"
test "$(systemctl show "$(unit "$modern")" -p ActiveState --value)" = inactive
test "$(systemctl show "$(unit "$modern")" -p Nice --value)" = 10
test "$(systemctl show "$(unit "$modern")" -p IOWeight --value)" = 10
test "$(systemctl show "$(unit "$modern")" -p CPUWeight --value)" = 25
echo PASS_LEGACY_BOOT_LINK_REMOVED_NO_RESTART_NO_SUCCESS_HOOK
echo PASS_STATIC_MANUAL_UNIT_NOT_STARTED_AND_NATIVE_WEIGHTS
for id in "$modern" "$doneid"; do
    systemctl start "$(unit "$id")" || true
    check_refused "$(unit "$id")"
done
python3 - <<'GUEST_VERIFY_PY'
import runpy,sys
sys.path.insert(0,"/usr/bin")
j=runpy.run_path("/usr/bin/btrfs-assistant-harbor-job",run_name="qa")
for i in ("e9ae1ccd-36e6-4cdd-81e5-9341eefbe020","a9ae1ccd-36e6-4cdd-81e5-9341eefbe020"):
    d=j["load"](i)
    assert d["state"]=="failed" and d.get("interrupted") is True,d
    assert d["attempts"]==0 and "launch_boot" not in d,d
    assert d["last_error"]=="Previous producer stopped; explicit resume required",d
    assert j["reported_state"](d,False)=="interrupted",d
d=j["load"]("b9ae1ccd-36e6-4cdd-81e5-9341eefbe020")
assert d["state"]=="completed" and d["attempts"]==0,d
GUEST_VERIFY_PY
test ! -e "$QA/success-hook-ran"
test ! -e "$QA/producer-executed"
echo PASS_DIRECT_STALE_AND_COMPLETED_START_REFUSED
echo HARBOR_BOOT_QA_PASS
systemctl poweroff --no-block
'''

def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--image", required=True, type=Path)
    parser.add_argument("--iso-tool", default="genisoimage")
    parser.add_argument("--firmware-code", type=Path, default=Path("/usr/share/OVMF/OVMF_CODE_4M.fd"))
    parser.add_argument("--firmware-vars", type=Path, default=Path("/usr/share/OVMF/OVMF_VARS_4M.fd"))
    parser.add_argument("--memory", type=int, default=1024)
    parser.add_argument("--accel", choices=("kvm", "tcg"), default="kvm")
    args = parser.parse_args()
    if os.getuid() == 0:
        parser.error("Run as unprivileged user")
    image = args.image.resolve(strict=True)
    before = image.stat()
    payload = io.BytesIO()
    with tarfile.open(fileobj=payload, mode="w:gz") as tar:
        for relative in (
            "backend/manual_jobs.py", "backend/cas_schedule.py", "backend/progress_status.py",
            "packaging/systemd/btrfs-assistant-harbor-job@.service",
            "packaging/systemd/btrfs-assistant-harbor-progress.service",
        ):
            file = PROJECT / relative
            tar.add(file, arcname=file.name)
        data = STAGE.encode()
        info = tarfile.TarInfo("stage.sh")
        info.size = len(data)
        info.mode = 0o700
        tar.addfile(info, io.BytesIO(data))
    blob = base64.b64encode(payload.getvalue()).decode()
    boot = (
        "set -eu; "
        "test \"$(systemd-detect-virt)\" = kvm || test \"$(systemd-detect-virt)\" = qemu; "
        "qa=/var/lib/harbor-native-qa; "
        "mkdir -p \"$qa\"; chmod 700 \"$qa\"; "
        "if test ! -f \"$qa/.fixture\"; then "
        f"printf '%s' '{blob}' | base64 -d | tar -xz -C \"$qa\"; "
        "touch \"$qa/.fixture\"; fi; "
        "systemd-run --no-block --unit=harbor-qa-stage "
        "/usr/bin/bash \"$qa/stage.sh\""
    )
    with tempfile.TemporaryDirectory(prefix="harbor-native-boot-") as tmp:
        root = Path(tmp)
        # Only the bootcmd module is needed; no accounts, ssh or upgrades.
        (root / "user-data").write_text("#cloud-config\n" + json.dumps({
            "cloud_init_modules": ["bootcmd"],
            "cloud_config_modules": [],
            "cloud_final_modules": [],
            "bootcmd": [["/usr/bin/bash", "-c", boot]],
        }) + "\n")
        (root / "meta-data").write_text(
            "instance-id: harbor-qa-" + uuid.uuid4().hex + "\nlocal-hostname: harbor-native-qa\n")
        subprocess.run([args.iso_tool, "-quiet", "-output", str(root / "seed.iso"),
                        "-volid", "cidata", "-joliet", "-rock",
                        str(root / "user-data"), str(root / "meta-data")], check=True)
        shutil.copyfile(args.firmware_vars, root / "vars.fd")
        serial = root / "serial.log"
        qemu = [
            "qemu-system-x86_64", "-machine", "q35,accel=" + args.accel,
            "-cpu", "host" if args.accel == "kvm" else "qemu64",
            "-m", str(args.memory), "-smp", "1",
            "-drive", f"if=pflash,format=raw,unit=0,readonly=on,file={args.firmware_code}",
            "-drive", f"if=pflash,format=raw,unit=1,file={root/'vars.fd'}",
            "-drive", f"file={image},format=qcow2,if=virtio,snapshot=on",
            "-drive", f"file={root/'seed.iso'},media=cdrom,format=raw,readonly=on",
            "-nic", "user,model=virtio,restrict=on",
            "-display", "none", "-monitor", "none", "-serial", f"file:{serial}",
        ]
        with (root / "qemu.log").open("wb") as log:
            proc = subprocess.Popen(qemu, stdout=log, stderr=subprocess.STDOUT,
                                    env={**os.environ, "TMPDIR": str(root)})
            try:
                deadline = time.monotonic() + 240
                while time.monotonic() < deadline and proc.poll() is None:
                    text = serial.read_text(errors="replace") if serial.exists() else ""
                    if "HARBOR_BOOT_QA_ERROR" in text:
                        raise RuntimeError("Native boot guard failed")
                    if "HARBOR_BOOT_QA_PASS" in text:
                        proc.wait(timeout=45)
                        break
                    time.sleep(2)
                text = serial.read_text(errors="replace") if serial.exists() else ""
                for line in text.splitlines():
                    if line.startswith(("PASS_", "HARBOR_BOOT_QA_")):
                        print(line, flush=True)
                if proc.returncode != 0 or "HARBOR_BOOT_QA_PASS" not in text:
                    raise RuntimeError("Guest did not finish both boot phases")
            except BaseException:
                for file in (serial, root / "qemu.log"):
                    if file.exists():
                        print(file.name, file.read_bytes()[-8000:].decode("utf8", "replace"), flush=True)
                raise
            finally:
                if proc.poll() is None:
                    proc.terminate()
                    try:
                        proc.wait(timeout=10)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                        proc.wait()
    after = image.stat()
    assert (after.st_size, after.st_mtime_ns) == (before.st_size, before.st_mtime_ns)
    print("PASS_NATIVE_BOOT_SOURCE_IMAGE_UNCHANGED", flush=True)

if __name__ == "__main__":
    main()
