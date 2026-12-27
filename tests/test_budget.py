from datetime import date, timedelta
from pathlib import Path

import duckdb
from fastapi.testclient import TestClient
from pytest import MonkeyPatch

from app.main import app

Row = tuple[
    date, str, str, float, float
]  # day, bank text, custom name, expense, income


def _write(tmp_path: Path, rows: list[Row]) -> None:
    values = ",".join(
        f"({i}::BIGINT, '{d.isoformat()}', {d.year}::BIGINT, {d.month}::BIGINT, 'x', "
        f"'{bank}', '{custom}', {dep}::DOUBLE, {rev}::DOUBLE, {rev - dep}::DOUBLE, "
        f"'{custom}', 'Débit', 'Divers', '', '', 'Chèque')"
        for i, (d, bank, custom, dep, rev) in enumerate(rows)
    )
    with duckdb.connect(":memory:") as con:
        con.sql(f"""
            SELECT * FROM (VALUES {values}) AS t(
                id, date, year, month, description, nom_original, nom_personnalise,
                depense, revenu, amount, magasin, type_paiement, categorie, statut,
                etiquette, compte
            )
            """).write_parquet(str(tmp_path / "records.parquet"))


def test_budget_flow(monkeypatch: MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("AUTH_MODE", "dev")
    monkeypatch.setenv("DEV_USER_GROUPS", "mesange-admins")
    monkeypatch.setattr("app.main.DATA_DIR", tmp_path)
    monkeypatch.setattr("app.main.APP_DB", tmp_path / "app.db")
    monkeypatch.setattr("app.main.RECORDS_PARQUET", tmp_path / "records.parquet")

    today = date.today()
    netflix: list[Row] = [
        (today - timedelta(days=30 * k), "NETFLIX.COM 123", "Netflix", 16.99, 0.0)
        for k in range(8)
    ]
    pay: list[Row] = [
        (today - timedelta(days=14 * k), "EMPLOYER PAY 1", "Paie", 0.0, 1500.0)
        for k in range(8)
    ]
    _write(tmp_path, netflix + pay)

    client = TestClient(app)
    page = client.get("/budget")
    assert page.status_code == 200
    assert "Netflix" in page.text
    assert "Paie" in page.text
    assert "Biweekly" in page.text

    resp = client.post(
        "/budget/decision",
        data={"key": "expense:custom:netflix", "action": "confirm"},
    )
    assert resp.status_code == 200
    resp = client.post(
        "/budget/decision",
        data={"key": "income:custom:paie", "action": "confirm"},
    )
    assert resp.status_code == 200
    assert "Not recurring" not in resp.text  # review queue is empty now
    assert "Retire" in resp.text

    # A price jump on the latest payment should raise a drift flag.
    netflix[0] = (today, "NETFLIX.COM 123", "Netflix", 19.99, 0.0)
    _write(tmp_path, netflix + pay)
    page = client.get("/budget")
    assert "Change detected" in page.text

    resp = client.post(
        "/budget/decision",
        data={
            "key": "expense:custom:netflix",
            "action": "accept",
            "note": "Price increase",
        },
    )
    assert resp.status_code == 200
    assert "Price increase" in resp.text
    assert "Change detected" not in resp.text
