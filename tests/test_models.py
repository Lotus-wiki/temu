from datetime import datetime, timezone

import pytest

from temu_pod.models import Tokens, parse_expiry, tokens_from_browser_json


def test_parse_expiry_iso():
    assert parse_expiry("2026-10-23T11:23:03Z") == datetime(2026, 10, 23, 11, 23, 3, tzinfo=timezone.utc)


def test_parse_expiry_epoch_seconds():
    assert parse_expiry(1792754583) == datetime(2026, 10, 23, 11, 23, 3, tzinfo=timezone.utc)


def test_parse_expiry_epoch_millis():
    assert parse_expiry(1792754583000) == datetime(2026, 10, 23, 11, 23, 3, tzinfo=timezone.utc)


@pytest.mark.parametrize("value", [None, "", "not-a-date"])
def test_parse_expiry_bad_values_return_none(value):
    assert parse_expiry(value) is None


def test_tokens_from_browser_json_camel_case():
    tokens = tokens_from_browser_json(
        {
            "accessToken": "a",
            "refreshToken": "r",
            "accessTokenExpiresAt": 1792754583000,
            "refreshTokenExpiresAt": "2026-11-22T11:23:03Z",
        }
    )
    assert tokens.access_token == "a"
    assert tokens.refresh_token == "r"
    assert tokens.access_expires_at == datetime(2026, 10, 23, 11, 23, 3, tzinfo=timezone.utc)


def test_tokens_from_browser_json_snake_case():
    tokens = tokens_from_browser_json({"access_token": "a", "refresh_token": "r"})
    assert tokens == Tokens("a", "r", None, None)


def test_tokens_from_browser_json_missing_token_raises():
    with pytest.raises(ValueError):
        tokens_from_browser_json({"accessToken": "", "refreshToken": "r"})
