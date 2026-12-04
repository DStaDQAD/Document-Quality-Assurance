"""One check inside Dataiku: a report and its Excel tables from a managed folder, the same pipeline
the web app runs (main._run_paired_pipeline), the result written back to the folder.

    from dataiku_spike.run import main
    main(folder="dokumen_uji", subfolder="skdu_tw3", publikasi="skdu")

The folder (or the subfolder in it) holds exactly one report (.docx or .pdf) and its Excel files.
Every sheet of every workbook is used unless `sheets` names them: {"file.xlsx": ["Tabel 1"]}, or
a plain list for every workbook. The result lands in hasil/<report>_<time>.json and .csv in the
same folder (or in `folder_hasil`), and a short summary is printed, short enough to retype.
"""
import asyncio
import concurrent.futures
import csv
import io
import json
import time
import traceback
from datetime import datetime
from pathlib import PurePosixPath
from typing import Any, Dict, List, Optional, Sequence, Tuple, Union

from dataiku_spike.setup_env import prepare

REPORT_SUFFIXES = (".docx", ".docm", ".pdf")
EXCEL_SUFFIXES = (".xls", ".xlsx", ".xlsm")
RESULT_DIR = "hasil"
VERDICT_ID = {"Entailed": "Sesuai", "Refuted": "Tidak Sesuai", "Inconclusive": "Tidak Cukup Data"}
CSV_COLUMNS = ("verdict", "operation", "metric_label", "claimed_value", "claimed_unit",
               "computed_value", "computed_unit", "delta", "matched_excel_source", "reason_code",
               "context_quote", "reasoning")

Sheets = Union[None, Sequence[str], Dict[str, Sequence[str]]]


def _open_folder(folder: Any):
    """A Dataiku managed folder by name or id; anything else is taken as a folder already."""
    if isinstance(folder, str):
        import dataiku
        return dataiku.Folder(folder)
    return folder


def _read(folder, path: str) -> bytes:
    with folder.get_download_stream(path) as stream:
        return stream.read()


def pick_files(paths: Sequence[str], subfolder: str = "") -> Tuple[str, List[str]]:
    """The one report and the Excel files under `subfolder`, earlier results left out."""
    prefix = "/" + subfolder.strip("/") + "/" if subfolder.strip("/") else "/"
    inside = [p for p in paths
              if p.startswith(prefix) and not p[len(prefix):].startswith(RESULT_DIR + "/")]
    reports = sorted(p for p in inside if p.lower().endswith(REPORT_SUFFIXES))
    excels = sorted(p for p in inside if p.lower().endswith(EXCEL_SUFFIXES))
    where = prefix.rstrip("/") or "/"
    if len(reports) != 1:
        found = ", ".join(reports) or "tidak ada"
        raise ValueError(f"Di {where} harus ada tepat satu laporan (.docx/.pdf); ditemukan: {found}")
    return reports[0], excels


def _sheets_for(name: str, data: bytes, sheets: Sheets) -> List[str]:
    if isinstance(sheets, dict):
        if name in sheets:
            return list(sheets[name])
    elif sheets:
        return list(sheets)
    from excel_parser_bi import list_sheet_names
    return list_sheet_names(data)


def _run_async(coro):
    """Run a coroutine to the end from a recipe (no loop) or a notebook (a loop already runs)."""
    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(asyncio.run, coro).result()


def to_rows(response) -> List[Dict[str, Any]]:
    rows = []
    for r in response.results:
        row = {c: getattr(r, c, None) for c in CSV_COLUMNS}
        row["verdict"] = VERDICT_ID.get(r.verdict, r.verdict)
        rows.append(row)
    return rows


def _csv_bytes(rows: List[Dict[str, Any]]) -> bytes:
    out = io.StringIO()
    writer = csv.DictWriter(out, fieldnames=CSV_COLUMNS)
    writer.writeheader()
    writer.writerows(rows)
    return out.getvalue().encode("utf-8-sig")  # BOM: Excel opens it with the right encoding


def summary_lines(response, seconds: float, max_refuted: int = 10) -> List[str]:
    lines = [f"Laporan: {response.pdf_filename} · {seconds:.0f} s",
             f"Klaim {response.total_facts}: Sesuai {response.entailed_count}, "
             f"Tidak Sesuai {response.refuted_count}, Tidak Cukup Data {response.inconclusive_count}"]
    if response.typo_check is not None:
        lines.append(f"Typo: {response.typo_check.total_issues}")
    refuted = [r for r in response.results if r.verdict == "Refuted"]
    for r in refuted[:max_refuted]:
        lines.append(f"  TS {r.metric_label}: klaim {r.claimed_value} vs tabel {r.computed_value}")
    if len(refuted) > max_refuted:
        lines.append(f"  ... dan {len(refuted) - max_refuted} lagi di file hasil")
    for note in response.ai_notes:
        lines.append(f"Catatan AI: {note}")
    for gap in response.coverage_gaps:
        lines.append(f"Tidak terbaca ({gap.stage}) hal. {gap.pages}: {gap.reason[:80]}")
    if response.unread_tables:
        lines.append(f"Tabel tidak terbaca: {len(response.unread_tables)}")
    return lines


def main(folder: Any, subfolder: str = "", publikasi: str = "", sheets: Sheets = None,
         typo: bool = True, grafik: bool = False, folder_hasil: Any = None,
         checker_name: str = "dataiku"):
    """Check the report in `folder`/`subfolder` against its Excel files; returns the response.

    `grafik` is off by default: the chart check reads pictures with the vision model, which is
    Gemini in this app, not the Copilot agent.
    """
    prepare()
    started = time.monotonic()
    try:
        source = _open_folder(folder)
        report_path, excel_paths = pick_files(source.list_paths_in_partition(), subfolder)
        if not excel_paths:
            raise ValueError("Tidak ada file Excel di sebelah laporan; pemeriksaan butuh minimal satu.")
        report_name = PurePosixPath(report_path).name
        excel_sources: List[Tuple[bytes, str, str]] = []
        for path in excel_paths:
            name = PurePosixPath(path).name
            data = _read(source, path)
            chosen = _sheets_for(name, data, sheets)
            print(f"Excel {name}: sheet {', '.join(chosen)}")
            excel_sources.extend((data, sheet, name) for sheet in chosen)
        print(f"Laporan {report_name}; mulai memeriksa ...")

        import main as app
        response = _run_async(app._run_paired_pipeline(
            _read(source, report_path), report_name, excel_sources, mode="excel",
            run_typo_check=typo, check_charts=grafik, checker_name=checker_name,
            publication=publikasi, account="dataiku",
        ))
        seconds = time.monotonic() - started

        target = _open_folder(folder_hasil) if folder_hasil is not None else source
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        base = f"{RESULT_DIR}/{PurePosixPath(report_name).stem}_{stamp}"
        target.upload_data(base + ".json",
                           json.dumps(response.model_dump(mode="json"), ensure_ascii=False,
                                      indent=1).encode("utf-8"))
        target.upload_data(base + ".csv", _csv_bytes(to_rows(response)))
        print("\n".join(summary_lines(response, seconds)))
        print(f"Hasil: {base}.json dan .csv")
        return response
    except Exception as exc:
        tail = traceback.format_exc().strip().splitlines()[-6:]
        print(f"GAGAL setelah {time.monotonic() - started:.0f} s: {type(exc).__name__}: {exc}")
        print("\n".join("  " + line for line in tail))
        raise
