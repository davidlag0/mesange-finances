import re
import shutil
import unicodedata
from collections.abc import Sequence
from datetime import date, datetime, timedelta
from io import BytesIO
from pathlib import Path

import duckdb
import pyarrow as pa
from python_calamine import CalamineWorkbook

REQUIRED_CANONICAL = [
    "date",
    "nom_original",
    "depense",
    "revenu",
    "nom_personnalise",
    "magasin",
    "type_paiement",
    "categorie",
    "statut",
    "etiquette",
    "compte",
]

HEADER_ALIASES: dict[str, list[str]] = {
    "date": ["date"],
    "nom_original": ["nom original", "nom_original"],
    "depense": ["depense", "depenses", "expense"],
    "revenu": ["revenu", "revenus", "income"],
    "nom_personnalise": ["nom personalise", "nom personnalise", "nom_personnalise"],
    "magasin": ["magasin", "marchand", "merchant"],
    "type_paiement": ["type de paiement", "type_paiement", "paiement"],
    "categorie": ["categorie", "category"],
    "statut": ["statut", "status"],
    "etiquette": ["etiquette", "etiquettes", "tag", "tags"],
    "compte": ["compte", "account"],
}

BILANS_REQUIRED_CANONICAL = ["date", "type", "categorie", "compte", "montant"]

BILANS_HEADER_ALIASES: dict[str, list[str]] = {
    "date": ["date"],
    "type": ["type"],
    "categorie": ["categorie", "category"],
    "compte": ["compte", "element", "account", "item"],
    "montant": ["montant", "amount", "solde", "balance", "valeur", "value"],
    "notes": ["notes", "note", "commentaire", "commentaires"],
}

SUMMARY_LABELS = {"total"}


def _norm_text(val: object) -> str:
    if val is None:
        return ""
    s = str(val).strip().lower()
    s = "".join(
        ch for ch in unicodedata.normalize("NFKD", s) if not unicodedata.combining(ch)
    )
    return re.sub(r"\s+", " ", s)


def _parse_date(val: object) -> date:
    if isinstance(val, datetime):
        return val.date()
    if isinstance(val, date):
        return val
    if isinstance(val, (int, float)) and not isinstance(val, bool):
        # Excel serial date epoch (1899-12-30 accounts for the 1900 leap-year bug)
        return date(1899, 12, 30) + timedelta(days=int(val))
    if isinstance(val, str):
        s = val.strip()
        # Try ISO first, then DD/MM/YYYY or YYYY/MM/DD if needed
        try:
            return date.fromisoformat(s[:10])
        except ValueError:
            for fmt in ("%Y/%m/%d", "%d/%m/%Y", "%d-%m-%Y"):
                try:
                    return datetime.strptime(s, fmt).date()
                except ValueError:
                    continue
    raise ValueError(f"Unsupported date value: {val!r}")


def _parse_optional_float(val: object) -> float:
    if val is None:
        return 0.0
    if isinstance(val, (int, float)) and not isinstance(val, bool):
        return float(val)
    s = str(val).strip()
    if not s:
        return 0.0
    # Strip currency symbols and spaces, handle comma decimal separators
    s = s.replace("$", "").replace("CAD", "").replace("\xa0", "").replace(" ", "")
    if "," in s and "." not in s:
        s = s.replace(",", ".")
    elif "," in s and "." in s:
        s = s.replace(",", "")
    return float(s)


def _parse_tags(val: object) -> list[str]:
    if val is None:
        return []
    parts = re.split(r"[;|]", str(val))
    seen: set[str] = set()
    tags: list[str] = []
    for p in parts:
        cleaned = p.strip()
        if cleaned and cleaned.lower() not in seen:
            seen.add(cleaned.lower())
            tags.append(cleaned)
    return tags


def _is_summary_row(raw_date: object, description: str) -> bool:
    date_str = _norm_text(raw_date)
    desc_str = _norm_text(description)
    return date_str in SUMMARY_LABELS or desc_str in SUMMARY_LABELS


def _find_header_row(
    rows: Sequence[Sequence[object]],
    aliases_map: dict[str, list[str]],
    min_matches: int,
) -> tuple[int, dict[str, int]] | tuple[None, dict[str, int]]:
    for idx, row in enumerate(rows[:15]):
        normalized_cells = {
            _norm_text(cell): c_idx
            for c_idx, cell in enumerate(row)
            if _norm_text(cell)
        }
        candidate_map: dict[str, int] = {}
        for canon, aliases in aliases_map.items():
            for alias in aliases:
                if alias in normalized_cells:
                    candidate_map[canon] = normalized_cells[alias]
                    break
        if len(candidate_map) >= min_matches:
            return idx, candidate_map
    return None, {}


def _resolve_sheet_name(
    sheet_names: list[str], requested: str | None, default: str
) -> str | None:
    target = requested or default
    if target in sheet_names:
        return target
    norm_target = _norm_text(target)
    for name in sheet_names:
        if _norm_text(name) == norm_target:
            return name
    return None


def _parse_bilan_type(val: object) -> str:
    norm = _norm_text(val)
    if norm in {"actif", "actifs", "asset", "assets"}:
        return "Actifs"
    if norm in {"passif", "passifs", "liability", "liabilities"}:
        return "Passifs"
    raise ValueError(f"Unsupported bilan type: {val!r}")


def _write_parquet_atomic(table: pa.Table, data_dir: Path, stem: str) -> int:
    data_dir.mkdir(parents=True, exist_ok=True)
    archive_dir = data_dir / "archive"
    archive_dir.mkdir(exist_ok=True)

    target_path = data_dir / f"{stem}.parquet"
    tmp_path = data_dir / f".{stem}.parquet.tmp"

    with duckdb.connect(":memory:") as con:
        con.from_arrow(table).write_parquet(str(tmp_path), compression="zstd")

    _ = shutil.copy2(
        tmp_path,
        archive_dir / f"{stem}_{datetime.now().strftime('%Y%m%d_%H%M%S')}.parquet",
    )
    _ = tmp_path.replace(target_path)

    with duckdb.connect(":memory:") as con:
        row = con.execute(
            "SELECT COUNT(*) FROM read_parquet(?)", [str(target_path)]
        ).fetchone()
        return row[0] if row and isinstance(row[0], int) else 0


def parse_donnees_bytes(xlsx_bytes: bytes, sheet_name: str | None = None) -> pa.Table:
    target_sheet = sheet_name or "Données"
    wb = CalamineWorkbook.from_filelike(BytesIO(xlsx_bytes))
    if target_sheet not in wb.sheet_names:
        raise ValueError(
            f"Sheet '{target_sheet}' not found. Available: {', '.join(wb.sheet_names)}"
        )
    rows = wb.get_sheet_by_name(target_sheet).to_python()

    if not rows:
        raise ValueError(f"Sheet '{target_sheet}' is empty.")

    header_row_idx, col_map = _find_header_row(rows, HEADER_ALIASES, min_matches=4)
    if header_row_idx is None:
        raise ValueError(f"Could not locate header row in '{target_sheet}'.")

    missing = [col for col in REQUIRED_CANONICAL if col not in col_map]
    if missing:
        raise ValueError(
            f"Missing required columns in '{target_sheet}': {', '.join(missing)}"
        )

    records: list[dict[str, object]] = []
    for offset, row in enumerate(rows[header_row_idx + 1 :], start=1):
        if not row or all(str(cell).strip() == "" for cell in row):
            continue

        def cell_val(key: str, current_row: Sequence[object] = row) -> object:
            i = col_map[key]
            return current_row[i] if i < len(current_row) else None

        raw_date = cell_val("date")
        if raw_date is None or str(raw_date).strip() == "":
            continue

        nom_orig = str(cell_val("nom_original") or "").strip()
        nom_pers = str(cell_val("nom_personnalise") or "").strip()
        description = nom_pers or nom_orig

        if _is_summary_row(raw_date, description):
            continue

        dt = _parse_date(raw_date)
        depense = _parse_optional_float(cell_val("depense"))
        revenu = _parse_optional_float(cell_val("revenu"))
        amount = revenu - depense
        magasin = str(cell_val("magasin") or "").strip()
        type_paiement = str(cell_val("type_paiement") or "").strip()
        categorie = (
            str(cell_val("categorie") or "Non catégorisé").strip() or "Non catégorisé"
        )
        statut = str(cell_val("statut") or "").strip()
        tags = _parse_tags(cell_val("etiquette"))
        etiquette = ", ".join(tags)
        compte = str(cell_val("compte") or "").strip()

        records.append(
            {
                "id": offset,
                "date": dt,
                "year": dt.year,
                "month": dt.month,
                "description": description,
                "nom_original": nom_orig,
                "nom_personnalise": nom_pers,
                "depense": depense,
                "revenu": revenu,
                "amount": amount,
                "magasin": magasin,
                "type_paiement": type_paiement,
                "categorie": categorie,
                "statut": statut,
                "etiquette": etiquette,
                "tags": tags,
                "compte": compte,
            }
        )

    if not records:
        raise ValueError(f"No valid transaction rows found in '{target_sheet}'.")

    schema = pa.schema(
        [
            ("id", pa.int64()),
            ("date", pa.date32()),
            ("year", pa.int32()),
            ("month", pa.int32()),
            ("description", pa.string()),
            ("nom_original", pa.string()),
            ("nom_personnalise", pa.string()),
            ("depense", pa.float64()),
            ("revenu", pa.float64()),
            ("amount", pa.float64()),
            ("magasin", pa.string()),
            ("type_paiement", pa.string()),
            ("categorie", pa.string()),
            ("statut", pa.string()),
            ("etiquette", pa.string()),
            ("tags", pa.list_(pa.string())),
            ("compte", pa.string()),
        ]
    )
    return pa.Table.from_pylist(records, schema=schema)


def parse_bilans_bytes(
    xlsx_bytes: bytes, sheet_name: str | None = None
) -> pa.Table | None:
    wb = CalamineWorkbook.from_filelike(BytesIO(xlsx_bytes))
    resolved = _resolve_sheet_name(wb.sheet_names, sheet_name, "Bilans")
    if resolved is None:
        if sheet_name is not None:
            raise ValueError(
                f"Sheet '{sheet_name}' not found. Available: {', '.join(wb.sheet_names)}"
            )
        return None

    rows = wb.get_sheet_by_name(resolved).to_python()
    if not rows:
        raise ValueError(f"Sheet '{resolved}' is empty.")

    header_row_idx, col_map = _find_header_row(
        rows, BILANS_HEADER_ALIASES, min_matches=4
    )
    if header_row_idx is None:
        raise ValueError(f"Could not locate header row in '{resolved}'.")

    missing = [col for col in BILANS_REQUIRED_CANONICAL if col not in col_map]
    if missing:
        raise ValueError(
            f"Missing required columns in '{resolved}': {', '.join(missing)}"
        )

    records: list[dict[str, object]] = []
    for offset, row in enumerate(rows[header_row_idx + 1 :], start=1):
        if not row or all(str(cell).strip() == "" for cell in row):
            continue

        def cell_val(key: str, current_row: Sequence[object] = row) -> object:
            i = col_map.get(key)
            if i is None or i >= len(current_row):
                return None
            return current_row[i]

        raw_date = cell_val("date")
        if raw_date is None or str(raw_date).strip() == "":
            continue

        compte = str(cell_val("compte") or "").strip()
        if _is_summary_row(raw_date, compte):
            continue

        raw_montant = cell_val("montant")
        # Blank montant cell means unused template row — skip; explicit 0 is kept.
        if raw_montant is None or str(raw_montant).strip() == "":
            continue

        dt = _parse_date(raw_date)
        bilan_type = _parse_bilan_type(cell_val("type"))
        categorie = (
            str(cell_val("categorie") or "Non catégorisé").strip() or "Non catégorisé"
        )
        if not compte:
            raise ValueError(
                f"Missing Compte value on row {header_row_idx + 1 + offset}."
            )
        montant = abs(_parse_optional_float(raw_montant))
        notes = str(cell_val("notes") or "").strip()

        records.append(
            {
                "id": offset,
                "date": dt,
                "year": dt.year,
                "month": dt.month,
                "type": bilan_type,
                "categorie": categorie,
                "compte": compte,
                "montant": montant,
                "notes": notes,
            }
        )

    if not records:
        raise ValueError(f"No valid balance sheet rows found in '{resolved}'.")

    schema = pa.schema(
        [
            ("id", pa.int64()),
            ("date", pa.date32()),
            ("year", pa.int32()),
            ("month", pa.int32()),
            ("type", pa.string()),
            ("categorie", pa.string()),
            ("compte", pa.string()),
            ("montant", pa.float64()),
            ("notes", pa.string()),
        ]
    )
    return pa.Table.from_pylist(records, schema=schema)


def write_records_parquet(
    xlsx_bytes: bytes, data_dir: Path, sheet_name: str | None = None
) -> int:
    table = parse_donnees_bytes(xlsx_bytes, sheet_name=sheet_name)
    return _write_parquet_atomic(table, data_dir, "records")


def write_bilans_parquet(
    xlsx_bytes: bytes, data_dir: Path, sheet_name: str | None = None
) -> int | None:
    table = parse_bilans_bytes(xlsx_bytes, sheet_name=sheet_name)
    if table is None:
        return None
    return _write_parquet_atomic(table, data_dir, "bilans")
