#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Run the collaboration site on a local HTTP port with Waitress."""
from __future__ import annotations

import os
from pathlib import Path

from app import create_app


BASE_DIR = Path(__file__).resolve().parent
app = create_app(data_dir=os.environ.get("YOLO_DATA_DIR", str(BASE_DIR / "data")))


def main() -> None:
    from waitress import serve

    host = os.environ.get("YOLO_HOST", "127.0.0.1")
    port = int(os.environ.get("YOLO_PORT", "7871"))
    threads = int(os.environ.get("YOLO_THREADS", "4"))
    print(f"YOLO Collaboration: http://{host}:{port}/", flush=True)
    serve(app, host=host, port=port, threads=threads)


if __name__ == "__main__":
    main()
