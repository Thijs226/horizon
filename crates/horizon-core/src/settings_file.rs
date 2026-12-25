//! The game's settings files (`options.txt`, `horizon-*.txt`), saved whole.
use std::fs::{self, File, Metadata};
use std::io::{self, ErrorKind, Write};
use std::path::Path;
use std::sync::atomic::{AtomicU32, Ordering};

static SAVES: AtomicU32 = AtomicU32::new(0);

/// Stage and sync the complete settings before replacing the destination when its access
/// rules can be preserved. Otherwise keep its inode: retain a proven-private recovery
/// copy if possible, or write directly when we cannot establish safe staging. An in-place
/// save is not atomic; only the staged fallback can retain a copy after a write failure.
pub fn write(path: &Path, text: &str) -> io::Result<()> {
    if fs::read(path).is_ok_and(|old| old == text.as_bytes()) {
        return Ok(());
    }
    let old = match retry_sharing(|| File::options().write(true).open(path)) {
        Ok(old) => {
            let metadata = old.metadata()?;
            Some((old, metadata))
        }
        Err(e) if e.kind() == ErrorKind::NotFound => None,
        // Closed to writing: it stays as it is.
        Err(e) => return Err(e),
    };
    // std does not expose a safe native ACL check/copy here on other platforms. Replacing
    // the file could change its ACL; even a sibling recovery copy could inherit a more
    // permissive ACL. Save through the opened destination without making such a copy.
    #[cfg(not(any(target_os = "linux", target_os = "android")))]
    if let Some((old, _)) = old {
        return write_synced(old, text);
    }
    #[cfg(any(target_os = "linux", target_os = "android"))]
    if old
        .as_ref()
        .is_some_and(|(file, _)| access_acl(file).is_err())
        && let Some((old, _)) = old
    {
        // An unknown old access rule (for example a MAC label) could also restrict
        // readers who share our UID. Owner-only mode on a sibling would not prove
        // equivalent confidentiality. Do not stage these settings.
        return write_synced(old, text);
    }
    let target = match fs::canonicalize(path) {
        Ok(target) => target,
        Err(e) if e.kind() == ErrorKind::NotFound && old.is_none() => {
            // Stage a dangling link's first save beside its final destination too.
            first_save_target(path)?
        }
        Err(e) => return Err(e),
    };
    let (beside, file, local) = match stage(target.parent().unwrap_or(Path::new(".")), &target) {
        Ok((path, file)) => (path, file, true),
        // A writable file in a directory closed to new files still has to save.
        Err(e) if old.is_some() && e.kind() == ErrorKind::PermissionDenied => {
            let (path, file) = stage(&std::env::temp_dir(), &target)?;
            (path, file, false)
        }
        Err(e) => return Err(e),
    };
    let replace = if local {
        match &old {
            None => true,
            Some((old, metadata)) => prepare_replacement(old, metadata, &file),
        }
    } else {
        false
    };
    #[cfg(any(target_os = "linux", target_os = "android"))]
    if !replace
        && !private_stage(&file)
        && let Some((old, _)) = old
    {
        // Do not write settings to a stage whose privacy could not be established. It
        // is still empty: even if its removal fails, no settings have been exposed.
        drop(file);
        let _ = fs::remove_file(&beside);
        return write_synced(old, text);
    }
    write_synced(file, text).inspect_err(|_| {
        let _ = fs::remove_file(&beside);
    })?;
    if replace {
        match retry_sharing(|| fs::rename(&beside, &target)) {
            Ok(()) => return Ok(()),
            Err(e) if old.is_none() => return Err(e),
            Err(_) => {}
        }
    }
    // Preserve hard links, existing ACLs we cannot reproduce, and files whose readers deny
    // delete sharing. This in-place fallback keeps a recoverable stage but is not atomic.
    let (old, _) = old.ok_or(ErrorKind::NotFound)?;
    finish_in_place(old, &beside, text)
}

/// Resolve the final name of a missing file, including chains of relative and absolute links.
/// Keep the OS's treatment of parent directories; do not lexically collapse `..` past a link.
fn first_save_target(path: &Path) -> io::Result<std::path::PathBuf> {
    let mut target = path.to_owned();
    // The initial open/canonicalize already rejects loops. Bound this separate walk too.
    for _ in 0..=40 {
        match fs::read_link(&target) {
            Ok(link) => target = target.parent().unwrap_or(Path::new("")).join(link),
            Err(e) if e.kind() == ErrorKind::NotFound => return Ok(target),
            Err(e) => return Err(e),
        }
    }
    Err(io::Error::new(
        ErrorKind::InvalidInput,
        "too many settings file symlinks",
    ))
}

fn finish_in_place(old: File, beside: &Path, text: &str) -> io::Result<()> {
    // Keep using the opened inode, not a path that could have changed since validation.
    // Never remove the complete copy on a failed or interrupted in-place save.
    write_synced(old, text).map_err(|e| {
        io::Error::new(
            e.kind(),
            format!("{e}. Settings saved at {}", beside.display()),
        )
    })?;
    // The destination is committed and synced. A stale stage is undesirable, but reporting
    // failure here would lie to callers about the completed save.
    let _ = fs::remove_file(beside);
    Ok(())
}

fn retry_sharing<T>(operation: impl Fn() -> io::Result<T>) -> io::Result<T> {
    #[cfg(windows)]
    for _ in 0..3 {
        match operation() {
            Err(e) if matches!(e.raw_os_error(), Some(5 | 32 | 33)) => {
                std::thread::sleep(std::time::Duration::from_millis(10));
            }
            result => return result,
        }
    }
    operation()
}

fn stage(location: &Path, target: &Path) -> io::Result<(std::path::PathBuf, File)> {
    let mut options = File::options();
    options.create_new(true).write(true);
    #[cfg(unix)]
    {
        use std::os::unix::fs::OpenOptionsExt;
        options.mode(0o600);
    }
    for _ in 0..128 {
        let beside = location.join(beside_name(target, SAVES.fetch_add(1, Ordering::Relaxed)));
        match options.open(&beside) {
            Ok(file) => return Ok((beside, file)),
            Err(e) if e.kind() == ErrorKind::AlreadyExists => continue,
            Err(e) => return Err(e),
        }
    }
    Err(ErrorKind::AlreadyExists.into())
}

fn beside_name(target: &Path, save: u32) -> String {
    let name = target.file_name().unwrap_or_default().to_string_lossy();
    format!(".{name}.{}.{save}.new", std::process::id())
}

fn write_synced(mut file: File, text: &str) -> io::Result<()> {
    file.write_all(text.as_bytes())?;
    file.set_len(text.len() as u64)?;
    // On a Mac `sync_all` also empties the drive's own cache: 20 ms a file, on the game's thread.
    #[cfg(unix)]
    rustix::fs::fsync(&file)?;
    #[cfg(not(unix))]
    file.sync_all()?;
    Ok(())
}

/// A file with a second name would keep the old text under that one. Only replace an
/// existing Linux file when ownership, ordinary permissions and the access ACL can be
/// preserved. For other platforms without safe ACL inspection, keep the original inode.
#[cfg(any(target_os = "linux", target_os = "android"))]
fn prepare_replacement(old_file: &File, old: &Metadata, new_file: &File) -> bool {
    use std::os::unix::fs::MetadataExt;
    let Ok(new) = new_file.metadata() else {
        return false;
    };
    if old.nlink() != 1 || (old.uid(), old.gid()) != (new.uid(), new.gid()) {
        return false;
    }
    // chmod also updates the ACL mask: compare the stage's effective ACL after applying
    // the old mode. No contents have been written yet.
    if new_file.set_permissions(old.permissions()).is_err() {
        return false;
    }
    if let (Ok(old_acl), Ok(new_acl)) = (access_acl(old_file), access_acl(new_file))
        && old_acl == new_acl
        && new_file
            .metadata()
            .is_ok_and(|new| new.mode() & 0o7777 == old.mode() & 0o7777)
    {
        return true;
    }
    // The stage may inherit a different ACL from its parent directory. Make it private
    // again before writing the recoverable copy for the in-place fallback.
    let _ = new_file.set_permissions(new.permissions());
    false
}

#[cfg(any(target_os = "linux", target_os = "android"))]
fn private_stage(file: &File) -> bool {
    use std::os::unix::fs::MetadataExt;
    // With only Linux's known POSIX mode/access ACL, zero group and other mode bits
    // also zero the group/ACL mask and other entry: only the creating owner can read.
    file.metadata().is_ok_and(|meta| meta.mode() & 0o077 == 0) && access_acl(file).is_ok()
}

#[cfg(any(target_os = "linux", target_os = "android"))]
fn access_acl(file: &File) -> rustix::io::Result<Option<Vec<u8>>> {
    use rustix::fs::{fgetxattr, fgetxattr_query, flistxattr, flistxattr_query};
    use rustix::io::Errno;
    const ACL: &str = "system.posix_acl_access";
    const LIMIT: usize = 64 * 1024;
    // Other visible access-control metadata is not interpreted here (including MAC
    // labels). Do not decide it is harmless just because the POSIX ACL is absent;
    // use the in-place fallback instead.
    let size = flistxattr_query(file)?;
    if size > LIMIT {
        return Err(Errno::RANGE);
    }
    let mut names = vec![0; size];
    let size = if size == 0 {
        0
    } else {
        flistxattr(file, names.as_mut_slice())?
    };
    if names[..size].split(|&b| b == 0).any(unhandled_access_xattr) {
        return Err(Errno::NOTSUP);
    }
    let size = match fgetxattr_query(file, ACL) {
        Ok(size) if size != 0 && size <= LIMIT => size,
        Err(Errno::NODATA) => return Ok(None),
        Err(e) => return Err(e),
        Ok(_) => return Err(Errno::RANGE),
    };
    let mut acl = vec![0; size];
    if fgetxattr(file, ACL, acl.as_mut_slice())? != size {
        return Err(Errno::RANGE);
    }
    Ok(Some(acl))
}

#[cfg(any(target_os = "linux", target_os = "android"))]
fn unhandled_access_xattr(name: &[u8]) -> bool {
    // Only the POSIX access ACL and ordinary Linux user metadata are understood here.
    // Reject opaque security/system/trusted namespaces and ACL-like user metadata.
    !name.is_empty()
        && name != b"system.posix_acl_access"
        && (!name.starts_with(b"user.") || name.windows(3).any(|w| w.eq_ignore_ascii_case(b"acl")))
}

#[cfg(not(any(target_os = "linux", target_os = "android")))]
fn prepare_replacement(_: &File, _: &Metadata, _: &File) -> bool {
    // POSIX mode bits and Windows's read-only flag do not establish ACL equivalence.
    // This crate has no safe native ACL API on these platforms. New files can still be
    // staged and renamed; existing files already took the direct-write path.
    false
}

#[cfg(all(test, unix))]
mod tests {
    use super::*;
    use std::fs::Permissions;
    use std::io::Read;
    use std::os::unix::fs::{MetadataExt, PermissionsExt, symlink};

    fn scratch(name: &str) -> std::path::PathBuf {
        let name = format!("horizon-settings-file-{name}-{}", std::process::id());
        let dir = std::env::temp_dir().join(name);
        let _ = fs::remove_dir_all(&dir);
        fs::create_dir_all(&dir).unwrap();
        dir
    }

    /// Ordinary compatible Linux files are replaced, so an old open handle keeps the
    /// previous bytes. Other platforms preserve the original file and its access rules.
    #[test]
    fn a_save_updates_the_file_a_link_names() {
        let dir = scratch("link");
        let shared = dir.join("shared");
        fs::create_dir_all(&shared).unwrap();
        let (file, link) = (shared.join("options.txt"), dir.join("options.txt"));
        symlink(&file, &link).unwrap();
        write(&link, "fov:0.5\n").unwrap();
        fs::set_permissions(&file, Permissions::from_mode(0o600)).unwrap();
        let mut open = File::open(&file).unwrap();
        let before = open.metadata().unwrap().ino();

        write(&link, "fov:0.75\n").unwrap();
        let mut old = String::new();
        open.read_to_string(&mut old).unwrap();
        #[cfg(any(target_os = "linux", target_os = "android"))]
        if matches!(access_acl(&open), Ok(None)) {
            assert_ne!(fs::metadata(&file).unwrap().ino(), before);
        }
        #[cfg(not(any(target_os = "linux", target_os = "android")))]
        assert_eq!(fs::metadata(&file).unwrap().ino(), before);
        if fs::metadata(&file).unwrap().ino() != before {
            assert_eq!(old, "fov:0.5\n");
        } else {
            assert_eq!(old, "fov:0.75\n");
        }
        assert!(link.is_symlink());
        assert_eq!(fs::read_to_string(&file).unwrap(), "fov:0.75\n");
        let saved = fs::metadata(&file).unwrap();
        assert_eq!(saved.mode() & 0o777, 0o600);
        assert_eq!(fs::read_dir(&shared).unwrap().count(), 1);

        write(&link, "fov:0.75\n").unwrap();
        assert_eq!(fs::metadata(&file).unwrap().ino(), saved.ino());

        fs::set_permissions(&shared, Permissions::from_mode(0o500)).unwrap();
        // A privileged test process can still create files here.
        let probe = shared.join("probe");
        if File::create_new(&probe).is_err() {
            write(&link, "fov:1.0\n").unwrap();
            assert_eq!(fs::read_to_string(&file).unwrap(), "fov:1.0\n");
        }
        fs::set_permissions(&shared, Permissions::from_mode(0o700)).unwrap();
        fs::remove_dir_all(&dir).unwrap();
    }

    #[test]
    fn a_first_save_follows_dangling_relative_and_absolute_link_chains() {
        let dir = scratch("dangling-chain");
        let shared = dir.join("shared");
        fs::create_dir(&shared).unwrap();
        let first = dir.join("first");
        let middle = shared.join("middle");
        let final_file = dir.join("final");
        symlink("shared/middle", &first).unwrap();
        symlink(&final_file, &middle).unwrap();
        write(&first, "first save\n").unwrap();
        assert_eq!(fs::read_to_string(&final_file).unwrap(), "first save\n");
        assert_eq!(fs::read_link(&first).unwrap(), Path::new("shared/middle"));
        assert_eq!(fs::read_link(&middle).unwrap(), final_file);
        fs::remove_file(&final_file).unwrap();
        fs::remove_file(&middle).unwrap();
        symlink("../final", &middle).unwrap();
        write(&first, "relative save\n").unwrap();
        assert_eq!(fs::read_to_string(&final_file).unwrap(), "relative save\n");
        assert_eq!(fs::read_link(&middle).unwrap(), Path::new("../final"));
        fs::remove_file(&middle).unwrap();
        symlink("../first", &middle).unwrap();
        assert!(write(&first, "cycle\n").is_err());
        assert_eq!(fs::read_to_string(&final_file).unwrap(), "relative save\n");
        assert_eq!(fs::read_link(&middle).unwrap(), Path::new("../first"));
        fs::remove_dir_all(&dir).unwrap();
    }

    #[cfg(target_os = "linux")]
    fn restrictive_acl(uid: u32) -> Vec<u8> {
        // Linux POSIX ACL xattr v2: owner rw, named user denied, group/mask/other r.
        let named = if uid == 65534 { 65533 } else { 65534 };
        let mut bytes = 2u32.to_le_bytes().to_vec();
        for (tag, mode, id) in [
            (1u16, 6u16, u32::MAX),
            (2, 0, named),
            (4, 4, u32::MAX),
            (16, 4, u32::MAX),
            (32, 4, u32::MAX),
        ] {
            bytes.extend_from_slice(&tag.to_le_bytes());
            bytes.extend_from_slice(&mode.to_le_bytes());
            bytes.extend_from_slice(&id.to_le_bytes());
        }
        bytes
    }

    #[cfg(target_os = "linux")]
    #[test]
    fn a_save_keeps_a_restrictive_access_acl_and_its_file() {
        use rustix::fs::{XattrFlags, fgetxattr, fsetxattr};
        let dir = scratch("access-acl");
        let path = dir.join("options.txt");
        fs::write(&path, "old\n").unwrap();
        let old = File::open(&path).unwrap();
        let acl = restrictive_acl(old.metadata().unwrap().uid());
        match fsetxattr(&old, "system.posix_acl_access", &acl, XattrFlags::empty()) {
            Ok(()) => {}
            Err(rustix::io::Errno::NOTSUP) => {
                fs::remove_dir_all(&dir).unwrap();
                return;
            }
            Err(e) => panic!("setting scratch ACL: {e}"),
        }
        let before = old.metadata().unwrap();
        write(&path, "new\n").unwrap();
        let saved = File::open(&path).unwrap();
        assert_eq!(fs::read_to_string(&path).unwrap(), "new\n");
        let mut actual = vec![0; acl.len()];
        assert_eq!(
            fgetxattr(&saved, "system.posix_acl_access", actual.as_mut_slice()).unwrap(),
            acl.len()
        );
        assert_eq!(actual, acl);
        assert_eq!(saved.metadata().unwrap().ino(), before.ino());
        fs::remove_dir_all(&dir).unwrap();
    }

    #[cfg(target_os = "linux")]
    #[test]
    fn a_save_does_not_inherit_a_different_acl_from_the_directory() {
        use rustix::fs::{XattrFlags, fgetxattr_query, fsetxattr};
        let dir = scratch("default-acl");
        let path = dir.join("options.txt");
        fs::write(&path, "old\n").unwrap();
        let old = File::open(&path).unwrap();
        let acl = restrictive_acl(old.metadata().unwrap().uid());
        let parent = File::open(&dir).unwrap();
        match fsetxattr(
            &parent,
            "system.posix_acl_default",
            &acl,
            XattrFlags::empty(),
        ) {
            Ok(()) => {}
            Err(rustix::io::Errno::NOTSUP) => {
                fs::remove_dir_all(&dir).unwrap();
                return;
            }
            Err(e) => panic!("setting scratch default ACL: {e}"),
        }
        let before = old.metadata().unwrap();
        assert_eq!(
            fgetxattr_query(&old, "system.posix_acl_access"),
            Err(rustix::io::Errno::NODATA)
        );
        write(&path, "new\n").unwrap();
        let saved = File::open(&path).unwrap();
        assert_eq!(fs::read_to_string(&path).unwrap(), "new\n");
        assert_eq!(
            fgetxattr_query(&saved, "system.posix_acl_access"),
            Err(rustix::io::Errno::NODATA)
        );
        assert_eq!(saved.metadata().unwrap().ino(), before.ino());
        fs::remove_dir_all(&dir).unwrap();
    }

    #[cfg(target_os = "linux")]
    #[test]
    fn a_save_can_replace_a_file_with_the_same_inherited_access_acl() {
        use rustix::fs::{XattrFlags, fgetxattr, fsetxattr};
        let dir = scratch("matching-acl");
        let parent = File::open(&dir).unwrap();
        let acl = restrictive_acl(parent.metadata().unwrap().uid());
        match fsetxattr(
            &parent,
            "system.posix_acl_default",
            &acl,
            XattrFlags::empty(),
        ) {
            Ok(()) => {}
            Err(rustix::io::Errno::NOTSUP) => {
                fs::remove_dir_all(&dir).unwrap();
                return;
            }
            Err(e) => panic!("setting scratch default ACL: {e}"),
        }
        let path = dir.join("options.txt");
        fs::write(&path, "old\n").unwrap();
        fs::set_permissions(&path, Permissions::from_mode(0o644)).unwrap();
        let mut old = File::open(&path).unwrap();
        let old_inode = old.metadata().unwrap().ino();
        let mut before = vec![0; acl.len()];
        assert_eq!(
            fgetxattr(&old, "system.posix_acl_access", before.as_mut_slice()).unwrap(),
            acl.len()
        );
        write(&path, "new\n").unwrap();
        let saved = File::open(&path).unwrap();
        let mut after = vec![0; acl.len()];
        assert_eq!(
            fgetxattr(&saved, "system.posix_acl_access", after.as_mut_slice()).unwrap(),
            acl.len()
        );
        assert_eq!(after, before);
        let equivalent_access = access_acl(&old).is_ok();
        let mut old_text = String::new();
        old.read_to_string(&mut old_text).unwrap();
        if equivalent_access {
            assert_ne!(saved.metadata().unwrap().ino(), old_inode);
            assert_eq!(old_text, "old\n");
        } else {
            // A labeled filesystem may have additional access rules we cannot compare.
            assert_eq!(saved.metadata().unwrap().ino(), old_inode);
            assert_eq!(old_text, "new\n");
        }
        assert_eq!(fs::read_to_string(&path).unwrap(), "new\n");
        fs::remove_dir_all(&dir).unwrap();
    }

    #[cfg(target_os = "linux")]
    #[test]
    fn a_recovery_stage_must_have_proven_owner_only_access() {
        use rustix::fs::{XattrFlags, fsetxattr};
        let dir = scratch("private-stage");
        let (stage_path, file) = stage(&dir, &dir.join("options.txt")).unwrap();
        if access_acl(&file).is_ok() {
            assert!(private_stage(&file));
        }
        file.set_permissions(Permissions::from_mode(0o644)).unwrap();
        assert!(!private_stage(&file));
        file.set_permissions(Permissions::from_mode(0o600)).unwrap();
        // Other visible ACL schemes cannot be interpreted as POSIX owner-only access.
        match fsetxattr(&file, "user.example_acl", b"unknown", XattrFlags::empty()) {
            Ok(()) => assert!(!private_stage(&file)),
            Err(rustix::io::Errno::NOTSUP) => {}
            Err(e) => panic!("setting scratch xattr: {e}"),
        }
        assert_eq!(fs::metadata(stage_path).unwrap().len(), 0);
        fs::remove_dir_all(&dir).unwrap();
    }

    #[cfg(target_os = "linux")]
    #[test]
    fn unknown_access_metadata_is_not_treated_as_an_absent_posix_acl() {
        for name in [
            b"security.selinux".as_slice(),
            b"security.SMACK64",
            b"security.capability",
            b"system.opaque",
            b"trusted.opaque",
            b"user.example_ACL",
        ] {
            assert!(unhandled_access_xattr(name), "{name:?}");
        }
        for name in [b"".as_slice(), b"system.posix_acl_access", b"user.comment"] {
            assert!(!unhandled_access_xattr(name), "{name:?}");
        }
    }

    #[test]
    fn in_place_save_keeps_the_opened_destination_if_its_name_changes() {
        let dir = scratch("opened-fallback");
        let target = dir.join("options.txt");
        let previous_name = dir.join("original.txt");
        let beside = dir.join("stage.new");
        fs::write(&target, "old\n").unwrap();
        let original = File::options().write(true).open(&target).unwrap();
        fs::rename(&target, &previous_name).unwrap();
        fs::write(&target, "unrelated\n").unwrap();
        fs::write(&beside, "new\n").unwrap();
        finish_in_place(original, &beside, "new\n").unwrap();
        assert_eq!(fs::read_to_string(&previous_name).unwrap(), "new\n");
        assert_eq!(fs::read_to_string(&target).unwrap(), "unrelated\n");
        assert!(!beside.exists());
        fs::remove_dir_all(&dir).unwrap();
    }

    #[test]
    fn a_committed_in_place_save_does_not_fail_if_stage_cleanup_fails() {
        let dir = scratch("cleanup-failure");
        let file = dir.join("options.txt");
        let other = dir.join("other-name.txt");
        let beside = dir.join("stage.new");
        fs::write(&file, "old\n").unwrap();
        fs::hard_link(&file, &other).unwrap();
        // A directory cannot be unlinked by remove_file, whatever the test user's privileges.
        fs::create_dir(&beside).unwrap();
        let open = File::options().write(true).open(&file).unwrap();
        finish_in_place(open, &beside, "new\n").unwrap();
        assert_eq!(fs::read_to_string(&file).unwrap(), "new\n");
        assert_eq!(fs::read_to_string(&other).unwrap(), "new\n");
        assert!(beside.is_dir());
        fs::remove_dir_all(&dir).unwrap();
    }

    #[test]
    fn a_save_preserves_shared_files_and_unrelated_links() {
        let dir = scratch("names");
        let (file, second, other) = (dir.join("a.txt"), dir.join("b.txt"), dir.join("other"));
        fs::write(&file, "fov:0.5\n").unwrap();
        fs::write(&other, "not a setting").unwrap();
        let next = SAVES.load(Ordering::Relaxed);
        for save in next..next + 8 {
            symlink(&other, dir.join(beside_name(&file, save))).unwrap();
        }
        write(&file, "fov:0.75\n").unwrap();
        assert_eq!(fs::read_to_string(&file).unwrap(), "fov:0.75\n");
        assert!(!file.is_symlink());
        assert_eq!(fs::read_to_string(&other).unwrap(), "not a setting");

        fs::hard_link(&file, &second).unwrap();
        write(&file, "fov:1.0\n").unwrap();
        assert_eq!(fs::read_to_string(&second).unwrap(), "fov:1.0\n");
        assert_eq!(fs::metadata(&file).unwrap().nlink(), 2);
        fs::remove_dir_all(&dir).unwrap();
    }
}

#[cfg(all(test, windows))]
#[test]
fn an_open_file_that_denies_replacement_still_saves() {
    use std::os::windows::fs::OpenOptionsExt;
    let path = std::env::temp_dir().join(format!("horizon-deny-delete-{}", std::process::id()));
    fs::write(&path, "old").unwrap();
    // FILE_SHARE_READ | FILE_SHARE_WRITE, without FILE_SHARE_DELETE.
    let open = File::options()
        .read(true)
        .share_mode(3)
        .open(&path)
        .unwrap();
    write(&path, "new").unwrap();
    assert_eq!(fs::read_to_string(&path).unwrap(), "new");
    drop(open);
    fs::remove_file(path).unwrap();
}
