"""Argument and enum names from AniList's published GraphQL schema.

Copied from the schema's `Query.Media`, `Page.airingSchedules` and enum definitions (checked 2026-11-11).
tests/test_anilist.py uses them to catch a misspelt argument or enum value in the bot's queries, which a
syntax-only check (graphql.parse) would let through. If AniList changes its schema, update this file.
"""

MEDIA_ARGS = {
    "id", "idMal", "startDate", "endDate", "season", "seasonYear", "type", "format", "status",
    "episodes", "duration", "chapters", "volumes", "isAdult", "genre", "tag", "minimumTagRank",
    "tagCategory", "onList", "licensedBy", "averageScore", "popularity", "source", "countryOfOrigin",
    "search", "id_not", "id_in", "id_not_in", "idMal_not", "idMal_in", "idMal_not_in",
    "startDate_greater", "startDate_lesser", "startDate_like", "endDate_greater", "endDate_lesser",
    "endDate_like", "format_in", "format_not", "format_not_in", "status_in", "status_not",
    "status_not_in", "episodes_greater", "episodes_lesser", "duration_greater", "duration_lesser",
    "chapters_greater", "chapters_lesser", "volumes_greater", "volumes_lesser", "genre_in",
    "genre_not_in", "tag_in", "tag_not_in", "tagCategory_in", "tagCategory_not_in", "licensedBy_in",
    "averageScore_not", "averageScore_greater", "averageScore_lesser", "popularity_not",
    "popularity_greater", "popularity_lesser", "source_in", "sort",
}  # fmt: skip

AIRING_SCHEDULE_ARGS = {
    "id", "mediaId", "episode", "airingAt", "notYetAired", "id_not", "id_in", "id_not_in",
    "mediaId_not", "mediaId_in", "mediaId_not_in", "episode_not", "episode_in", "episode_not_in",
    "episode_greater", "episode_lesser", "airingAt_greater", "airingAt_lesser", "sort",
}  # fmt: skip

# Query.Character and Page.characters (checked 2026-12-12 against AniList's reference docs).
CHARACTER_ARGS = {"id", "isBirthday", "search", "id_not", "id_in", "id_not_in", "sort"}
# Character.media takes these (and returns a MediaConnection), not the Media arguments above.
CHARACTER_MEDIA_ARGS = {"sort", "type", "onList", "page", "perPage"}

# Query.Staff, and Staff.characters (which returns a CharacterConnection; checked 2026-12-14 against
# AniList's reference docs). Staff.characters takes these, not the Character arguments above.
STAFF_ARGS = {"id", "isBirthday", "search", "id_not", "id_in", "id_not_in", "sort"}
STAFF_CHARACTERS_ARGS = {"sort", "page", "perPage"}

OTHER_FIELD_ARGS = {
    "Page": {"page", "perPage"},
    "studios": {"sort", "isMain"},
    "description": {"asHtml"},
    "voiceActors": {"language", "sort"},  # MediaEdge.voiceActors
}

CHARACTER_SORT = {
    "ID", "ID_DESC", "ROLE", "ROLE_DESC", "SEARCH_MATCH", "FAVOURITES", "FAVOURITES_DESC",
}  # fmt: skip
STAFF_LANGUAGE = {
    "JAPANESE", "ENGLISH", "KOREAN", "ITALIAN", "SPANISH", "PORTUGUESE", "FRENCH", "GERMAN",
    "HEBREW", "HUNGARIAN",
}  # fmt: skip

MEDIA_SORT = {
    "ID", "ID_DESC", "TITLE_ROMAJI", "TITLE_ROMAJI_DESC", "TITLE_ENGLISH", "TITLE_ENGLISH_DESC",
    "TITLE_NATIVE", "TITLE_NATIVE_DESC", "TYPE", "TYPE_DESC", "FORMAT", "FORMAT_DESC", "START_DATE",
    "START_DATE_DESC", "END_DATE", "END_DATE_DESC", "SCORE", "SCORE_DESC", "POPULARITY",
    "POPULARITY_DESC", "TRENDING", "TRENDING_DESC", "EPISODES", "EPISODES_DESC", "DURATION",
    "DURATION_DESC", "STATUS", "STATUS_DESC", "CHAPTERS", "CHAPTERS_DESC", "VOLUMES", "VOLUMES_DESC",
    "UPDATED_AT", "UPDATED_AT_DESC", "SEARCH_MATCH", "FAVOURITES", "FAVOURITES_DESC",
}  # fmt: skip

MEDIA_FORMAT = {
    "TV",
    "TV_SHORT",
    "MOVIE",
    "SPECIAL",
    "OVA",
    "ONA",
    "MUSIC",
    "MANGA",
    "NOVEL",
    "ONE_SHOT",
}
MEDIA_TYPE = {"ANIME", "MANGA"}
MEDIA_SEASON = {"WINTER", "SPRING", "SUMMER", "FALL"}  # checked 2026-12-03
AIRING_SORT = {
    "ID",
    "ID_DESC",
    "MEDIA_ID",
    "MEDIA_ID_DESC",
    "TIME",
    "TIME_DESC",
    "EPISODE",
    "EPISODE_DESC",
}

# Every field name the bot's queries select (Media, MediaConnection, MediaEdge, Page and friends).
QUERY_FIELD_NAMES = {
    "Media", "Page", "pageInfo", "hasNextPage", "media", "airingSchedules", "airingAt", "episode",
    "id", "siteUrl", "title", "romaji", "english", "native", "synonyms", "description", "format",
    "status", "episodes", "duration", "season", "seasonYear", "averageScore", "popularity", "genres",
    "isAdult", "startDate", "endDate", "year", "month", "day", "coverImage", "large", "color",
    "studios", "nodes", "name", "nextAiringEpisode", "relations", "edges", "relationType", "node",
    "type",
}  # fmt: skip

# Every field name the two character queries select.
CHARACTER_QUERY_FIELD_NAMES = {
    "Page", "characters", "Character", "id", "siteUrl", "name", "full", "native", "alternative",
    "favourites", "description", "image", "large", "media", "nodes", "edges", "characterRole",
    "node", "title", "romaji", "english", "seasonYear", "isAdult", "format", "voiceActors",
    "pageInfo", "hasNextPage",
}  # fmt: skip

# Every field name the voice-actor query selects (Staff, Staff.characters, CharacterEdge, Media).
STAFF_QUERY_FIELD_NAMES = {
    "Staff", "id", "characters", "edges", "role", "node", "name", "full", "favourites",
    "media", "title", "romaji", "english", "seasonYear", "isAdult",
}  # fmt: skip

# Query.Studio and Page.studios, Studio.media (checked 2026-12-16 against AniList's reference docs).
# Studio.media returns a MediaConnection and takes these, not the Media arguments above.
STUDIO_ARGS = {"id", "search", "id_not", "id_in", "id_not_in", "sort"}
STUDIO_MEDIA_ARGS = {"sort", "isMain", "onList", "page", "perPage"}
STUDIO_SORT = {
    "ID", "ID_DESC", "NAME", "NAME_DESC", "SEARCH_MATCH", "FAVOURITES", "FAVOURITES_DESC",
}  # fmt: skip

# Every field name the two studio queries select (Studio, StudioConnection.nodes, Media).
STUDIO_QUERY_FIELD_NAMES = {
    "Page", "studios", "Studio", "id", "name", "isAnimationStudio", "favourites", "siteUrl",
    "media", "nodes", "title", "romaji", "english", "native", "format", "status", "episodes",
    "averageScore", "popularity", "genres", "isAdult", "startDate", "year", "month", "day",
    "coverImage", "large", "color", "pageInfo", "hasNextPage",
}  # fmt: skip
