//! The world tracker advances a shared base whenever it encodes movement.
//! A viewer cannot skip a relative packet. Only combine small, straight,
//! position-only steps, in the same integer units as VecDelta.
use crate::fast_hash::FxHashSet;
use crate::lan::{Body, entity::Tracker};
use horizon_protocol::{
    buf::Reader,
    ids::play::clientbound as pid,
    packets::play::{Clientbound as C, MoveEntity, MoveEntityPos, VecDelta},
};

pub(in crate::lan) struct Pending {
    delta: [i16; 3],
    ground: bool,
    since: u64,
}

impl Pending {
    fn packet(&self, id: i32) -> Body {
        C::MoveEntityPos(MoveEntityPos(MoveEntity {
            id,
            delta: Some(VecDelta::Linear(self.delta)),
            rotation: None,
            on_ground: self.ground,
        }))
        .encode()
        .into()
    }
}

fn small_step(payload: &[u8]) -> Option<([i16; 3], bool)> {
    let C::MoveEntityPos(p) = C::decode(pid::MOVE_ENTITY_POS, payload).ok()? else {
        return None;
    };
    let delta = match p.0.delta? {
        VecDelta::Linear(d) => d,
        VecDelta::Stepped(v, _) if v.len() == 1 && v[0].1 == 1 => v[0].0,
        _ => return None,
    };
    // At most a sixteenth of a block per axis. Preserve larger moves,
    // bounces and turns intact, including their original interpolation.
    delta
        .iter()
        .all(|v| v.unsigned_abs() <= 256)
        .then_some((delta, p.0.on_ground))
}

pub(super) fn pace(
    tracker: &mut Tracker,
    out: &mut Vec<Body>,
    mobs: &FxHashSet<i32>,
    tick: u64,
    severe: bool,
) {
    let held = &mut tracker.held_moves;
    let due = |id: i32| tick.wrapping_add(id as u64).is_multiple_of(4);
    let mut filtered = Vec::with_capacity(out.len());
    for body in out.drain(..).flat_map(Body::unpack) {
        let mut r = Reader::new(&body);
        let Ok(kind) = r.varint() else {
            filtered.push(body);
            continue;
        };
        let payload = &body[r.position()..];
        let Ok(id) = r.varint() else {
            filtered.push(body);
            continue;
        };
        if !mobs.contains(&id) {
            filtered.push(body);
            continue;
        }
        match kind {
            pid::SET_ENTITY_MOTION | pid::ROTATE_HEAD | pid::MOVE_ENTITY_ROT => {
                if severe || !due(id) {
                    continue;
                }
            }
            pid::MOVE_ENTITY_POS | pid::MOVE_ENTITY_POS_ROT | pid::ENTITY_POSITION_SYNC => {
                if kind == pid::MOVE_ENTITY_POS
                    && let Some((step, ground)) = small_step(payload)
                {
                    let entry = held.entry(id).or_insert(Pending {
                        delta: [0; 3],
                        ground,
                        since: tick,
                    });
                    if entry.ground == ground
                        && entry.delta.iter().all(|v| v.unsigned_abs() <= 3 * 256)
                    {
                        for (v, d) in entry.delta.iter_mut().zip(step) {
                            *v += d;
                        }
                        continue;
                    }
                }
                if let Some(prev) = held.remove(&id) {
                    filtered.push(prev.packet(id));
                }
            }
            _ => {}
        }
        filtered.push(body);
    }
    held.retain(|&id, p| {
        // Combine at most two small steps under moderate load, four under
        // severe load. Never drop a position delta after advancing its base.
        let period = if severe { 4 } else { 2 };
        if !tick.wrapping_add(id as u64).is_multiple_of(period)
            && tick.saturating_sub(p.since) < period - 1
        {
            return true;
        }
        filtered.push(p.packet(id));
        false
    });
    *out = filtered;
}

pub(super) fn flush(tracker: &mut Tracker, out: &mut Vec<Body>) {
    if !tracker.held_moves.is_empty() {
        out.splice(..0, tracker.held_moves.drain().map(|(id, p)| p.packet(id)));
    }
}
