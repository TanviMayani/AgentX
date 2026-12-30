"""
Secure Document Intelligence service for AgentX (Phase 11).

Supports PDF, TXT, DOCX, CSV, and XLSX inside strictly user-isolated storage:
- Validates file extensions, byte size limits, path traversal, and real file magic/structure.
- Extracts readable text and structured tables safely (never executes files).
- Summarizes documents and answers questions via Qwen 2.5 7B strictly from file contents.
- Exports extracted tables or structured facts into formatted Excel workbooks.
"""

from __future__ import annotations

import csv
from io import BytesIO, StringIO
import json
import logging
from pathlib import Path
import re
from typing import Any
from uuid import uuid4
import zipfile

from docx import Document as DocxDocument
from langchain_core.messages import HumanMessage, SystemMessage
from langchain_ollama import ChatOllama
import openpyxl
from pypdf import PdfReader
from sqlalchemy.orm import Session

from agent_models import Report, UploadedDocument
from agents.planner import ensure_ollama_config
from services.excel_service import (
    ExcelReportInput,
    MAX_COLUMNS,
    MAX_ROWS,
    generate_excel_report,
)

logger = logging.getLogger("google-login-api.documents")

BACKEND_DIR = Path(__file__).resolve().parent.parent
DOCUMENTS_ROOT = (BACKEND_DIR / "uploaded_documents").resolve()
ALLOWED_DOCUMENT_EXTENSIONS = {".pdf", ".txt", ".docx", ".csv", ".xlsx"}
MAX_UPLOAD_SIZE_BYTES = 10 * 1024 * 1024  # 10 MB
MAX_EXTRACTED_TEXT_CHARS = 50000
MAX_STORED_TABLES = 8


def get_user_documents_dir(user_id: int) -> Path:
    """Return and ensure the private document upload directory for `user_id`."""
    if not isinstance(user_id, int) or user_id <= 0:
        raise ValueError("Invalid authenticated user ID for document storage.")
    DOCUMENTS_ROOT.mkdir(parents=True, exist_ok=True)
    user_dir = (DOCUMENTS_ROOT / f"user_{user_id}").resolve()
    if not user_dir.is_relative_to(DOCUMENTS_ROOT):
        raise ValueError("Invalid user documents directory path.")
    user_dir.mkdir(parents=True, exist_ok=True)
    return user_dir


def resolve_document_file_path(user_id: int, relative_path: str) -> Path:
    """Safely resolve a stored relative document path inside `user_<id>`."""
    rel = (relative_path or "").strip()
    if not rel or ".." in rel or rel.startswith(("/", "\\")) or ":" in rel:
        raise ValueError("Unsafe document path rejected.")
    user_dir = get_user_documents_dir(user_id)
    target = (DOCUMENTS_ROOT / rel).resolve()
    if not target.is_relative_to(user_dir):
        raise ValueError("Access denied: document lies outside user's private storage.")
    return target


def _sanitize_original_filename(raw_name: str) -> tuple[str, str]:
    """Strip any directory components from the uploaded filename and check extension."""
    base_name = Path(raw_name or "document").name
    cleaned = re.sub(r"[^A-Za-z0-9._ -]+", "_", base_name).strip() or "document"
    ext = Path(cleaned).suffix.lower()
    if ext not in ALLOWED_DOCUMENT_EXTENSIONS:
        allowed_str = ", ".join(sorted(ALLOWED_DOCUMENT_EXTENSIONS))
        raise ValueError(f"Unsupported file type '{ext or 'unknown'}'. Allowed: {allowed_str}.")
    return cleaned[:200], ext


def _decode_text_bytes(raw_bytes: bytes) -> str:
    """Verify bytes represent safe readable text (not a binary executable) and decode."""
    if not raw_bytes:
        raise ValueError("Uploaded file is empty.")
    if raw_bytes.startswith(b"%PDF-") or raw_bytes.startswith(b"MZ") or raw_bytes.startswith(b"\x7fELF"):
        raise ValueError("Uploaded file signature does not match plain text/CSV content.")

    for enc in ("utf-8-sig", "utf-8", "utf-16", "latin-1"):
        try:
            text = raw_bytes.decode(enc)
            if "\x00" in text:
                raise ValueError("Binary null bytes detected in text file.")
            return text
        except UnicodeDecodeError:
            continue
    raise ValueError("Could not decode uploaded file as readable text.")


def _validate_and_extract(
    raw_bytes: bytes,
    ext: str,
) -> tuple[str, list[dict[str, Any]]]:
    """
    Validate true file content/magic bytes matching `ext` and extract
    text + structured tables safely.
    """
    if len(raw_bytes) == 0:
        raise ValueError("Uploaded file is empty.")
    if len(raw_bytes) > MAX_UPLOAD_SIZE_BYTES:
        raise ValueError("Uploaded file exceeds the 10 MB size limit.")

    tables: list[dict[str, Any]] = []

    if ext == ".pdf":
        if not raw_bytes.startswith(b"%PDF-"):
            raise ValueError("Invalid PDF file: missing %PDF- signature.")
        try:
            reader = PdfReader(BytesIO(raw_bytes))
            pages_text: list[str] = []
            for idx, page in enumerate(reader.pages[:50], start=1):
                txt = (page.extract_text() or "").strip()
                if txt:
                    pages_text.append(f"--- Page {idx} ---\n{txt}")
            combined = "\n\n".join(pages_text).strip()
            if not combined:
                combined = "(PDF contains no extractable text layer.)"
            return combined[:MAX_EXTRACTED_TEXT_CHARS], tables
        except Exception as exc:
            raise ValueError(f"Could not parse PDF file safely: {type(exc).__name__}") from exc

    if ext == ".docx":
        if not zipfile.is_zipfile(BytesIO(raw_bytes)):
            raise ValueError("Invalid DOCX file: not a valid Word OOXML archive.")
        try:
            with zipfile.ZipFile(BytesIO(raw_bytes)) as zf:
                if "word/document.xml" not in zf.namelist():
                    raise ValueError("Invalid DOCX structure: missing word/document.xml.")
            doc = DocxDocument(BytesIO(raw_bytes))
            paragraphs = [p.text.strip() for p in doc.paragraphs if p.text.strip()]
            for t_idx, table in enumerate(doc.tables[:MAX_STORED_TABLES], start=1):
                rows_raw = [
                    [" ".join(cell.text.split()).strip() for cell in row.cells]
                    for row in table.rows[:MAX_ROWS]
                ]
                rows_raw = [r for r in rows_raw if any(c for c in r)]
                if len(rows_raw) >= 2:
                    headers = [h or f"Column {i + 1}" for i, h in enumerate(rows_raw[0][:MAX_COLUMNS])]
                    body = [r[: len(headers)] + [""] * max(0, len(headers) - len(r)) for r in rows_raw[1:]]
                    tables.append({"name": f"Table {t_idx}", "headers": headers, "rows": body})
            text = "\n".join(paragraphs)
            if tables:
                table_lines = []
                for t in tables:
                    table_lines.append(f"\n[{t['name']}] " + " | ".join(t["headers"]))
                    for r in t["rows"][:25]:
                        table_lines.append(" | ".join(r))
                text = (text + "\n" + "\n".join(table_lines)).strip()
            return (text or "(Empty DOCX document)")[:MAX_EXTRACTED_TEXT_CHARS], tables
        except ValueError:
            raise
        except Exception as exc:
            raise ValueError(f"Could not parse DOCX file safely: {type(exc).__name__}") from exc

    if ext == ".xlsx":
        if not zipfile.is_zipfile(BytesIO(raw_bytes)):
            raise ValueError("Invalid XLSX file: not a valid Excel OOXML archive.")
        try:
            with zipfile.ZipFile(BytesIO(raw_bytes)) as zf:
                if "xl/workbook.xml" not in zf.namelist():
                    raise ValueError("Invalid XLSX structure: missing xl/workbook.xml.")
            wb = openpyxl.load_workbook(BytesIO(raw_bytes), read_only=True, data_only=True)
            try:
                text_parts: list[str] = []
                for sheet_name in wb.sheetnames[:MAX_STORED_TABLES]:
                    ws = wb[sheet_name]
                    rows_raw: list[list[str]] = []
                    for row in ws.iter_rows(values_only=True):
                        str_row = ["" if v is None else " ".join(str(v).split()).strip() for v in row[:MAX_COLUMNS]]
                        if any(str_row):
                            rows_raw.append(str_row)
                        if len(rows_raw) >= MAX_ROWS:
                            break
                    if rows_raw:
                        headers = [h or f"Column {i + 1}" for i, h in enumerate(rows_raw[0])]
                        body = [r[: len(headers)] + [""] * max(0, len(headers) - len(r)) for r in rows_raw[1:]]
                        tables.append({"name": sheet_name[:31], "headers": headers, "rows": body})
                        text_parts.append(f"[{sheet_name}] " + " | ".join(headers))
                        for r in body[:30]:
                            text_parts.append(" | ".join(r))
                combined = "\n".join(text_parts) or "(Empty XLSX workbook)"
                return combined[:MAX_EXTRACTED_TEXT_CHARS], tables
            finally:
                wb.close()
        except ValueError:
            raise
        except Exception as exc:
            raise ValueError(f"Could not parse XLSX file safely: {type(exc).__name__}") from exc

    if ext == ".csv":
        decoded = _decode_text_bytes(raw_bytes)
        reader = csv.reader(StringIO(decoded))
        rows_raw: list[list[str]] = []
        for row in reader:
            cleaned_row = [" ".join(c.split()).strip() for c in row[:MAX_COLUMNS]]
            if any(cleaned_row):
                rows_raw.append(cleaned_row)
            if len(rows_raw) >= MAX_ROWS:
                break
        if rows_raw:
            headers = [h or f"Column {i + 1}" for i, h in enumerate(rows_raw[0])]
            body = [r[: len(headers)] + [""] * max(0, len(headers) - len(r)) for r in rows_raw[1:]]
            tables.append({"name": "CSV Data", "headers": headers, "rows": body})
        return decoded[:MAX_EXTRACTED_TEXT_CHARS], tables

    # .txt
    decoded = _decode_text_bytes(raw_bytes)
    return decoded[:MAX_EXTRACTED_TEXT_CHARS], tables


def summarize_document_content(
    *,
    filename: str,
    extracted_text: str,
    tables: list[dict[str, Any]],
) -> str:
    """Generate a concise summary grounded strictly in extracted document content."""
    if not extracted_text.strip():
        return "Document uploaded with no readable text."

    try:
        base_url, model_name = ensure_ollama_config()
        llm = ChatOllama(model=model_name, base_url=base_url, temperature=0.1, num_predict=512)
        prompt = json.dumps(
            {
                "filename": filename,
                "table_count": len(tables),
                "content_excerpt": extracted_text[:6000],
            },
            ensure_ascii=False,
        )
        res = llm.invoke(
            [
                SystemMessage(
                    content=(
                        "You are AgentX's Document Summarizer. "
                        "Summarize the uploaded document concisely in 2-4 sentences using ONLY facts explicitly written in the document. "
                        "Write in plain, professional language. Do not invent information."
                    )
                ),
                HumanMessage(content=prompt),
            ]
        )
        summary = (res.content if isinstance(res.content, str) else str(res.content)).strip()
        if summary:
            return summary[:1500]
    except Exception as exc:
        logger.warning("Document summary fallback used (%s).", type(exc).__name__)

    preview = " ".join(extracted_text.split())[:350]
    return f"Extracted {len(extracted_text)} characters and {len(tables)} table(s). Preview: {preview}"


def upload_and_process_document(
    db: Session,
    *,
    user_id: int,
    original_filename: str,
    raw_bytes: bytes,
) -> UploadedDocument:
    """Validate, store privately per-user, extract, summarize, and record an uploaded document."""
    safe_name, ext = _sanitize_original_filename(original_filename)
    extracted_text, tables = _validate_and_extract(raw_bytes, ext)

    user_dir = get_user_documents_dir(user_id)
    stored_filename = f"doc_{uuid4().hex[:12]}{ext}"
    relative_path = f"user_{user_id}/{stored_filename}"
    target_path = (DOCUMENTS_ROOT / relative_path).resolve()
    if not target_path.is_relative_to(user_dir):
        raise ValueError("Unsafe storage path rejected.")

    target_path.write_bytes(raw_bytes)
    try:
        summary = summarize_document_content(
            filename=safe_name,
            extracted_text=extracted_text,
            tables=tables,
        )
        doc = UploadedDocument(
            user_id=user_id,
            original_filename=safe_name,
            relative_path=relative_path,
            file_type=ext.lstrip("."),
            file_size_bytes=len(raw_bytes),
            summary=summary,
            extracted_text=extracted_text,
            structured_tables=tables,
        )
        db.add(doc)
        db.commit()
        db.refresh(doc)
        logger.info(
            "Stored document id=%s (type=%s, bytes=%d, tables=%d) for user_id=%s.",
            doc.id,
            doc.file_type,
            doc.file_size_bytes,
            len(tables),
            user_id,
        )
        return doc
    except Exception:
        db.rollback()
        if target_path.exists():
            try:
                target_path.unlink()
            except OSError:
                pass
        raise


def list_user_documents(db: Session, user_id: int) -> list[UploadedDocument]:
    """Return documents owned strictly by `user_id`."""
    return (
        db.query(UploadedDocument)
        .filter(UploadedDocument.user_id == user_id)
        .order_by(UploadedDocument.created_at.desc(), UploadedDocument.id.desc())
        .all()
    )


def get_user_document(
    db: Session,
    user_id: int,
    doc_id: int,
) -> UploadedDocument | None:
    """Return one document only if owned by `user_id`."""
    return (
        db.query(UploadedDocument)
        .filter(
            UploadedDocument.id == doc_id,
            UploadedDocument.user_id == user_id,
        )
        .first()
    )


def answer_document_question(
    doc: UploadedDocument,
    question: str,
) -> str:
    """Answer a user question grounded strictly in the uploaded document text."""
    base_url, model_name = ensure_ollama_config()
    llm = ChatOllama(model=model_name, base_url=base_url, temperature=0.1, num_predict=768)

    payload = json.dumps(
        {
            "filename": doc.original_filename,
            "file_type": doc.file_type,
            "question": question.strip(),
            "document_text": (doc.extracted_text or "")[:12000],
            "tables_preview": (doc.structured_tables or [])[:4],
        },
        ensure_ascii=False,
    )
    res = llm.invoke(
        [
            SystemMessage(
                content=(
                    "You are AgentX's Document Q&A Assistant. Answer the question using ONLY the provided `document_text` and `tables_preview`. "
                    "Write in plain, professional language. If the answer is not in the document, say so honestly. "
                    "Never invent details or reveal secrets."
                )
            ),
            HumanMessage(content=payload),
        ]
    )
    return (res.content if isinstance(res.content, str) else str(res.content)).strip()


def export_document_to_excel(
    db: Session,
    *,
    doc: UploadedDocument,
    user_id: int,
    task_id: int | None = None,
) -> dict[str, Any]:
    """
    Generate a formatted `.xlsx` workbook from the document's extracted tables
    (or extracted summary/text lines when no table was present), reusing
    the existing `generate_excel_report` service.
    """
    tables = list(doc.structured_tables or [])
    if tables and tables[0].get("headers") and tables[0].get("rows"):
        primary = tables[0]
        report_input = ExcelReportInput(
            title=f"Document Export - {doc.original_filename}"[:180],
            sheet_name=(primary.get("name") or "Document Data")[:31],
            headers=primary["headers"],
            rows=primary["rows"],
        )
    else:
        lines = [
            " ".join(line.split()).strip()
            for line in (doc.extracted_text or "").splitlines()
            if line.strip()
        ]
        if not lines:
            raise ValueError("Document does not contain extractable rows or text to export.")
        rows = [
            [idx, doc.original_filename, line[:500]]
            for idx, line in enumerate(lines[:MAX_ROWS], start=1)
        ]
        report_input = ExcelReportInput(
            title=f"Document Export - {doc.original_filename}"[:180],
            sheet_name="Extracted Content",
            headers=["Line", "Source Document", "Extracted Content"],
            rows=rows,
        )

    effective_task_id = task_id or 0
    meta = generate_excel_report(
        user_id=user_id,
        task_id=effective_task_id,
        report_input=report_input,
    )
    if task_id is not None:
        report_row = Report(
            user_id=user_id,
            task_id=task_id,
            title=meta["title"],
            filename=meta["filename"],
            relative_path=meta["relative_path"],
            row_count=meta["row_count"],
            column_count=meta["column_count"],
        )
        db.add(report_row)
        db.commit()
        db.refresh(report_row)
        meta["report_id"] = report_row.id
    return meta


def delete_user_document(db: Session, user_id: int, doc_id: int) -> bool:
    """Delete an uploaded document owned by `user_id` and its private file on disk."""
    doc = get_user_document(db, user_id, doc_id)
    if doc is None:
        return False

    try:
        file_path = resolve_document_file_path(user_id, doc.relative_path)
        if file_path.exists() and file_path.is_file():
            file_path.unlink()
    except Exception:
        pass

    db.delete(doc)
    db.commit()
    return True
