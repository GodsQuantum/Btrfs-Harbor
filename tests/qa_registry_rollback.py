#!/usr/bin/env python3
"""Verify a format-1 interrupted job survives real native package rollback.

Only disposable registry data is created. Installed backend code is imported
for its data functions; no systemctl, mount, snapshot or transfer is invoked.
"""
import argparse
from pathlib import Path
import runpy
import sys

IDENTIFIER = "e9ae1ccd-36e6-4cdd-81e5-9341eefbe020"
COMMAND = ["harbor-transport", "send", "--repo", "/mnt/qa",
           "--machine", "QA", "--name", "test", "--snapshot", "/qa/source"]
DOCUMENT = {"version": 1, "id": IDENTIFIER, "state": "running",
            "owner_uid": 1000, "repository": "/mnt/qa", "machine": "QA",
            "source_uuid": "10e91316-632c-435f-9275-acfb760017db",
            "command": COMMAND, "attempts": 1, "bytes_read": 123}

def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--phase", choices=("prepare", "check"), required=True)
    parser.add_argument("--root", required=True, type=Path)
    parser.add_argument("--backend-dir", type=Path, default=Path("/usr/bin"))
    args = parser.parse_args()
    root = args.root.resolve()
    # Disallow any actual registry path. Prepare requires a new scratch dir.
    if root == Path("/") or Path("/var/lib/btrfs-assistant-harbor") in root.parents:
        parser.error("Use a disposable test directory, not the live registry")
    sys.path.insert(0, str(args.backend_dir.resolve()))
    backend = runpy.run_path(str(args.backend_dir / "btrfs-assistant-harbor-job"),
                             run_name="harbor_qa_registry")
    if args.phase == "prepare":
        root.mkdir(mode=0o700, parents=True, exist_ok=False)
        doc = dict(DOCUMENT)
        backend["mark_interrupted"](doc, "QA simulated interruption")
        backend["save"](root / (IDENTIFIER + ".json"), doc)
    doc = backend["load"](IDENTIFIER, root)
    assert doc["state"] == "failed" and doc["interrupted"] is True
    assert doc["command"] == COMMAND and doc["attempts"] == 1 and doc["bytes_read"] == 123
    if "reported_state" in backend:
        assert backend["reported_state"](doc, False) == "interrupted"
    print("PASS_INSTALLED_BACKEND_REGISTRY_ROLLBACK", args.phase, flush=True)

if __name__ == "__main__":
    main()
