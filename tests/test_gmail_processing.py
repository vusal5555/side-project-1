# Import your existing SQLAlchemy engine here
from sqlalchemy.orm import Session

from side_project_v1.app.db.session import engine
from side_project_v1.app.services.gmail_service import (
    process_gmail_inbox,
)

with Session(engine) as session:
    print("Starting Gmail processing...")

    results = process_gmail_inbox(
        session=session,
        hotel_id=1,
        max_messages=1,
    )

    print("Results:", results)
