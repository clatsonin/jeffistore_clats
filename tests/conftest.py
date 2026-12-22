import pytest

from calldoctor import places


@pytest.fixture(autouse=True)
def no_real_ai(monkeypatch):
    """Tests never call Claude for real: anything not mocked falls back as if the AI were unavailable."""
    monkeypatch.setenv("CALLDOCTOR_AI", "off")


@pytest.fixture(autouse=True)
def no_real_google(monkeypatch, tmp_path):
    """Tests never call Google (it costs money) and never read the real .env."""
    def refuse(body, fields):
        raise AssertionError("a test tried to call Google Places for real")
    monkeypatch.setattr(places, "_post", refuse)
    monkeypatch.setattr(places, "ROOT", tmp_path)
    for k in ("GOOGLE_PLACES_API_KEY", "PLACES_MONTHLY_LIMIT", "LEADS_KEEP_DAYS"):
        monkeypatch.delenv(k, raising=False)
