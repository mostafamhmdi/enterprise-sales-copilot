import pytest

from app.db.session import close_pool


@pytest.fixture(scope="session", autouse=True)
def cleanup_db_pool():
    yield
    close_pool()