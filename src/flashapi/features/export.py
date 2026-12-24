"""Exports: CSV (built in), XLSX and PDF (optional dependencies)."""

from __future__ import annotations

import csv
import io
import json
import re
from datetime import date, datetime, time, timezone
from enum import Enum
from typing import Any

from flashapi.core.problem import FlashAPIError
from flashapi.core.schema import FieldType, ModelSchema
from flashapi.core.visibility import export_fields

CONTENT_TYPES = {
    "csv": "text/csv",
    "xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    "pdf": "application/pdf",
}

_SHEET_ROWS = 1_048_575  # what a sheet holds under its header
_UNPRINTABLE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")


def export(schema: ModelSchema, items: list[dict[str, Any]], params) -> tuple[bytes, str, str]:
    """The file a request asks for: its content, its media type and its name. Raises FlashAPIError."""
    fmt = (params.get("format") or "csv").lower()
    if fmt not in EXPORTERS:
        raise FlashAPIError("INVALID_PARAMETER", f"Unsupported format: {fmt}. Use csv, xlsx, or pdf")
    allowed = export_fields(schema)
    available = [f.name for f in schema.fields if f.name in allowed]
    asked = [name.strip() for name in (params.get("fields") or "").split(",") if name.strip()]
    fields = [name for name in dict.fromkeys(asked) if name in available] if asked else available
    if not fields:
        raise FlashAPIError("INVALID_PARAMETER", f"No valid fields. Available: {', '.join(available)}")
    kinds = {f.name: f.type for f in schema.fields}
    rows = [{name: _typed(item.get(name), kinds[name]) for name in fields} for item in items]
    try:
        content = EXPORTERS[fmt](rows, fields, title=schema.name) if fmt == "pdf" else EXPORTERS[fmt](rows, fields)
    except ImportError as e:
        raise FlashAPIError("FORMAT_UNAVAILABLE", str(e)) from e
    return content, CONTENT_TYPES[fmt], f"{schema.plural}.{fmt}"


def _typed(value: Any, kind: FieldType) -> Any:
    """Storages give dates as text: a spreadsheet sorts them only as dates."""
    reader = {FieldType.DATE: date, FieldType.DATETIME: datetime, FieldType.TIME: time}.get(kind)
    if reader is None or not isinstance(value, str):
        return value
    try:
        return reader.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return value


def _plain(value: Any) -> Any:
    """A value as every format can write it: text, a number, a boolean or a date."""
    if isinstance(value, Enum):
        value = value.value
    if isinstance(value, (dict, list, tuple)):
        return json.dumps(value, ensure_ascii=False, default=str)
    if value is None or isinstance(value, (str, int, float, bool, date, time)):
        return value
    from decimal import Decimal

    return value if isinstance(value, Decimal) else str(value)


def _text(value: Any) -> str:
    value = _plain(value)
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    return value.isoformat() if isinstance(value, (date, time)) else str(value)


def _inert(value: Any) -> str:
    """A stored text starting like a formula must not run in the spreadsheet of whoever opens it."""
    text = _text(value)
    return "'" + text if not isinstance(value, (int, float)) and looks_like_formula(text) else text


def looks_like_formula(text: str) -> bool:
    """Leading quotes do not count, so that an import can tell the one added above from the user's."""
    return text.lstrip("'").startswith(("=", "+", "-", "@", "\t", "\r"))


def export_csv(items: list[dict[str, Any]], fields: list[str]) -> bytes:
    output = io.StringIO(newline="")
    writer = csv.writer(output, delimiter=";")
    writer.writerow(fields)
    writer.writerows([_inert(item.get(name)) for name in fields] for item in items)
    return output.getvalue().encode("utf-8-sig")  # the mark tells Excel that this is UTF-8


def _cell(value: Any) -> Any:
    """What openpyxl accepts for a value: it raises on the rest."""
    value = _plain(value)
    if isinstance(value, datetime) and value.tzinfo:
        value = value.astimezone(timezone.utc).replace(tzinfo=None)
    if isinstance(value, time) and value.tzinfo:
        value = value.replace(tzinfo=None)
    if isinstance(value, date) and value.year < 1900:
        return value.isoformat()  # Excel has no date before
    if isinstance(value, int) and abs(value) > 2**53:
        return str(value)  # Excel would round it
    return _UNPRINTABLE.sub("", value) if isinstance(value, str) else value


def export_xlsx(items: list[dict[str, Any]], fields: list[str]) -> bytes:
    try:
        import openpyxl
        from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
        from openpyxl.utils import get_column_letter
    except ImportError as e:
        raise ImportError("openpyxl is required for XLSX export: pip install openpyxl") from e

    header_font = Font(bold=True, color="FFFFFF", size=11)
    header_fill = PatternFill(start_color="2563EB", end_color="2563EB", fill_type="solid")
    thin = Side(style="thin")
    border = Border(left=thin, right=thin, top=thin, bottom=thin)
    middle, center = Alignment(vertical="center"), Alignment(horizontal="center", vertical="center")

    wb = openpyxl.Workbook()
    for start in range(0, max(len(items), 1), _SHEET_ROWS):  # past the limit of a sheet, the next one
        ws = wb.active if start == 0 else wb.create_sheet()
        widths = [len(name) for name in fields]
        for col, name in enumerate(fields, 1):
            cell = ws.cell(row=1, column=col, value=name)
            cell.font, cell.fill, cell.alignment, cell.border = header_font, header_fill, center, border
        for row, item in enumerate(items[start:start + _SHEET_ROWS], 2):
            for col, name in enumerate(fields, 1):
                value = _cell(item.get(name))
                cell = ws.cell(row=row, column=col, value=value)
                if isinstance(value, str):
                    cell.data_type = "s"  # text, even when it starts with "="
                cell.border, cell.alignment = border, middle
                if value is not None:
                    widths[col - 1] = max(widths[col - 1], len(str(value)))
        for col, width in enumerate(widths, 1):
            ws.column_dimensions[get_column_letter(col)].width = min(width + 3, 50)
        ws.freeze_panes = "A2"
        ws.auto_filter.ref = ws.dimensions

    output = io.BytesIO()
    wb.save(output)
    return output.getvalue()


def export_pdf(items: list[dict[str, Any]], fields: list[str], title: str = "Export") -> bytes:
    try:
        from reportlab.lib import colors
        from reportlab.lib.pagesizes import A4, landscape
        from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
        from reportlab.pdfbase.pdfmetrics import stringWidth
        from reportlab.platypus import LongTable, Paragraph, SimpleDocTemplate, Spacer, TableStyle
    except ImportError as e:
        raise ImportError("reportlab is required for PDF export: pip install reportlab") from e
    from xml.sax.saxutils import escape

    size, head_size, pad, margin, narrowest = 7, 8, 4, 28, 40
    cell_style = ParagraphStyle("cell", fontName="Helvetica", fontSize=size, leading=size + 2, splitLongWords=1)
    head_style = ParagraphStyle("head", parent=cell_style, fontName="Helvetica-Bold", fontSize=head_size,
                                leading=head_size + 2, textColor=colors.white, alignment=1)
    rows = [[_text(item.get(name)) for name in fields] for item in items]

    # each column gets the room its content needs, up to a third of the page
    page_width, page_height = landscape(A4)
    room = page_width - 2 * margin
    wanted = []
    for i, name in enumerate(fields):
        width = stringWidth(name, "Helvetica-Bold", head_size)
        for row in rows[:200]:
            width = max(width, stringWidth(row[i][:200], "Helvetica", size))
        wanted.append(min(max(width + 2 * pad + 1, narrowest), room / 3))
    total = sum(wanted)
    if total > room and narrowest * len(fields) <= room:
        shrinkable = total - narrowest * len(fields)
        excess = total - room
        wanted = [w - (w - narrowest) * excess / shrinkable for w in wanted]
    elif total < room:
        wanted = [w * room / total for w in wanted]
    else:
        page_width = total + 2 * margin  # widen the page rather than cut columns off

    def fitted(text: str, i: int, style) -> Any:
        """Plain text is much faster to lay out: a paragraph only where lines must be broken."""
        if style is cell_style and "\n" not in text and len(text) < 200 \
                and stringWidth(text, "Helvetica", size) <= wanted[i] - 2 * pad:
            return text
        return Paragraph(escape(text).replace("\n", "<br/>"), style)

    data = [[fitted(name, i, head_style) for i, name in enumerate(fields)]]
    data += [[fitted(text, i, cell_style) for i, text in enumerate(row)] for row in rows]
    # a text taller than a page goes on to the next one
    table = LongTable(data, colWidths=wanted, repeatRows=1, splitInRow=1)
    table.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#2563EB")),
        ("FONTSIZE", (0, 1), (-1, -1), size),
        ("VALIGN", (0, 0), (-1, 0), "MIDDLE"),
        ("VALIGN", (0, 1), (-1, -1), "TOP"),
        ("GRID", (0, 0), (-1, -1), 0.5, colors.HexColor("#E5E7EB")),
        ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, colors.HexColor("#F9FAFB")]),
        *[(side + "PADDING", (0, 0), (-1, -1), pad) for side in ("TOP", "BOTTOM", "LEFT", "RIGHT")],
    ]))

    def footer(canvas, doc) -> None:
        canvas.setFont("Helvetica", size)
        canvas.setFillColor(colors.HexColor("#4B5563"))
        canvas.drawString(margin, margin / 2, datetime.now().strftime("%Y-%m-%d %H:%M"))
        canvas.drawRightString(page_width - margin, margin / 2, str(doc.page))

    output = io.BytesIO()
    SimpleDocTemplate(
        output, pagesize=(page_width, page_height), leftMargin=margin, rightMargin=margin,
        topMargin=margin, bottomMargin=margin, title=title,
    ).build([Paragraph(escape(title), getSampleStyleSheet()["Title"]), Spacer(1, 6), table],
            onFirstPage=footer, onLaterPages=footer)
    return output.getvalue()


EXPORTERS = {"csv": export_csv, "xlsx": export_xlsx, "pdf": export_pdf}
