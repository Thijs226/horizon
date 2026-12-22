from pathlib import Path


def replace(path, old, new):
    p = Path(path)
    text = p.read_text()
    assert old in text, f"missing in {path}: {old[:80]!r}"
    assert text.count(old) == 1, f"duplicate in {path}: {old[:80]!r}"
    p.write_text(text.replace(old, new, 1))


replace(
    "launcher/src/rust_toolchain.rs",
    """//! It downloads only the official Rust components a build needs (`rustc`, `cargo`, `rust-std`, and
//! on Windows `rust-mingw`) from static.rust-lang.org, each pinned by its SHA-256 below, and
//! unpacks them into the launcher's data folder. No rustup or player-installed compiler is used.""",
    """//! It downloads only the official Rust components a build needs (`rustc`, `cargo`, `rust-std`, and
//! on Windows `rust-mingw`) from static.rust-lang.org (or the mirror `RUSTUP_DIST_SERVER` names),
//! each pinned by its SHA-256 below, and unpacks them into the launcher's data folder. No rustup or
//! player-installed compiler is used.""",
)

replace(
    "launcher/src/rust_toolchain.rs",
    """/// build with (`tools/ci/rust-version`; horizon-mixins needs 1.95 or newer). Bumping it also
/// updates [`DIST`] and each platform's component checksums below.
pub const VERSION: &str = include_str!("../../tools/ci/rust-version").trim_ascii();
const DIST: &str = "https://static.rust-lang.org/dist/2026-10-15";""",
    """/// build with (`tools/ci/rust-version`; horizon-mixins needs 1.95 or newer). Bumping it also
/// updates [`DIST_DATE`] and each platform's component checksums below.
pub const VERSION: &str = include_str!("../../tools/ci/rust-version").trim_ascii();
const DIST_SERVER: &str = "https://static.rust-lang.org";
const DIST_DATE: &str = "2026-10-15";

/// The base of Rust's `dist/<date>` tree: the official server, or the mirror named by
/// `RUSTUP_DIST_SERVER` (as rustup uses). Every archive is still checked against its pinned
/// SHA-256 and byte length, so a mirror can only serve the pinned bytes.
fn dist_base() -> String {
    dist_base_from(std::env::var("RUSTUP_DIST_SERVER").ok().as_deref())
}

fn dist_base_from(server: Option<&str>) -> String {
    let server = server
        .map(str::trim)
        .map(|server| server.trim_end_matches('/'))
        .filter(|server| !server.is_empty())
        .unwrap_or(DIST_SERVER);
    format!("{server}/dist/{DIST_DATE}")
}""",
)

replace(
    "launcher/src/rust_toolchain.rs",
    'format!("{DIST}/{file}")',
    'format!("{}/{file}", dist_base())',
)

replace(
    "launcher/src/rust_toolchain/tests.rs",
    """#[test]
fn a_component_archive_unpacks_as_its_installer_would() {""",
    """#[test]
fn rust_archives_can_come_from_a_dist_mirror() {
    assert_eq!(super::dist_base_from(None), "https://static.rust-lang.org/dist/2026-10-15");
    assert_eq!(super::dist_base_from(Some("   ")), "https://static.rust-lang.org/dist/2026-10-15");
    assert_eq!(
        super::dist_base_from(Some(" https://mirror.example/rust-static/ ")),
        "https://mirror.example/rust-static/dist/2026-10-15"
    );
}

#[test]
fn a_component_archive_unpacks_as_its_installer_would() {""",
)

replace(
    "docs/modding/src/how-to/native-mods/04-what-the-launcher-does.md",
    "   launcher's pinned Rust toolchain and required linker tools if needed; the player's Rust is not used.",
    """   launcher's pinned Rust toolchain and required linker tools if needed; the player's Rust is not used.
   The toolchain archives come from the official Rust server, or from a mirror set in
   `RUSTUP_DIST_SERVER`; each archive is still checked against its pinned SHA-256 and length.""",
)
