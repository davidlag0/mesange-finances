import os
import socket
import subprocess
import sys
import time
from collections.abc import Generator
from pathlib import Path
from socketserver import BaseRequestHandler, TCPServer

import duckdb
import pytest
from playwright.sync_api import Page, expect


def _free_port() -> int:
    with TCPServer(("127.0.0.1", 0), BaseRequestHandler) as srv:
        return srv.server_address[1]


@pytest.fixture(scope="module")
def live_server(tmp_path_factory: pytest.TempPathFactory) -> Generator[str]:
    data_dir: Path = tmp_path_factory.mktemp("data")
    # Seed 2 records so filters, HTMX search, and CAD formatting render
    with duckdb.connect(":memory:") as con:
        con.sql("""
            SELECT * FROM (
                VALUES
                    (1::BIGINT, '2026-12-10', 2026::BIGINT, 12::BIGINT, 'Épicerie Metro', 'Metro', '', 42.5::DOUBLE, 0.0::DOUBLE, -42.5::DOUBLE, 'Metro', 'Débit', 'Alimentation', '', '', 'Chèque'),
                    (2::BIGINT, '2026-12-11', 2026::BIGINT, 12::BIGINT, 'Salaire', 'Employer', '', 0.0::DOUBLE, 1500.0::DOUBLE, 1500.0::DOUBLE, '', 'Dépôt', 'Revenu', '', '', 'Chèque')
            ) AS t(
                id, date, year, month, description, nom_original, nom_personnalise,
                depense, revenu, amount, magasin, type_paiement, categorie, statut,
                etiquette, compte
            )
            """).write_parquet(str(data_dir / "records.parquet"))

    port = _free_port()
    env = {
        **os.environ,
        "DATA_DIR": str(data_dir),
        "AUTH_MODE": "dev",
        "DEV_USER_GROUPS": "mesange-admins",
    }
    proc = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "uvicorn",
            "app.main:app",
            "--host",
            "127.0.0.1",
            "--port",
            str(port),
        ],
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    url = f"http://127.0.0.1:{port}"
    for _ in range(40):
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.2):
                break
        except OSError:
            time.sleep(0.1)
    try:
        yield url
    finally:
        proc.terminate()
        _ = proc.wait(timeout=5)


def test_htmx_search_and_language_switch(page: Page, live_server: str) -> None:
    _ = page.goto(live_server)
    expect(page.get_by_text("Épicerie Metro")).to_be_visible()

    # HTMX live search filters table without full page reload
    page.get_by_placeholder("Search description, merchant, tag...").fill("Metro")
    expect(page.get_by_text("Salaire")).to_be_hidden()
    expect(page.get_by_text("Épicerie Metro")).to_be_visible()

    # Switch profile language to fr_CA and verify currency formatting updates
    page.get_by_role("link", name="Profile").click()
    page.get_by_label("Français (Canada)").check()
    page.get_by_role("button", name="Save preferences").click()
    expect(page.get_by_text("Préférences enregistrées.")).to_be_visible()

    page.get_by_role("link", name="Grand livre").click()
    # Filters survive navigation until cleared with the link
    expect(page.get_by_text("Salaire")).to_be_hidden()
    expect(page.locator(".total")).to_contain_text("-42,50")

    page.get_by_role("button", name="Effacer les filtres").click()
    expect(page.get_by_text("Salaire")).to_be_visible()
    expect(page.locator(".total")).to_contain_text("1\u00a0457,50\u00a0$")


def test_charts_render(page: Page, live_server: str) -> None:
    _ = page.goto(f"{live_server}/charts")
    # Grid stays hidden until /charts/data returns, so visible means JS ran
    expect(page.locator("#chart-grid")).to_be_visible()
    expect(page.locator("#chart-spend")).to_be_visible()
    expect(page.locator("#chart-categories")).to_be_visible()
