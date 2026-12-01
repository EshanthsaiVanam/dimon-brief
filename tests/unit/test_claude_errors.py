from app.llm.claude_errors import ClaudeCLIError, ClaudeErrorCategory, classify_failure


def classify(**kwargs) -> ClaudeCLIError:
    defaults = {"exit_code": 1}
    defaults.update(kwargs)
    return classify_failure(**defaults)


class TestClassification:
    def test_missing_executable(self):
        err = classify(exit_code=None, executable_missing=True)
        assert err.category == ClaudeErrorCategory.CLAUDE_NOT_INSTALLED
        assert not err.retryable
        assert err.provider_unavailable

    def test_timeout(self):
        err = classify(exit_code=None, timed_out=True)
        assert err.category == ClaudeErrorCategory.CLAUDE_TIMEOUT
        assert err.retryable

    def test_cancelled(self):
        err = classify(exit_code=None, cancelled=True)
        assert err.category == ClaudeErrorCategory.CLAUDE_CANCELLED
        assert not err.retryable

    def test_auth_phrasings(self):
        for msg in (
            "Not logged in. Please run /login to authenticate.",
            "Authentication failed: invalid session",
            "Error: unauthorized (401)",
            "OAuth token has expired, please log in again",
        ):
            err = classify(stderr_tail=msg)
            assert err.category == ClaudeErrorCategory.CLAUDE_AUTH_REQUIRED, msg
            assert not err.retryable
            assert err.provider_unavailable

    def test_usage_limit_phrasings(self):
        for msg in (
            "You've reached your usage limit. Try again at 5:00 PM.",
            "Rate limit exceeded, too many requests (429)",
            "5-hour limit reached",
            "Weekly limit reached for your plan. Upgrade to continue.",
        ):
            err = classify(stderr_tail=msg)
            assert err.category == ClaudeErrorCategory.CLAUDE_USAGE_LIMIT_REACHED, msg
            assert not err.retryable
            assert err.provider_unavailable

    def test_subscription_phrasings(self):
        err = classify(stderr_tail="Your subscription expired; billing issue detected")
        assert err.category == ClaudeErrorCategory.CLAUDE_SUBSCRIPTION_UNAVAILABLE
        assert err.provider_unavailable

    def test_capability_phrasings(self):
        err = classify(stderr_tail="error: unknown option '--json-schema'")
        assert err.category == ClaudeErrorCategory.CLAUDE_CAPABILITY_UNSUPPORTED
        assert not err.retryable

    def test_transient_overload_is_retryable(self):
        err = classify(stderr_tail="upstream server error (503), overloaded")
        assert err.category == ClaudeErrorCategory.CLAUDE_PROCESS_FAILED
        assert err.retryable
        assert not err.provider_unavailable

    def test_generic_process_failure(self):
        err = classify(exit_code=2, stderr_tail="something odd happened")
        assert err.category == ClaudeErrorCategory.CLAUDE_PROCESS_FAILED
        assert "code 2" in err.safe_message


class TestSanitization:
    def test_secret_shaped_stderr_redacted(self):
        err = classify(stderr_tail="crash near api_key=sk-ant-fake1234567890abcdefghij in context")
        assert "sk-ant-fake1234567890abcdefghij" not in err.safe_message
        assert "sk-ant-fake1234567890abcdefghij" not in str(err)

    def test_message_truncated(self):
        err = classify(stderr_tail="x" * 5000)
        assert len(err.safe_message) <= 250
