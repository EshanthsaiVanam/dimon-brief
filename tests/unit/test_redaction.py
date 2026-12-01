import logging

from app.security.redaction import (
    REDACTED,
    RedactionFilter,
    clear_registered_secrets,
    contains_likely_secret,
    redact,
    register_secrets,
    safe_error_message,
)


class TestPatternRedaction:
    def test_anthropic_key(self):
        assert REDACTED in redact("key is sk-ant-abc123def456ghi789")

    def test_openai_key(self):
        assert REDACTED in redact("key is sk-proj1234567890abcdefghij")

    def test_bearer_token(self):
        assert REDACTED in redact("Authorization: Bearer eyJhbGciOiJIUzI1NiIsInR5cCI6")

    def test_cookie_header(self):
        assert REDACTED in redact("Cookie: session=abc123; auth_token=xyz")

    def test_password_assignment(self):
        assert REDACTED in redact("password=hunter2secret")
        assert REDACTED in redact('"api_key": "abcdef123456"')

    def test_private_key_block(self):
        # Marker assembled at runtime so secret scanners don't flag this test file.
        begin = "-----BEGIN RSA " + "PRIVATE " + "KEY-----"
        end = "-----END RSA " + "PRIVATE " + "KEY-----"
        assert REDACTED in redact(f"{begin}\nMIIabc\n{end}")

    def test_plain_text_untouched(self):
        msg = "collected 30 articles from wsj in 12.3s"
        assert redact(msg) == msg


class TestRegisteredSecrets:
    def teardown_method(self):
        clear_registered_secrets()

    def test_exact_value_redacted(self):
        register_secrets(["my-super-secret-value"])
        assert redact("error near my-super-secret-value here") == f"error near {REDACTED} here"

    def test_contains_likely_secret(self):
        register_secrets(["another-secret-9x"])
        assert contains_likely_secret("prefix another-secret-9x suffix")
        assert contains_likely_secret("Authorization: Bearer abcdefghijklmnop123456")
        assert not contains_likely_secret("a perfectly normal sentence")

    def test_short_values_not_registered(self):
        register_secrets(["ab"])
        assert redact("ab is fine") == "ab is fine"


class TestLoggingFilter:
    def test_filter_redacts_message(self):
        record = logging.LogRecord(
            "test",
            logging.INFO,
            __file__,
            1,
            "failed with api_key=verysecret123456",
            (),
            None,
        )
        RedactionFilter().filter(record)
        assert "verysecret123456" not in record.getMessage()
        assert REDACTED in record.getMessage()

    def test_safe_error_message_redacts_and_truncates(self):
        exc = RuntimeError("boom password=topsecret99 " + "x" * 500)
        msg = safe_error_message(exc)
        assert "topsecret99" not in msg
        assert len(msg) <= 300
