"""How the saved games are named and started, shared by /profile and /leaderboard."""

from kagari.db import GUESS_CHARACTER, HIGHER_LOWER, TRIVIA

GAME_NAMES = {
    TRIVIA: "🎯 Trivia",
    HIGHER_LOWER: "⬆️ Higher or lower",
    GUESS_CHARACTER: "🎭 Guess the character",
}
GAME_COMMANDS = {
    TRIVIA: "/trivia",
    HIGHER_LOWER: "/higher-lower",
    GUESS_CHARACTER: "/guess-character",
}


def percent(correct: int, played: int) -> int:
    """Whole-number share of right answers (0 when nothing was played)."""
    return round(100 * correct / played) if played else 0
