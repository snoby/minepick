import sys
from pathlib import Path

from fastapi.testclient import TestClient

WEBAPP_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(WEBAPP_DIR))

from server import app

client = TestClient(app)


def test_health_ok(tmp_path, monkeypatch):
    cli = tmp_path / "minepick.py"
    cli.touch()
    monkeypatch.setenv("MINEPICK_CLI", str(cli))

    response = client.get("/api/health")
    assert response.status_code == 200
    body = response.json()
    assert body["ok"] is True
    assert body["minepick"] == str(cli)
    assert body["python"] == sys.version.split()[0]


def test_health_missing_cli(tmp_path, monkeypatch):
    cli = tmp_path / "nonexistent.py"
    monkeypatch.setenv("MINEPICK_CLI", str(cli))

    response = client.get("/api/health")
    assert response.status_code == 200
    body = response.json()
    assert body["ok"] is False
    assert body["minepick"] == str(cli)


def test_index():
    response = client.get("/")
    assert response.status_code == 200
    assert "minepick" in response.text.lower()
