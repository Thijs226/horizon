//! Blocks drawn for this client only ("ghost blocks"), reached by mods through [`ClientHost`].
use crate::*;

/// Changes to what the client draws that nothing else in the game sees.
#[horizon_mod_api_macros::host_area]
pub trait ClientBlocksClientHost {
    /// Side: client.
    /// For a client mod: draws `state` at `pos` in place of the server's block (a ghost block).
    /// Only the picture changes. Collision, movement, the crosshair and block outline, block
    /// reads by the game and by mods, predicted changes, block entities, light and the terrain
    /// kept for later all go on with the server's block, and nothing is sent. The player walks
    /// through a ghost where the server has air and is stopped by the block an air ghost hides.
    ///
    /// The ghost is lit by the light the world has at `pos`, and changes none of it (a shader pack
    /// or ray tracing that finds its own light sources finds a ghost torch too). Where it lets
    /// light through and the server's block does not, the light around the hole comes in, so the
    /// faces an air ghost uncovers are lit. Particles, sounds, breaking cracks, entity shadows, the
    /// view from inside a block, rain, maps and far terrain follow the server's block.
    ///
    /// A block whose look is drawn from a block entity (a chest, sign, bed, banner, head) is drawn
    /// as one without data: closed, blank, plain. Hiding one hides that model, but not the
    /// extras the block entity draws itself, such as a campfire's food or a beacon's beam.
    ///
    /// The ghost ends with the next change at `pos` by the server (a block or section update,
    /// even to the same block, or a piston it moves) or by the player (a predicted place or
    /// break), when the column is sent again or unloaded, and with a login, respawn or change of
    /// level.
    /// [`Self::client_reset_block`] ends it sooner.
    ///
    /// Returns true when `state` is what is drawn at `pos` from now on; giving the server's own
    /// block ends a ghost there. False, with nothing changed, when not connected to a server
    /// (an integrated or dedicated server's own level has no ghosts), when `pos` is outside the
    /// world's height or in a column the client has not loaded, and for a state this client
    /// does not know.
    #[access(WorldOnly)]
    fn client_set_block(&mut self, _pos: [i32; 3], _state: BlockState) -> bool;
    /// Side: client.
    /// For a client mod: draws the server's block at `pos` again, ending
    /// [`Self::client_set_block`] there. True when a ghost block was ended; false when `pos`
    /// has none (it was never set, or has ended since).
    #[access(WorldOnly)]
    fn client_reset_block(&mut self, _pos: [i32; 3]) -> bool;
}
