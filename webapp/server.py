"""minepick web UI — FastAPI backend wrapping the minepick CLI."""

import os
import sys
from pathlib import Path

from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles

REPO_DIR = Path(__file__).resolve().parent.parent
STATIC_DIR = Path(__file__).resolve().parent / "static"

app = FastAPI(title="minepick web")


@app.get("/api/health")
def health() -> dict[str, bool | str]:
    """Report CLI file availability and the running Python version."""
    minepick_cli = Path(os.environ.get("MINEPICK_CLI", REPO_DIR / "minepick.py"))
    return {
        "ok": bool(minepick_cli.is_file()),
        "minepick": str(minepick_cli),
        "python": sys.version.split()[0],
    }


# Keep the root mount last so API routes take precedence.
app.mount("/", StaticFiles(directory=str(STATIC_DIR), html=True), name="static")
