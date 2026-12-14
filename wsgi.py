"""WSGI entry point for VybeFlow application.

This uses the main create_app() factory in app.py so that
the same configuration and blueprints are loaded for both
development and production.
"""
# Load .env before importing app so all env vars are available at module level
import os as _os
from pathlib import Path as _Path

_dotenv_path = _Path(__file__).parent / ".env"
if _dotenv_path.exists():
    try:
        from dotenv import load_dotenv as _load_dotenv
        _load_dotenv(dotenv_path=str(_dotenv_path), override=True)
    except ImportError:
        pass  # dotenv not installed; rely on system environment

from app import create_app

app, socketio = create_app()

if __name__ == "__main__":
    # Run with SocketIO so realtime features keep working.
    # Bind to localhost only for direct invocation; in production use gunicorn.
    socketio.run(app, host="127.0.0.1", port=5000, debug=False)  # noqa: S104
