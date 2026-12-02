import base64
import os
from datetime import UTC, datetime

import httpx
from cryptography.fernet import Fernet
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from side_project_v1.app.db.models import Enquiry, GmailConnection
from side_project_v1.app.services.enquiry_service import save_enquiry
from side_project_v1.app.services.room_booking_agent import (
    RoomBooking,
    extract_room_bookings,
)


def get_gmail_access_token(
    session: Session,
    hotel_id: int,
) -> str:

    # 1. Find the hotel's Gmail connection
    connection = session.scalar(
        select(GmailConnection).where(GmailConnection.hotel_id == hotel_id)
    )

    if connection is None:
        raise ValueError("Hotel has no Gmail connection")

    # 2. Decrypt the saved refresh token
    key = os.environ["GMAIL_TOKEN_ENCRYPTION_KEY"]
    fernet = Fernet(key.encode())

    refresh_token = fernet.decrypt(connection.encrypted_refresh_token.encode()).decode()

    # 3. Request a new access token from Google
    token_data = {
        "client_id": os.environ["GOOGLE_CLIENT_ID"],
        "client_secret": os.environ["GOOGLE_CLIENT_SECRET"],
        "refresh_token": refresh_token,
        "grant_type": "refresh_token",
    }

    with httpx.Client(timeout=10.0) as client:
        response = client.post(
            "https://oauth2.googleapis.com/token",
            data=token_data,
        )
        response.raise_for_status()

    # 4. Return the new access token
    access_token = response.json().get("access_token")

    if not access_token:
        raise RuntimeError("Google did not return an access token")

    return access_token


def fetch_gmail_messages(
    session: Session,
    hotel_id: int,
) -> list[dict]:

    # 1. Get a valid Gmail access token
    access_token = get_gmail_access_token(session, hotel_id)

    # 2. Prepare authorization
    headers = {"Authorization": f"Bearer {access_token}"}

    # 3. Request the latest 10 inbox messages
    with httpx.Client(timeout=10.0) as client:
        response = client.get(
            "https://gmail.googleapis.com/gmail/v1/users/me/messages",
            headers=headers,
            params={
                "maxResults": 10,
                "q": "in:inbox",
            },
        )

        response.raise_for_status()

    # 4. Extract message IDs
    data = response.json()

    return data.get("messages", [])


def extract_email_text(part: dict) -> str | None:
    if part.get("mimeType") == "text/plain":
        data = part.get("body", {}).get("data")

        if data:
            decoded = base64.urlsafe_b64decode(data)
            return decoded.decode("utf-8", errors="replace")

    for child in part.get("parts", []):
        text = extract_email_text(child)
        if text:
            return text

    return None


def get_gmail_message(
    session: Session,
    hotel_id: int,
    message_id: str,
) -> str:
    # 1. Get Gmail access token
    access_token = get_gmail_access_token(session, hotel_id)

    # 2. Retrieve the email from Google
    with httpx.Client(timeout=10.0) as client:
        response = client.get(
            f"https://gmail.googleapis.com/gmail/v1/users/me/messages/{message_id}",
            headers={"Authorization": f"Bearer {access_token}"},
            params={"format": "full"},
        )

        response.raise_for_status()

    # 3. Extract email content
    message = response.json()
    email_text = extract_email_text(message["payload"])

    if not email_text:
        raise ValueError("Email has no readable plain-text body")

    # Extract the email subject
    headers = message["payload"].get("headers", [])

    subject = next(
        (header["value"] for header in headers if header["name"].lower() == "subject"),
        "(No subject)",
    )

    # Convert Gmail's timestamp to a Python date
    timestamp = int(message["internalDate"]) / 1000

    email_date = datetime.fromtimestamp(timestamp, UTC).date()

    return {
        "id": message["id"],
        "subject": subject,
        "email": email_text,
        "email_date": email_date,
    }


def extract_gmail_reservation(
    session: Session,
    hotel_id: int,
    message_id: str,
) -> RoomBooking:

    # 1. Retrieve the email from Gmail
    email = get_gmail_message(
        session=session,
        hotel_id=hotel_id,
        message_id=message_id,
    )

    # 2. Pass the email to our AI agent
    booking = extract_room_bookings(
        email=email["email"],
        email_date=email["email_date"],
        subject=email["subject"],
    )

    # 3. Return extracted reservation details
    return booking


def process_gmail_enquiry(
    session: Session,
    hotel_id: int,
    message_id: str,
) -> dict:

    # 1. Check whether this Gmail message already exists
    existing = session.scalar(
        select(Enquiry).where(
            Enquiry.hotel_id == hotel_id,
            Enquiry.gmail_message_id == message_id,
        )
    )

    if existing is not None:
        return {
            "status": "skipped",
            "enquiry_id": existing.id,
        }

    # 2. Retrieve the Gmail message
    email = get_gmail_message(
        session=session,
        hotel_id=hotel_id,
        message_id=message_id,
    )

    # 3. Extract reservation details using AI
    booking = extract_room_bookings(
        email=email["email"],
        email_date=email["email_date"],
        subject=email["subject"],
    )

    # 4. Save the enquiry in PostgreSQL
    try:
        enquiry = save_enquiry(
            session,
            hotel_id,
            email["email"],
            email["email_date"],
            booking,
            gmail_message_id=message_id,
        )

    except IntegrityError:
        session.rollback()

        # Another worker may have saved this message first
        existing = session.scalar(
            select(Enquiry).where(
                Enquiry.hotel_id == hotel_id,
                Enquiry.gmail_message_id == message_id,
            )
        )

        if existing is None:
            raise

        return {
            "status": "skipped",
            "enquiry_id": existing.id,
        }

    return {
        "status": "created",
        "enquiry_id": enquiry.id,
    }


def process_gmail_inbox(
    session: Session,
    hotel_id: int,
    max_messages: int = 1,
) -> list[dict]:

    # 1. Fetch Gmail message IDs
    messages = fetch_gmail_messages(session, hotel_id)

    results = []

    # 2. Process messages one by one
    for message in messages[:max_messages]:
        result = process_gmail_enquiry(
            session=session,
            hotel_id=hotel_id,
            message_id=message["id"],
        )

        results.append(result)

    # 3. Return processing results
    return results
