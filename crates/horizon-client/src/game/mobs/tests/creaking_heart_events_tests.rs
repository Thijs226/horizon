//! `CreakingHeartBlockEntity`: the creaking a heart spawns posts
//! `ENTITY_PLACE` and entity event 60 (the poof cloud) at its position
//! (`spawnProtector`), each resin clump the hurt heart spreads posts
//! `BLOCK_PLACE` from the heart's own state (`creakingHurt`), and shearing a
//! copper golem posts `SHEAR` at the golem from the player
//! (`CopperGolem.mobInteract`).
use super::super::*;
use horizon_client::chunk::Chunk;
use horizon_client::mobs::creaking_heart::{GRAY, ORANGE};
use horizon_client::mobs::{Species, Who};
use horizon_client::particles::ParticleType;
use horizon_core::position::ChunkPos;
use std::sync::Arc;

fn game<'a>(resources: &'a mut Option<std::sync::Arc<crate::game::Resources>>) -> Game<'a> {
    let mut game = crate::game::game_tests::tests::server_game(resources);
    game.player = Some(PlayerMotion::new(game.motion, Vec3::new(4.5, 200.0, 4.5)).unwrap());
    game.build_registries();
    game.set_allow_commands(true);
    for x in -1..=1 {
        for z in -1..=1 {
            game.world
                .chunks
                .insert((x, z), Arc::new(Chunk::empty(x, z)));
            game.block_ticks
                .add_empty_chunk(ChunkPos::new(x, z))
                .unwrap();
        }
    }
    for command in [
        "difficulty easy",
        "forceload add -16 -16 16 16",
        // A floor under the whole spawn search of a heart at y 202, and night
        // for `CREAKING_ACTIVE`.
        "fill -16 199 -16 16 199 16 stone",
        "time set night",
        "tick freeze",
    ] {
        assert!(game.run_command(command), "{command}");
    }
    game
}

/// The game events posted while `f` runs, as `(event, position, source)`.
fn posted(
    game: &mut Game<'_>,
    f: impl FnOnce(&mut Game<'_>),
) -> Vec<(&'static str, [f64; 3], Option<Who>)> {
    crate::game::sculk::TEST_POSTED_EVENTS.with(|e| *e.borrow_mut() = Some(Vec::new()));
    f(game);
    crate::game::sculk::TEST_POSTED_EVENTS.with(|e| e.borrow_mut().take().unwrap_or_default())
}

/// A heart between pale oak logs, its ticker run until it spawns its creaking.
fn heart_with_a_creaking(game: &mut Game<'_>) -> (u32, [f64; 3]) {
    for command in [
        "setblock 0 201 0 minecraft:pale_oak_log[axis=y]",
        // The state a neighbour update leaves it in at night (awake), not the
        // default the block is placed as (uprooted, which never ticks).
        "setblock 0 202 0 minecraft:creaking_heart[axis=y,creaking_heart_state=awake]",
        "setblock 0 203 0 minecraft:pale_oak_log[axis=y]",
    ] {
        assert!(game.run_command(command), "{command}");
    }
    for _ in 0..300 {
        game.tick_creaking_heart((0, 202, 0)).unwrap();
        if let Some(m) = game.mobs.iter().find(|m| m.species() == Species::Creaking) {
            return (m.id, [m.position.x, m.position.y, m.position.z]);
        }
    }
    panic!("the heart spawned no creaking: {:?}", game.mobs.len());
}

#[test]
#[ignore = "daily"]
fn a_heart_spawn_posts_entity_place_and_the_poof() {
    let mut resources = None;
    let mut game = game(&mut resources);
    game.audio.capture = Some(Vec::new());
    crate::game::sculk::TEST_POSTED_EVENTS.with(|e| *e.borrow_mut() = Some(Vec::new()));
    let (id, at) = heart_with_a_creaking(&mut game);
    let events =
        crate::game::sculk::TEST_POSTED_EVENTS.with(|e| e.borrow_mut().take().unwrap_or_default());
    let places: Vec<_> = events
        .iter()
        .filter(|(event, ..)| *event == "minecraft:entity_place")
        .collect();
    assert_eq!(
        places,
        vec![&("minecraft:entity_place", at, Some(Who::Mob(id)))],
        "the creaking's ENTITY_PLACE: {events:?}"
    );
    let poofs: Vec<_> = game
        .queued_entity_packets()
        .iter()
        .filter(|(mob, event)| *mob == id as i32 && *event == 60)
        // The packet carries only the entity id and event; clients resolve
        // the poof's position from that entity, not a packet coordinate.
        .map(|&(mob, event)| {
            let entity = game.mobs.iter().find(|m| m.id == mob as u32).unwrap();
            (
                mob,
                event,
                [entity.position.x, entity.position.y, entity.position.z],
            )
        })
        .collect();
    assert_eq!(
        poofs,
        vec![(id as i32, 60, at)],
        "{:?}",
        game.lan_entity_events
    );
}

#[test]
#[ignore = "daily"]
fn each_resin_clump_posts_block_place() {
    let mut resources = None;
    let mut game = game(&mut resources);
    let (id, _) = heart_with_a_creaking(&mut game);
    let heart = game.world.block(0, 202, 0);
    assert_eq!(
        game.pack
            .assets
            .registry
            .state(heart)
            .and_then(|s| s.properties.get("creaking_heart_state").cloned()),
        Some("awake".into()),
        "night left the heart awake"
    );
    let events = posted(&mut game, |g| g.creaking_hurt([0, 202, 0], id, true));
    let clumps: Vec<_> = events
        .iter()
        .filter(|(event, ..)| *event == "minecraft:block_place")
        .collect();
    assert!(
        (2..=3).contains(&clumps.len()),
        "one BLOCK_PLACE per clump: {events:?}"
    );
    for (_, pos, source) in &clumps {
        assert_eq!(*source, None, "Context.of(state) has no source");
        let p = [
            pos[0].floor() as i32,
            pos[1].floor() as i32,
            pos[2].floor() as i32,
        ];
        let name = &*game
            .res
            .facts()
            .get(game.world.block(p[0], p[1], p[2]))
            .name;
        assert_eq!(name, "minecraft:resin_clump", "{p:?} holds {name}");
    }
}

#[test]
#[ignore = "daily"]
fn shearing_a_copper_golem_posts_shear_at_the_golem() {
    let mut resources = None;
    let mut game = game(&mut resources);
    assert!(game.run_command(
        "summon minecraft:copper_golem 4.5 200 4.5 \
         {NoAI:1b,PersistenceRequired:1b,next_weather_age:-2L}"
    ));
    let index = game
        .mobs
        .iter()
        .position(|m| m.species() == Species::CopperGolem)
        .expect("the golem");
    // OfferFlowerGoal.stop: the poppy on the antenna.
    game.receive_gift(game.mobs[index].id, "minecraft:poppy");
    assert!(game.golem_shearable(index), "the antenna holds the poppy");
    let at = {
        let p = game.mobs[index].position;
        [p.x, p.y, p.z]
    };
    let events = posted(&mut game, |g| {
        *g.held_mut() = Some(horizon_client::items::ItemStack::new("minecraft:shears", 1));
        assert!(g.interact_copper_golem(index, "minecraft:shears"));
    });
    let shears: Vec<_> = events
        .iter()
        .filter(|(event, ..)| *event == "minecraft:shear")
        .collect();
    assert_eq!(
        shears,
        vec![&("minecraft:shear", at, Some(Who::Player))],
        "the golem's SHEAR from the player: {events:?}"
    );
    assert!(
        game.mobs[index].saddle_item().is_none(),
        "the antenna is empty"
    );
}

#[test]
#[ignore = "daily"]
fn melee_hit_completes_creaking_heart_reaction_before_tick() {
    let mut resources = None;
    let mut game = game(&mut resources);
    let (id, at) = heart_with_a_creaking(&mut game);
    let index = game
        .mobs
        .iter()
        .position(|m| m.id == id)
        .expect("the creaking");
    game.lan_entity_events.clear();
    game.audio.capture = Some(Vec::new());

    let events = posted(&mut game, |g| {
        let _ = g.hurt_by_player(index, 2.0, horizon_client::mobs::Damage::player(at));
    });
    let sounds = game.audio.capture.take().unwrap_or_default();

    assert!(
        game.queued_entity_packets()
            .iter()
            .any(|&(mob, event)| mob == id as i32 && event == 66),
        "entity event 66 must fire inside hurt_by_player: {:?}",
        game.lan_entity_events
    );
    let action_pos = events
        .iter()
        .position(|(event, _, source)| {
            *event == "minecraft:entity_action" && *source == Some(Who::Mob(id))
        })
        .expect("ENTITY_ACTION posted at hurt time");
    let resin_pos = events
        .iter()
        .position(|(event, ..)| *event == "minecraft:block_place")
        .expect("resin BLOCK_PLACE posted at hurt time");
    assert!(
        action_pos < resin_pos,
        "ENTITY_ACTION must precede resin spread: {events:?}"
    );
    let resin_sound = sounds
        .iter()
        .position(|s| s.event == "minecraft:block.resin.place")
        .expect("resin place sound at hurt time");
    let sway_sound = sounds
        .iter()
        .position(|s| s.event == "minecraft:entity.creaking.sway")
        .expect("creaking sway sound at hurt time");
    assert!(
        resin_sound < sway_sound,
        "heart reaction must precede sway: {sounds:?}"
    );
    assert!(
        !horizon_client::mobs::creaking::hurt_pending(&game.mobs[index]),
        "pending hurt flags must be cleared"
    );

    // Next mob tick must not repeat event 66, resin spread, or sway.
    game.lan_entity_events.clear();
    game.audio.capture = Some(Vec::new());
    let tick_events = posted(&mut game, |g| {
        g.tick_mobs().unwrap();
    });
    let tick_sounds = game.audio.capture.take().unwrap_or_default();
    assert!(
        !game
            .queued_entity_packets()
            .iter()
            .any(|&(mob, event)| mob == id as i32 && event == 66),
        "tick must not repeat entity event 66: {:?}",
        game.lan_entity_events
    );
    assert!(
        !tick_events
            .iter()
            .any(|(event, ..)| *event == "minecraft:block_place"),
        "tick must not repeat resin spread: {tick_events:?}"
    );
    assert!(
        !tick_sounds
            .iter()
            .any(|s| s.event == "minecraft:entity.creaking.sway"),
        "tick must not repeat sway: {tick_sounds:?}"
    );
}

#[test]
#[ignore = "daily"]
fn player_arrow_completes_creaking_heart_reaction_before_tick() {
    use horizon_client::projectiles::{Hit, Projectile, ProjectileKind};

    let mut resources = None;
    let mut game = game(&mut resources);
    let (id, at) = heart_with_a_creaking(&mut game);
    let mut arrow = Projectile::new(
        ProjectileKind::Arrow {
            base_damage: 2.0,
            critical: false,
            effect: None,
        },
        Vec3::new(at[0] + 2.0, at[1] + 1.0, at[2]),
        Some(Who::Player),
    );
    arrow.id = 901;
    arrow.previous = arrow.position;
    arrow.velocity = Vec3::new(-1.0, 0.0, 0.0);
    game.lan_entity_events.clear();
    game.audio.capture = Some(Vec::new());

    let events = posted(&mut game, |g| {
        g.projectile_hit(
            &arrow,
            Hit::Entity {
                who: Who::Mob(id),
                at: Vec3::new(at[0], at[1] + 1.0, at[2]),
            },
        )
        .unwrap();
    });
    let sounds = game.audio.capture.take().unwrap_or_default();

    assert!(
        game.queued_entity_packets()
            .iter()
            .any(|&(mob, event)| mob == id as i32 && event == 66),
        "entity event 66 must fire inside projectile_hit: {:?}",
        game.lan_entity_events
    );
    assert!(
        events
            .iter()
            .any(|(event, ..)| *event == "minecraft:block_place"),
        "resin spread must run inside projectile_hit: {events:?}"
    );
    assert!(
        sounds
            .iter()
            .any(|s| s.event == "minecraft:entity.creaking.sway"),
        "sway must play inside projectile_hit: {sounds:?}"
    );

    // Next mob tick must not repeat the reaction.
    game.lan_entity_events.clear();
    game.audio.capture = Some(Vec::new());
    let tick_events = posted(&mut game, |g| {
        g.tick_mobs().unwrap();
    });
    let tick_sounds = game.audio.capture.take().unwrap_or_default();
    assert!(
        !game
            .queued_entity_packets()
            .iter()
            .any(|&(mob, event)| mob == id as i32 && event == 66),
        "tick must not repeat entity event 66"
    );
    assert!(
        !tick_events
            .iter()
            .any(|(event, ..)| *event == "minecraft:block_place"),
        "tick must not repeat resin spread"
    );
    assert!(
        !tick_sounds
            .iter()
            .any(|s| s.event == "minecraft:entity.creaking.sway"),
        "tick must not repeat sway"
    );
}

#[test]
#[ignore = "daily"]
fn credited_blast_completes_creaking_heart_reaction_before_tick() {
    let mut resources = None;
    let mut game = game(&mut resources);
    let (id, at) = heart_with_a_creaking(&mut game);
    game.lan_entity_events.clear();
    game.audio.capture = Some(Vec::new());

    let events = posted(&mut game, |g| {
        g.set_blast_by_player(true);
        let _ = g.explode_mob(
            [at[0] + 1.0, at[1] + 0.5, at[2]],
            3.0,
            false,
            crate::game::explosion::ExplosionSource::default(),
        );
        g.set_blast_by_player(false);
    });
    let sounds = game.audio.capture.take().unwrap_or_default();

    assert!(
        game.queued_entity_packets()
            .iter()
            .any(|&(mob, event)| mob == id as i32 && event == 66),
        "entity event 66 must fire inside credited blast: {:?}",
        game.lan_entity_events
    );
    assert!(
        events
            .iter()
            .any(|(event, ..)| *event == "minecraft:block_place"),
        "resin spread must run inside credited blast: {events:?}"
    );
    assert!(
        sounds
            .iter()
            .any(|s| s.event == "minecraft:entity.creaking.sway"),
        "sway must play inside credited blast: {sounds:?}"
    );

    // Next mob tick must not repeat the reaction.
    game.lan_entity_events.clear();
    game.audio.capture = Some(Vec::new());
    let tick_events = posted(&mut game, |g| {
        g.tick_mobs().unwrap();
    });
    let tick_sounds = game.audio.capture.take().unwrap_or_default();
    assert!(
        !game
            .queued_entity_packets()
            .iter()
            .any(|&(mob, event)| mob == id as i32 && event == 66),
        "tick must not repeat entity event 66"
    );
    assert!(
        !tick_events
            .iter()
            .any(|(event, ..)| *event == "minecraft:block_place"),
        "tick must not repeat resin spread"
    );
    assert!(
        !tick_sounds
            .iter()
            .any(|s| s.event == "minecraft:entity.creaking.sway"),
        "tick must not repeat sway"
    );
}

/// `Creaking.hurtServer` returns before event 66, `creakingHurt` and `playHurtSound` when the
/// direct entity is neither living nor a projectile and no player is to blame: fangs are neither.
#[test]
#[ignore = "daily"]
fn a_heart_bound_creaking_ignores_an_evokers_fangs() {
    let mut resources = None;
    let mut game = game(&mut resources);
    let (id, at) = heart_with_a_creaking(&mut game);
    // An evoker to own the fangs, clear of the bite box.
    assert!(
        game.run_command(&format!(
            "summon minecraft:evoker {} {} {}",
            at[0] + 6.0,
            at[1],
            at[2]
        )),
        "summon the evoker"
    );
    let owner = game
        .mobs
        .iter()
        .find(|m| m.species() == Species::Evoker)
        .expect("the evoker")
        .id;
    game.lan_entity_events.clear();
    game.audio.capture = Some(Vec::new());

    // `indirectMagic(fangs, owner)` bites at warmup -8.
    let events = posted(&mut game, |g| {
        g.add_fangs(at, 0.0, 0, owner);
        for _ in 0..12 {
            g.tick_fangs();
        }
    });
    let sounds = game.audio.capture.take().unwrap_or_default();

    assert!(
        game.queued_entity_packets()
            .iter()
            .any(|&(mob, event)| mob != id as i32 && event == 4),
        "the fangs must have struck: {:?}",
        game.lan_entity_events
    );
    assert!(
        !game
            .queued_entity_packets()
            .iter()
            .any(|&(mob, event)| mob == id as i32 && event == 66),
        "no entity event 66: {:?}",
        game.lan_entity_events
    );
    assert!(
        !sounds
            .iter()
            .any(|s| s.event == "minecraft:entity.creaking.sway"),
        "no sway: {sounds:?}"
    );
    assert!(
        !events
            .iter()
            .any(|(event, ..)| *event == "minecraft:block_place"),
        "no resin spread: {events:?}"
    );
}

/// Trail requests queued for the players (`ServerLevel.sendParticles`).
fn queued_trails(game: &Game<'_>) -> Vec<horizon_client::particles::ParticleOptions> {
    game.creatures
        .lan_particles
        .iter()
        .filter(|q| q.options.ty == ParticleType::Trail)
        .map(|q| (*q.options).clone())
        .collect()
}

fn rgb_of(options: &horizon_client::particles::ParticleOptions) -> u32 {
    let ch = |c: f32| ((c.clamp(0.0, 1.0) * 255.0).round() as u32) & 255;
    (ch(options.color[0]) << 16) | (ch(options.color[1]) << 8) | ch(options.color[2])
}

fn in_heart_cell(p: [f64; 3], heart: [i32; 3]) -> bool {
    (0..3).all(|i| p[i] >= f64::from(heart[i]) && p[i] < f64::from(heart[i]) + 1.0)
}

/// `Creaking.hurtServer` of a heart-bound protector asks the heart for
/// `creakingHurt`, which `emitParticles` sends as 20 gray trails from the
/// creaking towards the heart (`sendParticles`, count 1, no spread). The
/// window is a guest of the server thread, so those packets are what the
/// player sees (#29149).
#[test]
#[ignore = "daily"]
fn melee_hit_sends_gray_trails_from_the_creaking_towards_its_heart() {
    let mut resources = None;
    let mut game = game(&mut resources);
    game.options.dedicated = Some(Vec::new());
    let (id, at) = heart_with_a_creaking(&mut game);
    let index = game
        .mobs
        .iter()
        .position(|m| m.id == id)
        .expect("the creaking");
    game.creatures.lan_particles.clear();

    let _ = game.hurt_by_player(index, 2.0, horizon_client::mobs::Damage::player(at));

    let trails: Vec<_> = game
        .creatures
        .lan_particles
        .iter()
        .filter(|q| q.options.ty == ParticleType::Trail)
        .collect();
    assert_eq!(
        trails.len(),
        20,
        "creakingHurt emits 20 trails: {:?}",
        trails.len()
    );
    let bounds = game.mobs[index].bounds();
    let (lo, hi) = (bounds.min_position(), bounds.max_position());
    for q in &trails {
        assert_eq!(q.count, 1, "one particle per sendParticles");
        assert_eq!(q.spread, [0.0; 3]);
        assert_eq!(q.speed, [0.0; 3]);
        assert!(!q.force, "Minimal particles still hide heart trails");
        assert_eq!(rgb_of(&q.options), GRAY, "hurt trails are gray");
        let (target, duration) = q.options.trail.expect("TrailParticleOption");
        assert!(
            (10..=49).contains(&duration),
            "duration nextInt(40)+10: {duration}"
        );
        assert!(
            in_heart_cell(target, [0, 202, 0]),
            "trail flies to the heart cell: {target:?}"
        );
        assert!(
            q.at[0] >= lo.x && q.at[0] <= hi.x && q.at[1] >= lo.y && q.at[1] <= hi.y && q.at[2] >= lo.z && q.at[2] <= hi.z,
            "trail starts in the creaking: {:?} not in {lo:?}..{hi:?}",
            q.at
        );
    }

    // The next heart ticks keep the emitter going: orange towards the
    // creaking and gray towards the heart while emitter > 50.
    game.creatures.lan_particles.clear();
    game.tick_creaking_heart((0, 202, 0)).unwrap();
    let later = queued_trails(&game);
    assert_eq!(later.len(), 2, "emitter trails both ways: {later:?}");
    let colors: Vec<_> = later.iter().map(rgb_of).collect();
    assert!(
        colors.contains(&ORANGE),
        "heart to creaking is orange: {colors:?}"
    );
    assert!(
        colors.contains(&GRAY),
        "creaking to heart is gray: {colors:?}"
    );
}

/// A creaking spawned by command is not bound to a heart, so a player hit
/// never asks a heart for trails.
#[test]
#[ignore = "daily"]
fn hitting_an_unbound_creaking_sends_no_heart_trails() {
    let mut resources = None;
    let mut game = game(&mut resources);
    game.options.dedicated = Some(Vec::new());
    assert!(game.run_command("summon minecraft:creaking 4.5 200 4.5 {NoAI:1b}"));
    let index = game
        .mobs
        .iter()
        .position(|m| m.species() == Species::Creaking)
        .expect("the summoned creaking");
    assert!(
        game.mobs[index].extra.home.is_none(),
        "command-spawned creakings have no heart"
    );
    let at = {
        let p = game.mobs[index].position;
        [p.x, p.y, p.z]
    };
    game.creatures.lan_particles.clear();
    let _ = game.hurt_by_player(index, 2.0, horizon_client::mobs::Damage::player(at));
    assert!(
        queued_trails(&game).is_empty(),
        "unbound creaking trails: {:?}",
        queued_trails(&game)
    );
}
