"""Entry point for Vercel and for `uvicorn app:app`. The app is built on the first request."""

from support_bot.vercel import app

__all__ = ["app"]
