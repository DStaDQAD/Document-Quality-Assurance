"""Shared Pydantic request/response models for the fact-checking API."""

from datetime import date, datetime
from typing import Any, Dict, List, Literal, Optional

from pydantic import BaseModel, Field

# ---------------------------------------------------------------------------
# Paired PDF + Excel verification
# ---------------------------------------------------------------------------

# Why a claim came back Tidak Cukup Data:
#   di_luar_tabel          the uploaded tables are known not to hold it (absent item, other section)
#   tidak_ditemukan        no row of the uploaded tables matched it (outside them, or unmapped)
#   periode                the row exists but not for the period(s) the claim needs
#   jenis                  the row's unit / kind (level, %, yoy, mtm, index) cannot answer the claim
#   tabel_gagal_dibaca     the table that would answer it could not be read
#   klaim_tidak_lengkap    the claim as extracted cannot be judged (no number, no bound, no baseline)
#   angka_tidak_di_kalimat the claimed number is not printed in the sentence it was found in
#   ditinjau_ai            the Tinjauan AI moved a code verdict to Tidak Cukup Data
#   lainnya                none of the above (should stay rare: each one is a missing code)
ReasonCode = Literal[
    "di_luar_tabel", "tidak_ditemukan", "periode", "jenis", "tabel_gagal_dibaca",
    "klaim_tidak_lengkap", "angka_tidak_di_kalimat", "ditinjau_ai", "lainnya",
]


class ClaimRequest(BaseModel):
    claim: str = Field(..., min_length=1, description="The factual claim to verify against the database.")


class DocumentRequest(BaseModel):
    document: str = Field(..., min_length=1, description="Long-form text to scan for checkable factual claims.")


class VerifyClaimResponse(BaseModel):
    status: Literal["Entailed", "Refuted", "Inconclusive"]
    sql_query_used: str
    reasoning: str


class ClaimVerificationResult(BaseModel):
    claim: str
    status: Literal["Entailed", "Refuted", "Inconclusive", "Error"]
    sql_query_used: Optional[str] = None
    reasoning: str


class VerifyDocumentResponse(BaseModel):
    total_claims: int
    entailed_count: int
    refuted_count: int
    inconclusive_count: int
    error_count: int
    summary: str
    results: List[ClaimVerificationResult]


class UploadExcelSourceResponse(BaseModel):
    filename: str
    n_sheets: int
    n_facts: int
    auto_aggregate: int
    auto_not_aggregate: int
    llm_escalated: int
    defaulted: int


class PeriodResult(BaseModel):
    """One data point used to compute a FactVerificationResult.

    Temporal points carry (year, month); categorical points (non-time-series tables,
    e.g. an item list) carry col_label instead and leave year/month null.
    """
    metric_label: str
    year: Optional[int] = None
    month: Optional[str] = None
    col_label: Optional[str] = None
    excel_value: Optional[float] = None


class SourceValue(BaseModel):
    """What ONE reference source says about a claim, when more than one could answer it."""
    source: str                       # "filename / sheet" — the source's display label
    # "pdf" is a table in the report being checked; "pdf_other" a table in ANOTHER uploaded PDF;
    # "chart" the labels printed on one of the report's own charts.
    origin: Literal["excel", "pdf", "pdf_other", "chart"] = "excel"
    matched_label: Optional[str] = None   # the row label this source resolved the claim against
    computed_value: Optional[float] = None
    computed_unit: Optional[str] = None
    verdict: Literal["Entailed", "Refuted", "Inconclusive"]


class FactVerificationResult(BaseModel):
    # "formula": a strict claim judged on a formula over its cited cells; "ranking": the named
    # members against the rest, the comparison built by the code (strict/evaluate.py).
    # "comparison" / "reference": the report checked against itself — a sentence comparing two
    # of its own numbers the wrong way, a wrong 'Tabel N' pointer or numbering (document_checks).
    operation: Literal[
        "value", "yoy_growth", "average", "sum", "diff", "ratio",
        "is_increasing", "is_decreasing", "is_stable",
        "above_threshold", "below_threshold", "ranking", "formula",
        "comparison", "reference",
    ]
    metric_label: str  # display label - shared metric name, or "A / B" for cross-metric ops
    matched_excel_source: Optional[str] = None  # "filename / sheet" of the source that matched
    periods: List[PeriodResult] = Field(default_factory=list)
    claimed_value: Optional[float] = None
    claimed_unit: Optional[str] = None
    computed_value: Optional[float] = None
    computed_unit: Optional[str] = None
    delta: Optional[float] = None
    verdict: Literal["Entailed", "Refuted", "Inconclusive"]
    reasoning: str
    context_quote: str
    page_number: Optional[int] = None
    # "pointer" when the value was located by the tier-4 AI cell-pointer pass (the LLM
    # pointed at a coordinate; the number itself was read from the cell by code). The
    # cell references are appended to `reasoning`. None for normal table lookups.
    resolved_via: Optional[str] = None
    # Every source that could answer this claim, best-matching first — populated ONLY when
    # more than one could. The headline verdict above comes from the first entry.
    source_values: List[SourceValue] = Field(default_factory=list)
    # Set when those sources disagree beyond MATCH_TOLERANCE in the same unit:
    #   "internal" — two tables inside the PDF contradict each other (the report is
    #                internally inconsistent, regardless of whether the claim itself is right)
    #   "cross"    — a table in the PDF and an uploaded Excel sheet disagree (out of sync)
    #   "cross_pdf" — a table in ANOTHER uploaded PDF disagrees (often a revised figure)
    #   "chart"    — a chart in the report prints a different number for the same series
    # Deliberately NOT a fourth `verdict` value: a conflict is orthogonal to whether the claim
    # matches its best source, and entailed+refuted+inconclusive must keep summing to total_facts.
    source_conflict: Optional[Literal["internal", "cross", "cross_pdf", "chart"]] = None
    # What was checked: a sentence of the report ("narrative") or a data label printed on one of
    # its charts ("chart" — context_quote then names the chart, e.g. "Grafik 2 · …").
    checked_item: Literal["narrative", "chart"] = "narrative"
    # Set when the claim was about a quantified set of groups ("seluruh" = all, "sebagian besar"
    # = majority, "kelompok lainnya" = rest) and was judged on every group of the breakdown.
    group_scope: Optional[Literal["all", "majority", "rest"]] = None
    # Why a claim is Tidak Cukup Data (None for Sesuai / Tidak Sesuai). The verdict stays
    # Inconclusive; this says which kind of "cannot tell" it is (paired_verifier.REASON_CODES).
    reason_code: Optional[ReasonCode] = None


class ChartCheck(BaseModel):
    """One chart of the report, its printed labels checked against the tables, summarised.

    A chart is judged as a whole: `verdict` is the verdict most of its labels got, a tie going
    to the worse one (Tidak Sesuai, then Tidak Cukup Data) so a split chart is never shown green.
    Only the labels that did not come back Sesuai are carried, in `issues`; the others are
    counted.
    """
    page_number: Optional[int] = None  # PDF page; None for a Word chart
    caption: str                      # "Grafik 2"
    title: str                        # "IKK per Kelompok Pengeluaran"
    verdict: Literal["Entailed", "Refuted", "Inconclusive"]
    label_count: int
    entailed_count: int
    refuted_count: int
    inconclusive_count: int
    issues: List[FactVerificationResult] = Field(default_factory=list)
    # The chart itself, small: a data-URL JPEG of the region its labels were read from.
    thumbnail: Optional[str] = None
    # The drawing judged against the tables' series (chart_check.judge_drawing): "masuk akal" or
    # "perlu dicek" with its reason; None when no series of the chart is in the uploaded tables.
    drawing: Optional[Literal["masuk akal", "perlu dicek"]] = None
    drawing_note: str = ""
    # Legend series no uploaded table holds: their labels are Tidak Cukup Data, their lines unjudged.
    unchecked_series: List[str] = Field(default_factory=list)
    # Each mapped series and the table row it was compared with ("y.o.y: Total Impor (fob) > Nonmigas
    # (npi.xlsx, sheet Id)"): a chart drawn on another definition shows as such.
    series_rows: List[str] = Field(default_factory=list)


class TypoIssue(BaseModel):
    word: str
    start: int
    end: int
    category: Literal["ejaan", "tidak_baku", "grammar"]
    suggestion: str
    explanation: str
    page_number: Optional[int] = None
    # Set for a word in one of the document's own tables ("Tabel 3", "Lampiran 2"); None in the
    # narrative. Its start/end then count within that table's words, not the narrative.
    location: Optional[str] = None


class TypoCheckResponse(BaseModel):
    total_issues: int
    ejaan_count: int
    tidak_baku_count: int
    grammar_count: int
    summary: str
    issues: List[TypoIssue]


class TableSuggestion(BaseModel):
    """A BI table family that likely contains the data for claims found Inconclusive."""
    table: str            # human-readable table family, e.g. "Uang Primer (M0) — SEKI Tabel I.2"
    metrics: List[str]    # the inconclusive metric labels that point at this family


class NumberFormatNotice(BaseModel):
    """Set when the PDF's own tables do not agree on how a number is written.

    Not an error and not a verdict: every numeral is parsed under its own convention either way
    (see structured_extractor._decimal_separator). It is told to the reader because the same
    printed string — '10.0' — means ten in one convention and a hundred in the other, so anyone
    checking a claim by eye against those tables needs to know which pages switch.
    """
    dominant: Literal["en", "id"]
    minority: Literal["en", "id"]
    pages: List[int]


class CoverageGap(BaseModel):
    """Pages the model failed on, so no claim from them is in the result.

    The counts above the results only describe what was read. A gap the reader is not told about
    makes unread pages look like pages with nothing wrong in them.
    """
    stage: Literal["pdf", "extract"]  # "pdf": reading the page image; "extract": finding claims
    pages: List[int]                  # 1-based; empty when the failed part carried no page marker
    reason: str                       # the model's own error, shortened


class PairedVerificationResponse(BaseModel):
    pdf_filename: str
    # These four are positional parallel arrays, one entry per reference source. Note that in
    # "internal"/"both" mode a source can be a table transcribed from the PDF itself, in which
    # case excel_filenames repeats the PDF's name and excel_sheets holds "Hal. 7 · Lampiran 1…".
    # The "excel_" prefix is historical; renaming it would break the UI's saved filters.
    excel_filenames: List[str]
    excel_sheets: List[str]
    excel_units: List[str]
    # Which cascade tier parsed each source: "bi" | "generic" | "llm" | "pointer-only"
    # (aligned with excel_filenames), prefixed "pdf-" for sources transcribed out of the PDF.
    # "llm" means the structure was LLM-mapped; "pointer-only" means no parser understood the
    # sheet and claims are resolved by the tier-4 cell-pointer pass — both worth a glance.
    excel_parsers: List[str] = Field(default_factory=list)
    # Which reference pool was used: "excel" (uploaded workbooks), "internal" (tables inside
    # the PDF), "both", or "none" (neither — only the other PDFs' tables, see reference_pdfs).
    mode: str = "excel"
    # The other uploaded PDFs whose tables were a fallback reference for this one's narrative.
    reference_pdfs: List[str] = Field(default_factory=list)
    # How many results have source_conflict set — sources that contradict each other.
    conflict_count: int = 0
    total_facts: int
    entailed_count: int
    refuted_count: int
    inconclusive_count: int
    results: List[FactVerificationResult]
    typo_check: Optional[TypoCheckResponse] = None
    # Populated in the modes that read the PDF's own tables ("internal"/"both") when those
    # tables mix number conventions — see NumberFormatNotice.
    number_format_notice: Optional[NumberFormatNotice] = None
    # Parts of the document the model failed on while the rest succeeded — see CoverageGap. A
    # total failure never lands here: it raises instead.
    coverage_gaps: List[CoverageGap] = Field(default_factory=list)
    # Tables a Word report names by caption but whose picture could not be read (a PNG instead of
    # an EMF, a caption with no picture, or a picture whose columns do not fit its periods). A
    # claim only such a table could answer comes back Inconclusive; this says why.
    unread_tables: List[str] = Field(default_factory=list)
    # How many charts a Word report captions ("Grafik N"). Their content is never read; a
    # sentence's "(Grafik N)" is checked against the chart's title only.
    charts_title_only: int = 0
    # The AI steps that did not finish (the provider did not answer, or answered short): which
    # part kept the code's result instead. Empty when every AI step finished.
    ai_notes: List[str] = Field(default_factory=list)
    # Populated when Inconclusive claims match a known BI table family the user did not
    # upload — tells them WHICH statistical table would make those claims checkable.
    table_suggestions: List[TableSuggestion] = Field(default_factory=list)
    # The report's charts, one entry per chart (check_charts). Kept apart from `results` and from
    # the counts above, which cover the narrative's claims only. chart_label_count is the number
    # of printed labels behind them; chart_pages_unread the pages whose charts were located but
    # came back unread.
    chart_checks: List[ChartCheck] = Field(default_factory=list)
    # Whether the "Cek grafik" box was ticked for this check (None: a check from before it came back).
    charts_checked: Optional[bool] = None
    chart_label_count: int = 0
    chart_pages_unread: List[int] = Field(default_factory=list)
    # A strict check's claims with the cells they name (strict.claims.claim_to_dict), so a replay
    # can judge them again. Empty on the default path.
    strict_claims: List[Dict[str, Any]] = Field(default_factory=list)
    # The id this check was stored under in the history (Riwayat), or None when storing it
    # failed — the check itself still succeeded. See check_history.
    history_id: Optional[str] = None


class TableListResponse(BaseModel):
    tables: List[str]


class TableDataResponse(BaseModel):
    table: str
    columns: List[str]
    rows: List[List[Any]]
    total_rows: int
    limit: int
    offset: int


# ---------------------------------------------------------------------------
# Check history (Riwayat)
# ---------------------------------------------------------------------------


class CheckSummary(BaseModel):
    """One stored check as the history list shows it — everything but the full result."""
    id: Optional[str] = None
    created_at: Optional[datetime] = None   # UTC; the UI shows it in WIB
    filename: str
    file_kind: Literal["pdf", "docx"]
    checker_name: Optional[str] = None
    account: Optional[str] = None           # the login the check ran under; None before it was kept
    publication: Optional[str] = None       # a check_history.PUBLICATIONS key; None = "Umum"
    mode: str
    excel_files: List[str] = Field(default_factory=list)
    reference_files: List[str] = Field(default_factory=list)
    n_facts: int = 0
    n_match: int = 0
    n_mismatch: int = 0
    n_unverified: int = 0
    n_typos: int = 0
    n_charts: int = 0
    duration_s: float = 0.0
    tokens_in: int = 0
    tokens_out: int = 0


class CheckHistoryListResponse(BaseModel):
    items: List[CheckSummary]
    has_more: bool
    total: int = 0       # every match of the filters, not just this page


# ── History column filters (the Excel-style ▾ on each column of the History table) ────────────

# The History columns a filter can tick values of. "day" is a WIB date (YYYY-MM-DD); "" stands
# for "no value": a check without a publication ("Umum") or without a checker's name.
HistoryFacetColumn = Literal["day", "filename", "publication", "checker", "account", "mode"]
HistorySortColumn = Literal["created_at", "filename", "publication", "checker", "account", "mode", "result",
                            "duration"]
# The Hasil filter's kinds (Verifikasi only), any of which keeps a check: at least one Tidak
# Sesuai, at least one Tidak Cukup Data, or every claim Sesuai.
HistoryResultKind = Literal["mismatch", "unverified", "all_match"]


class HistoryColumnFilter(BaseModel):
    """The ticked values of one column, or — with exclude — the unticked ones, whichever list is
    shorter: unticking one file name out of hundreds sends one name, and a check saved later
    with a new value still shows."""
    values: List[str] = Field(default_factory=list, max_length=5000)
    exclude: bool = False


class HistoryQuery(BaseModel):
    """Everything that narrows and orders the History list."""
    q: str = ""
    date_from: Optional[date] = None   # whole WIB days, both included
    date_to: Optional[date] = None
    mismatch_only: bool = False        # Verifikasi only: at least one Tidak Sesuai (= results ["mismatch"])
    results: List[HistoryResultKind] = Field(default_factory=list, max_length=3)  # none = every result
    columns: Dict[HistoryFacetColumn, HistoryColumnFilter] = Field(default_factory=dict)
    sort: HistorySortColumn = "created_at"
    descending: bool = True
    # Publication keys ("" = Umum) in the order their labels sort, which only the UI knows:
    # sorting by Publikasi follows it, and falls back to the keys without it.
    publication_order: List[str] = Field(default_factory=list, max_length=100)
    limit: int = Field(default=50, ge=1, le=100)
    offset: int = Field(default=0, ge=0)


class HistoryFacetRequest(HistoryQuery):
    column: HistoryFacetColumn


class HistoryFacetValue(BaseModel):
    value: str
    count: int


class HistoryFacetResponse(BaseModel):
    values: List[HistoryFacetValue]


# ── Cek Terjemahan: the English version checked against the Indonesian one ────────────────────

class TranslationFinding(BaseModel):
    """One difference between a paragraph and its translation. "angka": a number on one side only
    (found by code); "makna": the same numbers saying something else, or a difference in direction,
    period, subject or unit (found by the LLM). Neither says which version is right."""
    kind: Literal["angka", "makna"]
    explanation: str
    id_quote: Optional[str] = None
    en_quote: Optional[str] = None
    only_id: List[str] = Field(default_factory=list)   # numbers as printed, ID side only
    only_en: List[str] = Field(default_factory=list)


class TranslationPair(BaseModel):
    """A paragraph and its translation (one side None when it has no counterpart). checked=False:
    the LLM could not read this pair, so its meaning is unchecked, not clean."""
    index: int
    id_text: Optional[str] = None
    en_text: Optional[str] = None
    # Where each paragraph is: its page in a PDF, its section heading in a Word document.
    id_page: Optional[int] = None
    en_page: Optional[int] = None
    id_section: Optional[str] = None
    en_section: Optional[str] = None
    checked: bool = True
    findings: List[TranslationFinding] = Field(default_factory=list)


class TranslationCheckResponse(BaseModel):
    """One document (siaran pers or laporan) checked EN against ID. Every pair is kept, so a
    reopened check still shows each finding in its place; the UI lists the pairs with findings."""
    document: Literal["siaran_pers", "laporan"]
    id_filename: str
    en_filename: str
    n_number: int = 0
    n_meaning: int = 0
    n_unchecked: int = 0
    duration_s: float = 0.0
    pairs: List[TranslationPair] = Field(default_factory=list)
    history_id: Optional[str] = None


class TranslationCheckSummary(BaseModel):
    """One stored Cek Terjemahan as Riwayat lists it — everything but the full result."""
    id: Optional[str] = None
    created_at: Optional[datetime] = None   # UTC; the UI shows it in WIB
    document: str                           # "siaran_pers" / "laporan"
    id_filename: str
    en_filename: str
    checker_name: Optional[str] = None
    account: Optional[str] = None
    publication: Optional[str] = None
    n_number: int = 0
    n_meaning: int = 0
    n_unchecked: int = 0
    duration_s: float = 0.0


class TranslationHistoryListResponse(BaseModel):
    items: List[TranslationCheckSummary]
    has_more: bool
    total: int = 0       # every match of the filters, not just this page
