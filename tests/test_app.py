from pathlib import Path

import duckdb
from fastapi.testclient import TestClient
from pydantic import BaseModel
from pytest import MonkeyPatch

from app.main import app


class _SpendSeries(BaseModel):
    label: str | int
    values: list[float]


class _StrSeries(BaseModel):
    label: str
    values: list[float]


class _NamedValue(BaseModel):
    name: str
    value: float


class _ChartData(BaseModel):
    labels: list[str]
    spend_series: list[_SpendSeries]
    flow_series: list[_StrSeries]
    categories: list[_NamedValue]
    merchants: list[_NamedValue]
    tags: list[_StrSeries]


class _BilanSummary(BaseModel):
    assets: float
    liabilities: float
    net_worth: float
    net_worth_delta: float | None


class _BilanAccountSeries(BaseModel):
    label: str
    values: list[float | None]
    pct_values: list[float | None]


class _BilanData(BaseModel):
    dates: list[str]
    from_date: str | None
    to_date: str | None
    summary: _BilanSummary | None
    account_series: list[_BilanAccountSeries]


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
    assert (
        client.post(
            "/admin/hidden-categories", data={"hidden_categories": "x"}
        ).status_code
        == 403
    )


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


def test_charts(monkeypatch: MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("AUTH_MODE", "dev")
    monkeypatch.setenv("DEV_USER_GROUPS", "mesange-users")
    monkeypatch.setattr("app.main.DATA_DIR", tmp_path)
    monkeypatch.setattr("app.main.APP_DB", tmp_path / "app.db")
    monkeypatch.setattr("app.main.RECORDS_PARQUET", tmp_path / "records.parquet")

    with duckdb.connect(":memory:") as con:
        con.sql("""
            SELECT * FROM (
                VALUES
                    (1::BIGINT, '2026-12-10', 2026::BIGINT, 12::BIGINT, 'Épicerie Metro', 'Metro', '', 42.5::DOUBLE, 0.0::DOUBLE, -42.5::DOUBLE, 'Metro', 'Débit', 'Alimentation', '', 'Courses', 'Chèque'),
                    (2::BIGINT, '2026-12-11', 2026::BIGINT, 12::BIGINT, 'Salaire', 'Employer', '', 0.0::DOUBLE, 1500.0::DOUBLE, 1500.0::DOUBLE, '', 'Dépôt', 'Revenu', '', '', 'Chèque'),
                    (3::BIGINT, '2025-11-05', 2025::BIGINT, 11::BIGINT, 'Café', 'Café', '', 8.0::DOUBLE, 0.0::DOUBLE, -8.0::DOUBLE, 'Café XYZ', 'Débit', 'Loisir', '', 'Pause', 'Chèque')
            ) AS t(
                id, date, year, month, description, nom_original, nom_personnalise,
                depense, revenu, amount, magasin, type_paiement, categorie, statut,
                etiquette, compte
            )
            """).write_parquet(str(tmp_path / "records.parquet"))

    client = TestClient(app)

    page = client.get("/charts")
    assert page.status_code == 200
    assert "chart-spend" in page.text

    # legend overflow suffix must come from the fr_CA catalog, not the msgid
    fr = client.get("/charts", headers={"accept-language": "fr-CA"})
    assert fr.status_code == 200
    assert "+%s autres" in fr.text

    data = _ChartData.model_validate_json(client.get("/charts/data").text)
    assert data.labels[0] == "2025-11"
    assert data.labels[-1] == "2026-12"
    assert len(data.labels) == 14  # gap-filled months between
    assert data.spend_series[0].label == "total"
    assert data.spend_series[0].values[0] == 8.0
    assert data.spend_series[0].values[-1] == 42.5
    assert data.flow_series[0].label == "expenses"
    assert data.flow_series[1].values[-1] == 1500.0
    assert {c.name for c in data.categories} == {"Alimentation", "Loisir"}
    assert data.merchants[0] == _NamedValue(name="Metro", value=42.5)
    assert [t.label for t in data.tags] == ["Courses", "Pause"]
    pause = data.tags[1]
    assert pause.values[0] == 8.0  # Nov 2025

    # Two selected years switch to a Jan-Dec comparison, one line per year
    comp = _ChartData.model_validate_json(
        client.get("/charts/data", params=[("year", "2025"), ("year", "2026")]).text
    )
    assert comp.labels == [f"{m:02d}" for m in range(1, 13)]
    assert [s.label for s in comp.spend_series] == [2025, 2026]
    assert comp.spend_series[0].values[10] == 8.0  # November
    assert comp.spend_series[1].values[11] == 42.5  # December

    # Category filter scopes breakdown, tags and merchants
    filtered = _ChartData.model_validate_json(
        client.get("/charts/data", params={"category": "Alimentation"}).text
    )
    assert [c.name for c in filtered.categories] == ["Alimentation"]
    assert [t.label for t in filtered.tags] == ["Courses"]
    assert [m.name for m in filtered.merchants] == ["Metro"]

    # Two selected categories → one line per category
    multi = _ChartData.model_validate_json(
        client.get(
            "/charts/data",
            params=[("category", "Alimentation"), ("category", "Loisir")],
        ).text
    )
    assert [s.label for s in multi.spend_series] == ["Alimentation", "Loisir"]
    assert multi.spend_series[0].values[-1] == 42.5
    assert multi.spend_series[1].values[0] == 8.0

    # Charts filter changes are saved for the Ledger (same cookie as /records)
    resp = client.get(
        "/charts/data",
        params=[("category", "Alimentation"), ("q", "Metro")],
    )
    cookie = resp.headers["set-cookie"]
    assert "ledger_filters=" in cookie
    assert "category=Alimentation" in cookie
    assert "q=Metro" in cookie

    # ...and the Ledger picks that state up
    home = client.get("/")
    assert home.status_code == 200
    assert "Épicerie Metro" in home.text
    assert "Salaire" not in home.text  # excluded by q=Metro and by category
    assert "Café" not in home.text  # excluded by category=Alimentation


def test_hidden_categories(monkeypatch: MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("AUTH_MODE", "dev")
    monkeypatch.setenv("DEV_USER_GROUPS", "mesange-admins")
    monkeypatch.setattr("app.main.DATA_DIR", tmp_path)
    monkeypatch.setattr("app.main.APP_DB", tmp_path / "app.db")
    monkeypatch.setattr("app.main.RECORDS_PARQUET", tmp_path / "records.parquet")

    with duckdb.connect(":memory:") as con:
        con.sql("""
            SELECT * FROM (
                VALUES
                    (1::BIGINT, '2026-12-10', 2026::BIGINT, 12::BIGINT, 'Épicerie Metro', 'Metro', '', 42.5::DOUBLE, 0.0::DOUBLE, -42.5::DOUBLE, 'Metro', 'Débit', 'Alimentation', '', 'Courses', 'Chèque'),
                    (2::BIGINT, '2025-11-05', 2025::BIGINT, 11::BIGINT, 'Café', 'Café', '', 8.0::DOUBLE, 0.0::DOUBLE, -8.0::DOUBLE, 'Café XYZ', 'Débit', 'Loisir', '', 'Pause', 'Chèque')
            ) AS t(
                id, date, year, month, description, nom_original, nom_personnalise,
                depense, revenu, amount, magasin, type_paiement, categorie, statut,
                etiquette, compte
            )
            """).write_parquet(str(tmp_path / "records.parquet"))

    client = TestClient(app)

    resp = client.post("/admin/hidden-categories", data={"hidden_categories": "Loisir"})
    assert resp.status_code == 200
    assert "Hidden categories saved." in resp.text
    assert "Loisir" in resp.text  # still shown in admin so it can be unchecked

    home = client.get("/", params={"year": "2025", "month": "11"})
    assert home.status_code == 200
    assert "Café" not in home.text
    assert "Loisir" not in home.text

    data = _ChartData.model_validate_json(client.get("/charts/data").text)
    assert {c.name for c in data.categories} == {"Alimentation"}

    # Unhiding restores the category and its transactions
    unhide = client.post("/admin/hidden-categories")
    assert unhide.status_code == 200
    restored = _ChartData.model_validate_json(client.get("/charts/data").text)
    assert {c.name for c in restored.categories} == {"Alimentation", "Loisir"}


def test_bilans(monkeypatch: MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("AUTH_MODE", "dev")
    monkeypatch.setenv("DEV_USER_GROUPS", "mesange-users")
    monkeypatch.setattr("app.main.DATA_DIR", tmp_path)
    monkeypatch.setattr("app.main.APP_DB", tmp_path / "app.db")
    monkeypatch.setattr("app.main.RECORDS_PARQUET", tmp_path / "records.parquet")
    monkeypatch.setattr("app.main.BILANS_PARQUET", tmp_path / "bilans.parquet")

    with duckdb.connect(":memory:") as con:
        con.sql("""
            SELECT * FROM (
                VALUES
                    (1::BIGINT, DATE '2026-10-04', 2026::INTEGER, 10::INTEGER, 'Actifs', 'Liquidités', 'Compte chèque BNC', 1000.0::DOUBLE, ''),
                    (2::BIGINT, DATE '2026-10-04', 2026::INTEGER, 10::INTEGER, 'Actifs', 'Placements liquides', 'CELI', 10000.0::DOUBLE, ''),
                    (3::BIGINT, DATE '2026-10-04', 2026::INTEGER, 10::INTEGER, 'Passifs', 'Court terme', 'Carte crédit', 500.0::DOUBLE, ''),
                    (4::BIGINT, DATE '2026-12-02', 2026::INTEGER, 12::INTEGER, 'Actifs', 'Liquidités', 'Compte chèque BNC', 1500.0::DOUBLE, ''),
                    (5::BIGINT, DATE '2026-12-02', 2026::INTEGER, 12::INTEGER, 'Actifs', 'Placements liquides', 'CELI', 12000.0::DOUBLE, 'Cotisation'),
                    (6::BIGINT, DATE '2026-12-02', 2026::INTEGER, 12::INTEGER, 'Passifs', 'Court terme', 'Carte crédit', 200.0::DOUBLE, '')
            ) AS t(id, date, year, month, type, categorie, compte, montant, notes)
            """).write_parquet(str(tmp_path / "bilans.parquet"))

    client = TestClient(app)

    page = client.get("/bilans")
    assert page.status_code == 200
    assert "chart-accounts" in page.text
    assert "CELI" in page.text

    resp = client.get("/bilans/data")
    assert resp.status_code == 200
    payload = _BilanData.model_validate_json(resp.text)
    assert payload.dates == ["2026-10-04", "2026-12-02"]
    assert payload.summary is not None
    assert payload.summary.assets == 13500.0
    assert payload.summary.liabilities == 200.0
    assert payload.summary.net_worth == 13300.0
    assert payload.summary.net_worth_delta == 2800.0

    # Account series includes both balance and % change
    celi = next(s for s in payload.account_series if s.label == "CELI")
    assert celi.values == [10000.0, 12000.0]
    assert celi.pct_values == [0.0, 20.0]

    # Filtering to specific accounts scopes charts and summary
    filtered = _BilanData.model_validate_json(
        client.get("/bilans/data", params={"account": "CELI"}).text
    )
    assert [s.label for s in filtered.account_series] == ["CELI"]
    assert filtered.summary is not None
    assert filtered.summary.assets == 12000.0
    assert filtered.summary.liabilities == 0.0

    # Inverted comparison dates are normalized so from_date <= to_date
    inverted = _BilanData.model_validate_json(
        client.get(
            "/bilans/data",
            params={"from_date": "2026-12-02", "to_date": "2026-10-04"},
        ).text
    )
    assert inverted.from_date == "2026-10-04"
    assert inverted.to_date == "2026-12-02"
