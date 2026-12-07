from datetime import UTC, datetime, timedelta

from sqlalchemy import and_, or_, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from side_project_v1.app.db.models import (
    Enquiry,
    GmailConnection,
    GmailProcessedMessage,
)
from side_project_v1.app.services.enquiry_service import save_enquiry
from side_project_v1.app.services.room_booking_agent import extract_room_bookings


def skip_if_enquiry_exists(session: Session, hotel_id: int, message_id: str):
    existing = session.scalar(
        select(Enquiry).where(
            Enquiry.hotel_id == hotel_id, Enquiry.gmail_message_id == message_id
        )
    )

    if existing is None:
        return None

    stmt = (
        insert(GmailProcessedMessage)
        .values(
            hotel_id=hotel_id,
            gmail_message_id=message_id,
            status="processed",
        )
        .on_conflict_do_update(
            constraint="uq_gmail_processed_message",
            set_={
                "status": "processed",
                "next_retry_at": None,
                "lease_expires_at": None,
            },
        )
    )

    session.execute(stmt)
    session.commit()

    return {
        "status": "skipped",
        "enquiry_id": existing.id,
    }


def ensure_tracking_record(session: Session, hotel_id: int, message_id: str):

    stmt = (
        insert(GmailProcessedMessage)
        .values(
            hotel_id=hotel_id,
            gmail_message_id=message_id,
            status="pending",
        )
        .on_conflict_do_nothing(constraint="uq_gmail_processed_message")
    )
    session.execute(stmt)
    session.commit()


def claim_gmail_message(session: Session, hotel_id: int, message_id: str) -> int | None:
    now = datetime.now(UTC)

    claim = (
        update(GmailProcessedMessage)
        .where(
            GmailProcessedMessage.hotel_id == hotel_id,
            GmailProcessedMessage.gmail_message_id == message_id,
            GmailProcessedMessage.attempt_count < 4,
            or_(
                and_(
                    GmailProcessedMessage.status.in_(["pending", "failed"]),
                    or_(
                        GmailProcessedMessage.next_retry_at.is_(None),
                        GmailProcessedMessage.next_retry_at <= now,
                    ),
                ),
                and_(
                    GmailProcessedMessage.status == "processing",
                    GmailProcessedMessage.lease_expires_at <= now,
                ),
            ),
        )
        .values(
            status="processing",
            attempt_count=GmailProcessedMessage.attempt_count + 1,
            next_retry_at=None,
            lease_expires_at=now + timedelta(minutes=10),
        )
        .returning(GmailProcessedMessage.attempt_count)
    )

    attempt = session.scalar(claim)

    session.commit()

    return attempt


def extract_and_save_gmail_enquiry(
    session: Session,
    hotel_id: int,
    message_id: str,
    attempt: int,
    connection_id: int | None,
):

    from side_project_v1.app.services.gmail_service import get_gmail_message

    message = get_gmail_message(session, hotel_id, message_id)

    extracted_enquiry = extract_room_bookings(
        message["email"], message["email_date"], message["subject"]
    )

    current_claim = session.scalar(
        select(GmailProcessedMessage)
        .where(
            GmailProcessedMessage.hotel_id == hotel_id,
            GmailProcessedMessage.gmail_message_id == message_id,
            GmailProcessedMessage.attempt_count == attempt,
            GmailProcessedMessage.status == "processing",
        )
        .with_for_update()
    )

    if current_claim is None:
        session.rollback()
        return {
            "status": "skipped",
            "reason": "Processing lease taken over",
        }

    active_connection = session.scalar(
        select(GmailConnection)
        .where(
            GmailConnection.hotel_id == hotel_id,
            GmailConnection.id == connection_id,
        )
        .with_for_update()
    )

    if active_connection is None:
        session.execute(
            update(GmailProcessedMessage)
            .where(
                GmailProcessedMessage.hotel_id == hotel_id,
                GmailProcessedMessage.gmail_message_id == message_id,
                GmailProcessedMessage.attempt_count == attempt,
                GmailProcessedMessage.status == "processing",
            )
            .values(
                status="ignored",
                next_retry_at=None,
                lease_expires_at=None,
            )
        )

        session.commit()
        return {"status": "skipped", "reason": "Gmail disconnected"}

    new_enquiry = save_enquiry(
        session=session,
        hotel_id=hotel_id,
        email=message["email"],
        email_date=message["email_date"],
        booking=extracted_enquiry,
        gmail_message_id=message_id,
    )

    return {
        "status": "created",
        "enquiry_id": new_enquiry.id,
    }


def handle_gmail_processing_error(
    session: Session, hotel_id: int, message_id: str, attempt: int, exp: Exception
) -> dict | None:
    session.rollback()

    existing = session.scalar(
        select(Enquiry).where(
            Enquiry.hotel_id == hotel_id,
            Enquiry.gmail_message_id == message_id,
        )
    )

    if isinstance(exp, IntegrityError) and existing is not None:
        session.execute(
            update(GmailProcessedMessage)
            .where(
                GmailProcessedMessage.hotel_id == hotel_id,
                GmailProcessedMessage.gmail_message_id == message_id,
            )
            .values(
                status="processed",
                next_retry_at=None,
                lease_expires_at=None,
            )
        )
        session.commit()
        return {"status": "skipped", "enquiry_id": existing.id}

    next_retry = None

    if attempt < 4:
        delay = (60, 300, 900)[attempt - 1]
        next_retry = datetime.now(UTC) + timedelta(seconds=delay)

    session.execute(
        update(GmailProcessedMessage)
        .where(
            GmailProcessedMessage.hotel_id == hotel_id,
            GmailProcessedMessage.gmail_message_id == message_id,
            GmailProcessedMessage.attempt_count == attempt,
            GmailProcessedMessage.status == "processing",
        )
        .values(
            status="failed",
            next_retry_at=next_retry,
            lease_expires_at=None,
        )
    )

    session.commit()
    return None


def mark_gmail_processed(
    session: Session, hotel_id: int, message_id: str, attempt: int
) -> None:
    session.execute(
        update(GmailProcessedMessage)
        .where(
            GmailProcessedMessage.hotel_id == hotel_id,
            GmailProcessedMessage.gmail_message_id == message_id,
            GmailProcessedMessage.attempt_count == attempt,
            GmailProcessedMessage.status == "processing",
        )
        .values(
            status="processed",
            next_retry_at=None,
            lease_expires_at=None,
        )
    )
    session.commit()
