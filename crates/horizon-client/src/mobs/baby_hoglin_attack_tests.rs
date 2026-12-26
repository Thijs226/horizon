//! Baby hoglins hunt and hit players in Java Edition, with weaker blows and
//! no upward throw, and they flee when hurt (`HoglinAi.findNearestValidAttackTarget`,
//! `HoglinAi.initFightActivity`, `HoglinBase.hurtAndThrowTarget`,
//! `HoglinAi.wasHurtBy`). Adults keep the same hunt and the adult blow.
use super::*;
use crate::mobs::world::{test_player, with_built_test_world};
use std::sync::Arc;

fn floor(world: &mut crate::world::World, registry: &horizon_world::registry::BlockRegistry) {
    let stone = registry.default_state("minecraft:stone").unwrap();
    for cx in -1..1 {
        for cz in -1..1 {
            world.chunks.insert(
                (cx, cz),
                std::sync::Arc::new(crate::chunk::Chunk::empty(cx, cz)),
            );
        }
    }
    for x in -4..5 {
        for z in -4..5 {
            world.set(x, 63, z, stone).unwrap();
        }
    }
}

fn hoglin(types: &crate::mobs::MobTypes, baby: bool) -> Mob {
    let mut m = Mob::new(
        1,
        Arc::new(types.types["minecraft:hoglin"].clone()),
        Vec3::new(0.5, 64.0, 0.5),
        0.0,
    );
    crate::mobs::ai::register(&mut m);
    crate::mobs::finalize::set_baby(&mut m, baby);
    m.persistent = true;
    m.on_ground = true;
    // The test world is the Overworld, where a hoglin converts unless
    // `IsImmuneToZombification` (`extra.flag2`) is set.
    m.extra.flag2 = true;
    m
}

fn attack_amount(events: &[MobEvent]) -> Option<f32> {
    events.iter().find_map(|e| match e {
        MobEvent::AttackPlayer(amount, ..) => Some(*amount),
        MobEvent::ForPlayer { event, .. } => match &**event {
            MobEvent::AttackPlayer(amount, ..) => Some(*amount),
            _ => None,
        },
        _ => None,
    })
}

fn pushed(events: &[MobEvent]) -> bool {
    events.iter().any(|e| match e {
        MobEvent::Push { .. } => true,
        MobEvent::ForPlayer { event, .. } => matches!(**event, MobEvent::Push { .. }),
        _ => false,
    })
}

fn tick_hoglin(
    m: &mut Mob,
    w: &mut MobWorld<'_>,
    level: &mut crate::health::TestLevel,
    events: &mut Vec<MobEvent>,
) {
    w.game_time += 1;
    events.clear();
    crate::mobs::ai::tick(m, w, &mut level.level(), events);
}

/// Tick a hoglin beside a survival player and record the first target and hit.
fn hunt(baby: bool, ticks: i32) -> Option<(Option<Who>, Option<f32>, bool, f32)> {
    let mut out = None;
    let ran = with_built_test_world(&[], floor, |w, types| {
        let mut w = w.clone();
        w.player = Some(test_player(Vec3::new(1.5, 64.0, 0.5)));
        let mut m = hoglin(types, baby);
        let damage = m.attrs.attack_damage;
        let mut test_level = crate::health::TestLevel::new(0);
        let mut events = Vec::new();
        let mut first_target = None;
        let mut hit = None;
        let mut threw = false;
        for _ in 0..ticks {
            tick_hoglin(&mut m, &mut w, &mut test_level, &mut events);
            if first_target.is_none() {
                first_target = m.ai.target;
            }
            if hit.is_none()
                && let Some(amount) = attack_amount(&events)
            {
                hit = Some(amount);
                threw = pushed(&events);
            }
            if first_target.is_some() && hit.is_some() {
                break;
            }
        }
        out = Some((first_target.or(m.ai.target), hit, threw, damage));
    });
    ran.then_some(out).flatten()
}

/// `HoglinAi.findNearestValidAttackTarget`: a baby hoglin takes a nearby
/// survival player, the same hunt an adult starts.
#[test]
fn a_baby_hoglin_targets_a_nearby_player() {
    let Some((target, _, _, _)) = hunt(true, 80) else {
        return;
    };
    assert_eq!(
        target,
        Some(Who::Player),
        "a baby hoglin should take the nearby player as its attack target"
    );
}

/// Adult parity for the same hunt.
#[test]
fn an_adult_hoglin_targets_a_nearby_player() {
    let Some((target, _, _, _)) = hunt(false, 80) else {
        return;
    };
    assert_eq!(
        target,
        Some(Who::Player),
        "an adult hoglin should take the nearby player as its attack target"
    );
}

/// `HoglinAi.initFightActivity` gives a baby `MeleeAttack.create(15)`, and
/// `Hoglin.ageBoundaryReached` sets its attack damage to 0.5.
/// `HoglinBase.hurtAndThrowTarget` uses that damage as-is and skips the throw.
#[test]
fn a_baby_hoglin_hits_a_player_for_half_a_heart_without_throwing() {
    let Some((target, hit, _, damage)) = hunt(true, 120) else {
        return;
    };
    assert_eq!(
        target,
        Some(Who::Player),
        "the baby must first take the player"
    );
    assert_eq!(damage, 0.5, "a baby hoglin's attack damage is 0.5");
    assert_eq!(
        hit,
        Some(0.5),
        "a baby hoglin hits the player for its 0.5 attack damage"
    );
}

/// Adult parity: the adult blow is at least half of 6 and it throws the player.
#[test]
fn an_adult_hoglin_hits_and_throws_a_player() {
    let Some((target, hit, threw, damage)) = hunt(false, 120) else {
        return;
    };
    assert_eq!(
        target,
        Some(Who::Player),
        "the adult must first take the player"
    );
    assert_eq!(damage, 6.0, "an adult hoglin's attack damage is 6");
    let amount = hit.expect("an adult hoglin should hit the nearby player");
    assert!(
        (3.0..9.0).contains(&amount),
        "an adult hoglin's hit is 6/2 + nextInt(6): {amount}"
    );
    assert!(threw, "an adult hoglin throws the player it hits");
}

/// `HoglinAi.wasHurtBy`: a baby retreats from the attacker instead of
/// retaliating, and while that retreat lasts it does not take the player again.
#[test]
fn a_hurt_baby_hoglin_flees_the_player_instead_of_attacking() {
    let ran = with_built_test_world(&[], floor, |w, types| {
        let mut w = w.clone();
        w.player = Some(test_player(Vec3::new(1.5, 64.0, 0.5)));
        let mut m = hoglin(types, true);
        let mut test_level = crate::health::TestLevel::new(0);
        let mut events = Vec::new();
        for _ in 0..80 {
            tick_hoglin(&mut m, &mut w, &mut test_level, &mut events);
            if m.ai.target == Some(Who::Player) {
                break;
            }
        }
        assert_eq!(
            m.ai.target,
            Some(Who::Player),
            "the baby must be hunting before the hit"
        );
        m.ai.last_hurt_by = Some(Who::Player);
        m.ai.last_hurt_by_time = 5;
        tick_hoglin(&mut m, &mut w, &mut test_level, &mut events);
        assert!(
            m.extra.piglin.avoid.is_some(),
            "a hurt baby hoglin retreats from the attacker"
        );
        assert_eq!(m.ai.target, None, "the retreat drops the attack target");
        for _ in 0..20 {
            tick_hoglin(&mut m, &mut w, &mut test_level, &mut events);
            assert_eq!(
                m.ai.target, None,
                "a retreating baby hoglin does not take the player again"
            );
            assert!(
                attack_amount(&events).is_none(),
                "a retreating baby hoglin does not hit the player: {events:?}"
            );
        }
    });
    let _ = ran;
}

/// Adult parity for `HoglinAi.wasHurtBy`: an adult retaliates and keeps the
/// player as its attack target.
#[test]
fn a_hurt_adult_hoglin_retaliates_against_the_player() {
    let ran = with_built_test_world(&[], floor, |w, types| {
        let mut w = w.clone();
        w.player = Some(test_player(Vec3::new(1.5, 64.0, 0.5)));
        let mut m = hoglin(types, false);
        m.ai.last_hurt_by = Some(Who::Player);
        m.ai.last_hurt_by_time = 5;
        let mut test_level = crate::health::TestLevel::new(0);
        let mut events = Vec::new();
        for _ in 0..40 {
            tick_hoglin(&mut m, &mut w, &mut test_level, &mut events);
            if m.ai.target == Some(Who::Player) {
                break;
            }
        }
        assert_eq!(
            m.ai.target,
            Some(Who::Player),
            "a hurt adult hoglin retaliates against the player"
        );
        assert!(
            m.extra.piglin.avoid.is_none(),
            "an adult hoglin does not flee a player hit"
        );
    });
    let _ = ran;
}
