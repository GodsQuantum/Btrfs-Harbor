import argparse
import hashlib
import json
import pathlib
import random
import re
import subprocess
import tempfile

def main():
    parser = argparse.ArgumentParser(description="Compare isolated CAS ingest builds; temp writes are syscall payload, not physical I/O.")
    parser.add_argument("--baseline", required=True, type=pathlib.Path)
    parser.add_argument("--candidate", required=True, type=pathlib.Path)
    parser.add_argument("--size-mib", type=int, default=64)
    args = parser.parse_args()
    if args.size_mib < 32 or args.size_mib > 256 or args.size_mib % 2:
        parser.error("Use an even size between 32 and 256 MiB")
    binaries = [(label, path.resolve()) for label, path in (("old", args.baseline), ("new", args.candidate))]
    hashes = [hashlib.sha256(path.read_bytes()).hexdigest() for _, path in binaries]
    if hashes[0] == hashes[1]:
        raise RuntimeError("Baseline and candidate binaries are identical")
    print(json.dumps({"binary_sha256": dict(zip(("old", "new"), hashes))}), flush=True)
    with tempfile.TemporaryDirectory(prefix="harbor-bench-") as directory:
        root = pathlib.Path(directory)
        data = root / "data"
        rng = random.Random(20261206)
        with data.open("wb") as out:
            for i in range(args.size_mib // 2):
                out.write(rng.randbytes(1024 * 1024))
                out.write(bytes([i]) * 1024 * 1024)
        expected = hashlib.sha256(data.read_bytes()).hexdigest()
        for label, binary in binaries:
            repo = root / (label + "-repo")
            repo.mkdir()
            subprocess.run([binary, "init", "--repo", repo, "--allow-local"],
                           check=True, stdout=subprocess.DEVNULL)
            for phase in ("first", "reuse1", "reuse2", "reuse3"):
                trace, timing = root / "trace", root / "time"
                result = subprocess.run(
                    ["/usr/bin/time", "-v", "-o", timing, "strace", "-f", "-yy", "-s", "0",
                     "-e", "trace=write,writev,pwrite64", "-o", trace, binary,
                     "ingest-file", "--repo", repo, "--name", phase, "--file", data,
                     "--experimental", "--allow-local"], check=True, capture_output=True, text=True)
                count = total = 0
                for line in trace.read_text().splitlines():
                    if ".harbor-temp-" in line:
                        match = re.search(r"= (\d+)\s*$", line)
                        if match:
                            count += 1
                            total += int(match.group(1))
                perf = {}
                for line in timing.read_text().splitlines():
                    for key in ("User time (seconds)", "System time (seconds)",
                                "Maximum resident set size (kbytes)",
                                "Elapsed (wall clock) time (h:mm:ss or m:ss)"):
                        if key in line:
                            perf[key] = line.split(key + ":", 1)[1].strip()
                ingest = json.loads(result.stdout)
                if ingest["stream_sha256"] != expected:
                    raise RuntimeError("Unexpected stream digest")
                print(json.dumps(dict(engine=label, phase=phase, source_bytes=data.stat().st_size,
                      temp_write_bytes=total, temp_write_calls=count, perf=perf, ingest=ingest),
                      sort_keys=True), flush=True)
            subprocess.run([binary, "verify", "--repo", repo, "--name", "reuse3"],
                           check=True, stdout=subprocess.DEVNULL)

if __name__ == "__main__":
    main()
