"""Unit tests for the named connection profiles config."""

from __future__ import annotations

from omniquery.config import ProfilesSettings


class TestProfilesResolve:
    def test_resolves_known_profile(self):
        s = ProfilesSettings(
            map="main=postgresql+asyncpg://u:p@h:5432/db;"
            "reports=mysql+aiomysql://u:p@h:3306/r"
        )
        assert s.resolve("main") == "postgresql+asyncpg://u:p@h:5432/db"
        assert s.resolve("reports") == "mysql+aiomysql://u:p@h:3306/r"

    def test_unknown_profile_returns_none(self):
        s = ProfilesSettings(map="main=sqlite+aiosqlite:///x.db")
        assert s.resolve("nope") is None

    def test_empty_map(self):
        assert ProfilesSettings(map="").resolve("main") is None

    def test_url_with_equals_in_query_string(self):
        # partition('=') splits on the FIRST '=' only.
        s = ProfilesSettings(map="dw=postgresql+asyncpg://h/db?sslmode=require")
        assert s.resolve("dw") == "postgresql+asyncpg://h/db?sslmode=require"

    def test_profile_ids(self):
        s = ProfilesSettings(map="a=u1;b=u2")
        assert s.profile_ids == ["a", "b"]
