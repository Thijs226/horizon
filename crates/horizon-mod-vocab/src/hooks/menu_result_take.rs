//! The `menu_result_take` hook: declarations the mod API generator reads (see `hooks/mod.rs`).

pub trait Hooks {
    /// A player took `stack` from the declared result slot `slot` of their mod block
    /// menu `menu` at `pos` (`Slot.onTake`), once per actual take, including a pickup,
    /// shift-click or hotbar swap. `player` is their UUID and `player_entity_id` their
    /// network id. The stack carries only the count moved, with its components.
    /// Server-side, after the click's player inventory, container and linked slots
    /// have been committed; a listener can read the remaining stack and refill it.
    /// No player's state is swapped in. The menu's custom handled quick-move routing
    /// is owned by that part, not by the default take implementation.
    #[hook(
        side = "server",
        contract = "listen",
        scope = "menu",
        key = "menu",
        neoforge = "Slot.onTake (no event)",
        cancellable = false
    )]
    fn menu_result_take();
}
