"""Header-safe, batch-oriented Google Sheets client using gspread v6."""

import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Protocol

import gspread
from gspread.utils import ValueInputOption, rowcol_to_a1

from app.db.repositories import normalize_company_key, normalize_website_input

REQUIRED_INPUT_COLUMNS: tuple[str, ...] = ("company_name",)
OPTIONAL_INPUT_COLUMNS: tuple[str, ...] = ("website",)
OUTPUT_COLUMNS: tuple[str, ...] = (
    "status",
    "fit",
    "score",
    "confidence",
    "reasoning",
    "evidence",
    "follow_up_question",
    "last_updated",
    "error",
)

MAX_NAME_LENGTH = 300
MAX_WEBSITE_LENGTH = 2048
# Google Sheets enforces a 50,000-character limit per cell; leave headroom.
MAX_CELL_LENGTH = 45_000

_HEADER_SEP_RE = re.compile(r"[\s\-]+")


class SheetError(RuntimeError):
    """Base error for Sheet configuration or schema issues."""


class SheetSchemaError(SheetError):
    """Raised when required header columns are missing from the worksheet."""


class WorksheetProtocol(Protocol):
    """Minimal subset of gspread.Worksheet used by SheetClient (easy to fake in tests)."""

    def get_all_values(self) -> list[list[str]]: ...

    def batch_update(
        self,
        data: list[dict[str, Any]],
        *,
        value_input_option: ValueInputOption | None = None,
    ) -> Any: ...


@dataclass(frozen=True, slots=True)
class SheetInputRow:
    """Validated company input row read from the Sheet."""

    row_number: int
    company_key: str
    company_name: str
    website: str | None


@dataclass(frozen=True, slots=True)
class SheetRowUpdate:
    """Output column values to write back to the row matching company_key."""

    company_key: str
    status: str
    fit: str = ""
    score: int | str = ""
    confidence: float | str = ""
    reasoning: str = ""
    evidence: str = ""
    follow_up_question: str = ""
    last_updated: str = ""
    error: str = ""

    def to_column_values(self) -> dict[str, str]:
        """Convert structured fields to length-capped string cell values."""
        raw: dict[str, str] = {
            "status": _cap_cell(self.status),
            "fit": _cap_cell(self.fit),
            "score": _cap_cell("" if self.score == "" else str(self.score)),
            "confidence": _cap_cell("" if self.confidence == "" else str(self.confidence)),
            "reasoning": _cap_cell(self.reasoning),
            "evidence": _cap_cell(self.evidence),
            "follow_up_question": _cap_cell(self.follow_up_question),
            "last_updated": _cap_cell(self.last_updated),
            "error": _cap_cell(self.error),
        }
        return raw


@dataclass(slots=True)
class WriteReport:
    """Summary returned after a batch write cycle."""

    updated_keys: list[str] = field(default_factory=list)
    missing_keys: list[str] = field(default_factory=list)
    duplicate_keys: list[str] = field(default_factory=list)
    rows_written: int = 0
    cells_written: int = 0
    headers_added: list[str] = field(default_factory=list)


def normalize_header(header: str) -> str:
    """Normalize a column header name for position-independent lookup."""
    return _HEADER_SEP_RE.sub("_", header.strip().lower()).strip("_")


def _cap_cell(value: str, limit: int = MAX_CELL_LENGTH) -> str:
    if len(value) <= limit:
        return value
    suffix = "... [truncated]"
    return value[: max(0, limit - len(suffix))] + suffix


def _cell_at(row: Sequence[str], index: int) -> str:
    if index < 0 or index >= len(row):
        return ""
    return row[index]


def parse_header_index(header_row: Sequence[str]) -> dict[str, int]:
    """Build a mapping from normalized header name to 0-based column index."""
    mapping: dict[str, int] = {}
    for idx, raw_name in enumerate(header_row):
        norm = normalize_header(raw_name)
        if norm and norm not in mapping:
            mapping[norm] = idx

    missing = [col for col in REQUIRED_INPUT_COLUMNS if col not in mapping]
    if missing:
        raise SheetSchemaError(f"Missing required Sheet header(s): {', '.join(missing)}")
    return mapping


def parse_service_account_json(raw_json: str) -> dict[str, Any]:
    """Parse service account JSON from an env var without exposing secrets in errors."""
    try:
        parsed = json.loads(raw_json)
    except json.JSONDecodeError as exc:
        raise SheetError("GOOGLE_SERVICE_ACCOUNT_JSON is not valid JSON.") from exc

    if not isinstance(parsed, dict):
        raise SheetError("GOOGLE_SERVICE_ACCOUNT_JSON must be a JSON object.")

    required_fields = ("type", "client_email", "private_key", "token_uri")
    missing = [key for key in required_fields if not parsed.get(key)]
    if missing:
        raise SheetError(
            f"GOOGLE_SERVICE_ACCOUNT_JSON is missing required field(s): {', '.join(missing)}"
        )

    private_key = parsed.get("private_key")
    if isinstance(private_key, str) and "\\n" in private_key:
        parsed = {**parsed, "private_key": private_key.replace("\\n", "\n")}
    return parsed


def open_worksheet(
    *,
    service_account_json: str,
    sheet_id: str,
    worksheet_name: str | None = None,
) -> gspread.Worksheet:
    """Authenticate via service account dict and open the target worksheet."""
    if not sheet_id.strip():
        raise SheetError("GOOGLE_SHEET_ID must be configured.")

    creds = parse_service_account_json(service_account_json)
    client = gspread.service_account_from_dict(creds)
    spreadsheet = client.open_by_key(sheet_id.strip())
    if worksheet_name and worksheet_name.strip():
        return spreadsheet.worksheet(worksheet_name.strip())
    return spreadsheet.sheet1


def format_evidence_for_sheet(evidence: Sequence[Mapping[str, Any]]) -> str:
    """Render validated evidence items into a compact human-readable cell string."""
    lines: list[str] = []
    for item in evidence:
        claim = str(item.get("claim", "")).strip()
        quote = str(item.get("quote", "")).strip()
        signal_id = item.get("signal_id")
        prefix = f"[signal:{signal_id}] " if signal_id is not None else ""
        if claim and quote:
            lines.append(f'{prefix}{claim} — "{quote}"')
        elif quote:
            lines.append(f'{prefix}"{quote}"')
        elif claim:
            lines.append(f"{prefix}{claim}")
    return _cap_cell("\n".join(lines))


class SheetClient:
    """Batch-oriented Google Sheet reader/writer obeying the section 4 contract."""

    def __init__(self, worksheet: WorksheetProtocol, *, max_rows: int = 500) -> None:
        self._worksheet = worksheet
        self._max_rows = max_rows

    def read_input_rows(self) -> list[SheetInputRow]:
        """Read company input rows by header name in a single API call."""
        values = self._worksheet.get_all_values()
        if not values:
            raise SheetSchemaError("Sheet is empty; expected header row with 'company_name'.")

        header_idx = parse_header_index(values[0])
        name_col = header_idx["company_name"]
        site_col = header_idx.get("website", -1)

        rows: list[SheetInputRow] = []
        for row_number, raw_row in enumerate(values[1:], start=2):
            if len(rows) >= self._max_rows:
                break
            raw_name = _cell_at(raw_row, name_col).strip()
            if not raw_name:
                continue
            name = raw_name[:MAX_NAME_LENGTH]
            raw_site = _cell_at(raw_row, site_col).strip() if site_col >= 0 else ""
            website = normalize_website_input(raw_site[:MAX_WEBSITE_LENGTH]) if raw_site else None
            key = normalize_company_key(name, website)
            rows.append(
                SheetInputRow(
                    row_number=row_number,
                    company_key=key,
                    company_name=name,
                    website=website,
                )
            )
        return rows

    def batch_write_results(self, updates: Sequence[SheetRowUpdate]) -> WriteReport:
        """Re-read the Sheet, locate rows by company_key, and batch-write RAW values.

        Writing each output cell by exact A1 address inside one batch_update:
        - Uses a single write API call (respecting the 60 writes/min/user quota).
        - Uses ValueInputOption.raw to block formula injection (=, +, -, @).
        - Never overwrites user columns sitting between output columns.
        - Stays accurate even if users sorted or inserted rows since the last read.
        """
        report = WriteReport()
        if not updates:
            return report

        values = self._worksheet.get_all_values()
        if not values:
            raise SheetSchemaError("Sheet is empty; expected header row with 'company_name'.")

        header_row = values[0]
        header_idx = parse_header_index(header_row)

        # Append any missing output column headers in one batch_update call.
        missing_headers = [col for col in OUTPUT_COLUMNS if col not in header_idx]
        if missing_headers:
            next_col_1based = len(header_row) + 1
            header_ranges: list[dict[str, Any]] = []
            for offset, col_name in enumerate(missing_headers):
                col_1based = next_col_1based + offset
                header_ranges.append(
                    {
                        "range": rowcol_to_a1(1, col_1based),
                        "values": [[col_name]],
                    }
                )
                header_idx[col_name] = col_1based - 1
            self._worksheet.batch_update(header_ranges, value_input_option=ValueInputOption.raw)
            report.headers_added = missing_headers

        name_col = header_idx["company_name"]
        site_col = header_idx.get("website", -1)

        # Map company_key -> list of 1-based row numbers (handles duplicate rows cleanly).
        rows_by_key: dict[str, list[int]] = {}
        for row_number, raw_row in enumerate(values[1:], start=2):
            raw_name = _cell_at(raw_row, name_col).strip()
            if not raw_name:
                continue
            name = raw_name[:MAX_NAME_LENGTH]
            raw_site = _cell_at(raw_row, site_col).strip() if site_col >= 0 else ""
            website = normalize_website_input(raw_site[:MAX_WEBSITE_LENGTH]) if raw_site else None
            key = normalize_company_key(name, website)
            rows_by_key.setdefault(key, []).append(row_number)

        payload: list[dict[str, Any]] = []
        seen_duplicates: set[str] = set()
        for item in updates:
            target_rows = rows_by_key.get(item.company_key)
            if not target_rows:
                report.missing_keys.append(item.company_key)
                continue
            if len(target_rows) > 1 and item.company_key not in seen_duplicates:
                seen_duplicates.add(item.company_key)
                report.duplicate_keys.append(item.company_key)

            col_values = item.to_column_values()
            for row_number in target_rows:
                for col_name, cell_value in col_values.items():
                    col_1based = header_idx[col_name] + 1
                    payload.append(
                        {
                            "range": rowcol_to_a1(row_number, col_1based),
                            "values": [[cell_value]],
                        }
                    )
                report.rows_written += 1
            report.updated_keys.append(item.company_key)

        if payload:
            self._worksheet.batch_update(payload, value_input_option=ValueInputOption.raw)
            report.cells_written = len(payload)

        return report
