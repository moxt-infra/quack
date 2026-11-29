import os

import pytest
from pydantic import ValidationError

from quack.config import Config


@pytest.fixture
def isolated_config(tmp_path, monkeypatch):
    """Read no user or workspace config, and restore every variable setup_runtime exports."""
    config_file = tmp_path / "quack.yaml"
    config_file.write_text("{}\n")
    monkeypatch.setenv("QUACK_CONFIG_FILE", str(config_file))
    for name in ("QUACK_JOBS", "QUACK_CACHE", "QUACK_CACHE_ACCESS"):
        # Setting first records the original value, so teardown restores it even after setup_runtime overwrites it.
        monkeypatch.setenv(name, "placeholder")
        monkeypatch.delenv(name)


@pytest.mark.usefixtures("isolated_config")
class TestConcurrencyConfig:
    def test_default_job_budget(self):
        assert Config().jobs == 8

    def test_environment_overrides_default_and_arguments_override_environment(self, monkeypatch):
        monkeypatch.setenv("QUACK_JOBS", "3")
        assert Config().jobs == 3
        assert Config(jobs=5).jobs == 5

    def test_non_positive_values_are_rejected(self, monkeypatch):
        monkeypatch.setenv("QUACK_JOBS", "0")
        with pytest.raises(ValidationError):
            Config()

    def test_runtime_exports_the_budget_to_nested_quack(self):
        Config(jobs=4).setup_runtime()
        assert os.environ["QUACK_JOBS"] == "4"
