# Kagari

Kagari is an anime Discord bot written in Python with [discord.py](https://discordpy.readthedocs.io). All of its data comes from the free [AniList](https://anilist.co) GraphQL API, which needs no API key, and it uses no paid services. It only answers slash commands: it needs no privileged intents and never reads messages.

## Commands

| Command | What it does |
|---|---|
| `/anime <title>` | Anime details: synopsis, score, episodes, studio, genres, next episode. Title suggestions as you type, tolerant of typos. Shows the series' seasons, movies and spin-offs, with a dropdown to open any related show. |
| `/recommend [genre] [min_score] [max_episodes]` | A random pick from the ~5,000 most popular anime that fit your filters. **Another one** never repeats a pick. |
| `/character <name>` | A character card: picture, series and role, Japanese and English voice actors, and a short bio. Dropdowns switch to other matching characters and to the other characters played by the voice actor; a **Voice** button picks the Japanese or the English actor. |
| `/season [winter / spring / summer / fall] [year]` | The top 25 anime of a season as cards, 5 per page, with a **Sort** button for popularity or score. Defaults to the current season. |
| `/compare <first> <second>` | Two anime side by side in one card: two columns (score, popularity, episodes, format, status, year, studio, genres) with both covers in a row, and a 🏆 on the higher score and the higher popularity. Title suggestions as in `/anime`. |
| `/studio <name>` | An animation studio and the shows it is the main studio of, as cards (5 per page), with a **Sort** button (popularity, score, newest), a dropdown that opens a show's full card and a dropdown of other matching studios. The name box suggests 25 random well-known studios each time, and narrows them as you type. |
| `/top [genre] [format]` | The top 10 anime as cards (5 per page), optionally of one genre and one format (TV, Movie, OVA, ONA). A **Sort** button cycles score, popularity and trending. |
| `/random-char` | A random anime character out of 5,000 of the most loved (each command picks its own random 1,000), as a `/character` card (voice actors and their other roles included), with a **Roll again** button. |
| `/higher-lower [metric]` | A game: two anime side by side, does the second one have a higher or lower score (or more episodes)? **Higher** / **Lower** buttons, a streak, and your best streak is saved. |
| `/guess-character` | Guess an anime character from their description with the name hidden. Four name buttons, a streak, and your best streak is saved. |
| `/profile [user]` | Your game stats (rounds, accuracy, best streaks) and watchlist counts on one card, or another member's. |
| `/leaderboard [game]` | The best streaks of everyone who has played Trivia, Higher or lower, or Guess the character. |
| `/vote <shows> [minutes]` | A quick poll: type 2 to 5 titles separated by commas (the box suggests shows as you type), and everyone votes with a button per show. One changeable vote each; the winner (or a tie) is announced when the starter ends it or the time (up to 24 hours) runs out. |
| `/airing [today / tomorrow / next 7 days]` | The most popular episodes airing in that window, as cards with times shown in each viewer's local time. |
| `/watchlist add / list / set / rate / remove` | A private, per-user watchlist (Plan to watch, Watching, Completed) with 1–10 ratings for completed shows, shown as cards. Stored in a local SQLite file. |
| `/trivia` | Guess the anime from its synopsis, with answer buttons and a streak counter. Your best streak is saved. |

Adult titles are hidden wherever AniList flags them. The bot keeps its own request budget and cache so it stays within AniList's rate limit.

## Quick start

You need Python 3.10 or newer and a Discord bot token.

1. Create an application at the [Discord Developer Portal](https://discord.com/developers/applications), add a bot and copy its token. Leave the privileged intents off.
2. Invite the bot to your server with the `bot` and `applications.commands` scopes and the *View Channels*, *Send Messages* and *Embed Links* permissions.
3. Install and configure:

   ```
   git clone <this repository's URL>
   cd kagari
   python -m venv .venv
   source .venv/bin/activate        # Windows: .venv\Scripts\activate
   pip install -r requirements.txt
   cp .env.example .env             # Windows: copy .env.example .env
   ```

4. Edit `.env` and set `DISCORD_TOKEN` (and `GUILD_ID` while testing, so commands appear instantly).
5. Start the bot: `python -m kagari`

Keep `.env` private. It is listed in `.gitignore`.

## Settings (`.env`)

| Name | Required | Default | Meaning |
|---|---|---|---|
| `DISCORD_TOKEN` | yes | none | Your bot token |
| `GUILD_ID` | no | empty | Your server's ID. Set, commands appear instantly in that server; empty registers them globally (can take a while) |
| `TIMEZONE` | no | `Asia/Tokyo` | Where "today" and "tomorrow" start and end for `/airing`, and which season is current for `/season` (any IANA name) |
| `ANILIST_MAX_PER_MINUTE` | no | `25` | Self-imposed cap on AniList requests (1 to 90) |
| `LOG_LEVEL` | no | `INFO` | `DEBUG`, `INFO`, `WARNING` or `ERROR` |
| `DATA_DIR` | no | `data` in the project | Where the bot keeps its saved files: the title list and the watchlist database |

On its first start the bot builds a local title list in the background (about 10 minutes, one AniList request every 6 seconds). Until it is ready, `/anime` suggestions only match whole words. If suggestions look wrong, `python -m kagari.check frieren` asks AniList the same question and says what went wrong.

## Running on a server

`deploy/kagari.service` is a systemd unit and `deploy/deploy.sh` pulls the latest `main` and restarts it. The steps are at the top of the service file. Run only one copy per bot token, or every command is answered twice.

## Development

```
pip install -r requirements-dev.txt
pytest
ruff check .
ruff format --check .
```

The tests run against fakes, with no network access, and check every AniList query's argument and field names against the published schema. GitHub Actions runs the same checks on Python 3.10 and 3.13.

```
kagari/
  __main__.py      starts the bot (python -m kagari)
  bot.py           bot class, command sync, error handling
  config.py        reads settings
  anilist.py       AniList client (cache, request budget, errors)
  catalog.py       local title list: typo-tolerant search and the random pool
  franchise.py     seasons, spin-offs and related shows
  embeds.py        embed building
  textutil.py      text cleanup
  errors.py        friendly error messages
  check.py         AniList check at start-up
  db.py            SQLite watchlist storage
  cogs/            one file per command: lookup, recommend, character, season, compare, studio, top, randomchar, higherlower, guesscharacter, profile, leaderboard, vote, airing, watchlist, trivia
tests/             automated tests
deploy/            systemd unit and deploy script
```

## Credits

Anime data from [AniList](https://anilist.co). Kagari is not affiliated with AniList or Discord.
