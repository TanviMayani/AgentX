"""
Formatted Excel (.xlsx) report generation and private user-scoped storage.

Security protections:
- Files are stored inside `backend/generated_reports/user_<id>/` (not exposed statically).
- Server generates safe `.xlsx` filenames only (never `.xlsm` or LLM-chosen paths).
- Path traversal (`..`, drive letters, absolute paths) is explicitly rejected.
- Worksheet names, column headers, row/column counts, and empty data are validated.
- Untrusted text starting with `=`, `+`, `-`, `@`, tab, or CR is neutralized to prevent
  Excel formula injection and stored explicitly as text.
"""

from datetime import datetime, timezone
import logging
from pathlib import Path
import re
from typing import Any
from uuid import uuid4

from openpyxl import Workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter
from pydantic import BaseModel, Field

logger = logging.getLogger("google-login-api.excel")

REPORTS_ROOT = (Path(__file__).resolve().parent.parent / "generated_reports").resolve()
MAX_COLUMNS = 20
MAX_ROWS = 500
MAX_CELL_CHARS = 2000
MAX_HEADER_CHARS = 100
INVALID_SHEET_CHARS_RE = re.compile(r"[\\/?*\[\]:]")
SAFE_FILENAME_RE = re.compile(r"^[A-Za-z0-9_.-]+\.xlsx$")
FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")


class ExcelReportInput(BaseModel):
    """Validated structured payload used to generate a formatted Excel workbook."""

    title: str = Field(min_length=1, max_length=200)
    sheet_name: str = Field(default="Report", min_length=1, max_length=60)
    headers: list[str] = Field(min_length=1, max_length=MAX_COLUMNS)
    rows: list[list[Any]] = Field(min_length=1, max_length=MAX_ROWS)


def sanitize_sheet_name(raw_name: str) -> str:
    """Clean a worksheet title to comply with Excel's 31-char and character limits."""
    cleaned = INVALID_SHEET_CHARS_RE.sub(" ", (raw_name or "").strip())
    cleaned = " ".join(cleaned.split()).strip("'")
    if not cleaned:
        return "AgentX Report"
    return cleaned[:31]


def sanitize_filename(raw_name: str) -> str:
    """
    Validate a safe `.xlsx` filename without directory components.

    Raises ValueError if path traversal, unsafe characters, or non-.xlsx extensions are found.
    """
    candidate = (raw_name or "").strip()
    if not candidate or "/" in candidate or "\\" in candidate or ".." in candidate or ":" in candidate:
        raise ValueError("Unsafe filename rejected.")
    if not SAFE_FILENAME_RE.match(candidate):
        raise ValueError("Filename must match safe characters and end with .xlsx.")
    return candidate


def build_safe_report_filename(task_id: int) -> str:
    """Generate a unique, safe `.xlsx` filename for a task report."""
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    short_id = uuid4().hex[:8]
    return sanitize_filename(f"agentx_task_{task_id}_{stamp}_{short_id}.xlsx")


def get_user_reports_dir(user_id: int) -> Path:
    """Return and ensure the private directory for a specific authenticated user."""
    if not isinstance(user_id, int) or user_id <= 0:
        raise ValueError("Invalid user_id for report storage.")
    REPORTS_ROOT.mkdir(parents=True, exist_ok=True)
    user_dir = (REPORTS_ROOT / f"user_{user_id}").resolve()
    if not user_dir.is_relative_to(REPORTS_ROOT):
        raise ValueError("Resolved user directory escapes reports root.")
    user_dir.mkdir(parents=True, exist_ok=True)
    return user_dir


def resolve_report_file_path(user_id: int, relative_path: str) -> Path:
    """Safely resolve a stored relative report path within the user's private directory."""
    rel = (relative_path or "").strip()
    if not rel or ".." in rel or rel.startswith(("/", "\\")) or ":" in rel:
        raise ValueError("Unsafe report file path rejected.")

    user_dir = get_user_reports_dir(user_id)
    target = (REPORTS_ROOT / rel).resolve()

    if not target.is_relative_to(user_dir):
        raise ValueError("Access denied: report path is outside user's private directory.")
    if target.suffix.lower() != ".xlsx":
        raise ValueError("Only .xlsx files are permitted.")
    sanitize_filename(target.name)
    return target


def sanitize_cell_value(value: Any) -> tuple[str | int | float | bool, bool]:
    """
    Sanitize a cell value and detect whether it must be forced as text.

    Returns (sanitized_value, force_text_type).
    Any string starting with '=', '+', '-', '@', tab, or CR (even after leading spaces)
    is prefixed with a single quote and forced to text to block formula injection.
    """
    if value is None:
        return "", True
    if isinstance(value, bool):
        return value, False
    if isinstance(value, (int, float)):
        return value, False

    text = str(value).strip()
    if len(text) > MAX_CELL_CHARS:
        text = text[:MAX_CELL_CHARS] + "..."

    if text and (text[0] in FORMULA_PREFIXES or text.lstrip().startswith(FORMULA_PREFIXES)):
        return "'" + text, True

    return text, True


def validate_report_payload(report: ExcelReportInput) -> tuple[str, str, list[str], list[list[Any]]]:
    """Validate and normalize report title, sheet name, headers, and data rows."""
    title = " ".join(report.title.split()).strip()[:200]
    if not title:
        raise ValueError("Report title cannot be empty.")

    sheet_name = sanitize_sheet_name(report.sheet_name)

    if not report.headers or len(report.headers) > MAX_COLUMNS:
        raise ValueError(f"Headers must contain between 1 and {MAX_COLUMNS} columns.")

    clean_headers: list[str] = []
    for raw_header in report.headers:
        header_text = " ".join(str(raw_header).split()).strip()[:MAX_HEADER_CHARS]
        if not header_text:
            raise ValueError("Column headers cannot be empty.")
        safe_header, _ = sanitize_cell_value(header_text)
        clean_headers.append(str(safe_header))

    if not report.rows or len(report.rows) > MAX_ROWS:
        raise ValueError(f"Report must contain between 1 and {MAX_ROWS} rows.")

    num_cols = len(clean_headers)
    clean_rows: list[list[Any]] = []
    for raw_row in report.rows:
        row_list = list(raw_row) if isinstance(raw_row, (list, tuple)) else [raw_row]
        padded = (row_list + [""] * num_cols)[:num_cols]
        if any(str(cell).strip() for cell in padded if cell is not None):
            clean_rows.append(padded)

    if not clean_rows:
        raise ValueError("Cannot generate an Excel report with no non-empty data rows.")

    return title, sheet_name, clean_headers, clean_rows


def generate_excel_report(
    *,
    user_id: int,
    task_id: int,
    report_input: ExcelReportInput,
) -> dict[str, Any]:
    """
    Validate structured data, build a formatted `.xlsx` workbook, and save it inside
    the authenticated user's private workspace.
    """
    title, sheet_name, headers, rows = validate_report_payload(report_input)

    user_dir = get_user_reports_dir(user_id)
    filename = build_safe_report_filename(task_id)
    file_path = (user_dir / filename).resolve()
    if not file_path.is_relative_to(user_dir):
        raise ValueError("Generated file path escapes user workspace.")

    wb = Workbook()
    ws = wb.active
    ws.title = sheet_name

    num_cols = len(headers)
    last_col_letter = get_column_letter(num_cols)

    thin_side = Side(border_style="thin", color="D1D5DB")
    cell_border = Border(left=thin_side, right=thin_side, top=thin_side, bottom=thin_side)

    # Row 1: Report Title
    ws.merge_cells(start_row=1, start_column=1, end_row=1, end_column=num_cols)
    title_cell = ws.cell(row=1, column=1)
    safe_title, _ = sanitize_cell_value(title)
    title_cell.value = safe_title
    title_cell.data_type = "s"
    title_cell.font = Font(name="Calibri", size=14, bold=True, color="1E3A8A")
    title_cell.alignment = Alignment(horizontal="left", vertical="center")
    ws.row_dimensions[1].height = 28

    # Row 2: Generated timestamp
    generated_at_str = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
    ws.merge_cells(start_row=2, start_column=1, end_row=2, end_column=num_cols)
    meta_cell = ws.cell(row=2, column=1)
    meta_cell.value = f"Generated by AgentX | {generated_at_str}"
    meta_cell.data_type = "s"
    meta_cell.font = Font(name="Calibri", size=10, italic=True, color="4B5563")
    meta_cell.alignment = Alignment(horizontal="left", vertical="center")
    ws.row_dimensions[2].height = 20

    # Row 3: Header Row
    header_fill = PatternFill(start_color="1D4ED8", end_color="1D4ED8", fill_type="solid")
    header_font = Font(name="Calibri", size=11, bold=True, color="FFFFFF")
    header_alignment = Alignment(horizontal="left", vertical="center", wrap_text=True)

    for col_idx, header in enumerate(headers, start=1):
        cell = ws.cell(row=3, column=col_idx)
        cell.value = header
        cell.data_type = "s"
        cell.font = header_font
        cell.fill = header_fill
        cell.alignment = header_alignment
        cell.border = cell_border
    ws.row_dimensions[3].height = 24

    # Row 4+: Data Rows with alternating shading
    even_fill = PatternFill(start_color="F9FAFB", end_color="F9FAFB", fill_type="solid")
    odd_fill = PatternFill(start_color="FFFFFF", end_color="FFFFFF", fill_type="solid")
    data_font = Font(name="Calibri", size=10, color="111827")
    data_alignment = Alignment(horizontal="left", vertical="top", wrap_text=True)

    col_widths = [len(h) for h in headers]

    bold_total_font = Font(name="Calibri", size=10, bold=True, color="111827")
    for row_offset, row_values in enumerate(rows):
        excel_row = 4 + row_offset
        row_fill = even_fill if row_offset % 2 == 1 else odd_fill
        is_total_row = any(
            str(val).strip().lower() in ("total", "grand total", "grand-total")
            for val in row_values
        )

        for col_idx, raw_val in enumerate(row_values, start=1):
            sanitized_val, force_text = sanitize_cell_value(raw_val)
            cell = ws.cell(row=excel_row, column=col_idx)
            cell.value = sanitized_val
            if force_text:
                cell.data_type = "s"
            cell.font = bold_total_font if is_total_row else data_font
            cell.fill = row_fill
            cell.alignment = data_alignment
            cell.border = cell_border

            val_len = len(str(sanitized_val))
            if val_len > col_widths[col_idx - 1]:
                col_widths[col_idx - 1] = val_len

    # Set readable column widths
    for col_idx, width in enumerate(col_widths, start=1):
        col_letter = get_column_letter(col_idx)
        ws.column_dimensions[col_letter].width = max(14, min(width + 4, 48))

    # Freeze header row and enable AutoFilter on header + data rows
    ws.freeze_panes = "A4"
    last_data_row = 3 + len(rows)
    ws.auto_filter.ref = f"A3:{last_col_letter}{last_data_row}"

    wb.save(file_path)

    relative_path = f"user_{user_id}/{filename}"
    logger.info(
        "Generated Excel report '%s' for user_id=%s task_id=%s (%d rows, %d cols).",
        filename,
        user_id,
        task_id,
        len(rows),
        num_cols,
    )

    return {
        "title": title,
        "sheet_name": sheet_name,
        "filename": filename,
        "relative_path": relative_path,
        "row_count": len(rows),
        "column_count": num_cols,
        "file_size_bytes": file_path.stat().st_size,
    }
