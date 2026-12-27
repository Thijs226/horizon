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
        let Some(entity) = self.world.block_entities.get(&key) else {
            // Decorated pots, campfires, chiseled bookshelves and shelves are kept as
            // saved entities rather than modelled in `block_entities`.
            let saved = crate::game::spill::saved_entity(self.world, pos)?;
            return horizon_client::block_entity_nbt::canonical(&saved);
        };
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
                let source = facts.fluid_level == 8 && !facts.fluid_falling;
                properties.insert("source".to_owned(), source.to_string());
                properties.insert("level".to_owned(), facts.fluid_level.to_string());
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
        let Some(entity) = self.level.world.block_entities.get(&key) else {
            let saved = crate::game::spill::saved_entity(self.level.world, pos)?;
            return horizon_client::block_entity_nbt::canonical(&saved);
        };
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
                let source = facts.fluid_level == 8 && !facts.fluid_falling;
                properties.insert("source".to_owned(), source.to_string());
                properties.insert("level".to_owned(), facts.fluid_level.to_string());
                name
            }
        };
        Some(LootFluid { name, properties })
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use horizon_client::{chunk::Chunk, chunk_map::ChunkMap};
    use horizon_world::loot::{LootPlace, evaluate_location_check_with};
    use horizon_world::registry::BlockRegistry;
    use serde_json::json;
    use std::sync::Arc;

    struct ChunkSource<'a> {
        chunks: &'a ChunkMap,
        registry: &'a BlockRegistry,
    }
    impl std::fmt::Debug for ChunkSource<'_> {
        fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
            f.debug_struct("ChunkSource").finish_non_exhaustive()
        }
    }
    impl LocationSource for ChunkSource<'_> {
        fn block(&self, pos: [i32; 3]) -> Option<LootBlockState> {
            let chunk = self.chunks.get(&(pos[0] >> 4, pos[2] >> 4))?;
            let state = self
                .registry
                .state(chunk.block(pos[0] & 15, pos[1], pos[2] & 15))?;
            Some(LootBlockState {
                name: state.name.clone(),
                properties: state.properties.clone(),
            })
        }
    }

    /// An offset block check reads a loaded chunk and fails on an unloaded one
    /// without loading it, as `Level.isLoaded` does.
    #[test]
    fn unloaded_offset_fails_without_loading_a_chunk() {
        let registry = BlockRegistry::from_facts_json(
            &br#"{"defaults":{"minecraft:air":0,"minecraft:oak_log":1},"states":[
            ["air",true,false,"","minecraft:air"],
            ["log",false,false,"",{"id":"minecraft:oak_log","properties":{"axis":"x"}}]
        ]}"#[..],
        )
        .unwrap();
        let mut positive = Chunk::empty(0, 0);
        positive.set(5, 200, 4, 1);
        let mut negative = Chunk::empty(-1, -1);
        negative.set(13, 200, 12, 1);
        let mut chunks = ChunkMap::default();
        chunks.insert((0, 0), Arc::new(positive));
        chunks.insert((-1, -1), Arc::new(negative));
        let source = ChunkSource {
            chunks: &chunks,
            registry: &registry,
        };
        let holder_set = |_: &str, value: &serde_json::Value| match value {
            serde_json::Value::String(s) => vec![s.clone()],
            serde_json::Value::Array(a) => a
                .iter()
                .filter_map(serde_json::Value::as_str)
                .map(str::to_owned)
                .collect(),
            _ => Vec::new(),
        };
        let condition = json!({"type":"minecraft:location_check","offsetX":1,
            "predicate":{"block":{"blocks":"minecraft:oak_log","state":{"axis":"x"}}}});
        let place = |origin: [f64; 3]| LootPlace {
            origin: Some(origin),
            ..Default::default()
        };
        assert!(evaluate_location_check_with(
            &condition,
            Some(&place([4.0, 200.0, 4.0])),
            None,
            &holder_set,
            Some(&source),
        ));
        assert!(evaluate_location_check_with(
            &condition,
            Some(&place([-4.0, 200.0, -4.0])),
            None,
            &holder_set,
            Some(&source),
        ));
        assert!(!evaluate_location_check_with(
            &condition,
            Some(&place([8.0, 200.0, 4.0])),
            None,
            &holder_set,
            Some(&source),
        ));
        let count = chunks.len();
        assert!(!evaluate_location_check_with(
            &condition,
            Some(&place([32.0, 200.0, 32.0])),
            None,
            &holder_set,
            Some(&source),
        ));
        assert_eq!(chunks.len(), count, "no chunk is loaded as a side effect");
    }
}
