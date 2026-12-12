"""Время без datetime.utcnow() (deprecated с Python 3.12)."""
import datetime


def utcnow() -> datetime.datetime:
    """Текущее UTC-время как naive datetime (формат хранимых в БД значений не меняется)."""
    return datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None)
