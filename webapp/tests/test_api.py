import os
import sys
from pathlib import Path

WEBAPP_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(WEBAPP_DIR))
os.environ.setdefault("MINEPICK_CLI", str(WEBAPP_DIR.parent / "minepick.py"))

from fastapi.testclient import TestClient
from server import app

client = TestClient(app)


def test_health_ok():
    response = client.get("/api/health")
    assert response.status_code == 200
    body = response.json()
    assert body["ok"] is True
    assert body["minepick"].endswith("minepick.py")
