import pytest


@pytest.fixture(autouse=True)
def no_real_ai(monkeypatch):
    """Tests never call Claude for real: anything not mocked falls back as if the AI were unavailable."""
    monkeypatch.setenv("CALLDOCTOR_AI", "off")
