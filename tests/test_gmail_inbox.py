from unittest.mock import MagicMock

from side_project_v1.app.services import gmail_service


def test_inbox_continues_after_failure(monkeypatch):
    session = MagicMock()

    # Simulate database query results
    saved = MagicMock()
    saved.all.return_value = ["already_saved"]

    processed = MagicMock()
    processed.all.return_value = []

    session.scalars.side_effect = [saved, processed]

    # Simulate Gmail returning four messages
    monkeypatch.setattr(
        gmail_service,
        "fetch_gmail_message_ids",
        lambda session, hotel_id: [
            {"id": "already_saved"},
            {"id": "email_1"},
            {"id": "email_2"},
            {"id": "email_3"},
        ],
    )

    def fake_process(session, hotel_id, message_id):
        if message_id == "email_2":
            raise ValueError("Email could not be processed")

        return {
            "status": "created",
            "message_id": message_id,
        }

    monkeypatch.setattr(
        gmail_service,
        "process_gmail_enquiry",
        fake_process,
    )

    results = gmail_service.process_gmail_inbox(
        session=session,
        hotel_id=1,
        max_messages=10,
    )

    assert len(results) == 3
    assert [r["status"] for r in results] == [
        "created",
        "failed",
        "created",
    ]

    session.rollback.assert_called_once()
