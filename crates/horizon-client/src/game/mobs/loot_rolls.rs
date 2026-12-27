//! Loot rolls with a mod listening to `enchanted_entity_loot`.

use super::Game;
use super::commands::Target;
use super::creatures::{death_hurt_source, from_loot};
use horizon_client::items::{ItemStack, Items};
use horizon_client::mobs::drops::{DeathRolls, PlainRolls, roll_asked, roll_entity_table};
use horizon_client::random_sequences::RandomSequences;
use horizon_core::random::{LegacyRandom, LevelRandom};
use horizon_world::loot::{
    EntityLootParams, LocationSource, LootBlockState, LootDamage, LootEntity, LootFluid, LootStack,
    LootStructure,
};
use mod_api::entity::health::HurtSource;
use mod_api::{EntityRef, LivingRef};
use std::cell::RefCell;
use std::rc::Rc;

/// A table's rolls with a mod listening to `enchanted_entity_loot`. The game
/// is shared with the roll's live location reader ([`ListenedLocation`]):
/// the listener is asked through it, and a `location_check` at an offset
/// reads the level through it, as it does with no listener. The two never
/// hold it at once. The randoms are taken out of the game for the roll and
/// put back while the listener runs (its host reaches them there) and when
/// the rolls end.
pub(in crate::game) struct ListenedRolls<'g, 'a, 'h> {
    game: Rc<RefCell<&'g mut Game<'a>>>,
    /// `None` only while the listener runs, when they are in the game.
    sequences: Option<RandomSequences>,
    level_random: Option<LevelRandom>,
    entity: LivingRef,
    source: &'h HurtSource<'h>,
    /// `LootContextParams.ATTACKING_ENTITY`.
    attacker: Option<EntityRef>,
}

impl<'g, 'a, 'h> ListenedRolls<'g, 'a, 'h> {
    /// A death's rolls: its attacker is the blow's causing entity.
    pub(in crate::game) fn new(
        game: &'g mut Game<'a>,
        entity: LivingRef,
        source: &'h HurtSource<'h>,
    ) -> Self {
        let attacker = u32::try_from(source.causing)
            .ok()
            .filter(|id| *id != 0)
            .map(|id| EntityRef::new(entity.entity().epoch(), id));
        Self::with_attacker(game, entity, source, attacker)
    }
    pub(in crate::game) fn with_attacker(
        game: &'g mut Game<'a>,
        entity: LivingRef,
        source: &'h HurtSource<'h>,
        attacker: Option<EntityRef>,
    ) -> Self {
        Self {
            sequences: Some(std::mem::take(&mut game.rand_sequences)),
            level_random: Some(game.world.random.clone()),
            game: Rc::new(RefCell::new(game)),
            entity,
            source,
            attacker,
        }
    }
    /// The live level for this roll's `location_check`s.
    pub(in crate::game) fn location(&self) -> ListenedLocation<'g, 'a> {
        ListenedLocation {
            game: Rc::clone(&self.game),
        }
    }
}

impl Drop for ListenedRolls<'_, '_, '_> {
    fn drop(&mut self) {
        // The randoms go home even when the roll or the listener panics;
        // `None` means they are already in the game (the listener was
        // running), so what it left there stands.
        if let Ok(mut game) = self.game.try_borrow_mut() {
            if let Some(sequences) = self.sequences.take() {
                game.rand_sequences = sequences;
            }
            if let Some(random) = self.level_random.take() {
                game.world.random = random;
            }
        }
    }
}

impl DeathRolls for ListenedRolls<'_, '_, '_> {
    fn sequences(&mut self) -> &mut RandomSequences {
        self.sequences
            .as_mut()
            .expect("the sequences are out of the game while the roll runs")
    }
    fn level_random(&mut self) -> &mut LegacyRandom {
        &mut **self
            .level_random
            .as_mut()
            .expect("the level random is out of the game while the roll runs")
    }
    fn asks_enchanted_level(&self) -> bool {
        true
    }
    fn enchanted_level(&mut self, enchantment: &str, level: i32) -> i32 {
        let Ok(id) = mod_api::Identifier::parse(enchantment) else {
            return level;
        };
        let mut asked = level.max(0) as u32;
        let mut game = self.game.borrow_mut();
        game.rand_sequences = self.sequences.take().unwrap_or_default();
        if let Some(random) = self.level_random.take() {
            game.world.random = random;
        }
        game.native_enchanted_entity_loot(self.entity, self.source, self.attacker, &id, &mut asked);
        self.sequences = Some(std::mem::take(&mut game.rand_sequences));
        self.level_random = Some(game.world.random.clone());
        i32::try_from(asked).unwrap_or(i32::MAX)
    }
}

/// The live level behind a listened roll: each read borrows the game the
/// listener is asked through and reads it as it then stands, so a listener
/// that changes nothing changes no `location_check` either.
pub(in crate::game) struct ListenedLocation<'g, 'a> {
    game: Rc<RefCell<&'g mut Game<'a>>>,
}
impl std::fmt::Debug for ListenedLocation<'_, '_> {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.debug_struct("ListenedLocation").finish_non_exhaustive()
    }
}
impl ListenedLocation<'_, '_> {
    fn read<T>(
        &self,
        read: impl FnOnce(&crate::game::loot_location::LiveLocation<'_, '_>) -> T,
    ) -> T {
        let game = self.game.borrow();
        let game = &**game;
        read(&crate::game::loot_location::live_location!(game))
    }
}
impl LocationSource for ListenedLocation<'_, '_> {
    fn dimension(&self) -> Option<&str> {
        Some(self.game.borrow().dim.id())
    }
    fn biome(&self, pos: [i32; 3]) -> Option<String> {
        self.read(|live| live.biome(pos))
    }
    fn block(&self, pos: [i32; 3]) -> Option<LootBlockState> {
        self.read(|live| live.block(pos))
    }
    fn block_entity(&self, pos: [i32; 3]) -> Option<horizon_core::nbt::Tag> {
        self.read(|live| live.block_entity(pos))
    }
    fn block_entity_components(&self, pos: [i32; 3]) -> Option<horizon_core::nbt::Tag> {
        self.read(|live| live.block_entity_components(pos))
    }
    fn light(&self, pos: [i32; 3]) -> Option<i32> {
        self.read(|live| live.light(pos))
    }
    fn can_see_sky(&self, pos: [i32; 3]) -> Option<bool> {
        self.read(|live| live.can_see_sky(pos))
    }
    fn fluid(&self, pos: [i32; 3]) -> Option<LootFluid> {
        self.read(|live| live.fluid(pos))
    }
    fn structures(&self, pos: [i32; 3]) -> Option<Vec<LootStructure>> {
        self.read(|live| live.structures(pos))
    }
    fn smokey(&self, pos: [i32; 3]) -> Option<bool> {
        self.read(|live| live.smokey(pos))
    }
}

/// `/loot ... kill`'s roll (`LootCommand.dropKillLoot`).
pub(in crate::game) struct KillRoll<'a> {
    /// The target's table (`Entity.getLootTable`).
    pub(in crate::game) table: &'a str,
    pub(in crate::game) target: Target,
    /// `LootContextParams.ATTACKING_ENTITY`: the command's source.
    pub(in crate::game) killer: Option<Target>,
    /// `LootContextParams.LAST_DAMAGE_PLAYER` is set.
    pub(in crate::game) by_player: bool,
    pub(in crate::game) held: Option<&'a ItemStack>,
    pub(in crate::game) keep_empty: bool,
}

impl Game<'_> {
    /// `LootTable.getRandomItems` of an entity's table, as its death rolls it. A mod listening to
    /// `enchanted_entity_loot` is asked about `living`, hit by `hurt`.
    pub(in crate::game) fn roll_death_table(
        &mut self,
        living: Option<LivingRef>,
        hurt: &HurtSource<'_>,
        table: &str,
        params: &EntityLootParams,
        seed: i64,
    ) -> Vec<LootStack> {
        let Some(loot) = self.server_loot.get() else {
            return Vec::new();
        };
        let world_seed = self.level.seed;
        let place = self.loot_place_at(params.origin.unwrap_or_default(), None);
        let listened = mod_api::__private::listened(mod_api::HookId::EnchantedEntityLoot);
        horizon_world::loot::with_native_loot_place(place, || match living.filter(|_| listened) {
            Some(living) => {
                // The listener is asked through the game, and the roll
                // still reads the live level for a `location_check` at
                // `ORIGIN + offset`, as it does with no listener.
                let mut rolls = ListenedRolls::new(self, living, hurt);
                let live = rolls.location();
                let params = if params.live.is_some() {
                    params.clone()
                } else {
                    EntityLootParams {
                        live: Some(&live),
                        ..params.clone()
                    }
                };
                roll_entity_table(&loot, world_seed, table, &params, &mut rolls, seed)
            }
            None if params.live.is_some() => {
                let mut rolls = PlainRolls {
                    sequences: &mut self.rand_sequences,
                    level_random: &mut self.world.random,
                };
                roll_entity_table(&loot, world_seed, table, params, &mut rolls, seed)
            }
            None => {
                // No listener holds the game, so the roll can read the live
                // level for a `location_check` at `ORIGIN + offset` (a dying
                // player's table included). The randoms are taken out so the
                // field-borrowed live reader can coexist with them.
                let mut sequences = std::mem::take(&mut self.rand_sequences);
                let mut random = self.world.random.clone();
                let live = crate::game::loot_location::live_location!(self);
                let params = EntityLootParams {
                    live: Some(&live),
                    ..params.clone()
                };
                let mut rolls = PlainRolls {
                    sequences: &mut sequences,
                    level_random: &mut random,
                };
                let rolled = roll_entity_table(&loot, world_seed, table, &params, &mut rolls, seed);
                self.world.random = random;
                self.rand_sequences = sequences;
                rolled
            }
        })
    }
    /// `LivingEntity.dropFromLootTable` for guest `conn`, who died as `entity` of `hurt`: what
    /// `minecraft:entities/player` gives, an empty table that data packs fill. `projectile` is
    /// the type of the one that hit them, gone by now. `killer` is the player who hurt them
    /// last, `None` inside for the one in place.
    pub(in crate::game) fn guest_death_loot(
        &mut self,
        conn: u32,
        entity: i32,
        hurt: &HurtSource<'_>,
        projectile: Option<&str>,
        killer: Option<Option<u32>>,
    ) -> Vec<ItemStack> {
        const TABLE: &str = "minecraft:entities/player";
        let rolls = (self.ui.rules).bool_at(horizon_client::gamerules::vanilla::MOB_DROPS)
            && (self.server_loot.get()).is_some_and(|loot| loot.has_table(TABLE));
        if !rolls {
            return Vec::new();
        }
        let source = self.blow_loot_entity(hurt.causing);
        let direct = match projectile {
            Some(kind) => Some(LootEntity {
                kind: kind.into(),
                ..Default::default()
            }),
            None if hurt.direct == hurt.causing => source.clone(),
            None => self.blow_loot_entity(hurt.direct),
        };
        let this = self.killer_loot_entity(Some(conn));
        let params = EntityLootParams {
            origin: this.position,
            this,
            damage: Some(LootDamage {
                kind: hurt.damage_type.into(),
                source,
                direct,
                is_direct: Some(hurt.direct == hurt.causing),
            }),
            luck: killer.map_or(0.0, |guest| self.player_luck_for(guest)),
            player: killer.map(|guest| self.killer_loot_entity(guest)),
            // `roll_death_table` reads the live level itself.
            live: None,
        };
        let living = self.effect_living_ref(Some(entity));
        self.roll_death_table(living, hurt, TABLE, &params, 0)
            .iter()
            .filter(|stack| !stack.is_empty())
            .map(from_loot)
            .collect()
    }
    /// The entity `id` of a killing blow; a mob gone in its own blast keeps its type.
    fn blow_loot_entity(&mut self, id: i32) -> Option<LootEntity> {
        let id = id as u32;
        let target = self
            .entity(id)
            .and_then(|entity| self.native_entity_target(entity));
        if let Some(target) = target {
            return self.death_loot_entity(target);
        }
        let (_, kind) = (self.combat.exploded_kinds.iter()).rfind(|(mob, _)| *mob == id)?;
        Some(LootEntity {
            powered: self.combat.charged_exploders.contains(&id),
            ..LootEntity::new(kind)
        })
    }
    /// The entity `/loot ... kill` names, with a mod to ask: `EnchantedEntityLootEvent`
    /// needs a `LivingEntity`, and a table of any other entity is not asked about.
    fn listened_kill_target(&self, target: Target) -> Option<LivingRef> {
        if !mod_api::__private::listened(mod_api::HookId::EnchantedEntityLoot) {
            return None;
        }
        let (Target::Mob(_)
        | Target::Stand(_)
        | Target::Dragon(_)
        | Target::Player
        | Target::Guest(_)) = target
        else {
            return None;
        };
        self.effect_living_ref(Some(self.network_entity_id(target)?))
    }
    /// The drops of `/loot ... kill`, from the table's random sequence, else
    /// the level random. It reads levels as a death does, and a mod listening
    /// to `enchanted_entity_loot` is asked: the damage is `magic()`, as
    /// vanilla's, whose source names nobody, so the attacker is the command's.
    pub(in crate::game) fn roll_kill_loot(&mut self, kill: KillRoll<'_>) -> Vec<ItemStack> {
        let KillRoll {
            table,
            target,
            killer,
            by_player,
            held,
            keep_empty,
        } = kill;
        // LootCommand.dropKillLoot supplies the selected live entity as THIS_ENTITY.
        let live_target = self.death_loot_entity(target);
        let loot = live_target.as_ref().and_then(|_| {
            horizon_client::structure_blocks::loot_data(
                &self.options.resources,
                &self.pack_files(),
                self.res.item_defaults(),
            )
        });
        let matcher = |predicate: &serde_json::Value, entity: &horizon_world::loot::LootEntity| {
            loot.as_ref()
                .is_some_and(|data| data.entity_matches(predicate, Some(entity)))
        };
        let live_target = live_target.as_ref().filter(|_| loot.is_some());
        // The listeners get the game, so the roll holds its own share of the items.
        let listened = self
            .server_items
            .clone()
            .zip(self.listened_kill_target(target));
        let sequence = world_items!(self).loot_sequence(table);
        let Some((items, entity)) = listened else {
            let mut sequences = std::mem::take(&mut self.rand_sequences);
            let seed = self.level.seed;
            let live = crate::game::loot_location::live_location!(self);
            let items = world_items!(self);
            let drops = match sequence {
                Some(id) => {
                    let random = sequences.get(&id, seed);
                    if let Some(target) = live_target {
                        items.entity_drops_with_target_live(
                            table,
                            by_player,
                            held,
                            target,
                            &matcher,
                            random,
                            keep_empty,
                            Some(&live),
                        )
                    } else {
                        items.entity_drops_for_command_with_live(
                            table,
                            by_player,
                            held,
                            random,
                            keep_empty,
                            Some(&live),
                        )
                    }
                }
                None => {
                    let mut random = self.world.random.clone();
                    let drops = if let Some(target) = live_target {
                        items.entity_drops_with_target_live(
                            table,
                            by_player,
                            held,
                            target,
                            &matcher,
                            &mut random,
                            keep_empty,
                            Some(&live),
                        )
                    } else {
                        items.entity_drops_for_command_with_live(
                            table,
                            by_player,
                            held,
                            &mut random,
                            keep_empty,
                            Some(&live),
                        )
                    };
                    self.world.random = random;
                    drops
                }
            };
            self.rand_sequences = sequences;
            return drops;
        };
        let epoch = entity.entity().epoch();
        let attacker = killer
            .and_then(|t| self.network_entity_id(t))
            .map(|id| EntityRef::new(epoch, id as u32));
        let seed = self.level.seed;
        let source = death_hurt_source("minecraft:magic", 0);
        let mut rolls = ListenedRolls::with_attacker(self, entity, &source, attacker);
        // As with no listener, a `location_check` at an offset reads the
        // live level.
        let live = rolls.location();
        let items: &Items = &items;
        match sequence {
            Some(id) => roll_asked(
                &mut rolls,
                |r| r.sequences().get(&id, seed),
                |random, ask| {
                    if let Some(target) = live_target {
                        items.entity_drops_asked_with_target_live(
                            table,
                            by_player,
                            held,
                            target,
                            &matcher,
                            random,
                            ask,
                            keep_empty,
                            Some(&live),
                        )
                    } else {
                        items.entity_drops_asked_with_live(
                            table,
                            by_player,
                            held,
                            random,
                            ask,
                            keep_empty,
                            Some(&live),
                        )
                    }
                },
            ),
            None => roll_asked(
                &mut rolls,
                |r| r.level_random(),
                |random, ask| {
                    if let Some(target) = live_target {
                        items.entity_drops_asked_with_target_live(
                            table,
                            by_player,
                            held,
                            target,
                            &matcher,
                            random,
                            ask,
                            keep_empty,
                            Some(&live),
                        )
                    } else {
                        items.entity_drops_asked_with_live(
                            table,
                            by_player,
                            held,
                            random,
                            ask,
                            keep_empty,
                            Some(&live),
                        )
                    }
                },
            ),
        }
    }
}
