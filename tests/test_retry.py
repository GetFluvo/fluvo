"""Tests for the retry module."""

from unittest.mock import MagicMock

from fluvo.lib import retry


class TestErrorCategorization:
    """Tests for error categorization functions."""

    def test_categorize_transient_timeout(self) -> None:
        """Test that timeout errors are categorized as transient."""
        category, pattern = retry.categorize_error("Connection timed out")
        assert category == retry.ErrorCategory.TRANSIENT
        assert pattern == "timed out"

    def test_categorize_transient_502(self) -> None:
        """A 502 is transient, by its text or a bare, digit-bounded status code."""
        category, pattern = retry.categorize_error("502 Bad Gateway")
        assert category == retry.ErrorCategory.TRANSIENT
        assert pattern == "bad gateway"
        # A bare code with no text still matches, on a digit boundary.
        category, pattern = retry.categorize_error("HTTP error 503")
        assert category == retry.ErrorCategory.TRANSIENT
        assert pattern == "503"

    def test_a_status_code_inside_a_number_is_not_a_gateway_error(self) -> None:
        """A 503 inside an id or amount must not read as a transient overload."""
        category, pattern = retry.categorize_error(
            "Invalid value for account 150300 on journal"
        )
        assert category == retry.ErrorCategory.PERMANENT
        assert pattern == "invalid value"

    def test_categorize_transient_deadlock(self) -> None:
        """Test that deadlock errors are categorized as transient."""
        category, pattern = retry.categorize_error(
            "could not serialize access due to concurrent update"
        )
        assert category == retry.ErrorCategory.TRANSIENT
        assert pattern == "could not serialize access"

    def test_categorize_transient_connection_pool(self) -> None:
        """Test that connection pool errors are categorized as transient."""
        category, pattern = retry.categorize_error("Connection pool is full")
        assert category == retry.ErrorCategory.TRANSIENT
        assert pattern == "connection pool"

    def test_categorize_transient_json_decode_error(self) -> None:
        """Test that JSONDecodeError (empty response) is categorized as transient."""
        # This error occurs when server crashes/restarts with single worker
        category, pattern = retry.categorize_error(
            "JSONDecodeError: Expecting value: line 1 column 1 (char 0)"
        )
        assert category == retry.ErrorCategory.TRANSIENT
        assert pattern in ("jsondecode", "json decode", "expecting value")

    def test_categorize_transient_empty_response(self) -> None:
        """Test that empty response errors are categorized as transient."""
        category, pattern = retry.categorize_error("Empty response from server")
        assert category == retry.ErrorCategory.TRANSIENT
        assert pattern == "empty response"

    def test_categorize_transient_connection_reset(self) -> None:
        """Test that connection reset errors are categorized as transient."""
        category, pattern = retry.categorize_error("Connection reset by peer")
        assert category == retry.ErrorCategory.TRANSIENT
        assert pattern == "connection reset"

    def test_categorize_transient_broken_pipe(self) -> None:
        """Test that broken pipe errors are categorized as transient."""
        category, pattern = retry.categorize_error("Broken pipe")
        assert category == retry.ErrorCategory.TRANSIENT
        assert pattern == "broken pipe"

    def test_categorize_transient_registry_reload(self) -> None:
        """Odoo registry-reload mid-request is transient, so it is retried."""
        category, pattern = retry.categorize_error(
            "RuntimeError: dictionary changed size during iteration"
        )
        assert category == retry.ErrorCategory.TRANSIENT
        assert pattern == "dictionary changed size during iteration"

    def test_categorize_transient_500_error(self) -> None:
        """Test that 500 internal server errors are categorized as transient."""
        category, pattern = retry.categorize_error("500 Internal Server Error")
        assert category == retry.ErrorCategory.TRANSIENT
        assert pattern in ("500", "internal server error")

    def test_permanent_error_with_incidental_500_not_transient(self) -> None:
        """A permanent error whose text merely contains '500' isn't transient (#11)."""
        category, pattern = retry.categorize_error("Invalid value 500 for field 'x'")
        assert category == retry.ErrorCategory.PERMANENT
        assert pattern == "invalid value"

    def test_permanent_error_with_incidental_memory_not_transient(self) -> None:
        """A 'memory'-substring field name no longer forces a transient retry (#11)."""
        category, _ = retry.categorize_error("unknown field memory_size in model")
        assert category == retry.ErrorCategory.PERMANENT

    def test_categorize_permanent_unique_constraint(self) -> None:
        """Test that unique constraint errors are categorized as permanent."""
        category, pattern = retry.categorize_error(
            "duplicate key value violates unique constraint"
        )
        assert category == retry.ErrorCategory.PERMANENT
        assert pattern in ("unique constraint", "duplicate key", "violates unique")

    def test_categorize_permanent_access_denied(self) -> None:
        """Test that access denied errors are categorized as permanent."""
        category, pattern = retry.categorize_error("Access denied for operation")
        assert category == retry.ErrorCategory.PERMANENT
        assert pattern == "access denied"

    def test_categorize_permanent_field_not_exist(self) -> None:
        """Test that field not exist errors are categorized as permanent."""
        category, pattern = retry.categorize_error(
            "Unknown field 'foo' on model 'res.partner'"
        )
        assert category == retry.ErrorCategory.PERMANENT
        assert pattern == "unknown field"

    def test_categorize_recoverable_missing_reference(self) -> None:
        """Test that missing reference errors are categorized as recoverable."""
        category, pattern = retry.categorize_error(
            "No matching record found for external id 'base.partner_123'"
        )
        assert category == retry.ErrorCategory.RECOVERABLE
        # Pattern matching is order-dependent
        assert pattern in ("no matching record found", "external id")

    def test_categorize_recoverable_company(self) -> None:
        """Test that company errors are categorized as recoverable."""
        category, pattern = retry.categorize_error(
            "Access to unauthorized company records"
        )
        assert category == retry.ErrorCategory.RECOVERABLE
        assert pattern == "company"

    def test_categorize_unknown_is_permanent(self) -> None:
        """Test that unknown errors default to permanent."""
        category, pattern = retry.categorize_error("Some weird error happened")
        assert category == retry.ErrorCategory.PERMANENT
        assert pattern == "unknown"


class TestBackoffDelay:
    """Tests for backoff delay calculation."""

    def test_exponential_backoff_increases(self) -> None:
        """Test that delay increases exponentially with attempts."""
        config = retry.RetryConfig(base_delay=1.0, exponential_base=2.0, jitter=False)

        delay1 = retry.calculate_backoff_delay(1, config)
        delay2 = retry.calculate_backoff_delay(2, config)
        delay3 = retry.calculate_backoff_delay(3, config)

        assert delay1 == 1.0
        assert delay2 == 2.0
        assert delay3 == 4.0

    def test_max_delay_caps_backoff(self) -> None:
        """Test that delay is capped at max_delay."""
        config = retry.RetryConfig(
            base_delay=1.0, exponential_base=2.0, max_delay=5.0, jitter=False
        )

        delay = retry.calculate_backoff_delay(10, config)
        assert delay == 5.0

    def test_jitter_adds_variation(self) -> None:
        """Test that jitter adds variation to delay."""
        config = retry.RetryConfig(base_delay=1.0, jitter=True)

        delays = [retry.calculate_backoff_delay(1, config) for _ in range(10)]

        # With jitter, not all delays should be exactly the same
        assert len(set(delays)) > 1


class TestRetryWithBackoff:
    """Tests for retry_with_backoff function."""

    def test_succeeds_first_try(self) -> None:
        """Test that successful first attempt returns immediately."""
        func = MagicMock(return_value="success")

        result, error = retry.retry_with_backoff(func)

        assert result == "success"
        assert error is None
        func.assert_called_once()

    def test_succeeds_after_transient_error(self) -> None:
        """Test retry succeeds after transient error."""
        call_count = 0

        def flaky_func() -> str:
            nonlocal call_count
            call_count += 1
            if call_count < 2:
                raise Exception("Connection timed out")
            return "success"

        config = retry.RetryConfig(max_retries=3, base_delay=0.01)
        result, error = retry.retry_with_backoff(flaky_func, config)

        assert result == "success"
        assert error is None
        assert call_count == 2

    def test_fails_on_permanent_error(self) -> None:
        """Test that permanent errors don't retry."""
        func = MagicMock(side_effect=Exception("Duplicate key violates unique"))

        config = retry.RetryConfig(max_retries=3, base_delay=0.01)
        result, error = retry.retry_with_backoff(func, config)

        assert result is None
        assert error is not None and "Duplicate key" in error
        func.assert_called_once()  # Only one attempt

    def test_max_retries_exceeded(self) -> None:
        """Test that retries stop after max_retries."""
        call_count = 0

        def always_fails() -> None:
            nonlocal call_count
            call_count += 1
            raise Exception("Connection timed out")

        config = retry.RetryConfig(max_retries=3, base_delay=0.01)
        result, error = retry.retry_with_backoff(always_fails, config)

        assert result is None
        assert error is not None
        assert call_count == 4  # Initial + 3 retries

    def test_stats_are_updated(self) -> None:
        """Test that retry stats are updated correctly."""
        call_count = 0

        def flaky_func() -> str:
            nonlocal call_count
            call_count += 1
            if call_count < 2:
                raise Exception("502 Bad Gateway")
            return "success"

        config = retry.RetryConfig(max_retries=3, base_delay=0.01)
        stats = retry.RetryStats()

        result, _error = retry.retry_with_backoff(flaky_func, config, stats)

        assert result == "success"
        assert stats.total_attempts == 2
        assert stats.successful_retries == 1
        assert stats.transient_errors == 1

    def test_on_retry_callback(self) -> None:
        """Test that on_retry callback is called."""
        call_count = 0

        def flaky_func() -> str:
            nonlocal call_count
            call_count += 1
            if call_count < 2:
                raise Exception("Connection timed out")
            return "success"

        callback = MagicMock()
        config = retry.RetryConfig(max_retries=3, base_delay=0.01)

        retry.retry_with_backoff(flaky_func, config, on_retry=callback)

        callback.assert_called_once()
        assert callback.call_args[0][0] == 1  # attempt number


class TestHelperFunctions:
    """Tests for helper functions."""

    def test_should_retry_transient(self) -> None:
        """Test should_retry_error for transient errors."""
        assert retry.should_retry_error("Connection timed out") is True
        assert retry.should_retry_error("502 Bad Gateway") is True

    def test_should_not_retry_permanent(self) -> None:
        """Test should_retry_error for permanent errors."""
        assert retry.should_retry_error("Duplicate key") is False
        assert retry.should_retry_error("Access denied") is False

    def test_is_recoverable(self) -> None:
        """Test is_recoverable_error function."""
        assert retry.is_recoverable_error("No matching record found") is True
        assert retry.is_recoverable_error("Company mismatch") is True
        assert retry.is_recoverable_error("Timeout") is False

    def test_get_retry_recommendation_transient(self) -> None:
        """Test recommendation for transient errors."""
        rec = retry.get_retry_recommendation("Connection timed out")

        assert rec["category"] == "transient"
        assert rec["should_retry"] is True
        assert rec["action"] == "retry"

    def test_get_retry_recommendation_permanent(self) -> None:
        """Test recommendation for permanent errors."""
        rec = retry.get_retry_recommendation("Duplicate key violation")

        assert rec["category"] == "permanent"
        assert rec["should_retry"] is False
        assert rec["action"] == "fail"

    def test_get_retry_recommendation_recoverable_company(self) -> None:
        """Test recommendation for company errors."""
        rec = retry.get_retry_recommendation("Access to unauthorized company")

        assert rec["category"] == "recoverable"
        assert rec["action"] == "adjust_context"
        assert "--all-companies" in rec["message"]

    def test_get_retry_recommendation_recoverable_reference(self) -> None:
        """Test recommendation for reference errors."""
        rec = retry.get_retry_recommendation("Reference not found in res.partner")

        assert rec["category"] == "recoverable"
        assert rec["action"] == "skip_or_create"

    def test_get_retry_recommendation_recoverable_investigate(self) -> None:
        """Test recommendation for other recoverable errors (covers lines 349-350)."""
        # Use a recoverable pattern that is NOT company, reference, or not_found related
        # "xmlid" is a recoverable pattern without company/reference/not_found
        rec = retry.get_retry_recommendation("Invalid xmlid format detected")

        assert rec["category"] == "recoverable"
        assert rec["action"] == "investigate"
        assert "Recoverable error" in rec["message"]


class TestRetryStats:
    """Tests for RetryStats dataclass."""

    def test_record_error_transient(self) -> None:
        """Test recording transient errors."""
        stats = retry.RetryStats()
        stats.record_error(retry.ErrorCategory.TRANSIENT, "timeout")

        assert stats.transient_errors == 1
        assert stats.error_counts["timeout"] == 1

    def test_record_error_permanent(self) -> None:
        """Test recording permanent errors."""
        stats = retry.RetryStats()
        stats.record_error(retry.ErrorCategory.PERMANENT, "unique constraint")

        assert stats.permanent_errors == 1
        assert stats.error_counts["unique constraint"] == 1

    def test_record_multiple_errors(self) -> None:
        """Test recording multiple errors."""
        stats = retry.RetryStats()
        stats.record_error(retry.ErrorCategory.TRANSIENT, "timeout")
        stats.record_error(retry.ErrorCategory.TRANSIENT, "timeout")
        stats.record_error(retry.ErrorCategory.PERMANENT, "constraint")

        assert stats.transient_errors == 2
        assert stats.permanent_errors == 1
        assert stats.error_counts["timeout"] == 2
        assert stats.error_counts["constraint"] == 1

    def test_record_error_recoverable(self) -> None:
        """Test recording recoverable errors (covers lines 59-60)."""
        stats = retry.RetryStats()
        stats.record_error(retry.ErrorCategory.RECOVERABLE, "external id")

        assert stats.recoverable_errors == 1
        assert stats.error_counts["external id"] == 1


class TestPayloadTooLarge:
    """Tests for is_payload_too_large (HTTP 413 detection)."""

    def test_pooled_jsonrpc_413_message(self) -> None:
        """The pooled json-rpc transport's 413 message is recognized."""
        assert retry.is_payload_too_large(
            "HTTP 413 Request Entity Too Large from Odoo endpoint: <html>...</html>"
        )

    def test_json2_unexpected_status_413(self) -> None:
        """Odoolib json2's 'Unexpected status code 413: ...' is recognized."""
        assert retry.is_payload_too_large(
            "Unexpected status code 413: <html><body>413 Request Entity Too Large"
        )

    def test_proxy_content_too_large_phrase(self) -> None:
        """The RFC 9110 'Content Too Large' phrasing is recognized."""
        assert retry.is_payload_too_large("413 Content Too Large")

    def test_payload_too_large_phrase(self) -> None:
        """A bare 'Payload Too Large' phrase is recognized."""
        assert retry.is_payload_too_large("Payload Too Large")

    def test_incidental_413_in_value_is_not_matched(self) -> None:
        """A bare '413' inside an unrelated value must NOT be treated as 413.

        Guards the same false-positive class the TRANSIENT patterns warn about.
        """
        assert not retry.is_payload_too_large("Invalid value 413 for field 'amount'")

    def test_unrelated_error_is_not_matched(self) -> None:
        """An ordinary error is not mistaken for a payload-size failure."""
        assert not retry.is_payload_too_large("Connection timed out")
