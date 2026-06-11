"""Unit tests for /profiles and /profiles/{id}/check.

The connectivity probe runs server-side by design (the IDE plugin never
holds a connection_url); SQLite in-memory engines make the probe real
without external services.
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from omniquery.adapters.web import app as web_app
from omniquery.config import ProfilesSettings, get_settings


@pytest.fixture()
def client():
    return TestClient(web_app.app, raise_server_exceptions=False)


@pytest.fixture()
def profiles_map(tmp_path):
    """Patch the cached settings object with a controlled PROFILES_MAP.

    File-based SQLite (not :memory:) because the shared engine pool passes
    pool_size/max_overflow, which StaticPool — used for :memory: — rejects.
    """
    settings = get_settings()
    original = settings.profiles
    settings.profiles = ProfilesSettings(
        map=f"local=sqlite+aiosqlite:///{tmp_path}/check.db;"
        "broken=postgresql+asyncpg://u:secretpw@127.0.0.1:1/nope"
    )
    yield settings.profiles
    settings.profiles = original


class TestListProfiles:
    def test_lists_ids_and_dialects_without_urls(self, client, profiles_map):
        body = client.get("/profiles").json()
        assert body == {
            "profiles": [
                {"id": "local", "dialect": "sqlite"},
                {"id": "broken", "dialect": "postgresql"},
            ]
        }
        assert "secretpw" not in str(body)

    def test_empty_map_gives_empty_list(self, client, profiles_map):
        get_settings().profiles = ProfilesSettings(map="")
        assert client.get("/profiles").json() == {"profiles": []}


class TestCheckProfile:
    def test_unknown_profile_is_404(self, client, profiles_map):
        response = client.get("/profiles/nope/check")
        assert response.status_code == 404
        assert "PROFILES_MAP" in response.json()["detail"]

    def test_sqlite_probe_succeeds(self, client, profiles_map):
        body = client.get("/profiles/local/check").json()
        assert body["ok"] is True
        assert body["dialect"] == "sqlite"
        assert body["latency_ms"] >= 0
        assert body["error"] is None

    def test_unreachable_db_reports_error_without_password(
        self, client, profiles_map
    ):
        body = client.get("/profiles/broken/check").json()
        assert body["ok"] is False
        assert body["dialect"] == "postgresql"
        assert body["error"]
        assert "secretpw" not in body["error"]


class TestDialectOf:
    @pytest.mark.parametrize(
        ("url", "expected"),
        [
            ("postgresql+asyncpg://u:p@h/db", "postgresql"),
            ("mysql+aiomysql://u:p@h/db", "mysql"),
            ("sqlite+aiosqlite:///x.db", "sqlite"),
            ("oracle://u:p@h/db", "oracle"),
            ("", ""),
        ],
    )
    def test_strips_driver_suffix(self, url, expected):
        assert web_app._dialect_of(url) == expected


class TestSanitizedDbError:
    def test_masks_password_and_truncates(self):
        url = "postgresql+asyncpg://user:hunter2@host:5432/db"
        exc = RuntimeError("auth failed for hunter2 at host " + "x" * 500)
        message = web_app._sanitized_db_error(url, exc)
        assert "hunter2" not in message
        assert "***" in message
        assert len(message) <= 300

    def test_unparseable_url_still_returns_message(self):
        message = web_app._sanitized_db_error("not a url", ValueError("boom"))
        assert "boom" in message
