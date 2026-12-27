import os
import tempfile

import fakeredis
import pytest
from fastapi.testclient import TestClient

# Ensure test defaults BEFORE importing app
os.environ.setdefault("ENVIRONMENT", "test")
os.environ.setdefault("JWT_SECRET", "test-jwt-secret-tomato-live-at-least-32-bytes-long")
os.environ.setdefault("WEBHOOK_SECRET", "whsec_aiopen_r2_test")
os.environ.setdefault("EVAL_ENABLED", "true")
os.environ.setdefault("RATE_LIMIT_ENABLED", "false")

from app.core.config import get_settings
from app.core.database import Base, configure_database, get_engine, get_session_factory
from app.core.redis_client import redis_manager
import app.models  # noqa: F401
from app.main import app


@pytest.fixture()
def test_env(tmp_path):
    """Provide an isolated SQLite file DB (supports multi-thread concurrency tests) and FakeRedis."""
    db_path = tmp_path / "test_tomato.db"
    db_url = f"sqlite:///{db_path.as_posix()}"

    get_settings.cache_clear()
    os.environ["DATABASE_URL"] = db_url
    os.environ["EVAL_ENABLED"] = "true"
    os.environ["WEBHOOK_SECRET"] = "whsec_aiopen_r2_test"
    os.environ["RATE_LIMIT_ENABLED"] = "false"

    engine = configure_database(db_url)
    Base.metadata.create_all(bind=engine)

    fake_r = fakeredis.FakeRedis(decode_responses=True)
    redis_manager.set_client(fake_r)

    with TestClient(app) as client:
        yield {
            "client": client,
            "db_url": db_url,
            "redis": fake_r,
            "session_factory": get_session_factory(),
        }

    redis_manager.set_client(None)
    engine.dispose()
    get_settings.cache_clear()


@pytest.fixture()
def client(test_env):
    return test_env["client"]


@pytest.fixture()
def session_factory(test_env):
    return test_env["session_factory"]
