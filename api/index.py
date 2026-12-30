"""Vercel Python entrypoint for the Scoreproof ASGI application."""

from scoreproof.hosted import create_app

app = create_app()
