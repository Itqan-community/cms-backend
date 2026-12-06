"""Tests for reading renamed environment variables."""

from decouple import Config, RepositoryEmpty
import pytest

from config.helpers import env as env_module
from config.helpers.env import renamed_bool


@pytest.fixture
def environ_only(monkeypatch):
    """Read os.environ only, so the developer's .env file cannot leak into the test."""
    monkeypatch.setattr(env_module, "config", Config(RepositoryEmpty()))
    monkeypatch.delenv("ENABLE_FANAR_DEPENDABOT", raising=False)
    monkeypatch.delenv("ENABLE_ITQAN_DEPENDABOT", raising=False)
    return monkeypatch


def test_renamed_bool_where_only_new_name_set_should_use_it(environ_only):
    # Arrange
    environ_only.setenv("ENABLE_FANAR_DEPENDABOT", "True")

    # Act / Assert
    assert renamed_bool("ENABLE_FANAR_DEPENDABOT", "ENABLE_ITQAN_DEPENDABOT") is True


def test_renamed_bool_where_only_old_name_set_should_fall_back_to_it(environ_only):
    # Arrange
    environ_only.setenv("ENABLE_ITQAN_DEPENDABOT", "True")

    # Act / Assert
    assert renamed_bool("ENABLE_FANAR_DEPENDABOT", "ENABLE_ITQAN_DEPENDABOT") is True


def test_renamed_bool_where_both_set_should_prefer_the_new_name(environ_only):
    # Arrange
    environ_only.setenv("ENABLE_FANAR_DEPENDABOT", "False")
    environ_only.setenv("ENABLE_ITQAN_DEPENDABOT", "True")

    # Act / Assert
    assert renamed_bool("ENABLE_FANAR_DEPENDABOT", "ENABLE_ITQAN_DEPENDABOT") is False


def test_renamed_bool_where_neither_set_should_return_default(environ_only):
    # Act / Assert
    assert renamed_bool("ENABLE_FANAR_DEPENDABOT", "ENABLE_ITQAN_DEPENDABOT") is False
    assert renamed_bool("ENABLE_FANAR_DEPENDABOT", "ENABLE_ITQAN_DEPENDABOT", default=True) is True
