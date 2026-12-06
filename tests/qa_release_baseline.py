#!/usr/bin/env python3
"""Download exact, independently SHA-256-pinned published rollback packages.

A release asset is durable, unlike a short-lived GitHub Actions artifact. An
unavailable asset, mismatched digest or different byte count fails the gate.
Only the runtime package is needed, not debug-symbol packages.
"""
import argparse
import hashlib
from pathlib import Path
import tempfile
from urllib.parse import quote
from urllib.request import Request, urlopen

RELEASE = "https://github.com/GodsQuantum/Btrfs-Harbor/releases/download/v1.0.0/"
ASSETS = {
    "arch": ("btrfs-assistant-harbor-1.0.0-1-x86_64.pkg.tar.zst",
             2360762, "d8814ebcd1ec7a0132669e4d24dde4b125489f9bb6e1cbc3565e5ae4eb7476ee"),
    "fedora44": ("btrfs-assistant-harbor-1.0.0-1.fc44.x86_64.rpm",
                 1972044, "974a6b2acc479cb0a7a98857738524ecddef236c5ab0564759958ddb0d5d7ac5"),
    "debian13": ("btrfs-assistant-harbor_1.0.0-1+deb13_amd64.deb",
                 2282444, "a2bd7454dc1de52ccf6a578175fc5396b6b4f680f0c9fb437637eafccb561b09"),
}

def fetch(platform: str, dest: Path) -> Path:
    name, expected_size, expected_hash = ASSETS[platform]
    dest.mkdir(parents=True, exist_ok=True)
    target = dest / name
    # Stage in the destination so an interrupted fetch cannot replace a valid file.
    with tempfile.TemporaryDirectory(prefix=".baseline-", dir=dest) as scratch:
        temp = Path(scratch) / name
        digest = hashlib.sha256()
        size = 0
        request = Request(RELEASE + quote(name, safe=""), headers={"User-Agent": "Harbor-release-QA"})
        with urlopen(request, timeout=60) as response, temp.open("xb") as out:
            while chunk := response.read(64 * 1024):
                size += len(chunk)
                if size > expected_size:
                    raise ValueError("Release asset larger than pinned size")
                digest.update(chunk)
                out.write(chunk)
        if size != expected_size or digest.hexdigest() != expected_hash:
            raise ValueError(f"Release baseline mismatch for {name}: {size} bytes, {digest.hexdigest()}")
        temp.replace(target)
    (dest / "SHA256SUMS").write_text(f"{expected_hash}  {name}\n")
    print(f"PASS_PINNED_RELEASE_BASELINE {platform} {name} sha256={expected_hash}", flush=True)
    return target

def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--platform", required=True, choices=sorted(ASSETS))
    parser.add_argument("--out", required=True, type=Path)
    args = parser.parse_args()
    fetch(args.platform, args.out)

if __name__ == "__main__":
    main()
