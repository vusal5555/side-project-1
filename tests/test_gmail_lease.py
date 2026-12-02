import os
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, delete, select
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session

from side_project_v1.app.db.models import (
    GmailProcessedMessage,
    Hotel,
)
from side_project_v1.app.services import gmail_service


def test_expired_lease_can_be_reclaimed(monkeypatch):
    url = os.environ["TEST_DATABASE_URL"]

    assert make_url(url).database == "hotel_inquiry_test"

    engine = create_engine(url)
    message_id = f"lease_test_{uuid4().hex}"
    hotel_id = None

    try:
        # 1. Create a temporary hotel and expired message
        with Session(engine) as session:
            hotel = Hotel(
                name="Lease Test Hotel",
                clerk_organization_id=f"org_test_{uuid4().hex}",
            )

            session.add(hotel)
            session.flush()

            hotel_id = hotel.id

            message = GmailProcessedMessage(
                hotel_id=hotel_id,
                gmail_message_id=message_id,
                status="processing",
                attempt_count=1,
                lease_expires_at=(datetime.now(UTC) - timedelta(minutes=1)),
            )

            session.add(message)
            session.commit()

        # 2. Simulate Gmail failing after lease recovery
        def fake_get_gmail_message(session, hotel_id, message_id):
            raise RuntimeError("Simulated Gmail failure")

        monkeypatch.setattr(
            gmail_service,
            "get_gmail_message",
            fake_get_gmail_message,
        )

        # 3. Attempt to reclaim the expired message
        with (
            Session(engine) as session,
            pytest.raises(
                RuntimeError,
                match="Simulated Gmail failure",
            ),
        ):
            gmail_service.process_gmail_enquiry(
                session=session,
                hotel_id=hotel_id,
                message_id=message_id,
            )

        # 4. Verify the message was reclaimed
        with Session(engine) as session:
            record = session.scalar(
                select(GmailProcessedMessage).where(
                    GmailProcessedMessage.hotel_id == hotel_id,
                    GmailProcessedMessage.gmail_message_id == message_id,
                )
            )

            assert record is not None
            assert record.attempt_count == 2
            assert record.status == "failed"
            assert record.next_retry_at is not None
            assert record.lease_expires_at is None

    finally:
        # 5. Remove test records
        if hotel_id is not None:
            with Session(engine) as session:
                session.execute(
                    delete(GmailProcessedMessage).where(
                        GmailProcessedMessage.hotel_id == hotel_id,
                        GmailProcessedMessage.gmail_message_id == message_id,
                    )
                )

                session.execute(delete(Hotel).where(Hotel.id == hotel_id))

                session.commit()

        engine.dispose()
