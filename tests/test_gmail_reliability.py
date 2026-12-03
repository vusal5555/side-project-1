from unittest.mock import MagicMock

import pytest

from side_project_v1.app.services import gmail_service


def test_failed_gmail_message_is_marked_failed(monkeypatch):
    session = MagicMock()

    # First lookup: no existing enquiry
    # Second lookup: processing claim succeeds (attempt 1)
    # Third lookup: no enquiry saved after failure
    session.scalar.side_effect = [
        None,  # Existing enquiry
        1,  # Processing attempt
        1,  # Gmail connection ID
        None,  # Existing enquiry after failure
    ]

    # Simulate a Gmail API failure
    def fake_get_gmail_message(session, hotel_id, message_id):
        raise RuntimeError("Simulated Gmail failure")

    monkeypatch.setattr(
        gmail_service,
        "get_gmail_message",
        fake_get_gmail_message,
    )

    # Processing should raise the original error
    with pytest.raises(RuntimeError, match="Simulated Gmail failure"):
        gmail_service.process_gmail_enquiry(
            session=session,
            hotel_id=1,
            message_id="test_failure_123",
        )

    # The failed operation must be rolled back
    session.rollback.assert_called_once()

    # Find the final SQL UPDATE
    updates = [
        call.args[0]
        for call in session.execute.call_args_list
        if getattr(call.args[0], "__visit_name__", None) == "update"
    ]

    assert updates

    # Check the values used to record the failure
    values = updates[-1].compile().params

    assert values["status"] == "failed"
    assert values["next_retry_at"] is not None
    assert values["lease_expires_at"] is None

    print("Failure handling test passed!")


from datetime import UTC, datetime


@pytest.mark.parametrize(
    "attempt, expected_delay",
    [
        (1, 60),
        (2, 300),
        (3, 900),
        (4, None),
    ],
)
def test_gmail_retry_schedule(
    monkeypatch,
    attempt,
    expected_delay,
):
    session = MagicMock()

    # No existing enquiry, claim succeeds,
    # no enquiry created after failure.
    session.scalar.side_effect = [
        None,  # No existing enquiry
        attempt,  # Successfully claimed processing attempt
        1,  # Gmail connection ID (new query)
        None,  # No enquiry saved by another worker
    ]

    def fake_get_gmail_message(session, hotel_id, message_id):
        raise RuntimeError("Simulated Gmail failure")

    monkeypatch.setattr(
        gmail_service,
        "get_gmail_message",
        fake_get_gmail_message,
    )

    before = datetime.now(UTC)

    with pytest.raises(RuntimeError):
        gmail_service.process_gmail_enquiry(
            session=session,
            hotel_id=1,
            message_id="retry_test_123",
        )

    after = datetime.now(UTC)

    # Inspect the final failure-status update.
    statement = session.execute.call_args_list[-1].args[0]
    values = statement.compile().params

    assert values["status"] == "failed"
    assert values["lease_expires_at"] is None

    next_retry = values["next_retry_at"]

    if expected_delay is None:
        assert next_retry is None
    else:
        assert next_retry is not None

        actual_delay = (next_retry - before).total_seconds()
        max_delay = (next_retry - after).total_seconds()

        assert actual_delay >= expected_delay
        assert max_delay <= expected_delay

    session.rollback.assert_called_once()
