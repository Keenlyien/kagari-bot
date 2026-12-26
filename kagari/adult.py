"""Who may see adult entries, and where.

Adult and Ecchi shows only ever appear in an age-restricted channel, and only when the bot's
owner turned `ENABLE_NSFW` on. Everything that shows or hides them asks here.
"""

import discord


def in_age_restricted_channel(interaction: discord.Interaction) -> bool:
    """True when the command or button was used in an age-restricted channel (or one of its
    threads). Direct messages and channels the bot cannot see are not."""
    check = getattr(interaction.channel, "is_nsfw", None)
    if not callable(check):
        return False
    try:
        return check() is True
    except Exception:  # an odd channel object must never turn into "allowed"
        return False


def can_show_adult(settings, interaction: discord.Interaction) -> bool:
    """Adult entries may be shown right now: the feature is on and this is an age-restricted
    channel."""
    return bool(settings.enable_nsfw) and in_age_restricted_channel(interaction)
