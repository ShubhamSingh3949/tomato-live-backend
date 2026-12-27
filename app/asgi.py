"""ASGI entrypoint convenience module for Vercel Python/FastAPI runtime (primary entrypoint: app/main.py)."""

from app.main import app

__all__ = ["app"]
