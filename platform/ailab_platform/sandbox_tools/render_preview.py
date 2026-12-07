"""Render a preview of an office file. Runs INSIDE the sandbox (copied there by the Broker).

    python render_preview.py <file> <out_dir>

Prints one JSON line: {"kind": "pages", "pages": [names...]} for slides / documents / PDFs (JPEG per page)
or {"kind": "sheets", "data": "sheets.json"} for spreadsheets, or {"error": "..."}.
Only standard tools of the sandbox image are used: LibreOffice, pdftoppm, openpyxl.
"""

from __future__ import annotations

import csv
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import zipfile
from pathlib import Path

PAGES = {".pptx", ".potx", ".ppt", ".odp", ".docx", ".doc", ".odt", ".pdf", ".rtf"}
SHEETS = {".xlsx", ".xlsm", ".xls", ".ods", ".csv", ".tsv"}
PRESENTATIONS = {".pptx", ".potx", ".ppt", ".odp"}
# Slide N must stay page N: the viewer and the slide text count hidden slides too.
PRESENTATION_PDF = 'pdf:impress_pdf_Export:{"ExportHiddenSlides":{"type":"boolean","value":"true"}}'
MAX_PAGES = 40
MAX_ROWS, MAX_COLS = 200, 40
MAX_SHEETS = 20
MAX_CELL_CHARS = 2000
MAX_SHEET_CHARS = 1_000_000
MAX_SHEET_MARKS = 200


def check_archive(source: Path) -> None:
    if source.suffix.lower() not in {".docx", ".xlsx", ".xlsm", ".pptx", ".potx", ".odt", ".ods", ".odp", ".odf", ".zip"}:
        return
    with zipfile.ZipFile(source) as archive:
        entries = archive.infolist()
        if len(entries) > 2048 or sum(entry.file_size for entry in entries) > 128 * 1024 * 1024:
            raise ValueError("archive_limit")
        if any(entry.file_size > max(1, entry.compress_size) * 200 for entry in entries):
            raise ValueError("archive_limit")


def _recalc_profile(profile: Path) -> None:
    """Make LibreOffice recalculate formulas when it loads a workbook.

    Excel files default to "never recalculate" (Calc/Formula/Load
    OOXMLRecalcMode = 1), so a sheet whose cells carry only formulas and no
    cached result exports empty cells: the preview then shows blanks where the
    numbers should be. 0 = always recalculate on load.
    """
    user = profile / "user"
    user.mkdir(parents=True, exist_ok=True)
    target = user / "registrymodifications.xcu"
    if target.exists():
        return
    target.write_text(
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<oor:items xmlns:oor="http://openoffice.org/2001/registry"'
        ' xmlns:xs="http://www.w3.org/2001/XMLSchema"'
        ' xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance">\n'
        '  <item oor:path="/org.openoffice.Office.Calc/Formula/Load">'
        '<prop oor:name="OOXMLRecalcMode" oor:op="fuse"><value>0</value></prop></item>\n'
        '  <item oor:path="/org.openoffice.Office.Calc/Formula/Load">'
        '<prop oor:name="ODFRecalcMode" oor:op="fuse"><value>0</value></prop></item>\n'
        "</oor:items>\n",
        encoding="utf-8",
    )


def soffice(src: Path, fmt: str, outdir: Path) -> Path:
    out = outdir / f"{src.stem}.{fmt.split(':')[0]}"
    if os.environ.get("AILAB_LO_LISTENER"):
        try:
            subprocess.run(
                [
                    "/usr/bin/python3",
                    os.environ.get("AILAB_LO_CLIENT", "/workspace/.ailab/uno_convert.py"),
                    str(src),
                    str(out),
                    fmt.partition(":")[2],
                ],
                check=True,
                capture_output=True,
                timeout=90,
            )
            if out.exists():
                return out
        except (OSError, subprocess.SubprocessError):
            pass
        out.unlink(missing_ok=True)
        if os.environ.get("AILAB_LO_STRICT"):
            raise RuntimeError("LibreOffice listener failed")
        # A failed listener can retain a profile lock; the cold fallback must
        # use a fresh profile rather than forward to the broken instance.
        configured = None
        # An interrupted UNO export can leave temporary/locked output state even
        # after its target is unlinked. Recover in a fresh namespace; the caller
        # owns outdir and cleans this directory with the rest of the render job.
        outdir = Path(tempfile.mkdtemp(prefix="lo-recovery-", dir=outdir))
        out = outdir / out.name
    else:
        configured = os.environ.get("AILAB_LO_PROFILE")
    profile = Path(configured) if configured else Path(tempfile.mkdtemp(prefix="lo-profile-"))
    _recalc_profile(profile)
    try:
        subprocess.run(
            [
                "soffice",
                f"-env:UserInstallation=file://{profile}",
                "--headless",
                "--convert-to",
                PRESENTATION_PDF if fmt == "pdf" and src.suffix.lower() in PRESENTATIONS else fmt,
                "--outdir",
                str(outdir),
                str(src),
            ],
            check=True,
            capture_output=True,
            timeout=90,
        )
    finally:
        if not configured:
            shutil.rmtree(profile, ignore_errors=True)
    if not out.exists():
        raise RuntimeError(f"LibreOffice produced no {fmt} for {src.name}")
    return out


MAX_PAGE_TEXT = 1500
MAX_TEXT_PAGES = 40


def page_text(pdf: Path, count: int | None) -> list[str]:
    """The text of each printed page, so a citation can name one of them.

    The viewer selects from this very PDF, so its quote is checked against the page it read.
    """
    limit = min(count if count is not None else MAX_TEXT_PAGES, MAX_TEXT_PAGES)
    if limit < 1:
        return []
    try:
        result = subprocess.run(
            ["pdftotext", "-layout", "-enc", "UTF-8", "-f", "1", "-l", str(limit), str(pdf), "-"],
            capture_output=True,
            text=True,
            timeout=60,
            check=True,
        )
    except (subprocess.SubprocessError, OSError):
        return []  # a missing text layer must not fail a render the images already produced
    # Empty pages keep their place: page N is the Nth entry, whatever it holds.
    pages = [page.strip()[:MAX_PAGE_TEXT] for page in result.stdout.split("\f")[:limit]]
    return pages if any(pages) else []


def pdf_only(src: Path, out: Path) -> dict:
    """The document as a PDF and nothing else: the shape this tool produced before page images."""
    target = out / "document.pdf"
    if src.suffix.lower() == ".pdf":
        shutil.copyfile(src, target)
    else:
        converted = soffice(src, "pdf", out)
        if converted != target:
            converted.replace(target)
    try:
        info = subprocess.run(["pdfinfo", str(target)], capture_output=True, text=True, timeout=15, check=True)
        match = re.search(r"^Pages:\s+(\d+)", info.stdout, re.MULTILINE)
        count = int(match[1]) if match else None
    except Exception:
        count = None
    return {"kind": "pdf", "pdf": "document.pdf", "page_count": count}


def sheet_starts(pdf: Path) -> list[dict] | None:
    """First rendered page of each printed sheet, from the bookmark Calc writes per sheet.

    Empty and hidden sheets print nothing and get no bookmark. None means the
    PDF carries no usable sheet outline; callers then report the mapping unknown.
    """
    try:
        from pypdf import PdfReader

        reader = PdfReader(pdf)
        starts = []
        for item in reader.outline:
            if isinstance(item, list):
                continue
            if len(starts) >= MAX_SHEET_MARKS:
                return None
            starts.append({"sheet": str(item.title)[:120], "first_page": reader.get_destination_page_number(item) + 1})
    except Exception:
        return None
    pages = [item["first_page"] for item in starts]
    return starts if starts and pages == sorted(set(pages)) and pages[0] >= 1 else None


def pages(src: Path, out: Path, selected: list[int] | None = None, *, save_pdf: bool = False, sheets: bool = False) -> dict:
    with tempfile.TemporaryDirectory() as tmp:
        convert_started = time.monotonic()
        pdf = src if src.suffix.lower() == ".pdf" else soffice(src, "pdf", Path(tmp))
        convert_seconds = time.monotonic() - convert_started
        info = subprocess.run(["pdfinfo", str(pdf)], capture_output=True, text=True, timeout=15, check=True)
        match = re.search(r"^Pages:\s+(\d+)", info.stdout, re.MULTILINE)
        count = int(match[1]) if match else None
        starts = sheet_starts(pdf) if sheets else None
        ranges = []
        for n in selected or []:
            # Consecutive pages share one pdftoppm call; the requested order is kept between runs.
            if ranges and ranges[-1][1] + 1 == n:
                ranges[-1] = (ranges[-1][0], n)
            else:
                ranges.append((n, n))
        ranges = ranges or [(1, MAX_PAGES)]
        raster_started = time.monotonic()
        png = os.environ.get("AILAB_PAGE_PNG") == "1"
        for first, last in ranges:
            if count is not None and last > count and selected:
                raise ValueError("page_out_of_range")
            subprocess.run(
                [
                    "pdftoppm",
                    *(["-png"] if png else ["-jpeg", "-jpegopt", "quality=82"]),
                    "-scale-to",
                    "1280",
                    "-f",
                    str(first),
                    "-l",
                    str(last),
                    str(pdf),
                    str(out / "p"),
                ],
                check=True,
                capture_output=True,
                timeout=90,
            )
        raster_seconds = time.monotonic() - raster_started
        if save_pdf and pdf.stat().st_size <= 32 * 1024 * 1024:
            shutil.copyfile(pdf, out / "document.pdf")
        texts = page_text(pdf, count) if save_pdf else []
    names = sorted((p.name for p in out.glob("p-*.png" if png else "p-*.jpg")), key=lambda n: int(n[2:-4]))
    if selected:
        order = {page: index for index, page in enumerate(selected)}
        names.sort(key=lambda name: order[int(name[2:-4])])
    return {
        "kind": "pages",
        "pages": names,
        "page_count": count,
        **({"sheet_pages": starts} if sheets else {}),
        "phases": {"convert_seconds": round(convert_seconds, 3), "raster_seconds": round(raster_seconds, 3)},
        **({"pdf_cache": "document.pdf"} if (out / "document.pdf").exists() else {}),
        **({"pages_text": texts} if texts else {}),
    }


def template_thumbnail(out: Path, result: dict) -> None:
    from PIL import Image

    Image.MAX_IMAGE_PIXELS = 16_000_000
    with Image.open(out / result["pages"][0]) as image:
        width = min(480, image.width)
        size = (width, max(1, round(image.height * width / image.width)))
        image.convert("RGB").resize(size, Image.Resampling.LANCZOS).save(out / "template-thumbnail.jpg", "JPEG", quality=82)


def _color(c) -> str | None:
    try:
        if c is not None and c.type == "rgb" and isinstance(c.rgb, str) and len(c.rgb) == 8 and c.rgb[:2] != "00":
            return c.rgb[2:]
    except Exception:
        pass
    return None


def _display(v, fmt: str) -> str:
    if v is None:
        return ""
    if isinstance(v, bool):
        return "TRUE" if v else "FALSE"
    if isinstance(v, int | float):
        f = fmt or ""
        if "%" in f:
            decimals = len(f.split(".")[1].split("%")[0]) if "." in f else 0
            return f"{v * 100:.{decimals}f}%"
        prefix = "¥" if "¥" in f else "$" if "$" in f else ""
        if "#,##0" in f or prefix:
            decimals = len(f.split(".")[1].rstrip(");-_ ")) if "." in f.split(";")[0] else 0
            decimals = min(decimals, 4)
            return f"{prefix}{v:,.{decimals}f}"
        if isinstance(v, float):
            return f"{v:.6g}"
        return str(v)
    if hasattr(v, "strftime"):
        return v.strftime("%Y-%m-%d") if "h" not in (fmt or "") else v.strftime("%Y-%m-%d %H:%M")
    return str(v)


def sheets(src: Path, out: Path, *, recalculate: bool = True) -> dict:
    if src.suffix.lower() in {".csv", ".tsv"}:
        rows = []
        count = 0
        with src.open(encoding="utf-8-sig", errors="replace", newline="") as stream:
            csv.field_size_limit(200_000)
            for row in csv.reader(stream, delimiter="\t" if src.suffix.lower() == ".tsv" else ","):
                count += 1
                if count > MAX_ROWS:
                    break
                rows.append([{"v": v[:2000]} for v in row[:MAX_COLS]])
        payload = {
            "sheets": [
                {
                    "name": src.stem,
                    "rows": rows,
                    "widths": [],
                    "merged": [],
                    "charts": 0,
                    "truncated": count > MAX_ROWS,
                    "size": [count, max(map(len, rows), default=0)],
                }
            ],
            "errors": [],
        }
        (out / "sheets.json").write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        return {"kind": "sheets", "data": "sheets.json", "errors": []}
    from openpyxl import load_workbook

    with tempfile.TemporaryDirectory() as tmp:
        native = src.suffix.lower() in (".xlsx", ".xlsm")
        if recalculate and shutil.which("soffice"):
            # LibreOffice recalculates on load and stores the results, so formula cells get values (openpyxl alone cannot)
            recalced = soffice(src, "xlsx:Calc MS Excel 2007 XML", Path(tmp))
        elif native:
            recalced = src  # no LibreOffice (a dev machine): formulas are shown as written, without values
        else:
            raise RuntimeError("LibreOffice is needed to preview this kind of spreadsheet")
        values = load_workbook(recalced, data_only=True, read_only=not recalculate)
        styles = load_workbook(src if native else recalced, read_only=not recalculate)
        result = []
        errors = []
        char_budget = MAX_SHEET_CHARS
        for ws in values.worksheets[:MAX_SHEETS]:
            if ws.max_row is None or ws.max_column is None:
                ws.calculate_dimension(force=True)
            st = styles[ws.title] if ws.title in styles.sheetnames else ws
            nrows, ncols = min(ws.max_row, MAX_ROWS), min(ws.max_column, MAX_COLS)
            rows = []
            for value_row, style_row in zip(
                ws.iter_rows(max_row=nrows, max_col=ncols), st.iter_rows(max_row=nrows, max_col=ncols), strict=True
            ):
                row = []
                for cell, sc in zip(value_row, style_row, strict=True):
                    text = _display(cell.value, sc.number_format)[:MAX_CELL_CHARS]
                    if not text and isinstance(sc.value, str) and sc.value.startswith("=") and recalced is src:
                        text = sc.value[:MAX_CELL_CHARS]
                    if text.startswith("#") and text.rstrip("!?0/") in ("#DIV", "#REF", "#VALUE", "#NAME", "#N/A", "#NUM", "#NULL"):
                        errors.append(f"{ws.title}!{cell.coordinate} {text}")
                    text = text[: max(0, char_budget)]
                    char_budget -= len(text)
                    item = {"v": text}
                    if sc.font is not None and sc.font.bold:
                        item["b"] = 1
                    if sc.fill is not None and sc.fill.fill_type == "solid" and (bg := _color(sc.fill.fgColor)):
                        item["bg"] = bg
                    if sc.font is not None and (fg := _color(sc.font.color)):
                        item["fg"] = fg
                    if isinstance(cell.value, int | float) and not isinstance(cell.value, bool):
                        item["n"] = 1
                    if isinstance(sc.value, str) and sc.value.startswith("="):
                        item["f"] = sc.value[:200]
                    row.append(item)
                rows.append(row)
            # charts and formatting stretch max_row far past the data: drop the empty tail
            while rows and not any(c["v"] or c.get("bg") for c in rows[-1]):
                rows.pop()
            widths = []
            for c in range(1, ncols + 1):
                from openpyxl.utils import get_column_letter

                dim = getattr(st, "column_dimensions", {}).get(get_column_letter(c))
                widths.append(round(dim.width, 1) if dim is not None and dim.width else None)
            result.append(
                {
                    "name": ws.title,
                    "rows": rows,
                    "widths": widths,
                    "merged": [str(m) for m in st.merged_cells.ranges][:200] if hasattr(st, "merged_cells") else [],
                    "charts": len(getattr(st, "_charts", [])),
                    "truncated": ws.max_row > MAX_ROWS or ws.max_column > MAX_COLS or char_budget <= 0,
                    "size": [ws.max_row, ws.max_column],
                }
            )
        values.close()
        styles.close()
    (out / "sheets.json").write_text(json.dumps({"sheets": result, "errors": errors[:50]}, ensure_ascii=False), encoding="utf-8")
    return {"kind": "sheets", "data": "sheets.json", "errors": errors[:20]}


def main() -> int:
    src, out = Path(sys.argv[1]), Path(sys.argv[2])
    out.mkdir(parents=True, exist_ok=True)
    ext = src.suffix.lower()
    try:
        check_archive(src)
        if "--pdf-legacy" in sys.argv[3:]:
            # The printed-document render failed: produce what the workspace used to get, so a
            # preview still opens - a grid for a spreadsheet, a bare PDF for everything else.
            result = sheets(src, out) if ext in SHEETS else pdf_only(src, out)
        elif "--pdf" in sys.argv[3:]:
            # One printed document for every office format, spreadsheets included: the workspace
            # then shows the same pages a library preview does, with the text of each of them.
            if ext in PAGES or ext in SHEETS:
                result = pages(src, out, save_pdf=True)
            else:
                result = {"error": f"no PDF preview for {ext} files"}
        elif ext in SHEETS and "--sheets" in sys.argv[3:]:
            result = sheets(src, out)
        elif ext in PAGES or ext in SHEETS:
            selected = None
            if "--pages" in sys.argv[3:]:
                selected = [int(n) for n in sys.argv[sys.argv.index("--pages") + 1].split(",")]
                if not 1 <= len(selected) <= MAX_PAGES or len(set(selected)) != len(selected) or any(n < 1 or n > 100000 for n in selected):
                    raise ValueError("invalid_page_selection")
            result = pages(src, out, selected, save_pdf="--save-pdf" in sys.argv[3:], sheets="--sheet-pages" in sys.argv[3:])
            if "--template-thumbnail" in sys.argv[3:]:
                template_thumbnail(out, result)
                result["thumbnail"] = "template-thumbnail.jpg"
        else:
            result = {"error": f"no preview for {ext} files"}
    except subprocess.TimeoutExpired:
        result = {"error": "rendering timed out"}
    except Exception as exc:
        result = {"error": f"{type(exc).__name__}: {exc}"[:500]}
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
