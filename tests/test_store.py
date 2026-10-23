from datetime import datetime, timezone

from temu_pod.models import Tokens
from temu_pod.store import Store


def test_save_and_load_roundtrip(tmp_path):
    store = Store(tmp_path / "t.db")
    tokens = Tokens("a", "r", datetime(2026, 10, 23, tzinfo=timezone.utc), None)
    store.save_tokens("default", tokens)
    loaded = store.load_tokens("default")
    assert loaded == tokens


def test_load_missing_returns_none(tmp_path):
    assert Store(tmp_path / "t.db").load_tokens("nobody") is None


def test_save_overwrites(tmp_path):
    store = Store(tmp_path / "t.db")
    store.save_tokens("default", Tokens("a1", "r1", None, None))
    store.save_tokens("default", Tokens("a2", "r2", None, None))
    loaded = store.load_tokens("default")
    assert loaded.access_token == "a2"
