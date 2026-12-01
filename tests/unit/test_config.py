import pytest
from pydantic import ValidationError

from app.config import DEFAULT_RANKING_WEIGHTS, Settings


class TestSettings:
    def test_defaults(self, monkeypatch: pytest.MonkeyPatch):
        monkeypatch.setenv("LLM_PROVIDER", "mock")
        s = Settings(_env_file=None)
        assert s.app_port == 8770
        assert s.app_timezone == "America/Chicago"
        assert s.temp_article_retention_hours == 24
        assert s.allow_env_password_login is False
        assert s.enable_email is False

    def test_run_time_validation(self):
        assert Settings(_env_file=None, daily_run_time="5:45").daily_run_time == "05:45"
        with pytest.raises(ValidationError):
            Settings(_env_file=None, daily_run_time="25:99")
        with pytest.raises(ValidationError):
            Settings(_env_file=None, daily_run_time="soon")

    def test_model_defaults_documented(self):
        s = Settings(_env_file=None)
        assert s.resolved_anthropic_model  # non-empty default
        assert s.resolved_openai_model
        s2 = Settings(_env_file=None, anthropic_model="custom-model")
        assert s2.resolved_anthropic_model == "custom-model"

    def test_secret_values_collects_only_nonempty(self):
        s = Settings(_env_file=None, anthropic_api_key="sk-ant-test123", ut_password="")
        values = s.secret_values()
        assert "sk-ant-test123" in values
        assert "" not in values

    def test_secrets_not_in_repr(self):
        s = Settings(_env_file=None, anthropic_api_key="sk-ant-supersecret")
        assert "sk-ant-supersecret" not in repr(s)
        assert "sk-ant-supersecret" not in str(s.anthropic_api_key)

    def test_ranking_weights_default(self):
        s = Settings(_env_file=None)
        assert s.ranking_weights == DEFAULT_RANKING_WEIGHTS
        assert s.ranking_weights is not DEFAULT_RANKING_WEIGHTS  # defensive copy
