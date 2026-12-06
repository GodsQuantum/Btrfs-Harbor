## Unreleased — resilience / native package revision 4

- Publish SMB objects and manifests using atomic no-replace rename rather than hard links, avoiding CIFS lease conflicts on affected kernels; preserve the NFS/local publication mechanism.
- Retry ambiguous exclusive CAS temporary-file creation using a new name and a freshly checked repository lease; never overwrite or delete the ambiguous entry. Read-only listing ignores only valid reserved regular temporary manifest names; destructive GC remains fail-closed.
- Keep manual backup authorization bound to one boot and one explicit start; stale or completed job activations cannot trigger success hooks or restart loops.
- Verify each archive in a Btrfs incremental chain with one read-only native validation pass, retaining complete object and stream digest checks and full preflight for actual restoration.
- Avoid an arbitrary two-hour verification timeout for explicitly authorized manual jobs; systemd owns cancellation.
- Select readonly Snapper source and archived parent lazily, without probing every historical snapshot; preserve immutable UUID checks and machine isolation.
- Apply low-priority native CPU/I/O settings to detached whole-computer backup jobs and respect civil backup-window deadlines across DST changes.
- Require digest-pinned native package rollback baselines and test actual boot authorization in a disposable systemd VM.

This is a candidate, not an additional stable release. Archive formats and existing recovery scope remain unchanged.

## 1.0.0 — 2026-10-24

Stable release for the documented Linux x86-64 backup scope:
- Qt 6 fork based on upstream Btrfs Assistant 2.3.2.
- Snapper backups, guarded and resumable Btrfs send, Rust CAS, native systemd schedules.
- Contextual KDE tray, EN/FR/zh-CN translations and optional success-only shutdown.
- Machine-set archive/EFI catalog, staged restoration in disposable VMs.
- Profile-scoped shutdown authorization and stricter archive/symlink validation.

Limits: Secure Boot, LUKS/LVM/RAID, multi-root, systemd-boot, destructive
network CAS GC and universal single-click bare-metal recovery remain
unsupported/unverified. Practice restoration on spare hardware or a VM.

# Changelog

## 0.1.5-5 — 2026-10-23

- Correct misleading ETA status: distinguish archive verification and unavailable ETA; never claim a paused backup without a pause event.

## 0.1.5-4 — 2026-10-23 (development candidate)

- Validate Btrfs v2 checkpoint frames, full SHA-256 and concatenated zstd in a single read (avoids an expensive double read of large NFS archives).
- Expose checksum failure reasons and a distinct backup-verification phase in the tray.
- Update Arch/CachyOS and Fedora candidate builds, without changing machine identity or existing backup data.

## 0.1.1 — 2026-10-22

- ⚓ Canonical Harbor anchor, ink/teal palette and brand identity in Qt, desktop menu, AppStream metadata and README.
- 🌍 New English, French and Simplified Chinese landing pages, concise features, documented support boundaries and verified release links.
- 📦 Versioned native Arch/CachyOS, Fedora 44 and Debian 13 packages. CI upgrades from the stable 0.1.0 baseline.
- 🧪 Tests ensure brand assets, desktop icons and translations stay consistent.

## 0.1.0 — 2026-10-22

- Linux x86-64 stable release: Qt/Snapper, Rust CAS full and incremental Btrfs backups, multi-machine shared repository, staged recovery.
- Verified QEMU send/receive, GUI cancellation, 1,000 CAS cycles, concurrent writers and distro package lifecycle.
- Fail-closed process execution and local-only destructive CAS GC guard.

[Releases](https://github.com/GodsQuantum/BTRFS-Assistant-Harbor/releases) · [Validation](docs/validation/QA_LINUX_STABLE_SCOPE_2026-10-22.md)
