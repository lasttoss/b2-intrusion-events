#!/usr/bin/env bash
# Build the submission PDF from docs/report/report.md.
#
# The page budget (2 A4) is part of the requirement, so it is checked here instead of being eyeballed: the
# script fails if the PDF is longer than two pages.
set -euo pipefail
cd "$(dirname "$0")/.."

OUT="docs/report/report.pdf"
python3 - <<'PYGEN'
import pathlib
import markdown

css = pathlib.Path("docs/report/report.css").read_text()
body = markdown.markdown(pathlib.Path("docs/report/report.md").read_text(),
                         extensions=["tables", "fenced_code"])
pathlib.Path("/tmp/b2-report.html").write_text(
    f'<!doctype html><html><head><meta charset="utf-8"><style>{css}</style></head>'
    f"<body>{body}</body></html>")
PYGEN

command -v weasyprint >/dev/null || { echo "weasyprint not installed (pip install weasyprint)"; exit 1; }
weasyprint /tmp/b2-report.html "$OUT"

pages=$(pdfinfo "$OUT" | awk '/^Pages/{print $2}')
echo "$OUT: $pages pages"
[ "$pages" -le 2 ] || { echo "FAIL: the report body must fit two A4 pages"; exit 1; }
