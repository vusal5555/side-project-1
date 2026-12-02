# Use the same engine import as your working test script
from sqlalchemy import select
from sqlalchemy.orm import Session

from side_project_v1.app.db.models import GmailConnection
from side_project_v1.app.db.session import engine
from side_project_v1.app.services.gmail_service import process_gmail_inbox


def run_gmail_worker():
    # Find all hotels with connected Gmail accounts
    with Session(engine) as session:
        hotel_ids = session.scalars(select(GmailConnection.hotel_id).distinct()).all()

    # Process each hotel's inbox
    for hotel_id in hotel_ids:
        with Session(engine) as session:
            try:
                results = process_gmail_inbox(
                    session=session,
                    hotel_id=hotel_id,
                    max_messages=10,
                )

                print(f"Hotel {hotel_id}: {results}")

            except Exception as exc:
                session.rollback()
                print(f"Hotel {hotel_id} failed: {exc}")


if __name__ == "__main__":
    run_gmail_worker()
