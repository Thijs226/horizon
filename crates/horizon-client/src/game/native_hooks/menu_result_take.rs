//! Notifications for takes from a mod block menu's declared result slots.
use super::*;

impl Game<'_> {
    /// A committed take of a stack from a declared mod menu result slot.
    pub(in crate::game) fn native_menu_result_take(
        &mut self,
        player: u128,
        player_entity_id: i32,
        menu: &str,
        pos: [i32; 3],
        slot: usize,
        stack: &ItemStack,
    ) {
        self.fire_menu_result_take(player, player_entity_id, menu, pos, slot, stack);
    }
}
