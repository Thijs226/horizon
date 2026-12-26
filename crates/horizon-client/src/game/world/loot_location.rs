//! Live level facts for a `location_check` at `ORIGIN + offset`, as
//! vanilla's `LocationCheck.test` reads `LocationPredicate.matches(level,
//! x + offset, ...)` from the level.
use super::{
    Biomes, BlockCollisionRegistry, Dim, GameLevel, Items, PackResources, Resources, World, end,
};
use horizon_core::nbt::Tag;
use horizon_world::chunk::BlockProperties;
use horizon_world::loot::{LocationSource, LootBlockState, LootFluid, LootStructure};

/// The live level behind a [`Game`] roll, as field borrows so it can coexist
/// with mutable borrows of the game's mobs, randoms and inventories.
pub(in crate::game) struct LiveLocation<'a, 'g> {
    pub(in crate::game) world: &'a World,
    pub(in crate::game) res: &'a Resources,
    pub(in crate::game) pack: &'a PackResources,
    pub(in crate::game) collision: &'a BlockCollisionRegistry<'g>,
    pub(in crate::game) dim: Dim,
    pub(in crate::game) darken: i32,
    pub(in crate::game) end: &'a end::EndState,
    pub(in crate::game) items: &'a Items,
    pub(in crate::game) biomes: &'a Biomes,
}
/// Builds a [`LiveLocation`] from a `Game`'s fields without borrowing the
/// whole game (so a caller can still mutate `mobs`, `rand_sequences`, ...).
macro_rules! live_location {
    ($s:ident) => {
        $crate::game::loot_location::LiveLocation {
            world: &$s.world,
            res: &$s.res,
            pack: &$s.pack,
            collision: $s.collision,
            dim: $s.dim,
            darken: $s.sky_darken(),
            end: &$s.end,
            items: world_items!($s),
            biomes: world_biomes!($s),
        }
    };
}
pub(in crate::game) use live_location;
impl std::fmt::Debug for LiveLocation<'_, '_> {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.debug_struct("LiveLocation").finish_non_exhaustive()
    }
}
impl LocationSource for LiveLocation<'_, '_> {
    fn dimension(&self) -> Option<&str> {
        Some(self.dim.id())
    }
    fn biome(&self, pos: [i32; 3]) -> Option<String> {
        self.world
            .chunks
            .get(&(pos[0] >> 4, pos[2] >> 4))
            .map(|chunk| {
                self.biomes
                    .get(chunk.biome(pos[0], pos[1], pos[2]))
                    .name
                    .clone()
            })
    }
    fn block(&self, pos: [i32; 3]) -> Option<LootBlockState> {
        if !self.world.is_loaded_at(pos[0], pos[1], pos[2]) {
            return None;
        }
        let state = self.world.block(pos[0], pos[1], pos[2]);
        let name = self.res.facts().get(state).name.to_string();
        let properties = self
            .pack
            .assets
            .registry
            .state(state)
            .map(|s| s.properties.clone())
            .unwrap_or_default();
        Some(LootBlockState { name, properties })
    }
    fn block_entity(&self, pos: [i32; 3]) -> Option<Tag> {
        if !self.world.is_loaded_at(pos[0], pos[1], pos[2]) {
            return None;
        }
        let key = (pos[0], pos[1], pos[2]);
        let entity = self.world.block_entities.get(&key)?;
        let state = self.world.block(pos[0], pos[1], pos[2]);
        let name = self.res.facts().get(state).name.to_string();
        let source = self.world.block_entity_source(key);
        let mut tag = crate::save::full_block_entity_data(
            key,
            entity,
            &name,
            source,
            self.world.block_name(key),
            self.world.block_lock(key),
        );
        crate::save::write_stored_block_entity_components(&mut tag, entity, source);
        Some(tag)
    }
    fn block_entity_components(&self, pos: [i32; 3]) -> Option<Tag> {
        let tag = self.block_entity(pos)?;
        Some(Tag::Compound(
            crate::block_entity_item::collected_components(&tag),
        ))
    }
    fn light(&self, pos: [i32; 3]) -> Option<i32> {
        if !self.world.is_loaded_at(pos[0], pos[1], pos[2]) {
            return None;
        }
        let packed = self.world.light(pos[0], pos[1], pos[2]);
        let sky = i32::from(packed >> 4);
        Some(i32::from(packed & 15).max(sky - self.darken))
    }
    fn can_see_sky(&self, pos: [i32; 3]) -> Option<bool> {
        if !self.world.is_loaded_at(pos[0], pos[1], pos[2]) {
            return None;
        }
        if !self.world.shape.sky_light {
            return Some(false);
        }
        Some(self.world.light(pos[0], pos[1], pos[2]) >> 4 >= 15)
    }
    fn fluid(&self, pos: [i32; 3]) -> Option<LootFluid> {
        if !self.world.is_loaded_at(pos[0], pos[1], pos[2]) {
            return None;
        }
        let state = self.world.block(pos[0], pos[1], pos[2]);
        let facts = self.res.facts().get(state);
        let mut properties = BlockProperties::new();
        let name = match facts.fluid {
            crate::blocks::Fluid::None => "minecraft:empty".to_owned(),
            crate::blocks::Fluid::Water | crate::blocks::Fluid::Lava => {
                let kind = if facts.fluid == crate::blocks::Fluid::Water {
                    "water"
                } else {
                    "lava"
                };
                let source = facts.fluid_level == 8 && !facts.fluid_falling;
                properties.insert("source".to_owned(), source.to_string());
                properties.insert("level".to_owned(), facts.fluid_level.to_string());
                format!("minecraft:{kind}")
            }
            crate::blocks::Fluid::Modded => {
                let name = self.res.behaviours().fluid(state).kind().name().to_owned();
                properties.insert("falling".to_owned(), facts.fluid_falling.to_string());
                name
            }
        };
        Some(LootFluid { name, properties })
    }
    fn structures(&self, pos: [i32; 3]) -> Option<Vec<LootStructure>> {
        if !self.world.is_loaded_at(pos[0], pos[1], pos[2]) {
            return None;
        }
        Some(
            super::structures::structures_reaching_in(
                self.world,
                &|| self.end.locator(),
                pos,
                &|_| true,
            )
            .into_iter()
            .map(|(name, piece)| LootStructure { name, piece })
            .collect(),
        )
    }
    fn smokey(&self, pos: [i32; 3]) -> Option<bool> {
        if !self.world.is_loaded_at(pos[0], pos[1], pos[2]) {
            return None;
        }
        Some(crate::beehive::smokey_with_source(
            pos,
            |x, y, z| &self.res.facts().get(self.world.block(x, y, z)).name,
            |x, y, z, key| {
                self.pack
                    .assets
                    .registry
                    .state(self.world.block(x, y, z))
                    .and_then(|s| s.properties.get(key))
                    .map(String::as_str)
            },
            |tag, block| {
                self.items
                    .block_tags
                    .get(tag)
                    .is_some_and(|s| s.contains(block))
            },
            |x, y, z| {
                let mut scene = horizon_client::collisions::SceneCollisions {
                    world: self.world,
                    binding: self.collision,
                    subject: None,
                };
                self.collision
                    .collision_shape_with_context(
                        &mut scene,
                        self.world.block(x, y, z),
                        horizon_core::position::BlockPos::new(x, y, z),
                        &horizon_world::collision_context::CollisionContext::empty(false),
                    )
                    .map(|shape| {
                        let offset = super::Vec3::new(f64::from(x), f64::from(y), f64::from(z));
                        shape.boxes().iter().map(|b| b.move_by(offset)).collect()
                    })
                    .unwrap_or_default()
            },
            |_, _, _| false,
        ))
    }
}

/// The live level behind a [`GameLevel`] roll (the mod-listener path). The
/// level carries no structure locator or smokey reader, so those stay
/// uncaptured here.
pub(in crate::game) struct LevelLocation<'a, 'w> {
    pub(in crate::game) level: &'a GameLevel<'w>,
}
impl std::fmt::Debug for LevelLocation<'_, '_> {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.debug_struct("LevelLocation").finish_non_exhaustive()
    }
}
impl LocationSource for LevelLocation<'_, '_> {
    fn dimension(&self) -> Option<&str> {
        Some(self.level.dimension.key().id())
    }
    fn biome(&self, pos: [i32; 3]) -> Option<String> {
        self.level
            .world
            .chunks
            .get(&(pos[0] >> 4, pos[2] >> 4))
            .map(|chunk| {
                self.level
                    .biomes
                    .get(chunk.biome(pos[0], pos[1], pos[2]))
                    .name
                    .clone()
            })
    }
    fn block(&self, pos: [i32; 3]) -> Option<LootBlockState> {
        if !self.level.world.is_loaded_at(pos[0], pos[1], pos[2]) {
            return None;
        }
        let state = self.level.world.block(pos[0], pos[1], pos[2]);
        let name = self.level.facts.get(state).name.to_string();
        let properties = self
            .level
            .registry
            .state(state)
            .map(|s| s.properties.clone())
            .unwrap_or_default();
        Some(LootBlockState { name, properties })
    }
    fn block_entity(&self, pos: [i32; 3]) -> Option<Tag> {
        if !self.level.world.is_loaded_at(pos[0], pos[1], pos[2]) {
            return None;
        }
        let key = (pos[0], pos[1], pos[2]);
        let entity = self.level.world.block_entities.get(&key)?;
        let state = self.level.world.block(pos[0], pos[1], pos[2]);
        let name = self.level.facts.get(state).name.to_string();
        let source = self.level.world.block_entity_source(key);
        let mut tag = crate::save::full_block_entity_data(
            key,
            entity,
            &name,
            source,
            self.level.world.block_name(key),
            self.level.world.block_lock(key),
        );
        crate::save::write_stored_block_entity_components(&mut tag, entity, source);
        Some(tag)
    }
    fn block_entity_components(&self, pos: [i32; 3]) -> Option<Tag> {
        let tag = self.block_entity(pos)?;
        Some(Tag::Compound(
            crate::block_entity_item::collected_components(&tag),
        ))
    }
    fn light(&self, pos: [i32; 3]) -> Option<i32> {
        if !self.level.world.is_loaded_at(pos[0], pos[1], pos[2]) {
            return None;
        }
        let packed = self.level.world.light(pos[0], pos[1], pos[2]);
        let sky = i32::from(packed >> 4);
        Some(i32::from(packed & 15).max(sky - self.level.darken))
    }
    fn can_see_sky(&self, pos: [i32; 3]) -> Option<bool> {
        if !self.level.world.is_loaded_at(pos[0], pos[1], pos[2]) {
            return None;
        }
        if !self.level.world.shape.sky_light {
            return Some(false);
        }
        Some(self.level.world.light(pos[0], pos[1], pos[2]) >> 4 >= 15)
    }
    fn fluid(&self, pos: [i32; 3]) -> Option<LootFluid> {
        if !self.level.world.is_loaded_at(pos[0], pos[1], pos[2]) {
            return None;
        }
        let state = self.level.world.block(pos[0], pos[1], pos[2]);
        let facts = self.level.facts.get(state);
        let mut properties = BlockProperties::new();
        let name = match facts.fluid {
            crate::blocks::Fluid::None => "minecraft:empty".to_owned(),
            crate::blocks::Fluid::Water | crate::blocks::Fluid::Lava => {
                let kind = if facts.fluid == crate::blocks::Fluid::Water {
                    "water"
                } else {
                    "lava"
                };
                let source = facts.fluid_level == 8 && !facts.fluid_falling;
                properties.insert("source".to_owned(), source.to_string());
                properties.insert("level".to_owned(), facts.fluid_level.to_string());
                format!("minecraft:{kind}")
            }
            crate::blocks::Fluid::Modded => {
                let name = self.level.behaviours.fluid(state).kind().name().to_owned();
                properties.insert("falling".to_owned(), facts.fluid_falling.to_string());
                name
            }
        };
        Some(LootFluid { name, properties })
    }
}
