from datetime import UTC, datetime


def utcnow() -> datetime:
    return datetime.now(UTC)


def parse_date(value: str) -> datetime:
    date = datetime.fromisoformat(value)
    # Historical SQLite timestamps had no timezone; migration interprets them as UTC.
    return date.replace(tzinfo=UTC) if date.tzinfo is None else date.astimezone(UTC)
