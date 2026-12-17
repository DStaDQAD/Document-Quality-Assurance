"""
Fact-Checking PoC: Text-to-SQL pipeline + LLM-as-a-Judge.

POST /api/verify-claim
    Request : {"claim": "<text claim>"}
    Response: {"status": "Entailed" | "Refuted" | "Inconclusive", "sql_query_used": "...", "reasoning": "..."}

POST /api/verify-document
    Request : {"document": "<long-form text>"}
    Response: per-claim verdicts plus a short aggregate summary, e.g.
        {
          "total_claims": 4,
          "entailed_count": 1, "refuted_count": 1, "inconclusive_count": 1, "error_count": 1,
          "summary": "4 claim(s) extracted: 1 entailed, 1 refuted, 1 inconclusive, 1 could not be verified due to a pipeline error.",
          "results": [
            {"claim": "...", "status": "Entailed", "sql_query_used": "...", "reasoning": "..."},
            ...
          ]
        }

POST /api/verify-document-pdf
    Request : multipart/form-data, field "file" = a digital PDF (must have a real text layer;
               scanned/image-only PDFs are not supported - no OCR).
    Response: same shape as /api/verify-document.

POST /api/upload-excel-source  --  DISABLED, route commented out (see the note above its code)
    Parsed a .xlsx workbook (style-aware header/aggregate detection - see excel_ingestion.py)
    and wrote it into the same database the other endpoints query, under a long/tidy
    `excel_facts` table. Turned off because it had no access control and whoever can call it
    controls what "ground truth" later fact-checks are compared against. The everyday
    PDF+Excel flow (/api/verify-paired) never touches this database.

GET /api/tables
    Response: {"tables": ["excel_facts", "indikator_ekonomi", "neraca_dagang"]}
    Lists every table in the database, so the UI's "Lihat Data" tab can browse raw ground-truth
    data - including rows ingested from Excel uploads - without going through SQL.

GET /api/tables/{table_name}?limit=200&offset=0
    Response: {"table": "...", "columns": [...], "rows": [[...], ...], "total_rows": N,
               "limit": 200, "offset": 0}
    Returns a page of raw rows for one table. `table_name` is validated against `/api/tables`'
    own list before being interpolated into SQL (SQLite has no parameterized identifiers).

Pipeline:
    1. Claim extraction - an LLM call pulls out atomic, checkable claims about data tracked in the
                       database from a free-text document (verify-document only).
    2. Text-to-SQL  - a single LLM call translates each claim into one SQL query (given the full
                       DB schema), executes it against a READ-ONLY SQLite connection, and returns
                       the data. Retries once with the error fed back if the query fails.
    3. LLM-as-a-Judge - a second LLM call compares the claim against the actual retrieved data
                       and issues a structured Entailed/Refuted verdict.
"""

import asyncio
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import tempfile
import time
from collections import OrderedDict
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from typing import Any, AsyncIterator, Callable, Dict, List, Optional, Tuple

from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from langchain_core.callbacks import UsageMetadataCallbackHandler
from fastapi.responses import (
    FileResponse,
    JSONResponse,
    PlainTextResponse,
    StreamingResponse,
)

from pydantic import BaseModel

import check_history
import team_settings
from db import DB_PATH, fetch_table_rows, get_readonly_db, list_tables
from excel_parser_bi import list_sheet_names
from excel_ingestion import ingest_bytes
from llm_provider import get_llm, get_review_llm, get_vision_llm
from perf_log import StageTimer, log_perf, usage_totals
from orchestrator import verify_document
from paired_verifier import verify_paired
from pdf_table_extraction import PdfTable, detect_number_format_mix, extract_tables_from_pdf, extract_tables_natively
from pdf_extraction import (
    MIN_USEFUL_CHARS,
    extract_narrative_text,
    extract_text_from_pdf,
    extract_text_from_pdf_vision_async,
)
from schemas import (
    CheckHistoryListResponse,
    CheckSummary,
    ClaimRequest,
    CoverageGap,
    DocumentRequest,
    FactVerificationResult,
    HistoryFacetRequest,
    HistoryFacetResponse,
    HistoryFacetValue,
    HistoryQuery,
    NumberFormatNotice,
    PairedVerificationResponse,
    TableDataResponse,
    TableListResponse,
    TranslationCheckResponse,
    TranslationCheckSummary,
    TranslationHistoryListResponse,
    UploadExcelSourceResponse,
    VerifyClaimResponse,
    VerifyDocumentResponse,
)
from translation_llm import check_translation_llm
import app_users
from chart_images import pdf_charts, word_charts
from table_typos import TableWords, check_table_typos, merge_typos, pdf_table_words, word_table_words
from typo_checker import check_typos
from verifier import build_judge_chain, build_sql_chain, verify_claim
from word_extraction import WordDocument, is_legacy_word_document, is_word_document, read_word_document
from document_checks import chart_titles

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("fact-checker")
check_history.warn_if_ephemeral()

_PAGE_MARKER_RE = re.compile(r'\[== Halaman \d+ ==\]')

# A provider's error can carry its whole JSON body; the reader needs the status and the gist.
_GAP_REASON_MAX_CHARS = 240

# Transcribed tables per PDF, keyed by content. The UI verifies several PDFs one request at a
# time and sends the others along as references, so without this every PDF's tables would be
# read once per PDF in the run — on a scanned report, a vision call per page each time.
# Small and in-process: it only has to outlive one run, never a restart.
_PDF_TABLE_CACHE: "OrderedDict[Tuple[str, bool], List[PdfTable]]" = OrderedDict()
_PDF_TABLE_CACHE_SIZE = 8


def _own_tables_for_typos(word: Optional[WordDocument], pdf_bytes: bytes,
                          already_read: List[PdfTable]) -> List[TableWords]:
    """The words of the document's own tables for the typo check: what each picture table of a Word
    file prints, or a PDF's tables as read for the check, else as the native text-layer reader
    finds them (no model, no cost). A scanned PDF has no text layer, so its tables are not checked."""
    if word is not None:
        return word_table_words(word.table_texts)
    if already_read:
        return pdf_table_words(already_read)
    tables, _answered, _pages = extract_tables_natively(pdf_bytes)
    return pdf_table_words(tables)


async def _tables_of(
    pdf_bytes: bytes,
    vision_llm,
    on_progress: Optional[Callable[[int, int], None]] = None,
) -> List[PdfTable]:
    """extract_tables_from_pdf, remembered per PDF content. Without a vision model fewer pages
    can be read, so that result is kept apart from the full one."""
    # A Word reference (the cross-file rule sends every other upload) is read without a model.
    if is_word_document(pdf_bytes):
        return read_word_document(pdf_bytes).tables
    key = (hashlib.sha256(pdf_bytes).hexdigest(), vision_llm is not None)
    if key in _PDF_TABLE_CACHE:
        _PDF_TABLE_CACHE.move_to_end(key)
        return _PDF_TABLE_CACHE[key]
    tables = await extract_tables_from_pdf(pdf_bytes, vision_llm, on_progress=on_progress)
    _PDF_TABLE_CACHE[key] = tables
    while len(_PDF_TABLE_CACHE) > _PDF_TABLE_CACHE_SIZE:
        _PDF_TABLE_CACHE.popitem(last=False)
    return tables

app = FastAPI(
    title="Fact-Checker PoC",
    description="Text-to-SQL + LLM-as-a-Judge fact-checking pipeline over a structured statistical database.",
)

# --- Access control (cookie session, login overlay lives in the shell) -----
# Only the data APIs require a session; the app shell (index.html) is served
# openly so the frontend can render the real UI *blurred* behind a login card
# and reveal it in place once the user logs in (no page redirect). Credentials
# come from the environment (APP_USERNAME / APP_PASSWORD) - never hard-code
# them, since this repo is public. If either is unset, auth is OFF (handy for
# local dev and tests); set both as Secrets on the host to enable it in prod.
#
# /api/login sets a signed, HttpOnly session cookie; the middleware then lets
# /api/* calls through only if that cookie is present and valid (else 401).
# The shell, /health, and the auth endpoints themselves stay open.
SESSION_COOKIE = "dqa_session"
SESSION_MAX_AGE = 12 * 3600  # re-login required after 12 hours
_OPEN_API_PATHS = {"/api/auth-status", "/api/login", "/api/logout"}


def _auth_enabled() -> bool:
    return bool(os.getenv("APP_USERNAME") and os.getenv("APP_PASSWORD"))


def _ai_review_enabled() -> bool:
    """AI_REVIEW=1/on/true runs the Tinjauan AI stage (ai_review.py). Off unless set: it adds an
    LLM call to every check, so it is opted into, not out of."""
    return os.getenv("AI_REVIEW", "").strip().lower() in ("1", "on", "true", "yes")


def _ai_review_new_refuted() -> str:
    """What a Tidak Sesuai found by the AI on a Tidak Cukup Data claim becomes: a flag ("note",
    the default) or the verdict ("verdict"). Anything else falls back to the safe default."""
    value = os.getenv("AI_REVIEW_NEW_REFUTED", "note").strip().lower()
    return value if value in ("note", "verdict") else "note"


def _session_secret() -> bytes:
    """Key used to sign session cookies. Uses SESSION_SECRET if set, otherwise a
    stable value derived from the credentials, so no extra Secret is required
    (changing the password invalidates existing sessions, which is fine)."""
    explicit = os.getenv("SESSION_SECRET")
    if explicit:
        return explicit.encode()
    seed = f"{os.getenv('APP_USERNAME', '')}:{os.getenv('APP_PASSWORD', '')}"
    return hashlib.sha256(seed.encode()).digest()


def _issue_session(user: str) -> str:
    payload = f"{user}:{int(time.time())}"
    sig = hmac.new(_session_secret(), payload.encode(), hashlib.sha256).hexdigest()
    return f"{payload}.{sig}"


def _is_main_user(user: Optional[str]) -> bool:
    return user is not None and user == os.getenv("APP_USERNAME", "")


def _session_user(cookie: str) -> Optional[str]:
    """The account a session cookie was issued to: the main account or a guest still listed in
    APP_USERS (app_users), within SESSION_MAX_AGE; None otherwise."""
    payload, sep, sig = cookie.rpartition(".")
    if not sep:
        return None
    expected = hmac.new(_session_secret(), payload.encode(), hashlib.sha256).hexdigest()
    if not secrets.compare_digest(sig, expected):
        return None
    user, sep, issued = payload.partition(":")
    if not sep or not (_is_main_user(user) or user in app_users.guest_users()):
        return None
    try:
        return user if (time.time() - int(issued)) < SESSION_MAX_AGE else None
    except ValueError:
        return None


def _valid_session(cookie: str) -> bool:
    return _session_user(cookie) is not None


def _account_of(request: Request) -> str:
    """The login this request runs under, stored with a check in the History: "" without the
    login gate."""
    if request is None or not _auth_enabled():
        return ""
    return _session_user(request.cookies.get(SESSION_COOKIE, "")) or ""


def _may_open_settings(user: Optional[str]) -> bool:
    """Pengaturan is the main account's: guests (APP_USERS) use every other page."""
    return not _auth_enabled() or _is_main_user(user)


@app.middleware("http")
async def auth_middleware(request: Request, call_next):
    path = request.url.path
    # Everything except the data APIs is open (the shell page, /health, static,
    # and the auth endpoints). Only gate /api/* that isn't an auth endpoint.
    if not _auth_enabled() or not path.startswith("/api/") or path in _OPEN_API_PATHS:
        return await call_next(request)
    user = _session_user(request.cookies.get(SESSION_COOKIE, ""))
    if user is None:
        return JSONResponse({"detail": "Not authenticated"}, status_code=401)
    # A guest reads GET /api/settings (the Quality Assurance page shows its publications, upload
    # hints and checker names from it) but changes nothing and reads no history of changes.
    reads_page_data = request.method == "GET" and path == "/api/settings"
    if path.startswith("/api/settings") and not reads_page_data and not _may_open_settings(user):
        return JSONResponse({"detail": "Akun ini tidak bisa membuka Pengaturan."}, status_code=403)
    return await call_next(request)
# --------------------------------------------------------------------------

STATIC_DIR = Path(__file__).parent / "static"

# Which build is actually serving. Render injects RENDER_GIT_COMMIT; .git/ is excluded from the
# image (see .dockerignore) so there is nothing else to read a revision from. Reported by
# /health, because "the dashboard says it deployed but the app behaves like the old version" is
# otherwise indistinguishable from a real bug — a deploy whose build failed keeps the previous
# instance live while the newest commit is still what the dashboard shows.
BUILD_ID = os.getenv("RENDER_GIT_COMMIT") or os.getenv("APP_BUILD") or "unknown"


def _ui_checksum() -> str:
    """Short digest of the shell the server would hand out, for comparing against a browser."""
    try:
        return hashlib.sha256((STATIC_DIR / "index.html").read_bytes()).hexdigest()[:12]
    except OSError:
        return "unknown"


@app.get("/")
async def ui_root() -> FileResponse:
    # no-cache means "revalidate before reuse", not "never store": the ETag FileResponse already
    # sends turns the check into a 304 on an unchanged file, so this costs a round trip and
    # nothing else. Without it the browser is free to keep a stale shell after a deploy, and the
    # user sees old JavaScript against a new API with no way to tell why.
    return FileResponse(
        STATIC_DIR / "index.html", headers={"Cache-Control": "no-cache"}
    )


@app.get("/favicon.svg", include_in_schema=False)
async def favicon() -> FileResponse:
    """Browser-tab icon — the sidebar brand logo as a standalone SVG."""
    return FileResponse(STATIC_DIR / "favicon.svg")


@app.get("/api/auth-status")
async def auth_status(request: Request) -> dict:
    """Lets the shell decide whether to show the login overlay. Open endpoint."""
    user = _session_user(request.cookies.get(SESSION_COOKIE, ""))
    authed = (not _auth_enabled()) or user is not None
    main_account = authed and _may_open_settings(user)
    return {"auth_required": _auth_enabled(), "authenticated": authed,
            "settings": main_account, "history_export": main_account,
            "history_import": main_account and check_history.history_import_enabled()}


@app.post("/api/login")
async def api_login(
    request: Request,
    username: str = Form(...),
    password: str = Form(...),
):
    main_ok = (
        _auth_enabled()
        and secrets.compare_digest(username, os.getenv("APP_USERNAME", ""))
        and secrets.compare_digest(password, os.getenv("APP_PASSWORD", ""))
    )
    stored = app_users.guest_users().get(username) if _auth_enabled() and not main_ok else None
    ok = main_ok or (stored is not None and app_users.verify_password(password, stored))
    if not ok:
        return JSONResponse({"ok": False, "detail": "Invalid credentials"}, status_code=401)

    # Behind the host's TLS proxy the internal scheme is http, so trust the
    # forwarded proto to decide the cookie's Secure/SameSite attributes.
    is_https = request.headers.get("x-forwarded-proto", request.url.scheme) == "https"
    # Hugging Face Spaces embeds the app in a cross-site <iframe>, so a SameSite=Lax
    # cookie is withheld on subsequent /api/* requests (login "works" but the next
    # call is 401). SameSite=None lets the cookie ride in that iframe, and it
    # requires Secure. Over plain http (local dev) fall back to Lax without Secure.
    resp = JSONResponse({"ok": True})
    resp.set_cookie(
        SESSION_COOKIE,
        _issue_session(username),
        max_age=SESSION_MAX_AGE,
        httponly=True,
        samesite="none" if is_https else "lax",
        secure=is_https,
    )
    return resp


@app.post("/api/logout")
async def api_logout() -> JSONResponse:
    resp = JSONResponse({"ok": True})
    resp.delete_cookie(SESSION_COOKIE)
    return resp


@app.post("/api/excel-sheets")
async def excel_sheets_endpoint(file: UploadFile = File(...)) -> dict:
    """List the worksheet names in an uploaded .xls/.xlsx file, for the sheet picker."""
    data = await file.read()
    try:
        return {"sheets": list_sheet_names(data)}
    except Exception as exc:
        logger.warning("Could not list sheets for %r: %s", file.filename, exc)
        raise HTTPException(status_code=400, detail=f"Tidak bisa membaca sheet Excel: {exc}") from exc


@app.post("/api/verify-claim", response_model=VerifyClaimResponse)
async def verify_claim_endpoint(payload: ClaimRequest) -> VerifyClaimResponse:
    claim = payload.claim.strip()

    try:
        database = get_readonly_db()
    except FileNotFoundError as exc:
        logger.error("Database file missing: %s", exc)
        raise HTTPException(status_code=500, detail=str(exc)) from exc
    except Exception as exc:  # connection-level failures (corrupt file, locked, etc.)
        logger.exception("Database connection error")
        raise HTTPException(status_code=500, detail=f"Database connection error: {exc}") from exc

    sql_chain = build_sql_chain(get_llm(temperature=0.0))
    judge_chain = build_judge_chain(get_llm(temperature=0.0))

    try:
        return verify_claim(claim, database, sql_chain, judge_chain)
    except Exception as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc


@app.post("/api/verify-document", response_model=VerifyDocumentResponse)
async def verify_document_endpoint(payload: DocumentRequest) -> VerifyDocumentResponse:
    document = payload.document.strip()

    try:
        return verify_document(document)
    except FileNotFoundError as exc:
        logger.error("Database file missing: %s", exc)
        raise HTTPException(status_code=500, detail=str(exc)) from exc
    except Exception as exc:
        logger.exception("Document verification pipeline failed")
        raise HTTPException(status_code=502, detail=f"Document verification failed: {exc}") from exc


@app.post("/api/verify-document-pdf", response_model=VerifyDocumentResponse)
async def verify_document_pdf_endpoint(file: UploadFile = File(...)) -> VerifyDocumentResponse:
    pdf_bytes = await file.read()

    try:
        document = extract_text_from_pdf(pdf_bytes)
    except Exception as exc:
        logger.warning("PDF text extraction failed for upload %r: %s", file.filename, exc)
        raise HTTPException(status_code=400, detail=f"Could not read PDF: {exc}") from exc

    content_chars = len(_PAGE_MARKER_RE.sub("", document).strip())
    if content_chars < MIN_USEFUL_CHARS:
        logger.warning(
            "PDF upload %r yielded only %d usable chars - no text layer / scanned PDF (no OCR here).",
            file.filename, content_chars,
        )
        raise HTTPException(
            status_code=400,
            detail="No extractable text found in the PDF. Scanned/image-only PDFs are not "
                   "supported by this endpoint (no OCR).",
        )

    try:
        return verify_document(document)
    except FileNotFoundError as exc:
        logger.error("Database file missing: %s", exc)
        raise HTTPException(status_code=500, detail=str(exc)) from exc
    except Exception as exc:
        logger.exception("Document verification pipeline failed")
        raise HTTPException(status_code=502, detail=f"Document verification failed: {exc}") from exc


@app.post("/api/extract-pdf-text")
async def extract_pdf_text_endpoint(
    file: UploadFile = File(...),
    use_vision: bool = False,
) -> dict:
    """Debug endpoint: extract and return raw text from a PDF without running verification.

    Returns the extracted text plus metadata so you can inspect exactly what the
    pipeline sees before fact extraction begins.

    Query params:
      use_vision=false  (default) — pypdf only, fast, no LLM cost
      use_vision=true   — force vision extraction even if pypdf succeeds
    """
    pdf_bytes = await file.read()
    filename = file.filename or "upload.pdf"

    try:
        text = extract_text_from_pdf(pdf_bytes)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"Gagal baca PDF: {exc}") from exc

    content_chars = len(_PAGE_MARKER_RE.sub("", text).strip())
    page_markers = _PAGE_MARKER_RE.findall(text)
    method = "pypdf"

    needs_vision = use_vision or content_chars < MIN_USEFUL_CHARS
    if needs_vision:
        try:
            vision_llm = get_vision_llm()
        except RuntimeError as exc:
            if content_chars < MIN_USEFUL_CHARS:
                raise HTTPException(status_code=400, detail=f"PDF butuh vision extraction tapi: {exc}") from exc
            vision_llm = None

        if vision_llm is not None:
            try:
                text = await extract_text_from_pdf_vision_async(pdf_bytes, vision_llm)
                content_chars = len(_PAGE_MARKER_RE.sub("", text).strip())
                page_markers = _PAGE_MARKER_RE.findall(text)
                method = f"vision ({type(vision_llm).__name__})"
            except Exception as exc:
                logger.exception("Vision extraction failed for %r", filename)
                raise HTTPException(status_code=502, detail=f"Vision extraction gagal: {exc}") from exc

    return {
        "filename": filename,
        "method": method,
        "page_count": len(page_markers),
        "char_count": content_chars,
        "text": text,
    }


@app.post("/api/extract-pdf-tables")
async def extract_pdf_tables_endpoint(file: UploadFile = File(...)) -> dict:
    """Debug endpoint: return the tables transcribed out of a PDF, without verifying anything.

    The reference values in "internal"/"both" mode are read off the rendered page by a vision
    model, so being able to inspect exactly what it read — before it feeds any verdict — is the
    cheapest way to diagnose a surprising result. Same spirit as /api/extract-pdf-text.
    """
    pdf_bytes = await file.read()

    try:
        vision_llm = get_vision_llm()
    except RuntimeError as exc:
        raise HTTPException(
            status_code=400, detail=f"Transkripsi tabel butuh model vision tapi: {exc}"
        ) from exc

    try:
        tables = await extract_tables_from_pdf(pdf_bytes, vision_llm)
    except Exception as exc:
        logger.exception("PDF table transcription failed for %r", file.filename)
        raise HTTPException(status_code=502, detail=f"Transkripsi tabel gagal: {exc}") from exc

    return {
        "filename": file.filename or "upload.pdf",
        "table_count": len(tables),
        "tables": [
            {
                "page_number": t.page_number,
                "caption": t.caption,
                "unit": t.unit,
                "label": t.label,
                "n_rows": len(t.grid),
                "n_cols": max((len(r) for r in t.grid), default=0),
                "grid": t.grid,
            }
            for t in tables
        ],
    }


# --- DISABLED for shared/multi-division deployment ------------------------
# /api/upload-excel-source writes uploaded workbooks into the shared "ground
# truth" database (excel_facts), i.e. the reference data every later fact-check
# is compared against. With the app exposed to other divisions and no auth,
# any caller could alter that reference data ("data poisoning"), so the
# endpoint is intentionally turned off. The everyday PDF+Excel flow
# (/api/verify-paired) is unaffected - it never touches this DB.
#
# To restore (ideally gate behind an admin-only token first), uncomment below.
# The imports it needs (ingest_bytes, UploadExcelSourceResponse) are kept.
#
# @app.post("/api/upload-excel-source", response_model=UploadExcelSourceResponse)
# async def upload_excel_source_endpoint(file: UploadFile = File(...)) -> UploadExcelSourceResponse:
#     file_bytes = await file.read()
#     filename = file.filename or "upload.xlsx"
#
#     try:
#         summary = ingest_bytes(file_bytes, filename, llm=get_llm(temperature=0.0))
#     except Exception as exc:
#         logger.warning("Excel ingestion failed for upload %r: %s", filename, exc)
#         raise HTTPException(status_code=400, detail=f"Could not ingest Excel file: {exc}") from exc
#
#     return UploadExcelSourceResponse(
#         filename=filename,
#         n_sheets=summary.n_sheets,
#         n_facts=summary.n_facts,
#         auto_aggregate=summary.auto_aggregate,
#         auto_not_aggregate=summary.auto_not_aggregate,
#         llm_escalated=summary.llm_escalated,
#         defaulted=summary.defaulted,
#     )
# --------------------------------------------------------------------------


async def _read_paired_uploads(
    pdf_file: UploadFile,
    excel_file: List[UploadFile],
    sheet_names: str,
    reference_pdf: Optional[List[UploadFile]] = None,
) -> Tuple[bytes, str, List[Tuple[bytes, str, str]], List[Tuple[bytes, str]]]:
    """Drain the multipart uploads into memory up front.

    Both paired endpoints do this before any pipeline work starts. The streaming endpoint
    especially needs it: its response generator runs after the handler returns, by which
    point the request body is no longer safe to read.
    """
    pdf_bytes = await pdf_file.read()
    sheets = [s.strip() for s in sheet_names.split(",") if s.strip()] or ["I.1"]

    excel_sources: List[Tuple[bytes, str, str]] = []
    for i, ef in enumerate(excel_file):
        sheet = sheets[i] if i < len(sheets) else sheets[-1]
        excel_sources.append((await ef.read(), sheet, ef.filename or f"table_{i+1}.xls"))

    references: List[Tuple[bytes, str]] = []
    for i, rf in enumerate(reference_pdf or []):
        references.append((await rf.read(), rf.filename or f"reference_{i+1}.pdf"))

    return pdf_bytes, (pdf_file.filename or "report.pdf"), excel_sources, references


async def _record_in_history(
    response: PairedVerificationResponse,
    *,
    pdf_filename: str,
    file_kind: str,
    mode: str,
    checker_name: str,
    account: str,
    publication: str,
    excel_sources: List[Tuple[bytes, str, str]],
    reference_pdfs: List[Tuple[bytes, str]],
    timer: StageTimer,
    usage_metadata: Optional[Dict[str, Any]],
) -> PairedVerificationResponse:
    """Store a finished check in the shared history and return the response with its id.

    The check already cost minutes and tokens, so the history never fails it: any error is
    logged and the response goes out with history_id None, which the UI reports as "not saved".
    """
    try:
        # Building the summary is inside the try too: odd usage metadata from a provider must
        # cost the history entry, not the finished check.
        tokens_in, tokens_out = usage_totals(usage_metadata)
        summary = CheckSummary(
            filename=pdf_filename,
            file_kind=file_kind,
            checker_name=checker_name,
            account=account,
            publication=publication,
            mode=mode,
            # One workbook is uploaded once per selected sheet; list each file once.
            excel_files=list(dict.fromkeys(name for _, _, name in excel_sources)),
            reference_files=[name for _, name in reference_pdfs],
            n_facts=response.total_facts,
            n_match=response.entailed_count,
            n_mismatch=response.refuted_count,
            n_unverified=response.inconclusive_count,
            n_typos=response.typo_check.total_issues if response.typo_check else 0,
            n_charts=len(response.chart_checks),
            duration_s=timer.total(),
            tokens_in=tokens_in,
            tokens_out=tokens_out,
        )
        check_id = await asyncio.to_thread(
            check_history.save_check, summary, response.model_dump(mode="json")
        )
    except Exception:
        logger.warning("History save failed for %s", pdf_filename, exc_info=True)
        return response
    return response.model_copy(update={"history_id": check_id})


def _unread_tables(word: Optional[WordDocument], mode: str) -> List[str]:
    """The Word report's tables whose content was not read. Against its own tables ("internal",
    "both") every caption the reader could not build a table from; against the Excel only, the
    ones whose picture holds no text (a PNG, a JPEG), whose pointers are judged from the caption."""
    if word is None:
        return []
    if mode in ("internal", "both"):
        return word.unread_tables
    return list(word.unreadable_tables.values())


async def _run_paired_pipeline(
    pdf_bytes: bytes,
    pdf_filename: str,
    excel_sources: List[Tuple[bytes, str, str]],
    emit: Optional[Callable[[Dict[str, Any]], None]] = None,
    mode: str = "excel",
    run_typo_check: bool = True,
    reference_pdfs: Optional[List[Tuple[bytes, str]]] = None,
    check_charts: bool = True,
    checker_name: str = "",
    publication: str = "",
    account: str = "",
) -> PairedVerificationResponse:
    """Run the full verification and return the merged fact + typo response.

    Shared by /api/verify-paired (which discards progress) and /api/verify-paired-stream
    (which forwards it to the client), so the two endpoints can never drift apart.

    `emit` receives stage event dicts (see paired_verifier.ProgressCb). It is only ever
    called from the event loop thread — never from inside asyncio.to_thread — so a caller
    may safely use a non-thread-safe sink such as asyncio.Queue.put_nowait.

    `mode` selects the reference pool: "excel" (uploaded workbooks only), "internal" (tables
    transcribed out of the PDF itself), "both", or "none" (neither). `reference_pdfs` are the
    other PDFs of the run, (bytes, filename) each: their tables are added to any mode as a
    fallback. `run_typo_check=False` skips the spelling/grammar pass and leaves typo_check null.
    `checker_name`, `publication` and `account` (the login) are stored with the check in the
    history (see _record_in_history).
    """
    # Observe every stage event for timing, then forward to the real sink (if any). This
    # single recording callback is passed to both this function's _emit and verify_paired's
    # progress_cb, so excel/extract/compare/typo/pdf are all captured — server-side only,
    # never added to the response or the frontend.
    timer = StageTimer()

    # One handler per request, bound to every model built below, so the log line can
    # report what this document actually cost in tokens. Same observability-only contract
    # as the timings: it never reaches the API response or the frontend.
    usage_handler = UsageMetadataCallbackHandler()
    callbacks = [usage_handler]

    def _record_and_forward(event: Dict[str, Any]) -> None:
        timer.observe(event)
        if emit is not None:
            emit(event)

    def _emit(stage: str, status: str, **extra) -> None:
        _record_and_forward({"type": "stage", "stage": stage, "status": status, **extra})

    vision_llm = None
    try:
        vision_llm = get_vision_llm(callbacks=callbacks)
    except RuntimeError:
        logger.warning("Vision LLM not available (GOOGLE_API_KEY missing); vision fallback disabled.")

    # Pages the model failed on while the rest of the document succeeded. The stages report them
    # through callbacks and they ride along on the response, so the counts are never read as
    # covering pages nobody checked.
    coverage_gaps: List[CoverageGap] = []

    def _gap_recorder(stage: str) -> Callable[[List[int], Any], None]:
        def _record(pages: List[int], error: Any) -> None:
            reason = str(error)
            if len(reason) > _GAP_REASON_MAX_CHARS:
                reason = reason[:_GAP_REASON_MAX_CHARS].rstrip() + "…"
            coverage_gaps.append(CoverageGap(stage=stage, pages=sorted(pages), reason=reason))
        return _record

    if is_legacy_word_document(pdf_filename):
        raise ValueError(
            "File Word format lama (.doc) belum didukung. Buka di Word, simpan sebagai .docx, "
            "lalu unggah lagi."
        )
    # A Word report carries its narrative and its tables as text: no vision pass, no pages.
    broken_word = ValueError("File Word ini rusak atau tidak bisa dibuka. Buka di Word, simpan "
                             "ulang sebagai .docx, lalu unggah lagi.")
    word = None
    if is_word_document(pdf_bytes):
        try:
            word = read_word_document(pdf_bytes)
        except Exception as exc:
            raise broken_word from exc
    elif pdf_filename.lower().endswith((".docx", ".docm")):
        raise broken_word

    # Extract the narrative text once and share it between fact-verification and the
    # typo/grammar check — the vision fallback is an LLM call, so re-extracting per
    # consumer would double its cost and rate-limit exposure for no benefit.
    _emit("pdf", "running", detail=pdf_filename)
    if word is not None:
        narrative_text = word.narrative_text
    else:
        # The text model tidies the text layer's split words and numbers ("Ju li", "Rp10. 448 ,1")
        # under a lock that lets it move only spaces (pdf_tidy).
        try:
            tidy_llm = get_llm(temperature=0.0, callbacks=callbacks)
        except Exception:
            logger.warning("Model teks tidak tersedia; teks PDF tidak dirapikan", exc_info=True)
            tidy_llm = None
        narrative_text = await extract_narrative_text(
            pdf_bytes, vision_llm, on_vision_gap=_gap_recorder("pdf"), text_llm=tidy_llm
        )
    n_pages = len(_PAGE_MARKER_RE.findall(narrative_text))
    n_chars = len(_PAGE_MARKER_RE.sub("", narrative_text).strip())
    where = "dokumen Word" if word is not None else f"{n_pages} halaman"
    _emit("pdf", "done", detail=f"{where} · {n_chars:,} karakter".replace(",", "."))

    # Transcribe the PDF's own tables when they are part of the reference pool. Sequential
    # rather than gathered with the narrative pass: both share the vision provider's semaphore
    # and rate-limit budget, so overlapping them buys little and makes progress illegible.
    pdf_tables: List[PdfTable] = []
    number_format_mix = None
    if mode in ("internal", "both"):
        _emit("tables", "running")

        def _on_table_progress(done: int, total: int) -> None:
            _emit("tables", "running", current=done, total=total, detail=f"{total} panggilan")

        # A vision model is not a precondition: on a digital report the text-layer reader
        # answers every page on its own (see extract_tables_from_pdf). Only when that reader
        # comes back empty-handed does the missing key actually cost the user anything, so
        # that is where the refusal belongs.
        if word is not None:
            pdf_tables = word.tables
            # In "both" the uploaded Excel still answers; only "internal" has nothing left.
            if not pdf_tables and mode == "internal":
                raise ValueError(
                    "Tidak ada tabel yang bisa dibaca dari dokumen Word ini. Tabel perlu ditempel "
                    "sebagai gambar EMF dari Excel dengan judul 'Tabel N.' atau 'Lampiran N.' "
                    "tepat di atasnya. " + "; ".join(word.unread_tables)
                )
        else:
            pdf_tables = await _tables_of(pdf_bytes, vision_llm, on_progress=_on_table_progress)
            if not pdf_tables and vision_llm is None:
                raise ValueError(
                    "Tidak ada tabel yang bisa dibaca dari lapisan teks PDF ini, dan mode tabel "
                    "internal tidak dapat memindai halamannya karena GOOGLE_API_KEY belum diatur."
                )
        # Only the empty case is reported here; when tables were found, verify_paired closes the
        # stage with a detail that names each one's parser (see its "tables" done event).
        if not pdf_tables:
            _emit("tables", "done", detail="Tidak ada tabel terbaca di dalam PDF")

        # Cheap (one text-layer read, no LLM) and only meaningful for the tables just read, so
        # it rides along with them rather than running for every document. A PDF property only.
        if word is None:
            number_format_mix = await asyncio.to_thread(detect_number_format_mix, pdf_bytes)

    # The other PDFs' tables, read the same way (and from the same cache) as this one's own.
    reference_tables: List[Tuple[str, List[PdfTable]]] = []
    if reference_pdfs:
        for i, (reference_bytes, reference_name) in enumerate(reference_pdfs, 1):
            _emit("reftables", "running", current=i - 1, total=len(reference_pdfs),
                  detail=reference_name)
            reference_tables.append((reference_name, await _tables_of(reference_bytes, vision_llm)))
        n_reference_tables = sum(len(tables) for _, tables in reference_tables)
        detail = f"{n_reference_tables} tabel dari {len(reference_pdfs)} PDF lain"
        if n_reference_tables == 0 and vision_llm is None:
            detail += " · tanpa model vision, hanya halaman dengan lapisan teks yang dibaca"
        _emit("reftables", "done", detail=detail)

    # The typo/grammar escalation call goes to the main model, like every other text call. It
    # used to prefer the vision model (Gemini) over the Groq text model of the time; on Render
    # that left it on a second key and credit, and when that call failed every ambiguous
    # candidate was dropped in silence: NPI Tw II-2026 R2_salah (2026-11-05) came back with 0
    # typos and missed a planted "internasonal" that DeepSeek finds.
    typo_llm = get_llm(temperature=0.0, callbacks=callbacks)

    async def _run_typo_check():
        # check_typos is sync (dictionary pass + one batched LLM call), so it goes to a
        # thread. The stage events are emitted from HERE, on the event loop, rather than
        # from inside the thread, keeping the emit contract single-threaded.
        _emit("typo", "running")
        result = await asyncio.to_thread(check_typos, narrative_text, typo_llm)
        # The document's own tables too: their captions, headers and row names (never numbers),
        # which the narrative never carries. A failure here never costs the narrative's result.
        try:
            tables = await asyncio.to_thread(_own_tables_for_typos, word, pdf_bytes, pdf_tables)
            table_issues = await asyncio.to_thread(check_table_typos, tables, typo_llm)
            result = merge_typos(result, table_issues)
        except Exception:
            logger.warning("Cek typo tabel dokumen gagal; hanya narasi yang diperiksa", exc_info=True)
        _emit("typo", "done", detail=result.summary)
        return result

    async def _maybe_typo_check():
        return await _run_typo_check() if run_typo_check else None

    # The document's charts, as pictures (Word pictures after "Grafik N", EMF drawn by emf_render;
    # PDF regions; scanned PDF pages for the model to locate charts on). Checked inside strict.
    charts: list = []
    scanned: list = []
    if check_charts:
        try:
            if word is not None:
                charts = await asyncio.to_thread(word_charts, pdf_bytes)
            else:
                charts, scanned = await asyncio.to_thread(pdf_charts, pdf_bytes)
        except Exception:
            logger.warning("Grafik dokumen tidak bisa dibaca; cek grafik dilewati", exc_info=True)

    # Fact verification and the typo/grammar check both only depend on narrative_text,
    # so run them concurrently to overlap their LLM round-trips instead of waiting for
    # the whole fact check to finish before the (single-call) typo pass even starts.
    fact_result, typo_result = await asyncio.gather(
        verify_paired(
            narrative_text=narrative_text,
            excel_sources=excel_sources,
            llm=get_llm(temperature=0.0, callbacks=callbacks),
            pdf_filename=pdf_filename,
            vision_llm=vision_llm,
            progress_cb=_record_and_forward,
            pdf_tables=pdf_tables,
            mode=mode,
            on_extract_gap=_gap_recorder("extract"),
            reference_tables=reference_tables,
            publication=publication,
            review_llm=(get_review_llm(callbacks=callbacks) if _ai_review_enabled() else None),
            review_new_refuted=_ai_review_new_refuted(),
            table_texts=word.table_texts if word is not None else None,
            unreadable_tables=word.unreadable_tables if word is not None else None,
            charts=charts,
            scanned=scanned,
        ),
        _maybe_typo_check(),
    )

    # Server-side timing + token cost → one readable app-log line (never the response/frontend).
    log_perf(
        pdf_filename=pdf_filename,
        n_pages=n_pages,
        n_facts=fact_result.total_facts,
        n_excel_sources=(len(excel_sources) + len(pdf_tables)
                         + sum(len(tables) for _, tables in reference_tables)),
        timer=timer,
        usage_metadata=usage_handler.usage_metadata,
    )
    notice = (
        NumberFormatNotice(
            dominant=number_format_mix.dominant,
            minority=number_format_mix.minority,
            pages=number_format_mix.pages,
        )
        if number_format_mix is not None else None
    )
    if word is not None:
        # The narrative's block markers are not pages; a "Hal. 3" badge would send the reader to
        # the wrong place in the document.
        fact_result = fact_result.model_copy(update={"results": [
            r.model_copy(update={"page_number": None}) for r in fact_result.results]})
        if typo_result is not None:
            typo_result = typo_result.model_copy(update={"issues": [
                i.model_copy(update={"page_number": None}) for i in typo_result.issues]})
        # Same for a failed extraction chunk: its "page" is a block number (the UI then says
        # "sebagian teks" instead of naming a page).
        coverage_gaps = [g.model_copy(update={"pages": []}) for g in coverage_gaps]
    response = fact_result.model_copy(update={
        "typo_check": typo_result,
        "number_format_notice": notice,
        "coverage_gaps": coverage_gaps,
        "unread_tables": _unread_tables(word, mode),
        "charts_title_only": len(chart_titles(word.narrative_text)) if word is not None else 0,
        "charts_checked": check_charts,
    })
    return await _record_in_history(
        response,
        pdf_filename=pdf_filename,
        file_kind="docx" if word is not None else "pdf",
        mode=mode,
        checker_name=checker_name,
        account=account,
        publication=publication,
        excel_sources=excel_sources,
        reference_pdfs=reference_pdfs or [],
        timer=timer,
        usage_metadata=usage_handler.usage_metadata,
    )


_VERIFICATION_MODES = ("excel", "internal", "both", "none")


def _validate_mode(
    mode: str,
    excel_sources: List[Tuple[bytes, str, str]],
    reference_pdfs: Optional[List[Tuple[bytes, str]]] = None,
) -> None:
    """Reject an unusable mode/upload combination with a 400 before any pipeline work starts.

    Called from both paired endpoints while the HTTP status is still negotiable — the streaming
    endpoint cannot report a 400 once its 200 and headers have been flushed.
    """
    if mode not in _VERIFICATION_MODES:
        raise HTTPException(
            status_code=400,
            detail=f"Mode '{mode}' tidak dikenal. Pilih salah satu: {', '.join(_VERIFICATION_MODES)}.",
        )
    if mode in ("excel", "both") and not excel_sources:
        raise HTTPException(
            status_code=400,
            detail=(
                "Mode ini memerlukan minimal satu file Excel. Gunakan mode 'internal' untuk "
                "memverifikasi klaim hanya terhadap tabel di dalam PDF."
            ),
        )
    if mode == "none" and not reference_pdfs:
        raise HTTPException(
            status_code=400,
            detail=(
                "Mode 'none' hanya membandingkan dengan tabel di PDF lain, jadi memerlukan "
                "minimal satu file reference_pdf."
            ),
        )


@app.post("/api/verify-paired", response_model=PairedVerificationResponse)
async def verify_paired_endpoint(
    pdf_file: UploadFile = File(..., description="PDF report to verify."),
    excel_file: List[UploadFile] = File(default=[], description="Zero or more .xls/.xlsx statistical tables."),
    sheet_names: str = "I.1",
    mode: str = "excel",
    run_typo_check: bool = True,
    check_charts: bool = True,
    reference_pdf: List[UploadFile] = File(
        default=[], description="The other PDFs of the run; their tables are a fallback reference."
    ),
    checker_name: str = "",
    publication: str = "",
    request: Request = None,
) -> PairedVerificationResponse:
    """Verify all quantitative claims in a PDF report against a pool of reference tables.

    No SQL is generated — comparisons are direct lookups into the parsed tables. Claims are
    checked against every source that can resolve them; the closest label match produces the
    verdict, and sources that contradict each other are reported as a conflict.

    sheet_names: comma-separated sheet names, one per Excel file (e.g. "I.1,II.1").
    If fewer sheet names than files are provided, the last sheet name is reused for remaining files.

    mode: "excel" (uploaded workbooks only — the default), "internal" (tables transcribed out of
    the PDF itself, no Excel required), "both", or "none" (only reference_pdf's tables).

    reference_pdf: zero or more OTHER reports. Their tables answer a claim only when the PDF's own
    tables and the Excel cannot, and otherwise flag a differing figure as a "cross_pdf" conflict.

    run_typo_check: set false to skip the spelling/grammar pass (typo_check comes back null).

    check_charts: set false to skip the chart check (on by default). On, every chart of the
    document is read by the model: its printed labels are judged against the tables, its drawing
    against the tables' series (chart_checks); the choice is kept in charts_checked.

    checker_name: optional; stored with the check in the history (GET /api/history).

    publication: optional publication type ("sk", "uang-primer-m0", ...; see
    check_history.PUBLICATIONS), stored with the check in the history. Unknown values are dropped.

    Returns the whole response in one shot. For live progress during the (typically 40s+)
    run, use /api/verify-paired-stream instead — same inputs, same final payload.
    """
    pdf_bytes, pdf_name, excel_sources, references = await _read_paired_uploads(
        pdf_file, excel_file, sheet_names, reference_pdf
    )
    _validate_mode(mode, excel_sources, references)

    try:
        return await _run_paired_pipeline(
            pdf_bytes, pdf_name, excel_sources, mode=mode, run_typo_check=run_typo_check,
            reference_pdfs=references, check_charts=check_charts, checker_name=checker_name,
            publication=publication, account=_account_of(request),
        )
    except Exception as exc:
        logger.exception("Paired verification failed")
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/verify-paired-stream")
async def verify_paired_stream_endpoint(
    pdf_file: UploadFile = File(..., description="PDF report to verify."),
    excel_file: List[UploadFile] = File(default=[], description="Zero or more .xls/.xlsx statistical tables."),
    sheet_names: str = "I.1",
    mode: str = "excel",
    run_typo_check: bool = True,
    check_charts: bool = True,
    reference_pdf: List[UploadFile] = File(
        default=[], description="The other PDFs of the run; their tables are a fallback reference."
    ),
    checker_name: str = "",
    publication: str = "",
    request: Request = None,
) -> StreamingResponse:
    """Same as /api/verify-paired, but streams progress while the pipeline runs.

    checker_name, publication: optional; stored with the check in the history (GET /api/history).

    The response is NDJSON (one JSON object per line), not SSE: the request is a multipart
    upload, which EventSource cannot send, and the browser reads this fine via fetch() +
    response.body.getReader(). Lines are one of:
        {"type": "stage",  "stage": "extract", "status": "running", "current": 2, "total": 3,
         "detail": "3 bagian teks"}
        {"type": "result", "data": {...}}    # the PairedVerificationResponse payload
        {"type": "error",  "detail": "..."}

    Failures arrive as a terminal "error" line rather than an HTTP error status: by the time
    the pipeline runs, the 200 and its headers have already been flushed to the client.
    """
    pdf_bytes, pdf_name, excel_sources, references = await _read_paired_uploads(
        pdf_file, excel_file, sheet_names, reference_pdf
    )
    _validate_mode(mode, excel_sources, references)
    account = _account_of(request)

    async def event_stream() -> AsyncIterator[str]:
        queue: asyncio.Queue = asyncio.Queue()
        done_sentinel = object()

        async def run() -> PairedVerificationResponse:
            try:
                return await _run_paired_pipeline(
                    pdf_bytes, pdf_name, excel_sources, emit=queue.put_nowait,
                    mode=mode, run_typo_check=run_typo_check, reference_pdfs=references,
                    check_charts=check_charts,
                    checker_name=checker_name,
                    publication=publication,
                    account=account,
                )
            finally:
                # Unblocks the drain loop below on success AND on failure; the exception
                # itself is re-raised by the `await task` that follows.
                queue.put_nowait(done_sentinel)

        task = asyncio.create_task(run())

        # Starlette cancels this generator when the client disconnects (the UI's Batalkan
        # button aborts the fetch). The pipeline is a separate task, so it has to be cancelled
        # explicitly or it runs on — still calling the LLM — for a reader who has gone. Work
        # already inside asyncio.to_thread finishes that one call; no later stage starts.
        try:
            while True:
                event = await queue.get()
                if event is done_sentinel:
                    break
                yield json.dumps(event, ensure_ascii=False) + "\n"

            try:
                result = await task
                payload = {"type": "result", "data": result.model_dump(mode="json")}
            except Exception as exc:
                logger.exception("Paired verification (stream) failed")
                payload = {"type": "error", "detail": str(exc)}
            yield json.dumps(payload, ensure_ascii=False) + "\n"
        finally:
            if not task.done():
                task.cancel()

    return StreamingResponse(
        event_stream(),
        media_type="application/x-ndjson",
        # Render (and nginx-family proxies generally) buffer responses by default, which
        # would hold every progress line back until the pipeline finished — defeating the
        # point. These ask the proxy to pass chunks through as they are produced.
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


_HISTORY_UNAVAILABLE = "History tidak dapat dibuka saat ini: database History tidak terhubung."


@app.get("/api/history", response_model=CheckHistoryListResponse)
async def list_history_endpoint(limit: int = 50, offset: int = 0, q: str = "", publication: str = "",
                                date_from: Optional[date] = None, date_to: Optional[date] = None,
                                mismatch_only: bool = False) -> CheckHistoryListResponse:
    """The shared check history, newest first, without the stored results.

    q: matches the document's file name or the checker's name, case-insensitively.
    publication: one publication key; an unknown one filters nothing.
    date_from, date_to: whole days in WIB, both included.
    mismatch_only: only the checks with at least one Tidak Sesuai.
    limit: page size, 1-100. has_more says whether another page follows; total counts every match.
    """
    limit = max(1, min(limit, 100))
    offset = max(0, offset)
    try:
        items, has_more, total = await asyncio.to_thread(
            lambda: check_history.list_checks(
                limit, offset, q, publication=check_history.normalize_publication(publication),
                date_from=date_from, date_to=date_to, mismatch_only=mismatch_only))
    except Exception as exc:
        logger.warning("History list failed", exc_info=True)
        raise HTTPException(status_code=503, detail=_HISTORY_UNAVAILABLE) from exc
    return CheckHistoryListResponse(items=items, has_more=has_more, total=total)


async def _search_history(kind: str, query: HistoryQuery):
    try:
        return await asyncio.to_thread(check_history.search_history, kind, query)
    except Exception as exc:
        logger.warning("History search failed (%s)", kind, exc_info=True)
        raise HTTPException(status_code=503, detail=_HISTORY_UNAVAILABLE) from exc


async def _history_facet(kind: str, request: HistoryFacetRequest) -> HistoryFacetResponse:
    try:
        values = await asyncio.to_thread(check_history.history_facet, kind, request, request.column)
    except Exception as exc:
        logger.warning("History facet failed (%s, %s)", kind, request.column, exc_info=True)
        raise HTTPException(status_code=503, detail=_HISTORY_UNAVAILABLE) from exc
    return HistoryFacetResponse(values=[HistoryFacetValue(value=v, count=n) for v, n in values])


@app.post("/api/history/search", response_model=CheckHistoryListResponse)
async def search_history_endpoint(query: HistoryQuery) -> CheckHistoryListResponse:
    """The History list with the column filters (the ▾ on each column) and a sort column, on top
    of the search, period, publication and "Ada Tidak Sesuai" filters GET /api/history has.
    A POST because a column filter can list many values."""
    items, has_more, total = await _search_history("paired", query)
    return CheckHistoryListResponse(items=items, has_more=has_more, total=total)


@app.post("/api/history/facets", response_model=HistoryFacetResponse)
async def history_facets_endpoint(request: HistoryFacetRequest) -> HistoryFacetResponse:
    """The values one column takes among the checks the other filters keep, with their counts."""
    return await _history_facet("paired", request)


@app.post("/api/translation-history/search", response_model=TranslationHistoryListResponse)
async def search_translation_history_endpoint(query: HistoryQuery) -> TranslationHistoryListResponse:
    """POST /api/history/search for the Cek Terjemahan list ("Dokumen" is the English file,
    "Mode" the document kind; mismatch_only does not apply)."""
    items, has_more, total = await _search_history("translation", query)
    return TranslationHistoryListResponse(items=items, has_more=has_more, total=total)


@app.post("/api/translation-history/facets", response_model=HistoryFacetResponse)
async def translation_history_facets_endpoint(request: HistoryFacetRequest) -> HistoryFacetResponse:
    return await _history_facet("translation", request)


@app.get("/api/history/{check_id}")
async def get_history_endpoint(check_id: str) -> JSONResponse:
    """One stored check: its summary, and its full result exactly as /api/verify-paired returned
    it (history_id set). The result is sent as stored, not re-validated against today's schema,
    so an old entry still opens after the response model has grown."""
    try:
        entry = await asyncio.to_thread(check_history.get_check, check_id)
    except Exception as exc:
        logger.warning("History read failed for %s", check_id, exc_info=True)
        raise HTTPException(status_code=503, detail=_HISTORY_UNAVAILABLE) from exc
    if entry is None:
        raise HTTPException(status_code=404, detail="Pengecekan ini tidak ada di History.")
    summary, result = entry
    return JSONResponse({"summary": summary.model_dump(mode="json"), "result": result})


# ── Ekspor / Impor Riwayat: the whole history as a SQLite file, for the main account only.
# Render exports; an installation with HISTORY_IMPORT on (Dataiku) adds such a file to its own
# history, never changing or deleting a check (check_history.merge_from_sqlite).

HISTORY_IMPORT_MAX_BYTES = 500 * 1024 * 1024
_MAIN_ACCOUNT_ONLY = "Hanya akun utama yang bisa mengekspor atau mengimpor Riwayat."


def _require_main_account(request: Request) -> None:
    if not _may_open_settings(_session_user(request.cookies.get(SESSION_COOKIE, ""))):
        raise HTTPException(status_code=403, detail=_MAIN_ACCOUNT_ONLY)


def _remove_quietly(path: str) -> None:
    try:
        os.unlink(path)
    except OSError:
        pass


@app.get("/api/history-export")
async def history_export_endpoint(request: Request) -> FileResponse:
    """The whole Riwayat (Verifikasi and Cek Terjemahan, results included) as a SQLite file."""
    _require_main_account(request)
    fd, path = tempfile.mkstemp(suffix=".db", prefix="riwayat_")
    os.close(fd)
    _remove_quietly(path)  # SQLite makes the file itself
    try:
        await asyncio.to_thread(check_history.export_to_sqlite, Path(path))
    except Exception as exc:
        _remove_quietly(path)
        logger.warning("History export failed", exc_info=True)
        raise HTTPException(status_code=503, detail=_HISTORY_UNAVAILABLE) from exc
    from starlette.background import BackgroundTask
    day = (datetime.now(timezone.utc) + timedelta(hours=7)).date().isoformat()  # WIB
    return FileResponse(path, media_type="application/vnd.sqlite3", filename=f"riwayat_{day}.db",
                        background=BackgroundTask(_remove_quietly, path))


@app.post("/api/history-import")
async def history_import_endpoint(request: Request, file: UploadFile = File(...)) -> dict:
    """Add a Riwayat export to this history: only the checks it lacks; nothing is changed or
    deleted. Off unless HISTORY_IMPORT is on (Dataiku)."""
    _require_main_account(request)
    if not check_history.history_import_enabled():
        raise HTTPException(status_code=403, detail="Impor Riwayat tidak tersedia di aplikasi ini.")
    fd, path = tempfile.mkstemp(suffix=".db", prefix="riwayat_impor_")
    try:
        size = 0
        with os.fdopen(fd, "wb") as out:
            while chunk := await file.read(1024 * 1024):
                size += len(chunk)
                if size > HISTORY_IMPORT_MAX_BYTES:
                    raise HTTPException(status_code=413, detail="File terlalu besar untuk ekspor Riwayat.")
                out.write(chunk)
        try:
            counts = await asyncio.to_thread(check_history.merge_from_sqlite, Path(path))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except Exception as exc:
            logger.warning("History import failed", exc_info=True)
            raise HTTPException(status_code=503, detail=_HISTORY_UNAVAILABLE) from exc
    finally:
        _remove_quietly(path)
    return {name: {"added": added, "existing": existing} for name, (added, existing) in counts.items()}


# ── Cek Terjemahan: an English publication against its Indonesian version (translation_llm.py).
# One document pair per request; stored in Riwayat's own translation_checks table.

_TRANSLATION_DOCUMENTS = ("siaran_pers", "laporan")


async def _document_text(data: bytes, filename: str) -> str:
    """The narrative of an uploaded Word or PDF document, as the paired check reads it."""
    if is_legacy_word_document(filename):
        raise ValueError(
            "File Word format lama (.doc) belum didukung. Buka di Word, simpan sebagai .docx, "
            "lalu unggah lagi."
        )
    if is_word_document(data):
        try:
            return read_word_document(data).narrative_text
        except Exception as exc:
            raise ValueError("File Word ini rusak atau tidak bisa dibuka. Buka di Word, simpan "
                             "ulang sebagai .docx, lalu unggah lagi.") from exc
    try:
        vision_llm = get_vision_llm()
    except RuntimeError:
        vision_llm = None
    # The text layer tidied as in the paired check (pdf_tidy): a number split by the layer
    # ("Rp10. 448 ,1") is otherwise missing on one side and read as a difference.
    try:
        tidy_llm = get_llm(temperature=0.0)
    except Exception:
        logger.warning("Model teks tidak tersedia; teks PDF tidak dirapikan", exc_info=True)
        tidy_llm = None
    return await extract_narrative_text(data, vision_llm, text_llm=tidy_llm)


async def _run_translation_check(id_bytes: bytes, en_bytes: bytes, id_name: str, en_name: str, *,
                                 document: str, checker_name: str, publication: str, account: Optional[str],
                                 emit=None) -> TranslationCheckResponse:
    """One Cek Terjemahan, saved to Riwayat. emit(event) is told each stage as it starts and ends;
    a failure is a ValueError or the model's own error, for the caller to report."""
    def stage(name: str, status: str) -> None:
        if emit is not None:
            emit({"type": "stage", "stage": name, "status": status})

    started = time.monotonic()
    stage("id", "running")
    id_text = await _document_text(id_bytes, id_name)
    stage("id", "done")
    stage("en", "running")
    en_text = await _document_text(en_bytes, en_name)
    stage("en", "done")
    stage("compare", "running")
    # The review model pairs, compares and reads the titles: on UB plants it caught 10/10
    # (the plain model 9/10), and on NPI and SKDU it kept to the pairing instructions the plain
    # model broke (2026-11-05). The publication's terms come from its notes file.
    review = get_review_llm()
    report = await check_translation_llm(id_text, en_text, review, document=document,
                                         id_filename=id_name, en_filename=en_name,
                                         id_is_word=is_word_document(id_bytes),
                                         en_is_word=is_word_document(en_bytes),
                                         heading_llm=review, pair_llm=review, publication=publication)
    stage("compare", "done")
    report.duration_s = round(time.monotonic() - started, 1)
    summary = TranslationCheckSummary(
        document=document, id_filename=id_name, en_filename=en_name, checker_name=checker_name,
        account=account or None, publication=publication, n_number=report.n_number, n_meaning=report.n_meaning,
        n_unchecked=report.n_unchecked, duration_s=report.duration_s)
    try:
        report.history_id = await asyncio.to_thread(
            check_history.save_translation_check, summary, report.model_dump(mode="json"))
    except Exception:
        logger.warning("Saving the translation check to the history failed", exc_info=True)
    return report


async def _translation_uploads(id_file: UploadFile, en_file: UploadFile, document: str):
    if document not in _TRANSLATION_DOCUMENTS:
        raise HTTPException(status_code=422, detail="document harus 'siaran_pers' atau 'laporan'.")
    id_bytes, en_bytes = await id_file.read(), await en_file.read()
    return id_bytes, en_bytes, id_file.filename or "indonesia.docx", en_file.filename or "inggris.docx"


@app.post("/api/check-translation", response_model=TranslationCheckResponse)
async def check_translation_endpoint(
    id_file: UploadFile = File(..., description="The Indonesian version (.docx or .pdf)."),
    en_file: UploadFile = File(..., description="The English version (.docx or .pdf)."),
    document: str = "laporan",
    checker_name: str = "",
    publication: str = "",
    request: Request = None,
) -> TranslationCheckResponse:
    """Check the English version of one document against its Indonesian version: numbers one
    side prints and the other does not (code), and differences in meaning (LLM). Differences are
    flagged; which side is wrong is the reviewer's call.

    document: "siaran_pers" or "laporan". checker_name, publication: stored with the check in
    Riwayat (GET /api/translation-history). A failed save leaves history_id null. A long PDF pair
    can outlast the proxy's wait (504 on Render): the app uses /api/check-translation-stream.
    """
    id_bytes, en_bytes, id_name, en_name = await _translation_uploads(id_file, en_file, document)
    try:
        return await _run_translation_check(id_bytes, en_bytes, id_name, en_name, document=document,
                                            checker_name=checker_name, publication=publication,
                                            account=_account_of(request))
    except Exception as exc:
        logger.exception("Translation check failed")
        raise HTTPException(status_code=400, detail=str(exc)) from exc


TRANSLATION_HEARTBEAT_S = 15.0


@app.post("/api/check-translation-stream")
async def check_translation_stream_endpoint(
    id_file: UploadFile = File(..., description="The Indonesian version (.docx or .pdf)."),
    en_file: UploadFile = File(..., description="The English version (.docx or .pdf)."),
    document: str = "laporan",
    checker_name: str = "",
    publication: str = "",
    request: Request = None,
) -> StreamingResponse:
    """Same as /api/check-translation, as NDJSON lines while it runs, so a pair of long PDFs
    (NPI Tw III-2026: about 10 minutes with the tidy step) no longer ends in a 504 from Render's
    proxy while the check finishes unseen. Lines:
        {"type": "stage", "stage": "id" | "en" | "compare", "status": "running" | "done"}
        {"type": "ping"}                      # every TRANSLATION_HEARTBEAT_S with nothing else
        {"type": "result", "data": {...}}     # the TranslationCheckResponse
        {"type": "error", "detail": "..."}
    """
    id_bytes, en_bytes, id_name, en_name = await _translation_uploads(id_file, en_file, document)
    account = _account_of(request)

    async def event_stream() -> AsyncIterator[str]:
        queue: asyncio.Queue = asyncio.Queue()
        done = object()

        async def run() -> TranslationCheckResponse:
            try:
                return await _run_translation_check(
                    id_bytes, en_bytes, id_name, en_name, document=document, checker_name=checker_name,
                    publication=publication, account=account, emit=queue.put_nowait)
            finally:
                queue.put_nowait(done)

        task = asyncio.create_task(run())
        try:
            while True:
                try:
                    event = await asyncio.wait_for(queue.get(), timeout=TRANSLATION_HEARTBEAT_S)
                except asyncio.TimeoutError:
                    yield json.dumps({"type": "ping"}) + "\n"
                    continue
                if event is done:
                    break
                yield json.dumps(event, ensure_ascii=False) + "\n"
            try:
                payload = {"type": "result", "data": (await task).model_dump(mode="json")}
            except Exception as exc:
                logger.exception("Translation check (stream) failed")
                payload = {"type": "error", "detail": str(exc)}
            yield json.dumps(payload, ensure_ascii=False) + "\n"
        finally:
            # A reader who has gone (Batalkan, a closed tab) stops the model calls too.
            if not task.done():
                task.cancel()

    return StreamingResponse(event_stream(), media_type="application/x-ndjson",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


@app.get("/api/translation-history", response_model=TranslationHistoryListResponse)
async def list_translation_history_endpoint(limit: int = 50, offset: int = 0, q: str = "",
                                            publication: str = "", date_from: Optional[date] = None,
                                            date_to: Optional[date] = None) -> TranslationHistoryListResponse:
    """Stored Cek Terjemahan checks, newest first; q matches either file name or the checker; the
    other filters as /api/history has them."""
    limit = max(1, min(limit, 100))
    offset = max(0, offset)
    try:
        items, has_more, total = await asyncio.to_thread(
            lambda: check_history.list_translation_checks(
                limit, offset, q, publication=check_history.normalize_publication(publication),
                date_from=date_from, date_to=date_to))
    except Exception as exc:
        logger.warning("Translation history list failed", exc_info=True)
        raise HTTPException(status_code=503, detail=_HISTORY_UNAVAILABLE) from exc
    return TranslationHistoryListResponse(items=items, has_more=has_more, total=total)


@app.get("/api/translation-history/{check_id}")
async def get_translation_history_endpoint(check_id: str) -> JSONResponse:
    """One stored Cek Terjemahan: its summary and its full result as it was returned."""
    try:
        entry = await asyncio.to_thread(check_history.get_translation_check, check_id)
    except Exception as exc:
        logger.warning("Translation history read failed for %s", check_id, exc_info=True)
        raise HTTPException(status_code=503, detail=_HISTORY_UNAVAILABLE) from exc
    if entry is None:
        raise HTTPException(status_code=404, detail="Pengecekan ini tidak ada di History.")
    summary, result = entry
    return JSONResponse({"summary": summary.model_dump(mode="json"), "result": result})


# ── Pengaturan (team_settings): hide/show publications, team aliases, notes for the Tinjauan AI.
# Shared by everyone signed in; every change carries the editor's name (`by`) and is logged.

_SETTINGS_UNAVAILABLE = "Settings tidak bisa dibuka sekarang; coba lagi sebentar lagi."


class _ByBody(BaseModel):
    by: str = ""


class _VisibilityBody(_ByBody):
    hidden: bool


class _AliasBody(_ByBody):
    phrase: str = ""
    row: str = ""


class _NoteBody(_ByBody):
    text: str = ""


class _NoteOrderBody(_ByBody):
    ids: List[int]


class _DocumentBody(_ByBody):
    shown: bool


class _CheckerBody(_ByBody):
    name: str


class _UploadHintsBody(_ByBody):
    press: str = ""
    report: str = ""
    excel: str = ""


async def _settings_call(fn, *args):
    """Run a team_settings call off the event loop, mapping its errors to HTTP."""
    try:
        return await asyncio.to_thread(fn, *args)
    except team_settings.UnknownPublication as exc:
        raise HTTPException(status_code=404, detail="Publikasi ini tidak dikenal.") from exc
    except team_settings.SettingsError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except Exception as exc:
        logger.warning("Settings call %s failed", getattr(fn, "__name__", fn), exc_info=True)
        raise HTTPException(status_code=503, detail=_SETTINGS_UNAVAILABLE) from exc


def _settings_snapshot() -> dict:
    return {
        "publications": [{"key": key, **settings} for key, settings in team_settings.snapshot().items()],
        "notes_max_words": team_settings.NOTES_MAX_WORDS,
        "checkers": team_settings.checkers(),
    }


@app.get("/api/settings")
async def get_settings_endpoint() -> JSONResponse:
    """Every publication's visibility, built-in notes per section (the Catatan tab), the team's phrases and conventions, and known rows; and the team's checker list."""
    return JSONResponse(await _settings_call(_settings_snapshot))


@app.get("/api/settings/changes")
async def get_settings_changes_endpoint(publication: str = "") -> JSONResponse:
    return JSONResponse({"changes": await _settings_call(team_settings.changes, publication or None)})


@app.put("/api/settings/{publication}/visibility")
async def put_visibility_endpoint(publication: str, body: _VisibilityBody) -> JSONResponse:
    await _settings_call(team_settings.set_hidden, publication, body.hidden, body.by)
    return JSONResponse({"ok": True})


@app.post("/api/settings/{publication}/aliases")
async def post_alias_endpoint(publication: str, body: _AliasBody) -> JSONResponse:
    return JSONResponse(await _settings_call(team_settings.add_alias, publication, body.phrase, body.row, body.by))


@app.put("/api/settings/{publication}/aliases/{alias_id}")
async def put_alias_endpoint(publication: str, alias_id: int, body: _AliasBody) -> JSONResponse:
    return JSONResponse(await _settings_call(
        team_settings.update_alias, publication, alias_id, body.phrase, body.row, body.by))


@app.delete("/api/settings/{publication}/aliases/{alias_id}")
async def delete_alias_endpoint(publication: str, alias_id: int, by: str = "") -> JSONResponse:
    await _settings_call(team_settings.delete_alias, publication, alias_id, by)
    return JSONResponse({"ok": True})


@app.post("/api/settings/{publication}/notes")
async def post_note_endpoint(publication: str, body: _NoteBody) -> JSONResponse:
    return JSONResponse(await _settings_call(team_settings.add_note, publication, body.text, body.by))


@app.put("/api/settings/{publication}/notes/order")
async def put_note_order_endpoint(publication: str, body: _NoteOrderBody) -> JSONResponse:
    await _settings_call(team_settings.reorder_notes, publication, body.ids, body.by)
    return JSONResponse({"ok": True})


@app.put("/api/settings/{publication}/notes/{note_id}")
async def put_note_endpoint(publication: str, note_id: int, body: _NoteBody) -> JSONResponse:
    return JSONResponse(await _settings_call(team_settings.update_note, publication, note_id, body.text, body.by))


@app.delete("/api/settings/{publication}/notes/{note_id}")
async def delete_note_endpoint(publication: str, note_id: int, by: str = "") -> JSONResponse:
    await _settings_call(team_settings.delete_note, publication, note_id, by)
    return JSONResponse({"ok": True})


@app.put("/api/settings/{publication}/upload-hints")
async def put_upload_hints_endpoint(publication: str, body: _UploadHintsBody) -> JSONResponse:
    """The example file names shown under each upload area for this publication."""
    return JSONResponse(await _settings_call(
        team_settings.set_upload_hints, publication, body.press, body.report, body.excel, body.by))


@app.put("/api/settings/{publication}/documents/{slot}")
async def put_document_endpoint(publication: str, slot: str, body: _DocumentBody) -> JSONResponse:
    """Show or hide one of the publication's documents (press, report, excel) on the upload card."""
    return JSONResponse(await _settings_call(team_settings.set_document, publication, slot, body.shown, body.by))


@app.post("/api/settings/checkers")
async def post_checker_endpoint(body: _CheckerBody) -> JSONResponse:
    """Add a name to the team's checker list (the QA pages' "Pilih nama pemeriksa")."""
    return JSONResponse(await _settings_call(team_settings.add_checker, body.name, body.by))


@app.delete("/api/settings/checkers/{checker_id}")
async def delete_checker_endpoint(checker_id: int, by: str = "") -> JSONResponse:
    await _settings_call(team_settings.delete_checker, checker_id, by)
    return JSONResponse({"ok": True})


@app.post("/api/settings/{publication}/reset")
async def post_reset_endpoint(publication: str, body: _ByBody) -> JSONResponse:
    await _settings_call(team_settings.reset, publication, body.by)
    return JSONResponse({"ok": True})


@app.get("/api/tables", response_model=TableListResponse)
async def list_tables_endpoint() -> TableListResponse:
    try:
        return TableListResponse(tables=list_tables())
    except FileNotFoundError as exc:
        logger.error("Database file missing: %s", exc)
        raise HTTPException(status_code=500, detail=str(exc)) from exc


@app.get("/api/tables/{table_name}", response_model=TableDataResponse)
async def get_table_data_endpoint(table_name: str, limit: int = 200, offset: int = 0) -> TableDataResponse:
    limit = max(1, min(limit, 1000))
    offset = max(0, offset)

    try:
        valid_tables = list_tables()
    except FileNotFoundError as exc:
        logger.error("Database file missing: %s", exc)
        raise HTTPException(status_code=500, detail=str(exc)) from exc

    if table_name not in valid_tables:
        raise HTTPException(status_code=404, detail=f"Tabel '{table_name}' tidak ditemukan.")

    columns, rows, total_rows = fetch_table_rows(table_name, limit=limit, offset=offset)
    return TableDataResponse(
        table=table_name,
        columns=columns,
        rows=[list(row) for row in rows],
        total_rows=total_rows,
        limit=limit,
        offset=offset,
    )


# Accept HEAD as well as GET: uptime pingers (e.g. UptimeRobot's free tier) probe with HEAD,
# and a GET-only route answers HEAD with 405, which flags a false "down" incident even though
# the request still reaches the server.
@app.api_route("/health", methods=["GET", "HEAD"])
async def health() -> dict:
    return {
        "status": "ok",
        "database_exists": DB_PATH.exists(),
        "build": BUILD_ID[:12],
        "ui_checksum": _ui_checksum(),
    }


if __name__ == "__main__":
    import uvicorn

    uvicorn.run("main:app", host="0.0.0.0", port=8000, reload=True)
