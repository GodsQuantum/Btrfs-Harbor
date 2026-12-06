# Resilient send — candidate qualification, 2026-12-06

Baseline: public main `c5b8e3033593a5caedcc79422aa26f2a58b64602`. Candidate only; no new production release or deployment. All tests use disposable fixtures. Existing archive and profile formats remain readable; no production archives are touched.

## Evidence

| Gate | Result |
|---|---|
| Rust release tests (all targets) | 61 passed; rustfmt and strict Clippy passed |
| Python | 179 passed (includes explicit resume, migrations, window expiry, owner identity, parent selection and batched service-state queries) |
| Qt build and CTest | 8/8; real CAS GUI cancellation/retry included in separate smoke run, 20 passed, 3 fixture-dependent skips |
| FR and zh-CN translation coverage | 500/500 each; no missing placeholders |
| Real isolated Btrfs full/incremental receive | PASS: bytes, permission, symlink, hardlink, xattr, ACL, sparse allocation, reflink physical-extent sharing, separate nested subvolume |
| Real isolated Btrfs refusal and recovery | PASS: corrupt object, missing parent, parent-protected local GC, staged restore, multi-volume |
| Injected destination EIO | PASS at 10%, 50%, 90% logical reader positions: same non-seekable reader, exact restored bytes |
| Real kernel NFSv4 | PASS: full + incremental; server frozen for 6 s after 3 new objects, original single producer consumed 117,473,366 bytes, restored files exact; unmounted destination fails closed. Kernel absorbed this outage (zero application-level retries); injected EIO tests cover application retries separately. |
| Real SMB3.1.1 | PASS: pre-send outage and live 6 s server freeze; one actual application retry, one Btrfs producer, 134,264,602 source bytes; native verification and byte-exact receive. |
| Full destination | PASS: real ENOSPC in a 12 MiB disposable tmpfs; no incomplete manifest, existing archive verified; enlarged destination and explicit retry restored data exactly |
| Static x86-64 musl transport | Built and exercised in real Alpine guest |
| Debian-format preview package | Built on Qt 6.11.2; SHA-256 `9c7fd99808ed123cfbc31525100eff99789a0db8510efed7462b09ad7f142fe8`; structural inspection only, not a distro-native lifecycle qualification |

## Abrupt guest power loss and explicit recovery

PASS: three real QEMU guest SIGKILLs followed by booting the same Btrfs disk, explicit retry, native stream verification and byte-exact staged receive. One vCPU, 768 MiB guest RAM. The 100,691,579-byte incremental stream was throttled for deterministic fault injection; cuts were observed at committed-object boundaries, not exact byte offsets.

| Target | Observed source bytes before cut | Source bytes read after explicit retry | Reused objects | Newly written CAS bytes | Native restoration |
|---|---:|---:|---:|---:|---|
| 10% | 11,212,442 (11.1%) | 100,691,579 | 2/18 | 89,481,370 | PASS |
| 50% | 56,708,752 (56.3%) | 100,691,579 | 9/18 | 43,983,940 | PASS |
| 90% | 99,091,827 (98.4%) | 100,691,579 | 17/18 | 1,599,801 | PASS |

All three final stream SHA-256 digests match. No interrupted manifest is published. The explicit retry regenerates the source stream; reused immutable objects avoid rewriting their payloads. Counters are application-level logical reads and compressed object writes, not physical block-device or network counters. A real guest reboot does not by itself qualify the native-systemd package lifecycle.

## Reproducible deduplication benchmark

`transport/tests/benchmark_reuse.py` compares distinct baseline and candidate binaries. Deterministic 64 MiB mixed corpus, three warm re-ingests, ten verified reused objects, identical SHA-256. Local laboratory, syscall writes traced; not physical SSD or NFS bandwidth measurements.

| Median warm runs | Baseline | Candidate |
|---|---:|---:|
| Bytes written to temporary CAS files | 33,562,115 | 2,153 |
| Temporary write calls | 11 | 1 |
| Elapsed | 0.54 s | 0.35 s |
| User + system CPU | 0.45 s | 0.33 s |
| Peak RSS | 76,656 KiB | 74,228 KiB |

First ingest writes were 33,562,114 bytes for both engines. Trace instrumentation affects elapsed time; these figures are not a general hardware performance claim. The first attempted benchmark was discarded because both binaries were identical; separate target directories and SHA-256 checks ensure the reported comparison is valid.

## Upstream architecture decision

Btrfs send emits a stateful ordered command stream. The requested resumable send/receive facility is still discussed in [btrfs-progs #720](https://github.com/kdave/btrfs-progs/issues/720). The [send reference](https://btrfs.readthedocs.io/en/latest/btrfs-send.html), [stream format](https://btrfs.readthedocs.io/en/latest/dev/dev-send-stream.html) and [release notes](https://btrfs.readthedocs.io/en/latest/CHANGES.html) describe protocol 2 but do not expose a safe native source offset resume token. [OpenZFS](https://openzfs.github.io/openzfs-docs/Basic%20Concepts/Operations/Send%20and%20Receive.html) has native resumable receive tokens; this cannot be transplanted into Btrfs userspace. [Borg](https://borgbackup.readthedocs.io/en/stable/faq.html), [Restic](https://restic.readthedocs.io/en/stable/040_backup.html) and [Kopia](https://kopia.io/docs/advanced/caching/) demonstrate durable partial objects and caching, not continuation of a dead Btrfs producer. [btrbk](https://digint.ch/btrbk/doc/btrbk.1.html) uses native snapshot parents. [systemd resource control](https://www.freedesktop.org/software/systemd/man/latest/systemd.resource-control.html) provides relative CPU and I/O controls.

Keep one producer through transient destination faults; preserve the bounded stream buffer and back-pressure. Never concatenate a prefix from one process with a suffix regenerated by another. Durable CAS objects are reusable but a dead producer requires full source regeneration unless a complete stream has been materialized. An optional complete-stream spool would incur extra writes/capacity; a partial spool cannot recreate the missing suffix. Do not enable a spool by default or add a new engine. Protocol 2 is already in use; compressed-data send and alternative extent-level schemes require separate compatibility and deduplication measurements. No speculative change to archive format, clone graph, or filesystem kernel.

## Remaining release gates

Native-systemd reboot/job migration and physical low-RAM/nearly-full-SSD PSI/I/O measurements remain separate gates. The Alpine guest power-loss tests above qualify the transport, not installed systemd lifecycle behavior. Package upgrade/rollback/remove on supported distributions, the three skipped GUI fixtures and exact-SHA certification CI remain required. Relative resource weights do not promise an absolute physical I/O cap or a deadline for uninterruptible kernel operations. No production-ready claim until those gates are demonstrated.

## Follow-up: native CI and rollback repair

The first remote certification of commit 9c80a7d completed with seven passing jobs and five failures. The portable Rust, Ubuntu Qt/Python, native Snapper, multiclient endurance, native GUI cancellation and Fedora Wayland gates passed. The failures were traced to expired October workflow artifacts, a 9p fixture hardcoding UID 1000, malformed directory entries in a TAR test fixture, and repeated NFS-Ganesha EREMOTEIO before the systemd transfer was launched. The exact underlying Ganesha VFS failure remains undiagnosed; no transport integrity check has been relaxed.

The three published v1.0.0 runtime packages now provide durable, independently SHA-pinned upgrade/rollback baselines (all downloaded and verified). Native package revision 2 is newer than revision 1. All three native lifecycle jobs require cross-version checks, including reading an interrupted format-1 registry record after downgrade and re-upgrade. The stored state remains the legacy 'failed' enum with an interruption flag; the current UI/CLI presents 'interrupted'. This has been tested with the actual old published DEB reader and the extracted revision-2 preview.

A real offline systemctl 261 test exposed that list-unit-files can omit enabled template instances after removal of the Install section. Migration now finds only the historical multi-user.target.wants links pointing to the generated template and uses systemctl disable without stopping transfers. Persistent and runtime links, idempotency, invalid/custom links, and rollback-readable records are covered by regression tests. Upgrade hooks reload only the read-only progress observer; they do not restart backup services.

The repaired local Python suite passes 183 tests; Qt CTest remains 8/8. The kernel NFS fixture now requires real root squash; the native systemd runner uses an isolated guest kernel NFS server, not Ganesha. The 9p tests derive their backup UID from the actual owner of the host share. The new native CI is required to qualify these changed fixtures and package hooks; prior failure results are not silently reclassified as passing. No deployment or stable publication is implied.
