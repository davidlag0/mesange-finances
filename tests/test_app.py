from pathlib import Path

from fastapi.testclient import TestClient
from pytest import MonkeyPatch

from app.main import app


def test_healthz() -> None:
    client = TestClient(app)
    resp = client.get("/healthz")
    assert resp.status_code == 200
    assert resp.json() == {"status": "ok"}


def test_admin_forbidden_for_standard_user(
    monkeypatch: MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("AUTH_MODE", "dev")
    monkeypatch.setenv("DEV_USER_GROUPS", "mesange-users")
    monkeypatch.setattr("app.main.DATA_DIR", tmp_path)
    monkeypatch.setattr("app.main.APP_DB", tmp_path / "app.db")
    monkeypatch.setattr("app.main.RECORDS_PARQUET", tmp_path / "records.parquet")

    client = TestClient(app)
    assert client.get("/").status_code == 200
    assert client.get("/admin").status_code == 403


def test_profile_language_switch(monkeypatch: MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("AUTH_MODE", "dev")
    monkeypatch.setenv("DEV_USER_GROUPS", "mesange-admins")
    monkeypatch.setattr("app.main.DATA_DIR", tmp_path)
    monkeypatch.setattr("app.main.APP_DB", tmp_path / "app.db")
    monkeypatch.setattr("app.main.RECORDS_PARQUET", tmp_path / "records.parquet")

    client = TestClient(app)
    resp = client.post("/profile/preferences", data={"locale_pref": "fr_CA"})
    assert resp.status_code == 200
    assert "Grand livre" in resp.text
