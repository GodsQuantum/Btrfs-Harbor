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

## Follow-up: revision 3, one-pass validation and boot authorization

The revision-2 package matrix passed Debian 13, Arch, Fedora 44 and Fedora
Wayland, including native upgrade/rollback. The next revision fixes an
additional demonstrated integration hazard: a stale direct start returning
zero could fire an existing administrator-defined systemd OnSuccess
continuation. Refusals now exit TEMPFAIL (75), with RestartPreventExitStatus
75, without touching the repository or launching Btrfs. A real newly
successful, authorized transfer retains its successful exit semantics.

The native boot harness `transport/tests/vm/e2e_systemd_boot_guard.py` uses
a disposable qcow2 snapshot of an Arch Linux cloud image, KVM, 1 GiB RAM,
NoCloud bootcmd and a serial result, with restricted networking and no
SSH dependency. It proved two distinct real kernel boot IDs, removal of a
legacy enablement link, no automatic producer, no success continuation,
no restart even with a retained Restart=on-failure drop-in, correct native
CPU/I/O weights, and refusal of explicit direct starts of stale and
completed records. The backing image size/mtime remained unchanged and
the temporary guest was removed. Earlier SSH-based fixtures and a
multi-user.target ordering attempt failed before executing the application
test and are not counted as passes.

### Native verification performance

The old verify-stream implementation read each object three times: full
chain verification, recover_into preflight, then native parser input.
The candidate validates the manifest graph first, then reads each object
once while checking compressed SHA-256, raw BLAKE3, lengths, and the full
stream SHA-256, feeding only the read-only native Btrfs parser. The parser
must also succeed. Actual receive/recovery still performs full preflight
before writing. No archive-format or restore contract change. See the
[Btrfs receive reference](https://btrfs.readthedocs.io/en/latest/btrfs-receive.html)
for the read-only dump mode.

Reproduce with `transport/tests/vm/e2e_verify_io.py`. A real Btrfs protocol-2
full+incremental chain (75,519,225 raw bytes, 19 entries) was created and
restored byte-for-byte in an isolated Alpine VM with 768 MiB configured RAM.
The same immutable CAS in tmpfs was verified by distinct static binaries,
alternating three untraced runs per binary, followed by one traced run per
binary. Object open counts match the actual manifest entries.

| Metric | Revision 2 | Revision 3 |
|---|---:|---:|
| Successful CAS object opens | 57 | 19 |
| Logical compressed payload bytes read | 226,563,519 | 75,521,173 |
| Median elapsed | 0.602801 s | 0.250939 s |
| Median user + system CPU | 0.602828 s | 0.252551 s |

Baseline binary SHA-256: `f2b55342aae6fa2fecc26a0be42451c43d643940ccf1413ed50174b41131cc61`.
Candidate binary SHA-256: `7ce1da7a16af568b4eda61dc6815f0b6ab633f8d38fba1833e57afa86e9805fe`.
These are logical payload reads and local warm-cache timings, not physical
SSD or NFS measurements. Regression tests reject missing/corrupt ancestors,
wrong full stream digest and native parser failure; actual restore still
refuses a corrupted stream before writing.

Explicit manual verification no longer has a hard-coded 7200-second Python
timeout. Systemd owns cancellation. Snapper planning now probes only the
selected readonly source and archived candidates; a 1000-snapshot test
requires two readonly checks and two UUID probes with one matching parent.
The entire machine backup path uses the same relative CPU/I/O priorities.
The scheduler computes elapsed seconds to the real civil window boundary,
including forward gaps and repeated clock hours. No new daemon or polling
service, no automatic daytime catch-up, no absolute device cap.

Local revision-3 proof: 64/64 Rust tests and strict Clippy, 189/189 Python
tests, 8/8 CTest, real native reboot guard and real Btrfs full/incremental
verification benchmark. A new exact-commit CI/native package matrix is
required for stable publication. Physical low-memory/near-full-SSD PSI
measurements and hardware-specific bare-metal restoration remain outside
the proven VM scope. Native resource weights are relative, not a physical
throughput guarantee. See [systemd resource control](https://www.freedesktop.org/software/systemd/man/latest/systemd.resource-control.html).

The six independent QEMU scenarios now run in a fail-fast-disabled matrix
with unique evidence artifacts. They still use the same pinned Alpine ISO,
the exact static candidate binary and the original test commands. This
reduces the serial critical path without dropping failure coverage. A
failed scenario does not suppress results from the other five.

## Follow-up: revision 4, ambiguous exclusive-create collision

Revision 3 certification (e7c4c3b, runs 47638703235 / 47638703218)
finished with 16/17 successful jobs, including the three abrupt guest
power losses, NFSv4, multimachine and all native packages. The SMB3 job
passed pre-send interruption and restore but failed during mid-stream
server freeze with Linux EEXIST at exclusive creation of a temporary
CAS object. The subsequent pexpect timeout obscured the already reported
transfer failure.

The SMB2 CREATE specification defines exclusive creation and replay
behavior:
[CREATE request](https://learn.microsoft.com/en-us/openspecs/windows_protocols/ms-smb2/e8fb45c1-a03d-44ca-b7ae-47385cfd7997),
[CREATE response](https://learn.microsoft.com/en-us/openspecs/windows_protocols/ms-smb2/f86b973b-2a01-484d-901f-6788ca53b980),
[network disconnect](https://learn.microsoft.com/en-us/openspecs/windows_protocols/ms-smb2/ae543f57-d993-4905-bce0-3cfc446c1fbb).
An acknowledgement lost after exclusive create is a plausible explanation;
no wire-level trace proves the exact kernel/server interaction.

The repair classifies only EEXIST from creation of the random unpublished
temporary name as a retryable collision. The existing bounded ingest
session relinquishes its lease, revalidates the mount and repository,
reacquires the lease, and creates a fresh UUID-named temporary file.
It never opens, truncates, publishes or removes the ambiguous pathname.
Other EEXIST failures remain permanent; existing immutable destination
objects and manifests retain their original comparison checks. No
producer replay, new format, global EEXIST exception or unsafe cleanup.
A read-only archive listing tolerates exact canonical UUIDv4 regular
temporary manifest files only; invalid names, symlinks and other
unexpected entries still fail closed. GC remains strict, including on
abandoned temporary entries; older listing clients may need a reviewed
offline cleanup before listing works if such an entry exists.

Deterministic tests exercise actual exclusive-create EEXIST, revalidation
and a fresh lease, bounded retry, unchanged collision content, no
destination overwrite, unrelated EEXIST fail-closed, and read-only
listing versus GC and symlinks. Local Rust tests: 66/66; Clippy strict
passes. The SMB guest harness now fails immediately on an explicit
failure marker rather than waiting for a success marker that cannot
arrive. An optional KVM accelerator is available for the disposable
local harness; the CI default remains TCG.

### SMB lease-safe publication

The first revision-4 SMB KVM test got past exclusive create and read
the complete 134,264,602-byte stream but failed during mandatory object
readback with EINVAL from openat. Its manifest remained unpublished.
A directly relevant upstream Linux CIFS patch from 2026-11-11 describes
[hard-link open EINVAL due to inode lease keys and pathname identity](https://lore-kernel.gnuweeb.org/linux-cifs/CAKYAXd8rY5K-s965GYKDC3WFw-a4nSBV_GL1Oy15%3DQ4MGEw7Qw%40mail.gmail.com/T/).
This is a plausible matching cause, not a wire-trace diagnosis of this
specific failure. Linux has supported [RENAME_NOREPLACE on CIFS](https://man7.org/linux/man-pages/man2/renameat2.2.html)
since 3.17.

Publication now selects native no-replace rename for SMB/CIFS (kernel
filesystem magic from the pinned directory descriptor), keeping the
established hard-link path for NFS and local filesystems. It closes the
written, synced temporary file before publication. It never uses a
replacing rename. Existing destinations take the existing verification
path, including a possible ENOENT replay where the destination already
exists. The entire digest/readback and directory sync contracts remain
in place. No mount option changes or custom kernel are required.
An unsupported atomic SMB rename fails closed. This adds a filesystem
identification syscall to publication; its incremental cost on high
latency NFS has not yet been measured.

The final revision-4 local Rust suite is 68/68 with strict Clippy and
formatting clean. New tests select the publication primitive by filesystem
magic, exercise actual atomic no-replace rename, and verify that both
committed content and ambiguous temporary files stay unchanged.

Final revision-4 SMB3.1.1 validation: PASS with two disposable Alpine
KVM guests and the original cache=none, soft, echo_interval=1 mount
settings. The pre-send outage and mid-stream six-second server freeze
after three new objects both passed native verification and restore.
The mid-stream test consumed 134,264,602 bytes, published 27 new
objects, recorded exactly one Btrfs producer PID (2080), and returned
stream SHA-256
`0eaec195b0f2f643b81d77e0e5b46e7656ba8c1c1dc2bf6f5225a67bda60c493`.
The kernel absorbed the mid-stream interruption with zero application
retries in this run. The deterministic exclusive-create tests, not this
particular outage, establish the application's collision-retry branch.
Both guests were powered off and cleaned up. Candidate static binary
SHA-256:
`b21a5e0d7beabdeba08ecc710ca07864325fb732e33138f744388a67361525c1`.

Other local results: 189/189 Python, 8/8 CTest, preview DEB revision 4
built, real published v1.0.0-1 backend registry reader and candidate
reader passed prepare/check/check rollback compatibility. Native
packages and the final full CI must be qualified on this exact revision.
