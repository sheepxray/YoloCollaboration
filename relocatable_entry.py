# -*- coding: utf-8 -*-
"""Stand-alone entry for the copied Flask application. Uses its own data and session key."""
from pathlib import Path
from app import create_app

HERE = Path(__file__).resolve().parent
import os

app = create_app(data_dir=os.environ.get('YOLO_MIGRATION_DATA_DIR') or HERE / 'data')
# Some short maintenance routes may be GETs; this cookie-only app enforces CSRF on writes.
# SameSite=Lax limits cookie use; only accept a same-origin browser Origin for state changes.
@app.before_request
def guard_browser_origin():
    from flask import request, abort
    origin=request.headers.get('Origin')
    if request.method in ('POST','PUT','PATCH','DELETE') and origin is not None:
        from urllib.parse import urlsplit
        if urlsplit(origin).netloc.lower() != request.host.lower() or urlsplit(origin).scheme not in ('http','https'):
            abort(403)
