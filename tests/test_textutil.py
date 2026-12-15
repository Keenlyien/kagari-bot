from kagari.textutil import MASK, redact_titles, strip_markup, truncate


def test_strip_markup_handles_html_entities_and_spoilers():
    raw = "Line one<br>Line two &amp; <i>more</i>.<br><br><br>~!Big spoiler!~ The end."
    assert strip_markup(raw) == "Line one\nLine two & more.\n\nThe end."


def test_strip_markup_drops_unclosed_spoiler():
    assert strip_markup("Safe part. ~!Never closed and long") == "Safe part."


def test_strip_markup_empty_inputs():
    assert strip_markup(None) == ""
    assert strip_markup("") == ""


def test_truncate_short_text_is_unchanged():
    assert truncate("hello", 10) == "hello"


def test_truncate_cuts_at_a_space_and_respects_limit():
    text = "The quick brown fox jumps over the lazy dog"
    out = truncate(text, 20)
    assert len(out) <= 20
    assert out.endswith("…")
    assert out == "The quick brown fox…"


def test_truncate_without_spaces_and_tiny_limits():
    assert truncate("x" * 50, 10) == "x" * 9 + "…"
    assert truncate("abc", 1) == "…"
    assert truncate("abc", 0) == ""


def test_redact_hides_titles_case_insensitively():
    out = redact_titles("FRIEREN walks. Later, frieren's friends...", ["Frieren"])
    assert "frieren" not in out.lower()
    assert out.count(MASK) == 2


def test_redact_uses_the_full_title_and_the_part_before_a_colon():
    title = "Sword Art Online: Alicization"
    out = redact_titles(
        "Sword Art Online is a game. Sword Art Online: Alicization is an arc.", [title]
    )
    assert out == f"{MASK} is a game. {MASK} is an arc."


def test_redact_longest_first_and_not_inside_other_words():
    out = redact_titles("Naruto Shippuden and the Narutomaki", ["Naruto", "Naruto Shippuden"])
    assert out == f"{MASK} and the Narutomaki"


def test_redact_ignores_very_short_names_and_none():
    text = "It is 86 and Re:Zero."
    assert redact_titles(text, ["86", None, "", "Re:Zero"]) == f"It is 86 and {MASK}."
    assert redact_titles(text, []) == text
