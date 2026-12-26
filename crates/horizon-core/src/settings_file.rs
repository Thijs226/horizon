//! The game's settings files (`options.txt`, `horizon-*.txt`), saved whole.
use std::fs::{self, File, Metadata};
use std::io::{self, ErrorKind, Write};
use std::path::Path;
use std::sync::atomic::{AtomicU32, Ordering};

static SAVES: AtomicU32 = AtomicU32::new(0);

/// Stage and sync the complete settings before replacing the destination. Where
/// replacement would break a shared file, retain the synced copy until the update succeeds.
pub fn write(path: &Path, text: &str) -> io::Result<()> {
    write_with(path, text, prepare_replacement, |from, to| {
        fs::rename(from, to)
    })
}

fn write_with(
    path: &Path,
    text: &str,
    prepare: impl FnOnce(&File, &Metadata, &File) -> io::Result<bool>,
    rename: impl Fn(&Path, &Path) -> io::Result<()>,
) -> io::Result<()> {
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
    // A writable mount may reject chmod or ACL changes on the stage. Keep the
    // original inode then, but only touch it after syncing a complete recovery copy.
    let replace = local
        && old
            .as_ref()
            .is_none_or(|(old, metadata)| prepare(old, metadata, &file).unwrap_or(false));
    write_synced(file, text).inspect_err(|_| {
        let _ = fs::remove_file(&beside);
    })?;
    if replace {
        match retry_sharing(|| rename(&beside, &target)) {
            Ok(()) => return Ok(()),
            Err(e) if old.is_none() => {
                let _ = fs::remove_file(&beside);
                return Err(e);
            }
            // A bind mount or Windows reader can deny replacement but allow writes.
            Err(_) => {}
        }
    }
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

/// A second name must keep seeing updates. Never change ownership by replacing the file.
fn prepare_replacement(_old_file: &File, old: &Metadata, new_file: &File) -> io::Result<bool> {
    #[cfg(unix)]
    {
        use std::os::unix::fs::MetadataExt;
        let new = new_file.metadata()?;
        if old.nlink() != 1 || (old.uid(), old.gid()) != (new.uid(), new.gid()) {
            return Ok(false);
        }
    }
    #[cfg(any(target_os = "linux", target_os = "android"))]
    copy_access_acl(_old_file, new_file)?;
    // Set the final mode after removing any inherited ACL and its group mask.
    new_file.set_permissions(old.permissions())?;
    Ok(true)
}

/// Preserve named entries, including explicit denials. A directory can also give
/// the stage a default ACL absent from the original. Query the access ACL directly
/// so unrelated attributes (e.g. a system-managed label) never disable staging.
#[cfg(any(target_os = "linux", target_os = "android"))]
fn copy_access_acl(old: &File, new: &File) -> io::Result<()> {
    use rustix::fs::{XattrFlags, fgetxattr, fgetxattr_query, fremovexattr, fsetxattr};
    use rustix::io::Errno;
    const ACL: &str = "system.posix_acl_access";
    match fgetxattr_query(old, ACL) {
        Ok(size) => {
            let mut acl = vec![0; size];
            let len = fgetxattr(old, ACL, acl.as_mut_slice())?;
            fsetxattr(new, ACL, &acl[..len], XattrFlags::empty())?;
        }
        Err(Errno::NODATA) => match fgetxattr_query(new, ACL) {
            Ok(_) => fremovexattr(new, ACL)?,
            Err(Errno::NODATA) => {}
            Err(e) => return Err(e.into()),
        },
        // Still replace with the permissions we could read.
        Err(Errno::NOTSUP | Errno::ACCESS | Errno::PERM) => {}
        Err(e) => return Err(e.into()),
    }
    Ok(())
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
        assert_ne!(fs::metadata(&file).unwrap().ino(), before);
        assert_eq!(old, "fov:0.5\n");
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
    fn a_save_copies_a_restrictive_access_acl() {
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
        assert_ne!(saved.metadata().unwrap().ino(), before.ino());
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
        assert_ne!(saved.metadata().unwrap().ino(), before.ino());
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
        let mut old_text = String::new();
        old.read_to_string(&mut old_text).unwrap();
        assert_ne!(saved.metadata().unwrap().ino(), old_inode);
        assert_eq!(old_text, "old\n");
        assert_eq!(fs::read_to_string(&path).unwrap(), "new\n");
        fs::remove_dir_all(&dir).unwrap();
    }

    #[cfg(target_os = "linux")]
    #[test]
    fn unrelated_attributes_do_not_bypass_the_staged_save() {
        use rustix::fs::{XattrFlags, fsetxattr};
        let dir = scratch("extra-attribute");
        let path = dir.join("options.txt");
        fs::write(&path, "original").unwrap();
        let mut old = File::open(&path).unwrap();
        match fsetxattr(&old, "user.example_acl", b"opaque", XattrFlags::empty()) {
            Ok(()) => {}
            Err(rustix::io::Errno::NOTSUP) => {
                fs::remove_dir_all(&dir).unwrap();
                return;
            }
            Err(e) => panic!("setting scratch xattr: {e}"),
        }
        write(&path, "new").unwrap();
        let mut previous = String::new();
        old.read_to_string(&mut previous).unwrap();
        assert_eq!(previous, "original");
        assert_eq!(fs::read_to_string(&path).unwrap(), "new");
        fs::remove_dir_all(&dir).unwrap();
    }

    #[test]
    fn unsupported_permissions_still_update_the_open_file() {
        let dir = scratch("unsupported-permissions");
        let path = dir.join("options.txt");
        fs::write(&path, "original").unwrap();
        let mut reader = File::open(&path).unwrap();
        write_with(
            &path,
            "new",
            |_, _, _| Err(ErrorKind::Unsupported.into()),
            |from, to| fs::rename(from, to),
        )
        .unwrap();
        let mut updated = String::new();
        reader.read_to_string(&mut updated).unwrap();
        assert_eq!(updated, "new");
        assert_eq!(fs::read_dir(&dir).unwrap().count(), 1);
        fs::remove_dir_all(dir).unwrap();
    }

    #[test]
    fn a_busy_destination_falls_back_only_for_an_existing_file() {
        let dir = scratch("busy-target");
        let path = dir.join("options.txt");
        let save = || {
            write_with(&path, "new settings", prepare_replacement, |_, _| {
                Err(ErrorKind::ResourceBusy.into())
            })
        };
        assert_eq!(save().unwrap_err().kind(), ErrorKind::ResourceBusy);
        assert!(!path.exists());
        fs::write(&path, "old").unwrap();
        let original = fs::metadata(&path).unwrap();
        save().unwrap();
        assert_eq!(fs::read_to_string(&path).unwrap(), "new settings");
        assert_eq!(fs::metadata(&path).unwrap().ino(), original.ino());
        assert_eq!(fs::read_dir(&dir).unwrap().count(), 1);
        fs::remove_dir_all(dir).unwrap();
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
