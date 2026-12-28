//! Contributor capes (#30700): a cape Horizon clients draw in place of a
//! player's equipped cape, showing their contributor rank on
//! horizon-rust/horizon. Only Horizon clients see it; the Mojang profile and
//! the protocol carry nothing, so everyone else sees the normal cape.
//!
//! Rank follows merged PRs on the repo, at the Discord ranking's thresholds.
//! Only merged PRs count: open and closed-unmerged PRs never do, so the
//! count fed to [`from_merged_prs`]/[`resolve`] must be merged-only.
//! King is not earned by count: founders and hand-granted high-value
//! contributors hold it by manual grant. A player must link their GitHub
//! account to their Minecraft account and opt in before any rank is known;
//! that linking/rank service lives on playhorizon.dev, outside this repo, so
//! [`rank_of`] returns `None` until the backend lands and is wired in here.

/// A contributor rank, lowest to highest.
#[derive(Clone, Copy, Debug, PartialEq, Eq, PartialOrd, Ord)]
pub enum Rank {
    Iron,
    Gold,
    Diamond,
    Netherite,
    King,
}

impl Rank {
    /// Merged PRs a rank needs; `None` for King, which is hand-granted only.
    pub const fn merged_prs(self) -> Option<u32> {
        match self {
            Self::Iron => Some(10),
            Self::Gold => Some(40),
            Self::Diamond => Some(100),
            Self::Netherite => Some(200),
            Self::King => None,
        }
    }

    /// The rank's id: its cape texture's file stem and atlas location suffix.
    pub const fn id(self) -> &'static str {
        match self {
            Self::Iron => "iron",
            Self::Gold => "gold",
            Self::Diamond => "diamond",
            Self::Netherite => "netherite",
            Self::King => "king",
        }
    }
}

/// The rank `merged_prs` merged PRs earn, or `None` below Iron. Never King:
/// no count earns it.
pub fn from_merged_prs(merged_prs: u32) -> Option<Rank> {
    [Rank::Netherite, Rank::Diamond, Rank::Gold, Rank::Iron]
        .into_iter()
        .find(|rank| rank.merged_prs().is_some_and(|need| merged_prs >= need))
}

/// A player's rank from their merged-PR count and whether they hold a manual
/// King grant (founder or hand-granted). The grant wins over any count.
pub fn resolve(merged_prs: u32, king_grant: bool) -> Option<Rank> {
    if king_grant {
        Some(Rank::King)
    } else {
        from_merged_prs(merged_prs)
    }
}

/// The known rank of the player with this UUID, if they linked GitHub to
/// Minecraft and opted in. The linking/rank backend is not in this repo yet
/// (#30700), so no rank is known and no cape is overridden; wiring the
/// playhorizon.dev endpoint in replaces this body, nothing else.
pub fn rank_of(_uuid: u128) -> Option<Rank> {
    None
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn thresholds_match_the_discord_ranking() {
        assert_eq!(from_merged_prs(0), None);
        assert_eq!(from_merged_prs(9), None);
        assert_eq!(from_merged_prs(10), Some(Rank::Iron));
        assert_eq!(from_merged_prs(39), Some(Rank::Iron));
        assert_eq!(from_merged_prs(40), Some(Rank::Gold));
        assert_eq!(from_merged_prs(99), Some(Rank::Gold));
        assert_eq!(from_merged_prs(100), Some(Rank::Diamond));
        assert_eq!(from_merged_prs(199), Some(Rank::Diamond));
        assert_eq!(from_merged_prs(200), Some(Rank::Netherite));
        // No count, however large, earns King.
        assert_eq!(from_merged_prs(u32::MAX), Some(Rank::Netherite));
    }

    #[test]
    fn king_is_a_manual_grant_that_wins_over_count() {
        assert_eq!(resolve(0, true), Some(Rank::King));
        assert_eq!(resolve(500, true), Some(Rank::King));
        assert_eq!(resolve(500, false), Some(Rank::Netherite));
        assert_eq!(resolve(0, false), None);
    }
}
