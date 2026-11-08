"""minepick web UI — FastAPI backend wrapping the minepick CLI."""

import os
import sys
from pathlib import Path

from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles

REPO_DIR = Path(__file__).resolve().parent.parent
MINEPICK_CLI = Path(os.environ.get("MINEPICK_CLI", REPO_DIR / "minepick.py"))
STATIC_DIR = Path(__file__).resolve().parent / "static"

app = FastAPI(title="minepick web")


@app.get("/api/health")
def health():
    return {
        "ok": bool(MINEPICK_CLI.is_file()),
        "minepick": str(MINEPICK_CLI),
        "python": sys.version,
    }


# Keep the root mount last so API routes take precedence.
app.mount("/", StaticFiles(directory=str(STATIC_DIR), html=True), name="static")
