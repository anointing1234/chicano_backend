"""
Gunicorn settings, loaded automatically when gunicorn starts in this folder (Render and Docker both do).
Command-line flags still win, e.g. `--workers 3`.

Why this exists: photo and document uploads from phones on slow mobile data can take well over
30 seconds (gunicorn's default limit). At 30 s gunicorn killed the request, and the app reported
"Can't reach Chicano Cruise". Threads also stop one slow upload from blocking every other request.
"""
import os

bind = f"0.0.0.0:{os.environ.get('PORT', '8000')}"
workers = int(os.environ.get("WEB_CONCURRENCY", "2"))
worker_class = "gthread"
threads = int(os.environ.get("GUNICORN_THREADS", "4"))
timeout = int(os.environ.get("GUNICORN_TIMEOUT", "180"))
graceful_timeout = 30
keepalive = 5
