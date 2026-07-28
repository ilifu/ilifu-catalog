"""Tests for theme resolution."""

from ilifu_catalog.theming import DEFAULT_THEME, THEME_COOKIE_NAME, VALID_THEMES, resolve_theme


def test_should_expose_the_three_shipped_themes_as_valid() -> None:
    assert frozenset({'dark', 'idia', 'amber'}) == VALID_THEMES


def test_should_default_to_the_terminal_theme() -> None:
    assert DEFAULT_THEME == 'dark'
    assert DEFAULT_THEME in VALID_THEMES


def test_should_name_the_theme_cookie() -> None:
    assert THEME_COOKIE_NAME == 'ilifu_theme'


def test_should_return_user_preference_when_it_is_a_valid_theme() -> None:
    assert resolve_theme('idia', 'amber') == 'idia'


def test_should_return_cookie_theme_when_user_preference_is_absent() -> None:
    assert resolve_theme(None, 'amber') == 'amber'


def test_should_return_default_theme_when_neither_preference_nor_cookie_is_set() -> None:
    assert resolve_theme(None, None) == DEFAULT_THEME


def test_should_fall_back_to_cookie_when_user_preference_is_not_a_valid_theme() -> None:
    assert resolve_theme('not-a-theme', 'idia') == 'idia'


def test_should_fall_back_to_default_when_cookie_is_not_a_valid_theme_either() -> None:
    assert resolve_theme('not-a-theme', 'also-not-a-theme') == DEFAULT_THEME


def test_should_fall_back_to_default_when_user_preference_is_invalid_and_cookie_is_absent() -> None:
    assert resolve_theme('not-a-theme', None) == DEFAULT_THEME


def test_should_prefer_user_preference_over_cookie_when_both_are_valid_and_differ() -> None:
    assert resolve_theme('amber', 'idia') == 'amber'
