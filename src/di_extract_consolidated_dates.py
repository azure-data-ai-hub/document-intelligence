import os
import re
import csv
import argparse
from pathlib import Path
from typing import List, Dict, Any, Iterable, Tuple

from dotenv import load_dotenv
from azure.ai.documentintelligence import DocumentIntelligenceClient
from azure.ai.documentintelligence.models import AnalyzeDocumentRequest
from azure.core.credentials import AzureKeyCredential
from rich.console import Console

console = Console()
MODEL_ID = "prebuilt-layout"
# Default date token pattern like 09/May or 9/May etc. Short English month names
DEFAULT_DATE_PATTERN = r"^\d{1,2}/(Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)$"
SPEI_KEYWORDS = ("SPEI ENVIADO", "SPEI RECIBIDO")

def load_settings():
    load_dotenv()
    endpoint = os.getenv("AZURE_DOCUMENTINTELLIGENCE_ENDPOINT")
    key = os.getenv("AZURE_DOCUMENTINTELLIGENCE_KEY")
    if not endpoint or not key:
        raise SystemExit("Missing AZURE_DOCUMENTINTELLIGENCE_ENDPOINT or AZURE_DOCUMENTINTELLIGENCE_KEY in environment (.env)")
    return endpoint, key

def get_client(endpoint: str, key: str):
    return DocumentIntelligenceClient(endpoint=endpoint, credential=AzureKeyCredential(key))

def analyze_file(client: DocumentIntelligenceClient, file_path: Path):
    with open(file_path, "rb") as f:
        poller = client.begin_analyze_document(MODEL_ID, body=AnalyzeDocumentRequest(bytes_source=f.read()))
    return poller.result()

def extract_tables(result) -> List[Dict[str, Any]]:
    tables_out: List[Dict[str, Any]] = []
    for idx, table in enumerate(result.tables or []):
        rows = table.row_count
        cols = table.column_count
        matrix: List[List[str]] = [["" for _ in range(cols)] for _ in range(rows)]
        for cell in table.cells:
            r = cell.row_index
            c = cell.column_index
            text = cell.content if hasattr(cell, 'content') and cell.content else ""
            row_span = getattr(cell, 'row_span', 1) or 1
            col_span = getattr(cell, 'column_span', 1) or 1
            for rr in range(r, r + row_span):
                for cc in range(c, c + col_span):
                    matrix[rr][cc] = text
        tables_out.append({
            "table_index": idx,
            "cells": matrix
        })
    return tables_out

def iter_pdfs(path: Path) -> Iterable[Path]:
    if path.is_file():
        if path.suffix.lower() == ".pdf":
            yield path
    else:
        for p in sorted(path.glob("**/*.pdf")):
            if p.is_file():
                yield p

def filter_rows_date_pattern(tables: List[Dict[str, Any]], pattern: re.Pattern) -> List[List[str]]:
    matched: List[List[str]] = []
    for t in tables:
        for row in t["cells"]:
            if len(row) < 2:
                continue
            col0 = (row[0] or "").strip()
            col1 = (row[1] or "").strip()
            if pattern.match(col0) and pattern.match(col1):
                matched.append(row)
    return matched

def filter_tables_and_merge_rows(tables: List[Dict[str, Any]], pattern: re.Pattern) -> List[List[str]]:
    """Return processed rows.

    Logic:
    1. If a table contains at least one row whose first two columns both match date pattern -> include the whole table.
    2. Within an included table, treat rows with blank/missing first two columns as continuation rows belonging to the most recent date row.
       Merge their non-empty remaining column values into that prior row (append into the first empty slot or concatenate with space if already filled).
    3. Tables without any date row are skipped entirely.
    """
    processed: List[List[str]] = []
    for t in tables:
        rows = t["cells"]
        has_date = False
        for r in rows:
            if len(r) >= 2 and pattern.match((r[0] or "").strip() or "") and pattern.match((r[1] or "").strip() or ""):
                has_date = True
                break
        if not has_date:
            continue  # skip table
        # Now process merging
        current_anchor: List[str] | None = None
        for r in rows:
            # Defensive copy to avoid mutating original matrix
            row = list(r)
            if len(row) < 2:
                # treat as continuation if anchor exists
                if current_anchor is not None:
                    _merge_continuation(current_anchor, row)
                continue
            c0 = (row[0] or "").strip()
            c1 = (row[1] or "").strip()
            if pattern.match(c0) and pattern.match(c1):
                # New anchor row
                processed.append(row)
                current_anchor = row
            else:
                # Continuation if first two columns empty
                if (not c0) and (not c1) and current_anchor is not None:
                    _merge_continuation(current_anchor, row)
                else:
                    # Non-date row with content in first columns -> treat as its own line
                    processed.append(row)
                    current_anchor = row  # becomes new anchor even if not a date row
    return processed

def _merge_continuation(anchor: List[str], continuation: List[str]):
    """Merge continuation row cells (from col2 onward) into anchor.
    Rules:
    - Start at column index 2.
    - If anchor has empty cell -> move continuation cell there.
    - Else concatenate with a space (avoid duplicate spaces) if continuation cell non-empty and differs.
    - Extend anchor if continuation has more columns.
    """
    for idx in range(2, len(continuation)):
        val = (continuation[idx] or "").strip()
        if not val:
            continue
        if idx >= len(anchor):
            # pad anchor up to idx
            anchor.extend(["" for _ in range(idx - len(anchor) + 1)])
        if not anchor[idx]:
            anchor[idx] = val
        else:
            if val not in anchor[idx]:  # avoid duplicating exact value
                anchor[idx] = anchor[idx].rstrip() + " " + val

def write_consolidated(rows: List[List[str]], out_file: Path, include_source: bool):
    # unchanged except description line; will still work for new logic
    if not rows:
        console.print("[yellow]No matching rows found; nothing written.")
        return
    max_cols = max(len(r) for r in rows)
    header = []
    if include_source:
        header.extend(["source_file", "table_index"])  # metadata columns
    header.extend([f"col{i}" for i in range(max_cols)])
    with open(out_file, "w", newline="", encoding="utf-8") as f:
        writer = csv.writer(f)
        writer.writerow(header)
        for r in rows:
            meta = []
            if include_source:
                source = getattr(r, '__source_file__', '')
                table_idx = getattr(r, '__table_index__', '')
                meta = [source, table_idx]
            padded = list(r) + ["" for _ in range(max_cols - len(r))]
            writer.writerow(meta + padded)
    console.print(f"[green]Wrote consolidated CSV: {out_file}")

def parse_args():
    p = argparse.ArgumentParser(description="Extract rows from tables with date anchors; optionally filter by SPEI keywords in third column.")
    p.add_argument("input", type=Path, help="Path to a PDF file or a directory containing PDFs")
    p.add_argument("--outdir", type=Path, default=Path("output"), help="Directory to place consolidated file (default: output)")
    p.add_argument("--outfile", default="consolidated_dates.csv", help="Output CSV filename (default: consolidated_dates.csv)")
    p.add_argument("--pattern", default=DEFAULT_DATE_PATTERN, help="Regex for date token match applied to first two columns (default provided)")
    p.add_argument("--include-source", action="store_true", help="Include source_file and table_index metadata columns")
    p.add_argument("--limit", type=int, default=0, help="Optional limit on number of PDFs processed (0 = no limit)")
    p.add_argument("--no-spei-filter", action="store_true", help="Disable SPEI filtering (keep all rows from included tables)")
    return p.parse_args()

def main():
    args = parse_args()
    args.outdir.mkdir(parents=True, exist_ok=True)
    pattern = re.compile(args.pattern, re.IGNORECASE)
    endpoint, key = load_settings()
    client = get_client(endpoint, key)

    all_rows: List[List[str]] = []
    count = 0
    for pdf_path in iter_pdfs(args.input):
        if args.limit and count >= args.limit:
            break
        count += 1
        console.print(f"[cyan]Analyzing {pdf_path}...")
        try:
            result = analyze_file(client, pdf_path)
        except Exception as e:
            console.print(f"[red]Failed {pdf_path}: {e}")
            continue
        tables = extract_tables(result)
        rows_processed = filter_tables_and_merge_rows(tables, pattern)
        if not args.no_spei_filter:
            rows_processed = [r for r in rows_processed if len(r) >= 3 and any(k in (r[2] or '').upper() for k in SPEI_KEYWORDS)]
        if args.include_source and rows_processed:
            enriched = []
            for r in rows_processed:
                class Row(list):
                    pass
                r_obj = Row(r)
                setattr(r_obj, '__source_file__', pdf_path.name)
                setattr(r_obj, '__table_index__', '*')
                enriched.append(r_obj)
            rows_processed = enriched
        all_rows.extend(rows_processed)

    out_file = args.outdir / args.outfile
    write_consolidated(all_rows, out_file, args.include_source)
    console.print(f"[bold green]Done. Processed {count} PDF(s); output {len(all_rows)} row(s).")

if __name__ == "__main__":
    main()
