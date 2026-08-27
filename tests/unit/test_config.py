from __future__ import annotations

import importlib

import pytest


@pytest.fixture(autouse=True)
def _isolated_cwd(monkeypatch: pytest.MonkeyPatch, tmp_path):
    """Run every settings test outside the repo so the developer's own
    .env (now honoured by the nested settings classes too) cannot leak in."""
    monkeypatch.chdir(tmp_path)


def _reload_settings():
    import omniquery.config as cfg

    importlib.reload(cfg)
    cfg.get_settings.cache_clear()
    return cfg.get_settings()


def test_defaults(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.delenv("LLM_PROVIDER", raising=False)
    s = _reload_settings()
    assert s.environment == "development"
    assert s.llm.provider == "ollama"
    assert s.llm.model == "llama3.2:latest"
    assert s.db.database_url is None
    assert s.cache.enabled is True


def test_llm_provider_overridable(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("LLM_PROVIDER", "openai")
    monkeypatch.setenv("LLM_MODEL", "gpt-4o-mini")
    monkeypatch.setenv("LLM_OPENAI_API_KEY", "sk-xxx")
    s = _reload_settings()
    assert s.llm.provider == "openai"
    assert s.llm.model == "gpt-4o-mini"
    assert s.llm.openai_api_key is not None
    assert s.llm.openai_api_key.get_secret_value() == "sk-xxx"


def test_translate_llm_unset_reuses_main_model(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv("LLM_TRANSLATE_PROVIDER", raising=False)
    monkeypatch.delenv("LLM_TRANSLATE_MODEL", raising=False)
    s = _reload_settings()
    assert s.llm.for_translation() is None


def test_translate_llm_full_override(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("LLM_PROVIDER", "ollama")
    monkeypatch.setenv("LLM_MODEL", "llama3.2:latest")
    monkeypatch.setenv("LLM_TRANSLATE_PROVIDER", "openai")
    monkeypatch.setenv("LLM_TRANSLATE_MODEL", "gpt-4o")
    monkeypatch.setenv("LLM_OPENAI_API_KEY", "sk-xxx")
    s = _reload_settings()
    t = s.llm.for_translation()
    assert t is not None
    assert t.provider == "openai"
    assert t.model == "gpt-4o"
    # main settings untouched — rewriter/prose stay on the cheap model
    assert s.llm.provider == "ollama"
    assert s.llm.model == "llama3.2:latest"


def test_translate_llm_model_only_inherits_provider(
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setenv("LLM_PROVIDER", "ollama")
    monkeypatch.delenv("LLM_TRANSLATE_PROVIDER", raising=False)
    monkeypatch.setenv("LLM_TRANSLATE_MODEL", "qwen2.5-coder:14b")
    s = _reload_settings()
    t = s.llm.for_translation()
    assert t is not None
    assert t.provider == "ollama"
    assert t.model == "qwen2.5-coder:14b"


def test_database_url_loaded(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv(
        "DATABASE_URL", "postgresql+asyncpg://user:pwd@localhost/db"
    )
    s = _reload_settings()
    assert s.db.database_url is not None
    assert "user:pwd" in s.db.database_url.get_secret_value()


def test_dotenv_feeds_nested_settings(
    monkeypatch: pytest.MonkeyPatch, tmp_path
):
    """.env must reach the nested settings classes, not only the root.

    Regression: env_file was declared on ``Settings`` alone, so LLM_*/DB_*/
    CACHE_* in .env were ignored outside Docker (where compose exports real
    env vars).
    """
    for var in ("LLM_PROVIDER", "LLM_MODEL", "LLM_OPENAI_API_KEY"):
        monkeypatch.delenv(var, raising=False)
    (tmp_path / ".env").write_text(
        "LLM_PROVIDER=openai\n"
        "LLM_MODEL=gpt-4o\n"
        "LLM_OPENAI_API_KEY=sk-from-dotenv\n"
        "PERSIST_ENABLED=false\n"
    )
    s = _reload_settings()
    assert s.llm.provider == "openai"
    assert s.llm.model == "gpt-4o"
    assert s.llm.openai_api_key is not None
    assert s.llm.openai_api_key.get_secret_value() == "sk-from-dotenv"
    assert s.persistence.enabled is False
