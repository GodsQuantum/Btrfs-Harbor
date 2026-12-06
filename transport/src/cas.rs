//! Experimental Btrfs stream CAS. Immutable verified objects; no published
//! manifest until EOF and the producer reports successful completion.
//! Does NOT mutate Snapper metadata, mounts or existing Harbor backups.
use crate::retry::{RetryOutcome, is_transient};
use anyhow::{Context, Result, anyhow, ensure};
use fastcdc::v2020::StreamCDC;
use fs2::FileExt;
use serde::{Deserialize, Serialize};
use sha2::{Digest, Sha256};
use std::collections::{BTreeMap, BTreeSet, HashSet};
use std::ffi::CString;
use std::fs::{self, File};
use std::io::{self, Read, Write};
use std::os::fd::{AsRawFd, FromRawFd};
use std::os::unix::ffi::OsStrExt;
#[cfg(unix)]
use std::path::{Component, Path, PathBuf};
use std::thread;
use std::time::Duration;
use uuid::Uuid;

const MIN_CHUNK: usize = 1024 * 1024;
const AVG_CHUNK: usize = 4 * 1024 * 1024;
const MAX_CHUNK: usize = 16 * 1024 * 1024;
const MAX_MANIFEST: u64 = 64 * 1024 * 1024;
const MAX_OBJECTS: usize = 250_000;

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
struct Entry {
    hash: String,
    raw_size: usize,
    zstd_sha256: String,
    zstd_size: usize,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct SnapshotIdentity {
    pub source_uuid: Uuid,
    pub parent_uuid: Option<Uuid>,
    pub parent_archive: Option<String>,
    pub protocol: u32,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
struct Manifest {
    format: u32,
    repository: Uuid,
    name: String,
    raw_sha256: String,
    raw_size: u64,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    identity: Option<SnapshotIdentity>,
    objects: Vec<Entry>,
}

#[derive(Debug, PartialEq, Eq)]
pub struct IngestStats {
    pub new_objects: usize,
    pub reused_objects: usize,
    pub raw_sha256: String,
}

#[derive(Debug, Serialize)]
pub struct ArchiveInfo {
    pub name: String,
    pub raw_size: u64,
    pub source_uuid: Option<Uuid>,
    pub parent_archive: Option<String>,
}

/// Exact preview of an explicit deletion; no mutation until the complete
/// plan digest is confirmed. A plan is bound to both repository ID and state.
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct GcPlan {
    pub repository: Uuid,
    pub remove_archives: Vec<String>,
    pub retain_archives: Vec<String>,
    pub orphan_objects: usize,
    pub reclaim_bytes: u64,
    pub plan_sha256: String,
}

pub struct Repository {
    root: PathBuf,
    id: Uuid,
}

/// One bounded retry budget for a single live stream. Only repository
/// operations are replayable; the source reader never goes inside a retry.
pub struct IngestSession<'a> {
    remaining: u32,
    retries: u32,
    gate: &'a mut dyn FnMut() -> Result<()>,
    wait: &'a mut dyn FnMut(u64),
    lease: Option<File>,
    #[cfg(test)]
    fault: Option<Box<dyn FnMut() -> Result<()> + 'a>>,
}

impl<'a> IngestSession<'a> {
    pub fn new(
        retries: u32,
        gate: &'a mut dyn FnMut() -> Result<()>,
        wait: &'a mut dyn FnMut(u64),
    ) -> Self {
        Self {
            remaining: retries,
            retries: 0,
            gate,
            wait,
            lease: None,
            #[cfg(test)]
            fault: None,
        }
    }

    fn run<T>(&mut self, repo: &Repository, mut operation: impl FnMut() -> Result<T>) -> Result<T> {
        loop {
            let result = (|| {
                if self.lease.is_none() {
                    (self.gate)()?;
                    self.lease = Some(repo.lock()?);
                    repo.guard()?;
                }
                #[cfg(test)]
                if let Some(fault) = self.fault.as_mut() {
                    fault()?;
                }
                operation()
            })();
            match result {
                Err(error)
                    if self.remaining > 0
                        && (is_transient(&error)
                            || error.downcast_ref::<TemporaryCreateCollision>().is_some()) =>
                {
                    // A stale network lease cannot establish exclusion.
                    // Reopen and recheck identity before retrying; final
                    // readback checks every earlier chunk under the new lease.
                    self.lease.take();
                    let delay = (1u64 << self.retries.min(6)).min(60);
                    self.remaining -= 1;
                    self.retries += 1;
                    (self.wait)(delay);
                }
                other => return other,
            }
        }
    }
}

fn hex_digest(bytes: &[u8]) -> String {
    format!("{:x}", Sha256::digest(bytes))
}

fn valid_hash(hash: &str) -> bool {
    hash.len() == 64
        && hash
            .bytes()
            .all(|c| c.is_ascii_hexdigit() && !c.is_ascii_uppercase())
}
fn safe_name(name: &str) -> bool {
    !name.is_empty()
        && name.len() <= 160
        && name
            .bytes()
            .all(|c| c.is_ascii_alphanumeric() || b"_.-".contains(&c))
        && name != "."
        && name != ".."
        && !name.starts_with('.')
}
/// Resolve each directory component using a pinned descriptor; rejecting
/// intermediate symlinks avoids path-based time-of-check/time-of-use redirection.
fn checked_dir_open(path: &Path) -> Result<File> {
    ensure!(path.is_absolute(), "repository path must be absolute");
    let mut dir = File::open("/")?;
    for component in path.components() {
        match component {
            Component::RootDir | Component::CurDir => {}
            Component::Normal(part) => {
                let name = CString::new(part.as_bytes())?;
                let fd = unsafe {
                    libc::openat(
                        dir.as_raw_fd(),
                        name.as_ptr(),
                        libc::O_DIRECTORY | libc::O_RDONLY | libc::O_NOFOLLOW | libc::O_CLOEXEC,
                    )
                };
                if fd < 0 {
                    return Err(io::Error::last_os_error()).with_context(|| {
                        format!("unsafe repository directory {}", path.display())
                    });
                }
                dir = unsafe { File::from_raw_fd(fd) };
            }
            _ => return Err(anyhow!("unsafe parent directory traversal")),
        }
    }
    Ok(dir)
}
fn basename_cstr(path: &Path) -> Result<CString> {
    Ok(CString::new(
        path.file_name()
            .context("missing repository filename")?
            .as_bytes(),
    )?)
}
fn open_regular(path: &Path) -> Result<File> {
    let dir = checked_dir_open(path.parent().context("missing file parent")?)?;
    let name = basename_cstr(path)?;
    let fd = unsafe {
        libc::openat(
            dir.as_raw_fd(),
            name.as_ptr(),
            libc::O_RDONLY | libc::O_NOFOLLOW | libc::O_CLOEXEC,
        )
    };
    if fd < 0 {
        return Err(io::Error::last_os_error())
            .with_context(|| format!("read regular repository file {}", path.display()));
    }
    let file = unsafe { File::from_raw_fd(fd) };
    ensure!(file.metadata()?.is_file(), "not regular file");
    Ok(file)
}
fn open_lock_file(path: &Path) -> Result<File> {
    let dir = checked_dir_open(path.parent().context("missing lock parent")?)?;
    let name = basename_cstr(path)?;
    let fd = unsafe {
        libc::openat(
            dir.as_raw_fd(),
            name.as_ptr(),
            libc::O_RDWR | libc::O_CREAT | libc::O_NOFOLLOW | libc::O_CLOEXEC,
            0o600 as libc::mode_t,
        )
    };
    if fd < 0 {
        return Err(io::Error::last_os_error()).context("open repository lock");
    }
    let file = unsafe { File::from_raw_fd(fd) };
    ensure!(file.metadata()?.is_file(), "lock must be regular file");
    Ok(file)
}
fn unlink_regular(path: &Path) -> Result<()> {
    let dir = checked_dir_open(path.parent().context("missing unlink parent")?)?;
    let name = basename_cstr(path)?;
    let rc = unsafe { libc::unlinkat(dir.as_raw_fd(), name.as_ptr(), 0) };
    if rc < 0 {
        return Err(io::Error::last_os_error()).context("unlink pinned repository file");
    }
    dir.sync_all()?;
    Ok(())
}
fn ensure_subdir(parent: &Path, name: &str) -> Result<()> {
    let dir = checked_dir_open(parent)?;
    let component = CString::new(name)?;
    let result = unsafe { libc::mkdirat(dir.as_raw_fd(), component.as_ptr(), 0o777) };
    if result < 0 {
        let error = io::Error::last_os_error();
        if error.kind() != io::ErrorKind::AlreadyExists {
            return Err(error).context("create pinned repository directory");
        }
    }
    checked_dir_open(&parent.join(name))?;
    dir.sync_all()?;
    Ok(())
}
// An exclusive create whose acknowledgement was lost may return EEXIST on
// SMB/NFS replay. Only a collision at our random, unpublished temporary name
// is eligible for retry; never classify arbitrary EEXIST as a network error.
#[derive(Debug)]
struct TemporaryCreateCollision;
impl std::fmt::Display for TemporaryCreateCollision {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.write_str("exclusive CAS temporary create collided; retry with a fresh name")
    }
}

fn write_unique(directory: &Path, name: &str, content: &[u8]) -> Result<bool> {
    write_unique_named(
        directory,
        name,
        content,
        &format!(".harbor-temp-{}", Uuid::new_v4()),
    )
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum Publication {
    HardLink,
    RenameNoReplace,
}

fn publication_for_magic(kind: u32) -> Publication {
    // Linux magic.h: SMB_SUPER_MAGIC, CIFS_SUPER_MAGIC, SMB2_SUPER_MAGIC.
    // Avoid a second pathname/automount probe: inspect the pinned directory.
    match kind {
        0x517b | 0xff534d42 | 0xfe534d42 => Publication::RenameNoReplace,
        _ => Publication::HardLink,
    }
}

fn publication_for_directory(dir: &File) -> Result<Publication> {
    let mut stat = std::mem::MaybeUninit::<libc::statfs>::uninit();
    if unsafe { libc::fstatfs(dir.as_raw_fd(), stat.as_mut_ptr()) } < 0 {
        return Err(io::Error::last_os_error()).context("inspect publication filesystem");
    }
    Ok(publication_for_magic(
        unsafe { stat.assume_init() }.f_type as u32,
    ))
}

fn write_unique_named(
    directory: &Path,
    name: &str,
    content: &[u8],
    temp_name: &str,
) -> Result<bool> {
    let dir = checked_dir_open(directory)?;
    let publication = publication_for_directory(&dir)?;
    write_unique_pinned(&dir, name, content, temp_name, publication)
}

fn write_unique_pinned(
    dir: &File,
    name: &str,
    content: &[u8],
    temp_name: &str,
    publication: Publication,
) -> Result<bool> {
    let dest = CString::new(name)?;
    let temporary = CString::new(temp_name)?;
    let fd = unsafe {
        libc::openat(
            dir.as_raw_fd(),
            temporary.as_ptr(),
            libc::O_WRONLY | libc::O_CREAT | libc::O_EXCL | libc::O_NOFOLLOW | libc::O_CLOEXEC,
            0o600 as libc::mode_t,
        )
    };
    if fd < 0 {
        let error = io::Error::last_os_error();
        if error.kind() == io::ErrorKind::AlreadyExists {
            // We cannot prove ownership of the ambiguous path. Never open,
            // truncate, publish or unlink it. IngestSession drops its lease,
            // rechecks the mount/repository and retries with a new UUID.
            return Err(error).context(TemporaryCreateCollision);
        }
        return Err(error).context("create CAS temporary object");
    }
    let mut file = unsafe { File::from_raw_fd(fd) };
    let written = file.write_all(content).and_then(|_| file.sync_all());
    // Close before publishing. In particular, do not introduce a second
    // pathname to an open/leased SMB inode (Linux CIFS hard-link EINVAL).
    drop(file);
    let mut renamed = false;
    let result = (|| -> Result<bool> {
        written?;
        let rc = unsafe {
            match publication {
                Publication::HardLink => libc::linkat(
                    dir.as_raw_fd(),
                    temporary.as_ptr(),
                    dir.as_raw_fd(),
                    dest.as_ptr(),
                    0,
                ) as libc::c_long,
                Publication::RenameNoReplace => libc::syscall(
                    libc::SYS_renameat2,
                    dir.as_raw_fd(),
                    temporary.as_ptr(),
                    dir.as_raw_fd(),
                    dest.as_ptr(),
                    libc::RENAME_NOREPLACE,
                ),
            }
        };
        if rc < 0 {
            let error = io::Error::last_os_error();
            if error.kind() == io::ErrorKind::AlreadyExists {
                return Ok(false);
            }
            // An acknowledged replay may find the temporary name gone.
            // If the destination exists, return the existing-object path:
            // the caller still validates its full content/identity.
            if publication == Publication::RenameNoReplace
                && error.kind() == io::ErrorKind::NotFound
            {
                let mut stat = std::mem::MaybeUninit::<libc::stat>::uninit();
                let exists = unsafe {
                    libc::fstatat(
                        dir.as_raw_fd(),
                        dest.as_ptr(),
                        stat.as_mut_ptr(),
                        libc::AT_SYMLINK_NOFOLLOW,
                    )
                } == 0;
                if exists {
                    dir.sync_all()?;
                    return Ok(false);
                }
            }
            return Err(error).with_context(|| match publication {
                Publication::HardLink => "publish immutable CAS object via hard link",
                Publication::RenameNoReplace => {
                    "publish immutable CAS object via atomic no-replace rename"
                }
            });
        }
        renamed = publication == Publication::RenameNoReplace;
        dir.sync_all()?;
        Ok(true)
    })();
    // A successful rename consumed the temporary name. Never unlink the
    // destination or fall back to a replacing rename.
    if !renamed {
        let _ = unsafe { libc::unlinkat(dir.as_raw_fd(), temporary.as_ptr(), 0) };
    }
    result
}
fn checked_real_directory(path: &Path) -> Result<()> {
    checked_dir_open(path)?;
    Ok(())
}
// Hold the directory inode from openat/O_NOFOLLOW through readdir itself.
// Directory entry paths returned by /proc are never trusted for further I/O.
fn read_dir_pinned(path: &Path) -> Result<fs::ReadDir> {
    let dir = checked_dir_open(path)?;
    let fdpath = format!("/proc/self/fd/{}", dir.as_raw_fd());
    fs::read_dir(&fdpath).with_context(|| format!("readdir pinned {}", path.display()))
}

// Keep network read errors as io::Error in anyhow's causal chain. Parsing
// directly from a CIFS/NFS reader converts transient EAGAIN/EIO into a
// serde_json error (line 1 column 1), bypassing bounded transport retry.
// Malformed JSON remains a permanent integrity failure, never retried.
fn read_manifest_json<R: Read>(reader: R) -> Result<Manifest> {
    let mut bytes = Vec::new();
    reader.take(MAX_MANIFEST + 1).read_to_end(&mut bytes)?;
    ensure!(bytes.len() as u64 <= MAX_MANIFEST, "oversized manifest");
    Ok(serde_json::from_slice(&bytes)?)
}

// Linux CIFS may return EINVAL from a stale read handle after a real SMB3
// link interruption. This narrow exception is permitted ONLY for replaying
// verified object bytes during the pre-commit readback, never for metadata,
// malformed payloads, local filesystems, or repository identity changes.
fn cifs_reconnected_read_errno(error: &anyhow::Error) -> bool {
    error.chain().any(|cause| {
        cause
            .downcast_ref::<io::Error>()
            .is_some_and(|e| e.raw_os_error() == Some(libc::EINVAL))
    })
}

impl Repository {
    pub fn initialize(root: &Path) -> Result<Self> {
        ensure!(
            root.is_dir() && !root.is_symlink(),
            "root must be an existing directory"
        );
        let marker = root.join(".harbor-repo-id");
        if marker.exists() || marker.is_symlink() {
            return Self::open(root);
        }
        let id = Uuid::new_v4();
        if !write_unique(root, ".harbor-repo-id", id.to_string().as_bytes())? {
            return Self::open(root);
        }
        let repo = Self {
            root: root.to_path_buf(),
            id,
        };
        repo.ensure_directories()?;
        Ok(repo)
    }
    pub fn open(root: &Path) -> Result<Self> {
        checked_real_directory(root).context("repository root unavailable")?;
        let marker = root.join(".harbor-repo-id");
        let mut id_string = String::new();
        open_regular(&marker)?
            .take(80)
            .read_to_string(&mut id_string)?;
        let id = Uuid::parse_str(id_string.trim()).context("invalid repository marker")?;
        let repo = Self {
            root: root.to_path_buf(),
            id,
        };
        repo.check_directories()?;
        Ok(repo)
    }
    pub fn id(&self) -> Uuid {
        self.id
    }
    fn guard(&self) -> Result<()> {
        checked_real_directory(&self.root).context("repository root inaccessible")?;
        let marker = self.root.join(".harbor-repo-id");
        let mut id_string = String::new();
        open_regular(&marker)?
            .take(80)
            .read_to_string(&mut id_string)?;
        ensure!(
            Uuid::parse_str(id_string.trim())? == self.id,
            "repository identity changed"
        );
        self.check_directories()
    }
    fn ensure_directories(&self) -> Result<()> {
        for name in ["objects", "manifests"] {
            ensure_subdir(&self.root, name)?;
        }
        Ok(())
    }
    fn check_directories(&self) -> Result<()> {
        for name in ["objects", "manifests"] {
            let path = self.root.join(name);
            checked_real_directory(&path)
                .with_context(|| format!("missing or unsafe repository directory: {name}"))?;
        }
        Ok(())
    }

    fn object_path(&self, hash: &str, create: bool) -> Result<PathBuf> {
        ensure!(valid_hash(hash), "invalid object digest");
        let prefix = self.root.join("objects").join(&hash[..2]);
        if create {
            ensure_subdir(&self.root.join("objects"), &hash[..2])?;
        }
        checked_real_directory(&prefix)?;
        Ok(prefix.join(format!("{hash}.zst")))
    }
    /// A reserved @-delimited identifier cannot collide with any legacy
    /// archive name (legacy names only allow [A-Za-z0-9_.-]).
    pub fn machine_archive_id(machine: &str, archive: &str) -> Result<String> {
        ensure!(
            safe_name(machine) && machine.len() <= 64,
            "invalid machine name"
        );
        ensure!(safe_name(archive), "invalid snapshot archive name");
        Ok(format!("m@{machine}@{archive}"))
    }
    fn machine_parts(name: &str) -> Result<Option<(&str, &str)>> {
        if let Some(rest) = name.strip_prefix("m@") {
            let (machine, archive) = rest
                .split_once('@')
                .ok_or_else(|| anyhow!("malformed machine-qualified archive"))?;
            ensure!(
                Self::machine_archive_id(machine, archive)? == name,
                "malformed machine-qualified archive"
            );
            Ok(Some((machine, archive)))
        } else {
            ensure!(safe_name(name), "invalid legacy archive name");
            Ok(None)
        }
    }
    fn manifest_path(&self, name: &str) -> Result<PathBuf> {
        if let Some((machine, archive)) = Self::machine_parts(name)? {
            let machines = self.root.join("machines");
            checked_real_directory(&machines)?;
            let home = machines.join(machine);
            checked_real_directory(&home)?;
            let dir = home.join("manifests");
            checked_real_directory(&dir)?;
            return Ok(dir.join(format!("{archive}.json")));
        }
        Ok(self.root.join("manifests").join(format!("{name}.json")))
    }
    pub fn manifest_exists(&self, name: &str) -> bool {
        self.manifest_path(name).is_ok_and(|p| p.exists())
    }
    fn load_manifest(&self, name: &str) -> Result<Manifest> {
        self.guard()?;
        let manifest_path = self.manifest_path(name)?;
        let f = open_regular(&manifest_path)?;
        ensure!(f.metadata()?.len() <= MAX_MANIFEST, "oversized manifest");
        let manifest = read_manifest_json(f)?;
        ensure!(
            manifest.format == 1 && manifest.repository == self.id && manifest.name == name,
            "manifest identity mismatch"
        );
        ensure!(valid_hash(&manifest.raw_sha256), "invalid raw digest");
        ensure!(manifest.objects.len() <= MAX_OBJECTS, "too many objects");
        let mut raw_length = 0u64;
        for obj in &manifest.objects {
            ensure!(
                valid_hash(&obj.hash) && valid_hash(&obj.zstd_sha256),
                "invalid object metadata"
            );
            ensure!(
                (1..=MAX_CHUNK).contains(&obj.raw_size),
                "invalid object raw length"
            );
            ensure!(
                (1..=MAX_CHUNK * 2).contains(&obj.zstd_size),
                "invalid compressed length"
            );
            raw_length = raw_length
                .checked_add(obj.raw_size as u64)
                .ok_or_else(|| anyhow!("raw length overflow"))?;
        }
        ensure!(raw_length == manifest.raw_size, "manifest length mismatch");
        Ok(manifest)
    }
    fn read_object(&self, entry: &Entry) -> Result<Vec<u8>> {
        self.guard()?;
        let path = self.object_path(&entry.hash, false)?;
        let f = open_regular(&path)?;
        ensure!(
            f.metadata()?.len() == entry.zstd_size as u64,
            "compressed object size mismatch"
        );
        let mut compressed = Vec::new();
        f.take((MAX_CHUNK * 2 + 1) as u64)
            .read_to_end(&mut compressed)?;
        ensure!(
            compressed.len() == entry.zstd_size,
            "truncated compressed object"
        );
        ensure!(
            hex_digest(&compressed) == entry.zstd_sha256,
            "compressed SHA-256 mismatch"
        );
        let raw = zstd::bulk::decompress(&compressed, entry.raw_size)
            .context("cannot decompress object")?;
        ensure!(raw.len() == entry.raw_size, "decompressed length mismatch");
        ensure!(
            blake3::hash(&raw).to_hex().as_str() == entry.hash,
            "raw object BLAKE3 mismatch"
        );
        Ok(raw)
    }
    fn read_object_before_commit(&self, entry: &Entry, is_cifs: bool) -> Result<Vec<u8>> {
        // Every retry re-opens the object and validates compressed SHA-256,
        // uncompressed BLAKE3 and exact sizes. A malformed object or changed
        // repository identity fails immediately; only CIFS EINVAL is retried.
        for attempt in 0..=4 {
            match self.read_object(entry) {
                Ok(bytes) => return Ok(bytes),
                Err(error) if is_cifs && cifs_reconnected_read_errno(&error) && attempt < 4 => {
                    thread::sleep(Duration::from_millis(250 * (1u64 << attempt)));
                }
                Err(error) => return Err(error),
            }
        }
        unreachable!("bounded CIFS readback retry returned on final attempt")
    }
    fn inspect_existing_object(&self, hash: &str, raw_size: usize) -> Result<Option<Entry>> {
        self.guard()?;
        ensure!(valid_hash(hash), "invalid object digest");
        let path = self
            .root
            .join("objects")
            .join(&hash[..2])
            .join(format!("{hash}.zst"));
        let fd = match open_regular(&path) {
            Ok(fd) => fd,
            Err(error)
                if error.chain().any(|cause| {
                    cause
                        .downcast_ref::<io::Error>()
                        .is_some_and(|e| e.kind() == io::ErrorKind::NotFound)
                }) =>
            {
                return Ok(None);
            }
            Err(error) => return Err(error),
        };
        ensure!(
            fd.metadata()?.len() <= (MAX_CHUNK * 2) as u64,
            "existing compressed chunk exceeds safety limit"
        );
        let mut stored = Vec::new();
        fd.take((MAX_CHUNK * 2 + 1) as u64)
            .read_to_end(&mut stored)?;
        ensure!(!stored.is_empty(), "existing compressed chunk is empty");
        let raw = zstd::bulk::decompress(&stored, raw_size)
            .context("existing compressed chunk cannot be decompressed")?;
        ensure!(
            raw.len() == raw_size && blake3::hash(&raw).to_hex().as_str() == hash,
            "existing compressed chunk raw BLAKE3 mismatch"
        );
        Ok(Some(Entry {
            hash: hash.to_string(),
            raw_size,
            zstd_sha256: hex_digest(&stored),
            zstd_size: stored.len(),
        }))
    }

    /// Repository-side read lease, held for the *entire* restoration.
    /// Future destructive GC must acquire the same file's exclusive lock.
    /// This guarantees exclusion on filesystems that correctly implement
    /// flock(); remote NFS/SMB semantics require independent qualification.
    pub fn read_lease(&self) -> Result<File> {
        self.guard()?;
        let fd = open_lock_file(&self.root.join(".harbor-repo.lock"))?;
        FileExt::lock_shared(&fd)?;
        self.guard()?;
        Ok(fd)
    }

    fn lock(&self) -> Result<File> {
        self.guard()?;
        let fd = open_lock_file(&self.root.join(".harbor-repo.lock"))?;
        fd.lock_exclusive()?;
        Ok(fd)
    }

    // Include legacy manifests and all machine manifests in every inventory.
    // Only the read-only list may skip our exact reserved temporary namespace.
    // GC still fails closed, including on abandoned temporary files, until
    // an administrator has established that no writer owns them.
    fn manifest_inventory(&self, list_only: bool) -> Result<Vec<String>> {
        self.guard()?;
        let mut found = Vec::new();
        let mut scan = |directory: &Path, machine: Option<&str>| -> Result<()> {
            checked_real_directory(directory)?;
            for entry in read_dir_pinned(directory)? {
                let entry = entry?;
                let file = entry
                    .file_name()
                    .into_string()
                    .map_err(|_| anyhow!("non-UTF8 manifest"))?;
                if let Some(raw) = file.strip_prefix(".harbor-temp-") {
                    let reserved = Uuid::parse_str(raw)
                        .is_ok_and(|id| id.get_version_num() == 4 && id.to_string() == raw);
                    if reserved && list_only {
                        ensure!(
                            entry.file_type()?.is_file(),
                            "unsafe temporary manifest entry"
                        );
                        // Not a published archive: safe to omit from listing,
                        // but never reclaim an ambiguous temporary here.
                        continue;
                    }
                }
                let archive = file
                    .strip_suffix(".json")
                    .ok_or_else(|| anyhow!("unexpected manifest file; inspect unpublished temporary files with all writers stopped"))?;
                ensure!(safe_name(archive), "unsafe manifest filename");
                ensure!(found.len() < 10_000, "manifest inventory limit exceeded");
                found.push(match machine {
                    Some(m) => Self::machine_archive_id(m, archive)?,
                    None => archive.to_owned(),
                });
            }
            Ok(())
        };
        scan(&self.root.join("manifests"), None)?;
        let machines = self.root.join("machines");
        if machines.exists() || machines.is_symlink() {
            checked_real_directory(&machines)?;
            for entry in read_dir_pinned(&machines)? {
                let entry = entry?;
                let machine = entry
                    .file_name()
                    .into_string()
                    .map_err(|_| anyhow!("non-UTF8 machine"))?;
                ensure!(
                    safe_name(&machine) && machine.len() <= 64,
                    "unsafe machine directory"
                );
                let home = machines.join(&machine);
                checked_real_directory(&home)?;
                scan(&home.join("manifests"), Some(&machine))?;
            }
        }
        Ok(found)
    }

    pub fn list_archives(&self) -> Result<Vec<ArchiveInfo>> {
        let mut results = Vec::new();
        for name in self.manifest_inventory(true)? {
            let manifest = self.load_manifest(&name)?;
            results.push(ArchiveInfo {
                name,
                raw_size: manifest.raw_size,
                source_uuid: manifest.identity.as_ref().map(|i| i.source_uuid),
                parent_archive: manifest.identity.and_then(|i| i.parent_archive),
            });
        }
        results.sort_by(|a, b| a.name.cmp(&b.name));
        Ok(results)
    }

    fn all_manifests(&self) -> Result<BTreeMap<String, Manifest>> {
        let mut found = BTreeMap::new();
        for name in self.manifest_inventory(false)? {
            let manifest = self.load_manifest(&name)?;
            found.insert(name, manifest);
        }
        Ok(found)
    }

    /// Inventory object paths without trusting the prefix/extension alone.
    /// Unpublished chunks from interrupted ingests are swept on explicit GC.
    fn all_objects(&self) -> Result<BTreeMap<String, (PathBuf, u64)>> {
        self.guard()?;
        let mut found = BTreeMap::new();
        let objects_dir = self.root.join("objects");
        for prefix in read_dir_pinned(&objects_dir)? {
            let prefix = prefix?;
            let label = prefix
                .file_name()
                .into_string()
                .map_err(|_| anyhow!("non-UTF8 object prefix"))?;
            ensure!(
                label.len() == 2
                    && label
                        .bytes()
                        .all(|c| c.is_ascii_hexdigit() && !c.is_ascii_uppercase()),
                "unexpected object prefix"
            );
            let prefix_path = objects_dir.join(&label);
            checked_real_directory(&prefix_path)?;
            for entry in read_dir_pinned(&prefix_path)? {
                let entry = entry?;
                let filename = entry
                    .file_name()
                    .into_string()
                    .map_err(|_| anyhow!("non-UTF8 object filename"))?;
                let hash = filename
                    .strip_suffix(".zst")
                    .ok_or_else(|| anyhow!("unexpected object filename"))?;
                ensure!(
                    valid_hash(hash) && hash.starts_with(&label),
                    "malformed object filename or prefix"
                );
                let object_path = prefix_path.join(&filename);
                let md = open_regular(&object_path)?.metadata()?;
                ensure!(md.is_file(), "non-regular object entry");
                ensure!(
                    found.len() < 2_000_000,
                    "object inventory exceeds safety cap"
                );
                found.insert(hash.to_string(), (object_path, md.len()));
            }
        }
        Ok(found)
    }

    fn gc_plan_locked(&self, requested: &[String]) -> Result<GcPlan> {
        ensure!(requested.len() <= 10_000, "too many explicit archive names");
        let selected: BTreeSet<String> = requested.iter().cloned().collect();
        ensure!(
            requested.len() == selected.len(),
            "duplicate archive selection"
        );
        for name in &selected {
            Self::machine_parts(name)?;
        }
        let manifests = self.all_manifests()?;
        for name in &selected {
            ensure!(manifests.contains_key(name), "unknown archive: {name}");
        }

        let mut retained_hashes = BTreeSet::new();
        let mut sha = Sha256::new();
        sha.update(b"Harbor CAS GC plan v1\0");
        sha.update(self.id.as_bytes());
        // Bind confirm token to every manifest's content, including archives
        // not slated for deletion. This prevents stale-plan confirmation.
        for (name, manifest) in &manifests {
            let mut original = Vec::new();
            open_regular(&self.manifest_path(name)?)?
                .take(MAX_MANIFEST + 1)
                .read_to_end(&mut original)?;
            ensure!(
                original.len() as u64 <= MAX_MANIFEST,
                "oversized manifest during GC"
            );
            sha.update((name.len() as u64).to_le_bytes());
            sha.update(name.as_bytes());
            sha.update((original.len() as u64).to_le_bytes());
            sha.update(Sha256::digest(&original));
            if !selected.contains(name) {
                // The complete retained incremental dependency graph must be
                // present, acyclic and UUID-consistent before deleting anything.
                // This also protects against preexisting malformed graph roots.
                let mut node = name.as_str();
                let mut visited = BTreeSet::new();
                while let Some(identity) = manifests
                    .get(node)
                    .and_then(|manifest| manifest.identity.as_ref())
                {
                    ensure!(visited.insert(node), "cyclic retained parent graph");
                    ensure!(visited.len() <= 128, "retained parent depth exceeded");
                    ensure!(
                        identity.protocol == 2,
                        "unsupported retained Btrfs protocol"
                    );
                    match (&identity.parent_uuid, &identity.parent_archive) {
                        (None, None) => break,
                        (Some(parent_uuid), Some(parent)) => {
                            ensure!(
                                !selected.contains(parent),
                                "retained archive {name} still needs parent {parent}"
                            );
                            let ancestor = manifests.get(parent).ok_or_else(|| {
                                anyhow!("retained archive {name} has missing parent {parent}")
                            })?;
                            ensure!(
                                ancestor
                                    .identity
                                    .as_ref()
                                    .is_some_and(|i| i.source_uuid == *parent_uuid),
                                "retained archive {name} parent UUID mismatch"
                            );
                            node = parent;
                        }
                        _ => return Err(anyhow!("incomplete retained parent link")),
                    }
                }
                for part in &manifest.objects {
                    retained_hashes.insert(part.hash.clone());
                }
                // No existing retained backup may depend on a missing or
                // damaged stream, even if the selected archive is removable.
                self.verify(name)?;
            }
        }
        for name in &selected {
            sha.update(name.as_bytes());
            sha.update([0u8]);
        }
        let objects = self.all_objects()?;
        let mut orphans = 0usize;
        let mut reclaim_bytes = 0u64;
        for (hash, (_, size)) in &objects {
            sha.update(hash.as_bytes());
            sha.update(size.to_le_bytes());
            if !retained_hashes.contains(hash) {
                orphans += 1;
                reclaim_bytes = reclaim_bytes
                    .checked_add(*size)
                    .ok_or_else(|| anyhow!("reclaim size overflow"))?;
            }
        }
        for hash in retained_hashes {
            ensure!(
                objects.contains_key(&hash),
                "retained object missing: {hash}"
            );
        }
        Ok(GcPlan {
            repository: self.id,
            remove_archives: selected.into_iter().collect(),
            retain_archives: manifests
                .keys()
                .filter(|n| !requested.contains(n))
                .cloned()
                .collect(),
            orphan_objects: orphans,
            reclaim_bytes,
            plan_sha256: hex_digest(&sha.finalize()),
        })
    }

    /// Build dry-run under the exclusive repository lock, including immutable
    /// manifest graph, bytewise verification of all remaining archives, and
    /// a conservative object inventory. No file is removed.
    pub fn gc_preview(&self, names: &[String]) -> Result<GcPlan> {
        let _lock = self.lock()?;
        self.gc_plan_locked(names)
    }

    /// The *same* exclusive lock is held from plan validation to fsync after
    /// manifest deletion and orphan sweep. Manifest-first deletions make
    /// crashes leave reclaimable orphans, never retained streams without data.
    pub fn gc_confirm(&self, names: &[String], expected_digest: &str) -> Result<GcPlan> {
        ensure!(valid_hash(expected_digest), "invalid plan token");
        let _lock = self.lock()?;
        let plan = self.gc_plan_locked(names)?;
        ensure!(
            plan.plan_sha256 == expected_digest,
            "repository changed since preview; re-run dry-run"
        );
        for name in &plan.remove_archives {
            self.guard()?;
            let path = self.manifest_path(name)?;
            unlink_regular(&path)?;
        }
        // Recalculate after manifest deletion: if an error/crash interrupted
        // removal, a later explicit empty-selection sweep can reclaim orphans.
        let current = self.all_manifests()?;
        let referenced: BTreeSet<_> = current
            .values()
            .flat_map(|m| m.objects.iter().map(|e| e.hash.clone()))
            .collect();
        let objects = self.all_objects()?;
        // Filesystem directory fsync after EVERY unlink is prohibitively slow
        // on rotational XFS, even for a few thousand CAS chunks. Keep
        // directory FDs pinned while holding the same exclusive repository
        // lock, and sync once per changed hash-prefix directory. The archive
        // manifests have already been unlinked and fsynced above, so a
        // crash before this sweep completes can only leave ORPHANS, never
        // deprive a retained archive of referenced data.
        let mut changed_dirs: BTreeMap<PathBuf, File> = BTreeMap::new();
        let sweep = (|| -> Result<()> {
            for (hash, (path, _)) in objects {
                if referenced.contains(&hash) {
                    continue;
                }
                self.guard()?;
                let parent = path.parent().context("orphan object has no parent")?;
                if !changed_dirs.contains_key(parent) {
                    changed_dirs.insert(parent.to_path_buf(), checked_dir_open(parent)?);
                }
                let fd = changed_dirs
                    .get(parent)
                    .context("pinned orphan object directory missing")?;
                let leaf = basename_cstr(&path)?;
                let rc = unsafe { libc::unlinkat(fd.as_raw_fd(), leaf.as_ptr(), 0) };
                if rc < 0 {
                    return Err(io::Error::last_os_error())
                        .context("unlink pinned CAS orphan object");
                }
            }
            Ok(())
        })();
        // Sync even if a later unlink fails: a retry after partial cleanup
        // can reclaim any survivors via the ordinary empty-selection plan.
        let flush = changed_dirs.values().try_for_each(|dir| {
            dir.sync_all()
                .context("sync CAS orphan prefix after batch purge")
        });
        sweep?;
        flush?;
        Ok(plan)
    }

    pub fn snapshot_identity(&self, name: &str) -> Result<Option<SnapshotIdentity>> {
        Ok(self.load_manifest(name)?.identity)
    }

    fn validate_snapshot_identity(&self, name: &str, identity: &SnapshotIdentity) -> Result<()> {
        ensure!(identity.protocol == 2, "unsupported Btrfs send protocol");
        ensure!(!identity.source_uuid.is_nil(), "missing source UUID");
        match (identity.parent_uuid, identity.parent_archive.as_deref()) {
            (None, None) => Ok(()),
            (Some(parent_uuid), Some(parent_name)) => {
                ensure!(parent_uuid != identity.source_uuid, "self-parent snapshot");
                ensure!(parent_name != name, "self-parent archive");
                if let Some((machine, _)) = Self::machine_parts(name)? {
                    ensure!(
                        Self::machine_parts(parent_name)?.is_some_and(|(m, _)| m == machine),
                        "incremental parent must belong to the same machine"
                    );
                }
                let parent = self.load_manifest(parent_name)?;
                ensure!(
                    parent
                        .identity
                        .as_ref()
                        .is_some_and(|i| i.source_uuid == parent_uuid),
                    "incremental parent is not a verified archived snapshot"
                );
                Ok(())
            }
            _ => Err(anyhow!(
                "incremental parent UUID and parent archive must both be specified"
            )),
        }
    }

    pub fn ingest<R: Read, F: FnOnce() -> bool>(
        &self,
        name: &str,
        stream: R,
        eof_success: F,
    ) -> Result<IngestStats> {
        self.ingest_without_retry(name, stream, eof_success, None, &mut |_, _, _| {})
    }

    pub fn ingest_snapshot<R: Read, F: FnOnce() -> bool>(
        &self,
        name: &str,
        stream: R,
        eof_success: F,
        identity: SnapshotIdentity,
    ) -> Result<IngestStats> {
        self.ingest_without_retry(name, stream, eof_success, Some(identity), &mut |_, _, _| {})
    }

    /// Report bytes consumed from the source stream, new compressed bytes,
    /// and verified reused compressed bytes (not kernel/network I/O counters).
    pub fn ingest_snapshot_with_progress<R: Read, F: FnOnce() -> bool, P: FnMut(u64, u64, u64)>(
        &self,
        name: &str,
        stream: R,
        eof_success: F,
        identity: SnapshotIdentity,
        mut progress: P,
    ) -> Result<IngestStats> {
        self.ingest_without_retry(name, stream, eof_success, Some(identity), &mut progress)
    }

    fn ingest_without_retry<R: Read, F: FnOnce() -> bool>(
        &self,
        name: &str,
        stream: R,
        eof_success: F,
        identity: Option<SnapshotIdentity>,
        progress: &mut dyn FnMut(u64, u64, u64),
    ) -> Result<IngestStats> {
        let mut gate = || Ok(());
        let mut wait = |_| {};
        let mut session = IngestSession::new(0, &mut gate, &mut wait);
        self.ingest_inner(name, stream, eof_success, identity, progress, &mut session)
    }

    pub fn ingest_snapshot_with_retry<R: Read, F: FnOnce() -> bool, P: FnMut(u64, u64, u64)>(
        &self,
        name: &str,
        stream: R,
        eof_success: F,
        identity: SnapshotIdentity,
        mut progress: P,
        mut session: IngestSession<'_>,
    ) -> Result<RetryOutcome<IngestStats>> {
        ensure!(session.remaining <= 100, "retry bound exceeded");
        let value = self.ingest_inner(
            name,
            stream,
            eof_success,
            Some(identity),
            &mut progress,
            &mut session,
        )?;
        Ok(RetryOutcome {
            value,
            retries: session.retries,
        })
    }

    fn ingest_inner<R: Read, F: FnOnce() -> bool>(
        &self,
        name: &str,
        stream: R,
        eof_success: F,
        identity: Option<SnapshotIdentity>,
        progress: &mut dyn FnMut(u64, u64, u64),
        session: &mut IngestSession<'_>,
    ) -> Result<IngestStats> {
        let manifest_path = session.run(self, || {
            if let Some((machine, _)) = Self::machine_parts(name)? {
                let machines = self.root.join("machines");
                ensure_subdir(&self.root, "machines")?;
                let home = machines.join(machine);
                ensure_subdir(&machines, machine)?;
                ensure_subdir(&home, "manifests")?;
            }
            if let Some(ref identity) = identity {
                self.validate_snapshot_identity(name, identity)?;
            }
            self.manifest_path(name)
        })?;
        let mut raw_digest = Sha256::new();
        let mut raw_size = 0u64;
        let mut uploaded_bytes = 0u64;
        let mut reused_bytes = 0u64;
        let mut entries = Vec::new();
        let mut new_objects = 0usize;
        let mut reused_objects = 0usize;
        // StreamCDC owns a bounded buffer. When repository I/O stalls it
        // is not advanced; the OS pipe applies backpressure to btrfs send.
        let cdc = StreamCDC::new(stream, MIN_CHUNK, AVG_CHUNK, MAX_CHUNK);
        for chunk in cdc {
            let chunk = chunk.context("source stream read failed")?;
            ensure!(!chunk.data.is_empty(), "empty data chunk");
            ensure!(
                entries.len() < MAX_OBJECTS,
                "source exceeds maximum object index"
            );
            raw_digest.update(&chunk.data);
            raw_size = raw_size
                .checked_add(chunk.data.len() as u64)
                .ok_or_else(|| anyhow!("raw size overflow"))?;
            let hash = blake3::hash(&chunk.data).to_hex().to_string();
            // The currently processed raw chunk and its optional compressed
            // representation are kept across a transport retry. Already
            // present objects need neither recompression nor a temp write.
            let mut packed: Option<(Vec<u8>, Entry)> = None;
            let (entry, created) = session.run(self, || {
                if let Some(existing) = self.inspect_existing_object(&hash, chunk.data.len())? {
                    if packed.is_some() {
                        // A prior publish may have succeeded before fsync
                        // failed. Establish directory durability on retry.
                        let path = self.object_path(&hash, false)?;
                        checked_dir_open(path.parent().unwrap())?.sync_all()?;
                    }
                    return Ok((existing, false));
                }
                if packed.is_none() {
                    let bytes = zstd::bulk::compress(&chunk.data, 1)?;
                    let entry = Entry {
                        hash: hash.clone(),
                        raw_size: chunk.data.len(),
                        zstd_sha256: hex_digest(&bytes),
                        zstd_size: bytes.len(),
                    };
                    packed = Some((bytes, entry));
                }
                let (bytes, entry) = packed.as_ref().unwrap();
                self.guard()?;
                let path = self.object_path(&hash, true)?;
                let directory = path.parent().context("object has no parent")?;
                if write_unique(
                    directory,
                    path.file_name().unwrap().to_str().unwrap(),
                    bytes,
                )? {
                    Ok((entry.clone(), true))
                } else {
                    let existing = self
                        .inspect_existing_object(&hash, chunk.data.len())?
                        .context("existing content-addressed object disappeared")?;
                    checked_dir_open(directory)?.sync_all()?;
                    Ok((existing, false))
                }
            })?;
            if created {
                new_objects += 1;
                uploaded_bytes = uploaded_bytes.saturating_add(entry.zstd_size as u64);
            } else {
                reused_objects += 1;
                reused_bytes = reused_bytes.saturating_add(entry.zstd_size as u64);
            }
            entries.push(entry);
            progress(raw_size, uploaded_bytes, reused_bytes);
        }
        ensure!(
            eof_success(),
            "producer did not confirm successful EOF; no manifest published"
        );
        let hexsha = format!("{:x}", raw_digest.finalize());
        let manifest = Manifest {
            format: 1,
            repository: self.id,
            name: name.to_string(),
            raw_sha256: hexsha.clone(),
            raw_size,
            identity,
            objects: entries,
        };
        let data = serde_json::to_vec(&manifest)?;
        ensure!((data.len() as u64) <= MAX_MANIFEST, "manifest too large");
        // If a lease was lost, local GC could have reclaimed an unpublished
        // object. Read back the entire stream and revalidate the parent under
        // the SAME lease used to publish. A finalization retry never reads
        // from the producer, but must repeat remote readback for safety.
        session.run(self, || {
            self.guard()?;
            if let Some(ref identity) = manifest.identity {
                self.validate_snapshot_identity(name, identity)?;
            }
            let is_cifs = crate::mount_probe::actual_filesystem(&self.root)? == "cifs";
            let mut readback_sha256 = Sha256::new();
            for entry in &manifest.objects {
                readback_sha256.update(
                    self.read_object_before_commit(entry, is_cifs)
                        .context("remote object readback failed; archive not committed")?,
                );
            }
            ensure!(
                format!("{:x}", readback_sha256.finalize()) == hexsha,
                "remote readback stream SHA-256 mismatch; archive not committed"
            );
            self.guard()?;
            if !manifest_path.exists()
                && !manifest_path.is_symlink()
                && write_unique(
                    manifest_path.parent().unwrap(),
                    manifest_path.file_name().unwrap().to_str().unwrap(),
                    &data,
                )?
            {
                return Ok(());
            }
            let previous = self.load_manifest(name)?;
            ensure!(
                previous.raw_sha256 == manifest.raw_sha256
                    && previous.raw_size == manifest.raw_size
                    && previous.objects == manifest.objects
                    && previous.identity == manifest.identity,
                "existing manifest differs; will not overwrite archive"
            );
            checked_dir_open(manifest_path.parent().unwrap())?.sync_all()?;
            Ok(())
        })?;
        Ok(IngestStats {
            new_objects,
            reused_objects,
            raw_sha256: hexsha,
        })
    }
    /// Validate the complete manifest graph without reading object payloads.
    /// This is NOT a restore/integrity verdict. Only use it before a full
    /// verified read under the same repository read lease.
    pub fn restore_chain_metadata(&self, name: &str) -> Result<Vec<String>> {
        let mut seen = HashSet::new();
        let mut chain = Vec::new();
        let mut current = name.to_owned();
        let mut expected_uuid: Option<Uuid> = None;
        loop {
            ensure!(seen.insert(current.clone()), "cyclic incremental chain");
            ensure!(seen.len() <= 128, "incremental chain depth exceeded");
            let manifest = self.load_manifest(&current)?;
            let identity = manifest
                .identity
                .ok_or_else(|| anyhow!("missing Btrfs snapshot provenance"))?;
            ensure!(identity.protocol == 2, "unsupported Btrfs stream protocol");
            if let Some(expected) = expected_uuid {
                ensure!(
                    identity.source_uuid == expected,
                    "incremental parent UUID mismatch"
                );
            }
            chain.push(current.clone());
            match (identity.parent_uuid, identity.parent_archive) {
                (None, None) => break,
                (Some(uuid), Some(parent)) => {
                    expected_uuid = Some(uuid);
                    current = parent;
                }
                _ => return Err(anyhow!("incomplete parent chain")),
            }
        }
        chain.reverse();
        Ok(chain)
    }

    /// Return the fully verified chain, from original full send to target.
    pub fn verified_restore_chain(&self, name: &str) -> Result<Vec<String>> {
        let chain = self.restore_chain_metadata(name)?;
        for archive in &chain {
            self.verify(archive)?;
        }
        Ok(chain)
    }

    pub fn verify(&self, name: &str) -> Result<u64> {
        self.verify_into_readonly_sink(name, &mut io::sink())
    }

    /// Check every object and the complete SHA-256 while delivering the
    /// stream once. A later corrupt object can still cause failure after
    /// earlier verified chunks have been written. The sink MUST be read-only
    /// validation (e.g. btrfs receive --dump), not an actual restore target.
    /// Use recover_into for an actual restore with full preflight.
    pub fn verify_into_readonly_sink<W: Write>(&self, name: &str, output: &mut W) -> Result<u64> {
        let manifest = self.load_manifest(name)?;
        let mut digest = Sha256::new();
        let mut len = 0u64;
        for entry in &manifest.objects {
            let chunk = self.read_object(entry)?;
            len = len
                .checked_add(chunk.len() as u64)
                .context("raw length overflow")?;
            digest.update(&chunk);
            output.write_all(&chunk)?;
        }
        ensure!(
            len == manifest.raw_size && format!("{:x}", digest.finalize()) == manifest.raw_sha256,
            "full stream checksum mismatch"
        );
        Ok(len)
    }
    pub fn recover_into<W: Write>(&self, name: &str, output: &mut W) -> Result<u64> {
        // Full integrity pass first. On corruption, refuse to write any output.
        let expected = self.verify(name)?;
        let manifest = self.load_manifest(name)?;
        for entry in &manifest.objects {
            output.write_all(&self.read_object(entry)?)?;
        }
        Ok(expected)
    }
}

#[cfg(test)]
mod network_manifest_tests {
    use super::*;
    use std::io::{self, Read};

    struct FailingRemoteRead;
    impl Read for FailingRemoteRead {
        fn read(&mut self, _buffer: &mut [u8]) -> io::Result<usize> {
            Err(io::Error::from_raw_os_error(11))
        }
    }

    #[test]
    fn transient_store_fault_preserves_producer_and_verified_prefix() {
        use std::cell::Cell;
        use std::rc::Rc;
        let temp = tempfile::TempDir::new().unwrap();
        let repo = Repository::initialize(temp.path()).unwrap();
        // Inject a temporary I/O error after some data has already been
        // consumed. The producer's Read instance is not seekable/restartable.
        for percent in [10, 50, 90] {
            let input = vec![percent as u8; 20 * 1024 * 1024];
            let read_bytes = Rc::new(Cell::new(0usize));
            struct Counted<'a> {
                data: &'a [u8],
                bytes: Rc<Cell<usize>>,
            }
            impl Read for Counted<'_> {
                fn read(&mut self, buf: &mut [u8]) -> io::Result<usize> {
                    let n = self.data.read(buf)?;
                    self.bytes.set(self.bytes.get() + n);
                    Ok(n)
                }
            }
            let counter = read_bytes.clone();
            let fault = Cell::new(false);
            let mut gate = || Ok(());
            let mut wait = |_| {};
            let mut session = IngestSession::new(3, &mut gate, &mut wait);
            session.fault = Some(Box::new(|| {
                if !fault.get() && counter.get() >= input.len() * percent / 100 {
                    fault.set(true);
                    return Err(io::Error::from_raw_os_error(libc::EIO).into());
                }
                Ok(())
            }));
            let name = format!("fault-{percent}");
            let source = Counted {
                data: &input,
                bytes: read_bytes.clone(),
            };
            let stats = repo
                .ingest_inner(
                    &name,
                    source,
                    || true,
                    None,
                    &mut |_, _, _| {},
                    &mut session,
                )
                .unwrap();
            assert!(fault.get(), "fault must actually occur");
            assert_eq!(session.retries, 1);
            drop(session);
            assert_eq!(read_bytes.get(), input.len(), "no producer replay");
            assert!(stats.new_objects > 0);
            let mut restored = Vec::new();
            repo.recover_into(&name, &mut restored).unwrap();
            assert_eq!(restored, input);
        }
    }

    #[test]
    fn smb_filesystem_selects_atomic_no_replace_not_hardlink() {
        for magic in [0x517b, 0xff534d42, 0xfe534d42] {
            assert_eq!(publication_for_magic(magic), Publication::RenameNoReplace);
        }
        for magic in [0x6969, 0x9123683e, 0xef53, 0x01021994] {
            assert_eq!(publication_for_magic(magic), Publication::HardLink);
        }
    }

    #[test]
    fn atomic_rename_preserves_existing_destination_and_ambiguous_temp() {
        let temp = tempfile::TempDir::new().unwrap();
        let dir = checked_dir_open(temp.path()).unwrap();
        let name = "object.zst";
        let first = format!(".harbor-temp-{}", Uuid::new_v4());
        let next = format!(".harbor-temp-{}", Uuid::new_v4());
        let collision = format!(".harbor-temp-{}", Uuid::new_v4());
        let publish = |bytes: &[u8], scratch: &str| {
            write_unique_pinned(&dir, name, bytes, scratch, Publication::RenameNoReplace)
        };
        assert!(publish(b"immutable payload", &first).unwrap());
        assert!(!temp.path().join(&first).exists());
        assert!(!publish(b"other content", &next).unwrap());
        assert!(!temp.path().join(&next).exists());
        fs::write(temp.path().join(&collision), b"unowned").unwrap();
        let error = publish(b"other content", &collision).unwrap_err();
        assert!(error.downcast_ref::<TemporaryCreateCollision>().is_some());
        assert_eq!(fs::read(temp.path().join(&collision)).unwrap(), b"unowned");
        assert_eq!(
            fs::read(temp.path().join(name)).unwrap(),
            b"immutable payload"
        );
    }

    #[test]
    fn ambiguous_exclusive_create_retries_new_name_under_a_fresh_lease() {
        use std::cell::Cell;
        let temp = tempfile::TempDir::new().unwrap();
        let repo = Repository::initialize(temp.path()).unwrap();
        let dir = temp.path().join("manifests");
        let collision = format!(".harbor-temp-{}", Uuid::new_v4());
        let collision_path = dir.join(&collision);
        fs::write(&collision_path, b"unowned existing file").unwrap();
        let error = write_unique_named(&dir, "archive.json", b"new", &collision).unwrap_err();
        assert!(error.downcast_ref::<TemporaryCreateCollision>().is_some());
        assert!(
            !is_transient(&error),
            "EEXIST must not become globally transient"
        );
        assert!(!dir.join("archive.json").exists());
        let gates = Cell::new(0);
        let attempts = Cell::new(0);
        let mut gate = || {
            gates.set(gates.get() + 1);
            Ok(())
        };
        let mut waits = Vec::new();
        let mut wait = |seconds| waits.push(seconds);
        let mut session = IngestSession::new(2, &mut gate, &mut wait);
        let published = session
            .run(&repo, || {
                attempts.set(attempts.get() + 1);
                if attempts.get() == 1 {
                    write_unique_named(&dir, "archive.json", b"new", &collision)
                } else {
                    write_unique(&dir, "archive.json", b"new")
                }
            })
            .unwrap();
        assert!(published);
        assert_eq!(session.retries, 1);
        assert_eq!(gates.get(), 2);
        drop(session);
        assert_eq!(waits, vec![1]);
        assert_eq!(fs::read(&collision_path).unwrap(), b"unowned existing file");
        assert_eq!(fs::read(dir.join("archive.json")).unwrap(), b"new");
        assert!(!write_unique(&dir, "archive.json", b"replacement").unwrap());
        assert_eq!(fs::read(dir.join("archive.json")).unwrap(), b"new");

        let mut gate = || Ok(());
        let mut wait = |_| panic!("unrelated EEXIST must fail immediately");
        let mut session = IngestSession::new(2, &mut gate, &mut wait);
        assert!(
            session
                .run::<()>(&repo, || Err(
                    io::Error::from_raw_os_error(libc::EEXIST).into()
                ))
                .is_err()
        );
    }

    #[test]
    fn abandoned_manifest_temp_does_not_hide_committed_archives_or_relax_gc() {
        use std::os::unix::fs::symlink;
        let temp = tempfile::TempDir::new().unwrap();
        let repo = Repository::initialize(temp.path()).unwrap();
        repo.ingest("safe", &b"verified"[..], || true).unwrap();
        let dir = temp.path().join("manifests");
        let name = format!(".harbor-temp-{}", Uuid::new_v4());
        let path = dir.join(name);
        fs::write(&path, b"incomplete uncommitted record").unwrap();
        assert_eq!(repo.list_archives().unwrap().len(), 1);
        assert_eq!(repo.verify("safe").unwrap(), 8);
        assert!(repo.gc_preview(&[]).is_err());
        assert_eq!(fs::read(&path).unwrap(), b"incomplete uncommitted record");
        fs::remove_file(&path).unwrap();
        symlink(temp.path().join(".harbor-repo-id"), &path).unwrap();
        assert!(repo.list_archives().is_err());
        fs::remove_file(&path).unwrap();
        fs::write(dir.join(".harbor-temp-unknown"), b"unexpected").unwrap();
        assert!(repo.list_archives().is_err());
    }

    #[test]
    fn remote_manifest_eagain_retains_underlying_io_error_for_retry() {
        let err = read_manifest_json(FailingRemoteRead).unwrap_err();
        assert!(err.chain().any(|cause| {
            cause
                .downcast_ref::<io::Error>()
                .is_some_and(|e| e.raw_os_error() == Some(11))
        }));
    }

    #[test]
    fn cifs_reconnect_einval_is_only_a_readback_io_exception() {
        let transient = anyhow::Error::new(io::Error::from_raw_os_error(libc::EINVAL));
        assert!(cifs_reconnected_read_errno(&transient));
        for errno in [libc::EACCES, libc::ENOENT, libc::EIO, libc::ESTALE] {
            let unrelated = anyhow::Error::new(io::Error::from_raw_os_error(errno));
            assert!(!cifs_reconnected_read_errno(&unrelated));
        }
        let integrity_failure = anyhow!("compressed SHA-256 mismatch");
        assert!(!cifs_reconnected_read_errno(&integrity_failure));
    }

    #[test]
    fn malformed_manifest_remains_permanent_parse_error() {
        let err = read_manifest_json(&b"{broken"[..]).unwrap_err();
        assert!(
            !err.chain()
                .any(|cause| cause.downcast_ref::<io::Error>().is_some())
        );
    }
}
