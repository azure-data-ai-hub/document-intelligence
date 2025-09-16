import os
import argparse
import csv
import json
from pathlib import Path
from typing import List, Dict, Any

from dotenv import load_dotenv
from rich.console import Console
from rich.table import Table as RichTable
from rich import box

from azure.ai.documentintelligence import DocumentIntelligenceClient
from azure.ai.documentintelligence.models import AnalyzeDocumentRequest
from azure.core.credentials import AzureKeyCredential

console = Console()

MODEL_ID = "prebuilt-layout"  # Extracts tables, text, selection marks


def load_settings():
    load_dotenv()
    endpoint = os.getenv("AZURE_DOCUMENTINTELLIGENCE_ENDPOINT")
    key = os.getenv("AZURE_DOCUMENTINTELLIGENCE_KEY")
    api_version = os.getenv("AZURE_DOCUMENTINTELLIGENCE_API_VERSION") or None
    if not endpoint or not key:
        raise SystemExit("Missing AZURE_DOCUMENTINTELLIGENCE_ENDPOINT or AZURE_DOCUMENTINTELLIGENCE_KEY in environment (.env)")
    return endpoint, key, api_version


def get_client(endpoint: str, key: str, api_version: str | None):
    # sdk picks default if api_version None
    return DocumentIntelligenceClient(endpoint=endpoint, credential=AzureKeyCredential(key))


def analyze_file(client: DocumentIntelligenceClient, file_path: Path):
    with open(file_path, "rb") as f:
        poller = client.begin_analyze_document(MODEL_ID, body=AnalyzeDocumentRequest(bytes_source=f.read()))
    result = poller.result()
    return result


def extract_tables(result) -> List[Dict[str, Any]]:
    tables_out: List[Dict[str, Any]] = []
    for idx, table in enumerate(result.tables or []):
        rows = table.row_count
        cols = table.column_count
        # Initialize matrix
        matrix: List[List[str]] = [["" for _ in range(cols)] for _ in range(rows)]
        for cell in table.cells:
            r = cell.row_index
            c = cell.column_index
            text = cell.content if hasattr(cell, 'content') and cell.content else ""  # new SDK property
            # handle row_span / column_span
            row_span = getattr(cell, 'row_span', 1) or 1
            col_span = getattr(cell, 'column_span', 1) or 1
            for rr in range(r, r + row_span):
                for cc in range(c, c + col_span):
                    matrix[rr][cc] = text
        tables_out.append({
            "table_index": idx,
            "row_count": rows,
            "column_count": cols,
            "cells": matrix
        })
    return tables_out


def save_as_csv(tables: List[Dict[str, Any]], output_dir: Path, stem: str):
    for t in tables:
        filename = output_dir / f"{stem}_table{t['table_index']}.csv"
        with open(filename, "w", newline="", encoding="utf-8") as f:
            writer = csv.writer(f)
            for row in t["cells"]:
                writer.writerow(row)
        console.print(f"[green]Wrote {filename}")


def save_as_json(tables: List[Dict[str, Any]], output_dir: Path, stem: str):
    filename = output_dir / f"{stem}_tables.json"
    with open(filename, "w", encoding="utf-8") as f:
        json.dump(tables, f, ensure_ascii=False, indent=2)
    console.print(f"[green]Wrote {filename}")


def pretty_print_tables(tables: List[Dict[str, Any]]):
    for t in tables:
        rt = RichTable(title=f"Table {t['table_index']} ({t['row_count']}x{t['column_count']})", box=box.SIMPLE_HEAVY)
        # Add columns
        for col in range(t['column_count']):
            rt.add_column(f"C{col}")
        for row in t['cells']:
            rt.add_row(*[cell if cell else "" for cell in row])
        console.print(rt)


def parse_args():
    p = argparse.ArgumentParser(description="Extract tables from a PDF using Azure Document Intelligence prebuilt-layout model")
    p.add_argument("input", type=Path, help="Path to PDF file")
    p.add_argument("--out", type=Path, default=Path("output"), help="Output directory (default: output)")
    p.add_argument("--format", choices=["csv", "json", "both"], default="both", help="Output format")
    p.add_argument("--no-pretty", action="store_true", help="Skip console pretty print")
    return p.parse_args()


def main():
    args = parse_args()
    if not args.input.exists():
        raise SystemExit(f"Input file not found: {args.input}")
    args.out.mkdir(parents=True, exist_ok=True)

    endpoint, key, api_version = load_settings()
    client = get_client(endpoint, key, api_version)

    console.print(f"[cyan]Analyzing {args.input} with model {MODEL_ID}...")
    result = analyze_file(client, args.input)

    tables = extract_tables(result)
    if not tables:
        console.print("[yellow]No tables found.")
        return

    stem = args.input.stem
    if args.format in ("csv", "both"):
        save_as_csv(tables, args.out, stem)
    if args.format in ("json", "both"):
        save_as_json(tables, args.out, stem)

    if not args.no_pretty:
        pretty_print_tables(tables)

    console.print(f"[bold green]Done. Extracted {len(tables)} table(s).")


if __name__ == "__main__":
    main()
