//! The `powder_snow_walkable` hook: declarations the mod API generator reads (see `hooks/mod.rs`).

pub trait Hooks {
    /// Whether the entity `entity` (its network id) can walk on the powder snow block at `pos` (`PowderSnowBlock.canEntityWalkOnPowderSnow`): `can_walk` starts with vanilla's answer, whether the entity's type is in `#minecraft:powder_snow_walkable_mobs` or, for a living entity, it wears leather boots on its feet, and a mod may set either value. `true` holds the entity on top of the powder snow, `false` lets it sink in. It fires for the powder snow blocks a player, mob, TNT, dropped item or falling block collides with, before the shape is read, including the native collision query, and when a player is lifted out of powder snow. It fires on both sides and on the client's replayed ticks, with the loop `context` of the side that ticks the entity (its registries, settings and mod list): register the mod on both, and keep the listener a pure function of its inputs so prediction and the server agree. Beyond NeoForge: there is no counterpart. Diverges from upstream: new hook.
    #[notes = r#"## Powder snow walkability

- **`powder_snow_walkable(context, entity, pos, can_walk)`**: edit whether `entity` walks on the powder snow block at `pos` (`PowderSnowBlock.canEntityWalkOnPowderSnow`). `can_walk` holds vanilla's answer: the entity type is in `#minecraft:powder_snow_walkable_mobs`, or a living entity wears leather boots. Set it to true or false to hold an entity on the powder snow or let it sink in. It fires on both sides and on the client's replayed ticks, with the loop `context` of the side that ticks the entity (see [The loop context](#the-loop-context)), so a mod registers on both and keeps the listener a pure function of its inputs. With no listener the cost is one `listened` branch per powder snow collision query. Beyond NeoForge (no counterpart); Diverges from upstream: new hook."#]
    #[hook(
        side = "both",
        contract = "listen",
        context = "loop",
        cancellable = false,
        target = "horizon_client_lib::motion::native_powder_snow_walkable",
        neoforge = "none (vanilla PowderSnowBlock.canEntityWalkOnPowderSnow; NeoForge adds no event or extension for it)"
    )]
    fn powder_snow_walkable();
}
