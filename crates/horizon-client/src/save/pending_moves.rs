//! Shutdown can rewrite an unloaded chunk while an entity that left it is written somewhere else.
//! The source keeps that entity until the destination record is on disk. A journal of those moves
//! lets the next open finish the source cleanup if the process stops in between, without leaving
//! two copies that a later pickup could turn into a duplicate.
use super::*;
use crate::entity_nbt;
use crate::fast_hash::FxHashSet;

/// One entity that a terminal save kept in `from` until `to` is written.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct PendingMove {
    pub uuid: [i32; 4],
    pub from: (i32, i32),
    pub to: (i32, i32),
}

const FILE: &str = "pending-moves.dat";

impl SaveDir {
    fn pending_moves_path(&self) -> PathBuf {
        self.root.join("entities").join(FILE)
    }

    /// Remember moves whose source still holds a fallback copy.
    pub fn store_pending_entity_moves(&self, moves: &[PendingMove]) -> Result<()> {
        if moves.is_empty() {
            return self.clear_pending_entity_moves();
        }
        self.pending_moves_ready.store(true, Ordering::Release);
        let path = self.pending_moves_path();
        if let Some(folder) = path.parent() {
            fs::create_dir_all(folder)?;
        }
        write_dat_durable(&path, encode_moves(moves))
    }

    /// Drop the journal after the source records no longer hold the moved entities.
    pub fn clear_pending_entity_moves(&self) -> Result<()> {
        let path = self.pending_moves_path();
        match fs::remove_file(&path) {
            Ok(()) => sync_folder(&path).map_err(Into::into),
            Err(error) if error.kind() == std::io::ErrorKind::NotFound => Ok(()),
            Err(error) => Err(error.into()),
        }
    }

    /// Finish a shutdown cleanup that a previous process left behind. Runs once per open, and
    /// never against a journal this process is still writing.
    pub(super) fn recover_pending_entity_moves(&self) {
        if self.pending_moves_ready.load(Ordering::Acquire) {
            return;
        }
        let _turn = self
            .pending_moves_lock
            .lock()
            .unwrap_or_else(|e| e.into_inner());
        if self.pending_moves_ready.swap(true, Ordering::AcqRel) {
            return;
        }
        if let Err(error) = self.apply_pending_entity_moves() {
            log::warn!("Horizon: could not finish entity moves left by the last stop: {error}");
            self.pending_moves_ready.store(false, Ordering::Release);
        }
    }

    fn apply_pending_entity_moves(&self) -> Result<()> {
        let path = self.pending_moves_path();
        let moves = match try_read_dat(&path) {
            Err(DatIssue::Missing) => return Ok(()),
            Err(DatIssue::Unreadable(why)) => {
                log::warn!(
                    "{}: {why}; leaving stored entity copies as they are",
                    path.display()
                );
                return Ok(());
            }
            Ok(tag) => decode_moves(&tag),
        };
        if moves.is_empty() {
            return self.clear_pending_entity_moves();
        }
        let mut by_source: HashMap<(i32, i32), FxHashSet<[i32; 4]>> = HashMap::new();
        for mv in &moves {
            let dest = self.try_load_entities_raw(mv.to.0, mv.to.1)?;
            if tree_has_uuid(&dest, mv.uuid) {
                by_source.entry(mv.from).or_default().insert(mv.uuid);
            }
        }
        let mut rewritten = Vec::new();
        for (from, uuids) in by_source {
            let stored = self.try_load_entities_raw(from.0, from.1)?;
            rewritten.push((from, without_uuids(stored, &uuids)));
        }
        if !rewritten.is_empty() {
            self.save_entities(rewritten)?;
            self.flush_durable()?;
        }
        self.clear_pending_entity_moves()
    }

    /// [`Self::try_load_entities`] without running recovery, for the recovery itself.
    fn try_load_entities_raw(&self, x: i32, z: i32) -> Result<Vec<Tag>> {
        self.load_entities_from(x, z, None, || self.try_read_record("entities", x, z))
    }
}

fn encode_moves(moves: &[PendingMove]) -> Tag {
    Tag::compound([(
        "moves",
        Tag::List(
            moves
                .iter()
                .map(|mv| {
                    Tag::compound([
                        ("UUID", Tag::IntArray(mv.uuid.to_vec())),
                        ("from", Tag::IntArray(vec![mv.from.0, mv.from.1])),
                        ("to", Tag::IntArray(vec![mv.to.0, mv.to.1])),
                    ])
                })
                .collect(),
        ),
    )])
}

fn decode_moves(tag: &Tag) -> Vec<PendingMove> {
    let Some(Tag::List(list)) = tag.get("moves") else {
        return Vec::new();
    };
    list.iter()
        .filter_map(|entry| {
            let uuid = entity_nbt::uuid(entry)?;
            let from = int_pair(entry.get("from"))?;
            let to = int_pair(entry.get("to"))?;
            Some(PendingMove { uuid, from, to })
        })
        .collect()
}

fn int_pair(tag: Option<&Tag>) -> Option<(i32, i32)> {
    match tag {
        Some(Tag::IntArray(v)) if v.len() == 2 => Some((v[0], v[1])),
        _ => None,
    }
}

fn tree_has_uuid(trees: &[Tag], uuid: [i32; 4]) -> bool {
    trees.iter().any(|tree| tag_has_uuid(tree, uuid))
}

fn tag_has_uuid(tag: &Tag, uuid: [i32; 4]) -> bool {
    entity_nbt::uuid(tag) == Some(uuid)
        || entity_nbt::riders(tag).any(|rider| tag_has_uuid(rider, uuid))
}

fn without_uuids(stored: Vec<Tag>, gone: &FxHashSet<[i32; 4]>) -> Vec<Tag> {
    let mut out = Vec::with_capacity(stored.len());
    for tree in stored {
        let mut got_off = Vec::new();
        out.extend(rest_of(tree, gone, &mut got_off));
        out.append(&mut got_off);
    }
    out
}

fn rest_of(mut tree: Tag, gone: &FxHashSet<[i32; 4]>, got_off: &mut Vec<Tag>) -> Option<Tag> {
    let kept = entity_nbt::uuid(&tree).is_none_or(|uuid| !gone.contains(&uuid));
    for &key in entity_nbt::rider_keys(&tree) {
        if let Tag::Compound(fields) = &mut tree
            && let Some(Tag::List(riders)) = fields.get_mut(&key.into())
            && !riders.is_empty()
        {
            let mut rest = Vec::with_capacity(riders.len());
            for rider in std::mem::take(riders) {
                rest.extend(rest_of(rider, gone, got_off));
            }
            if !kept {
                got_off.append(&mut rest);
            } else if rest.is_empty() {
                fields.remove(&key.into());
            } else {
                *riders = rest;
            }
        }
    }
    kept.then_some(tree)
}
