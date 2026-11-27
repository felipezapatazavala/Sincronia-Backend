import csv
import io
import re
import xml.sax.saxutils as saxutils
import zipfile
from datetime import datetime, timezone
from typing import Any, Optional

from rut_utils import calcular_montos_bhe, calcular_montos_tributarios, formatear_rut_visual


def calcular_totales_pago_export(pay: dict[str, Any]) -> tuple[int, int, int, str]:
    """Resuelve (monto_bruto, retencion_sii, monto_liquido, tipo_documento) sin inflar 0% en e-Boleta/Sociedades."""
    tipo_doc = str(pay.get("tipoDocumento") or "bhe").strip().lower()
    if tipo_doc not in {"bhe", "eboleta_exenta", "eboleta_afecta"}:
        tipo_doc = "bhe"
    tipo_ret = str(pay.get("tipoRetencion") or "").strip().lower()
    bruto = int(pay.get("montoBruto") or pay.get("monto") or 0)
    ret = int(pay.get("retencionSII") or 0)
    if tipo_doc in {"eboleta_exenta", "eboleta_afecta"} or tipo_ret == "sin_retencion":
        ret = 0
    elif pay.get("boletaEmitida") and ret == 0 and bruto > 0 and tipo_ret == "":
        _, ret, _ = calcular_montos_bhe(bruto)
    liq = max(0, bruto - ret)
    return bruto, ret, liq, tipo_doc


def etiqueta_documento_sii(tipo_documento: str) -> str:
    doc = (tipo_documento or "bhe").strip().lower()
    if doc == "eboleta_exenta":
        return "e-Boleta Exenta (DTE 41)"
    if doc == "eboleta_afecta":
        return "e-Boleta Afecta IVA (DTE 39)"
    return "Boleta Honorarios (BHE)"


def _fmt_clp(valor: int) -> str:
    return f"${max(0, int(valor)):,}".replace(",", ".")


def _strip_xml_invalid(text: str) -> str:
    return re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", "", text)


def _excel_col_name(idx: int) -> str:
    out = ""
    n = idx + 1
    while n > 0:
        n, rem = divmod(n - 1, 26)
        out = chr(65 + rem) + out
    return out


def _sanitize_sheet_name(name: str, existing: set[str]) -> str:
    cleaned = re.sub(r"[:\\/?*\[\]]", " ", name).strip() or "Hoja"
    base = cleaned[:31]
    candidate = base
    suffix = 2
    while candidate in existing:
        tag = f" {suffix}"
        candidate = f"{base[: 31 - len(tag)]}{tag}"
        suffix += 1
    existing.add(candidate)
    return candidate


def build_xlsx_bytes(sheets: list[tuple[str, list[str], list[list[Any]]]]) -> bytes:
    """Genera un archivo Excel OOXML (.xlsx) con múltiples hojas y sin dependencias externas."""
    used_names: set[str] = set()
    normalized_sheets = [
        (_sanitize_sheet_name(title, used_names), headers, rows)
        for title, headers, rows in sheets
    ]
    if not normalized_sheets:
        normalized_sheets = [("Datos", ["Sin datos"], [])]

    content_types_overrides = "\n".join(
        f'  <Override PartName="/xl/worksheets/sheet{i}.xml" '
        f'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
        for i in range(1, len(normalized_sheets) + 1)
    )
    content_types_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">\n'
        '  <Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>\n'
        '  <Default Extension="xml" ContentType="application/xml"/>\n'
        '  <Override PartName="/xl/workbook.xml" '
        'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>\n'
        '  <Override PartName="/xl/styles.xml" '
        'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"/>\n'
        f"{content_types_overrides}\n"
        "</Types>"
    )

    root_rels_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">\n'
        '  <Relationship Id="rId1" '
        'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" '
        'Target="xl/workbook.xml"/>\n'
        "</Relationships>"
    )

    wb_sheets_xml = "\n".join(
        f'    <sheet name="{saxutils.escape(title)}" sheetId="{i}" r:id="rId{i}"/>'
        for i, (title, _, _) in enumerate(normalized_sheets, start=1)
    )
    workbook_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
        '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">\n'
        f"  <sheets>\n{wb_sheets_xml}\n  </sheets>\n"
        "</workbook>"
    )

    wb_rels = "\n".join(
        [
            f'  <Relationship Id="rId{i}" '
            f'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" '
            f'Target="worksheets/sheet{i}.xml"/>'
            for i in range(1, len(normalized_sheets) + 1)
        ]
        + [
            f'  <Relationship Id="rId{len(normalized_sheets) + 1}" '
            'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" '
            'Target="styles.xml"/>'
        ]
    )
    workbook_rels_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">\n'
        f"{wb_rels}\n"
        "</Relationships>"
    )

    styles_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
        '<styleSheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">\n'
        '  <fonts count="2">\n'
        '    <font><sz val="11"/><name val="Calibri"/></font>\n'
        '    <font><b/><color rgb="FFFFFFFF"/><sz val="11"/><name val="Calibri"/></font>\n'
        "  </fonts>\n"
        '  <fills count="3">\n'
        '    <fill><patternFill patternType="none"/></fill>\n'
        '    <fill><patternFill patternType="gray125"/></fill>\n'
        '    <fill><patternFill patternType="solid"><fgColor rgb="FF6D28D9"/><bgColor indexed="64"/></patternFill></fill>\n'
        "  </fills>\n"
        '  <borders count="1"><border><left/><right/><top/><bottom/><diagonal/></border></borders>\n'
        '  <cellStyleXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0"/></cellStyleXfs>\n'
        '  <cellXfs count="2">\n'
        '    <xf numFmtId="0" fontId="0" fillId="0" borderId="0" xfId="0"/>\n'
        '    <xf numFmtId="0" fontId="1" fillId="2" borderId="0" xfId="0" applyFont="1" applyFill="1"/>\n'
        "  </cellXfs>\n"
        "</styleSheet>"
    )

    def _build_sheet_xml(headers: list[str], rows: list[list[Any]]) -> str:
        all_rows: list[tuple[int, list[Any], bool]] = []
        if headers:
            all_rows.append((1, headers, True))
        start_idx = 2 if headers else 1
        for offset, row in enumerate(rows):
            all_rows.append((start_idx + offset, row, False))

        row_chunks: list[str] = []
        for row_num, cells, is_header in all_rows:
            cell_xmls: list[str] = []
            for col_idx, val in enumerate(cells):
                ref = f"{_excel_col_name(col_idx)}{row_num}"
                style_attr = ' s="1"' if is_header else ""
                if isinstance(val, (int, float)) and not isinstance(val, bool) and not is_header:
                    cell_xmls.append(f'<c r="{ref}"{style_attr}><v>{val}</v></c>')
                else:
                    text = saxutils.escape(_strip_xml_invalid(str(val if val is not None else "")))
                    cell_xmls.append(f'<c r="{ref}" t="inlineStr"{style_attr}><is><t>{text}</t></is></c>')
            row_chunks.append(f'<row r="{row_num}">{"".join(cell_xmls)}</row>')

        max_cols = max([len(headers)] + [len(r) for r in rows] + [1])
        col_widths = "".join(f'<col min="{i}" max="{i}" width="20" customWidth="1"/>' for i in range(1, max_cols + 1))
        return (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
            '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">\n'
            f"  <cols>{col_widths}</cols>\n"
            f'  <sheetData>{"".join(row_chunks)}</sheetData>\n'
            "</worksheet>"
        )

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", content_types_xml.encode("utf-8"))
        zf.writestr("_rels/.rels", root_rels_xml.encode("utf-8"))
        zf.writestr("xl/workbook.xml", workbook_xml.encode("utf-8"))
        zf.writestr("xl/_rels/workbook.xml.rels", workbook_rels_xml.encode("utf-8"))
        zf.writestr("xl/styles.xml", styles_xml.encode("utf-8"))
        for idx, (_, headers, rows) in enumerate(normalized_sheets, start=1):
            zf.writestr(f"xl/worksheets/sheet{idx}.xml", _build_sheet_xml(headers, rows).encode("utf-8"))
    return buf.getvalue()


def build_zip_bytes(entries: list[tuple[str, bytes]]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for name, data in entries:
            zf.writestr(name, data)
    return buf.getvalue()


def _csv_bytes(headers: list[str], rows: list[list[Any]]) -> bytes:
    out = io.StringIO()
    writer = csv.writer(out)
    writer.writerow(headers)
    for row in rows:
        writer.writerow(["" if v is None else v for v in row])
    return ("\ufeff" + out.getvalue()).encode("utf-8")


def build_patients_csv_bytes(patients: list[dict[str, Any]]) -> bytes:
    headers = [
        "Nombre",
        "RUT",
        "Adulto Responsable / Apoderado",
        "Teléfono",
        "Modalidad",
        "Correo",
        "Dirección",
        "Valor Sesión",
        "Es Menor",
        "Parentesco Apoderado",
        "Teléfono Apoderado",
        "RUT Receptor BHE",
        "Correo Receptor BHE",
        "Estado",
        "Fecha Registro",
        "Fecha Primera Sesión",
        "ID",
    ]
    rows: list[list[Any]] = []
    for p in sorted(patients, key=lambda x: str(x.get("nombre") or "").lower()):
        es_menor = bool(p.get("esMenorDeEdad"))
        boleta_otro = bool(p.get("boletaAOtro"))
        receptor_nombre = (p.get("nombreBoleta") if boleta_otro and p.get("nombreBoleta") else p.get("adultoResponsable")) or ""
        rows.append(
            [
                p.get("nombre", ""),
                p.get("rut", ""),
                receptor_nombre,
                p.get("telefono", ""),
                p.get("modalidad", "Presencial"),
                p.get("correo", ""),
                p.get("direccion", ""),
                int(p.get("valorSesion", 35000) or 0),
                "Sí" if es_menor else "No",
                p.get("parentescoApoderado", "") if es_menor else "",
                p.get("telefonoApoderado", ""),
                p.get("rutBoleta", ""),
                p.get("correoBoleta", ""),
                "Activo" if p.get("esActivo", True) else "En Pausa / Alta",
                str(p.get("fechaRegistro") or "")[:10],
                str(p.get("fechaPrimeraSesion") or "")[:10],
                p.get("id", ""),
            ]
        )
    return _csv_bytes(headers, rows)


def build_appointments_csv_bytes(appointments: list[dict[str, Any]], payments: list[dict[str, Any]]) -> bytes:
    pay_by_cita = {str(p.get("citaID")): p for p in payments if p.get("citaID")}
    headers = [
        "Fecha",
        "Hora",
        "Paciente",
        "Duración (min)",
        "Modalidad",
        "Estado",
        "Pago Registrado",
        "Monto Pagado",
        "Boleta SII",
        "Folio BHE",
        "Enlace Reunión",
        "Notas",
        "ID",
    ]
    rows: list[list[Any]] = []
    for c in sorted(appointments, key=lambda x: str(x.get("fecha") or ""), reverse=True):
        fecha_raw = str(c.get("fecha") or "")
        pay = pay_by_cita.get(str(c.get("id")))
        rows.append(
            [
                fecha_raw[:10],
                fecha_raw[11:16],
                c.get("nombrePaciente", ""),
                int(c.get("duracion", 60) or 60),
                c.get("modalidad", "Presencial"),
                c.get("estado", "Agendada"),
                "Sí" if pay else "Pendiente",
                int(pay.get("monto", 0) or 0) if pay else 0,
                "Emitida" if (pay and pay.get("boletaEmitida")) else "No",
                pay.get("folioBoleta") or "" if pay else "",
                c.get("linkReunion", ""),
                c.get("notas", ""),
                c.get("id", ""),
            ]
        )
    return _csv_bytes(headers, rows)


def build_payments_csv_bytes(payments: list[dict[str, Any]], patients: list[dict[str, Any]]) -> bytes:
    pat_map = {str(p.get("id")): p for p in patients}
    headers = [
        "Fecha",
        "Paciente",
        "RUT Paciente",
        "Medio de Pago",
        "Tipo Documento SII",
        "Monto Bruto",
        "Retención SII",
        "Monto Líquido",
        "Boleta SII",
        "Folio",
        "Observación",
        "ID",
    ]
    rows: list[list[Any]] = []
    for pay in sorted(payments, key=lambda x: str(x.get("fecha") or ""), reverse=True):
        pac = pat_map.get(str(pay.get("pacienteID"))) or {}
        bruto, ret, liq, tipo_doc = calcular_totales_pago_export(pay)
        rows.append(
            [
                str(pay.get("fecha") or "")[:10],
                pay.get("nombrePaciente", ""),
                pac.get("rut", ""),
                pay.get("medio", ""),
                etiqueta_documento_sii(tipo_doc),
                bruto,
                ret,
                liq,
                "Emitida" if pay.get("boletaEmitida") else "Pendiente",
                pay.get("folioBoleta") or "",
                pay.get("observacion", ""),
                pay.get("id", ""),
            ]
        )
    return _csv_bytes(headers, rows)


# --- Generador PDF 1.4 puro en Python (sin Chromium ni dependencias externas) ---

def _pdf_escape(text: str) -> bytes:
    raw = text.replace("\r", " ").replace("\n", " ")
    encoded = raw.encode("cp1252", errors="replace")
    out = bytearray()
    for b in encoded:
        if b in (40, 41, 92):  # (, ), \
            out.append(92)
        out.append(b)
    return bytes(out)


def _approx_text_width(text: str, font_size: float) -> float:
    return len(text) * font_size * 0.50


def _wrap_text(text: str, max_width: float, font_size: float) -> list[str]:
    words = text.split()
    if not words:
        return [""]
    lines: list[str] = []
    cur = words[0]
    for w in words[1:]:
        cand = f"{cur} {w}"
        if _approx_text_width(cand, font_size) <= max_width:
            cur = cand
        else:
            lines.append(cur)
            cur = w
    lines.append(cur)
    return lines


class _SimplePdfDoc:
    def __init__(self, width: float = 595.0, height: float = 792.0) -> None:
        self.width = width
        self.height = height
        self.pages: list[list[bytes]] = []
        self.new_page()

    def new_page(self) -> None:
        self.pages.append([])

    def _y(self, top_y: float) -> float:
        return self.height - top_y

    def _cmd(self, raw: bytes) -> None:
        self.pages[-1].append(raw)

    def rect_stroke(self, x: float, top_y: float, w: float, h: float, line_w: float = 0.8, rgb: tuple[float, float, float] = (0, 0, 0)) -> None:
        y = self.height - top_y - h
        self._cmd(f"q {line_w:.2f} w {rgb[0]:.3f} {rgb[1]:.3f} {rgb[2]:.3f} RG {x:.2f} {y:.2f} {w:.2f} {h:.2f} re S Q\n".encode("ascii"))

    def rect_fill(self, x: float, top_y: float, w: float, h: float, rgb: tuple[float, float, float]) -> None:
        y = self.height - top_y - h
        self._cmd(f"q {rgb[0]:.3f} {rgb[1]:.3f} {rgb[2]:.3f} rg {x:.2f} {y:.2f} {w:.2f} {h:.2f} re f Q\n".encode("ascii"))

    def line(self, x1: float, top_y1: float, x2: float, top_y2: float, line_w: float = 0.8, rgb: tuple[float, float, float] = (0, 0, 0)) -> None:
        y1 = self._y(top_y1)
        y2 = self._y(top_y2)
        self._cmd(f"q {line_w:.2f} w {rgb[0]:.3f} {rgb[1]:.3f} {rgb[2]:.3f} RG {x1:.2f} {y1:.2f} m {x2:.2f} {y2:.2f} l S Q\n".encode("ascii"))

    def text(
        self,
        txt: str,
        x: float,
        top_y: float,
        *,
        size: float = 9.0,
        bold: bool = False,
        align: str = "left",
        width: float = 0.0,
        rgb: tuple[float, float, float] = (0, 0, 0),
    ) -> None:
        clean = str(txt or "")
        tw = _approx_text_width(clean, size)
        draw_x = x
        if width > 0 and align == "center":
            draw_x = x + max(0.0, (width - tw) / 2.0)
        elif width > 0 and align == "right":
            draw_x = x + max(0.0, width - tw)
        baseline_y = self._y(top_y + size)
        font_ref = "/F2" if bold else "/F1"
        esc = _pdf_escape(clean)
        prefix = f"q {rgb[0]:.3f} {rgb[1]:.3f} {rgb[2]:.3f} rg BT {font_ref} {size:.2f} Tf 1 0 0 1 {draw_x:.2f} {baseline_y:.2f} Tm (".encode("ascii")
        suffix = b") Tj ET Q\n"
        self._cmd(prefix + esc + suffix)

    def build_bytes(self) -> bytes:
        # Objects: 1 Catalog, 2 Pages, 3 F1, 4 F2, then 2 objs per page (Page, Stream)
        objects: list[bytes] = []
        page_obj_nums: list[int] = []
        for idx in range(len(self.pages)):
            page_obj_nums.append(5 + idx * 2)

        kids_ref = " ".join(f"{n} 0 R" for n in page_obj_nums)
        objects.append(b"<< /Type /Catalog /Pages 2 0 R >>")
        objects.append(f"<< /Type /Pages /Kids [{kids_ref}] /Count {len(self.pages)} >>".encode("ascii"))
        objects.append(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /Encoding /WinAnsiEncoding >>")
        objects.append(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica-Bold /Encoding /WinAnsiEncoding >>")

        for idx, page_cmds in enumerate(self.pages):
            page_num = 5 + idx * 2
            content_num = page_num + 1
            stream_data = b"".join(page_cmds)
            page_dict = (
                f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 {self.width:.0f} {self.height:.0f}] "
                f"/Resources << /Font << /F1 3 0 R /F2 4 0 R >> >> /Contents {content_num} 0 R >>"
            ).encode("ascii")
            stream_obj = (
                f"<< /Length {len(stream_data)} >>\nstream\n".encode("ascii")
                + stream_data
                + b"\nendstream"
            )
            objects.append(page_dict)
            objects.append(stream_obj)

        out = bytearray(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")
        offsets: list[int] = [0]
        for obj_id, obj_body in enumerate(objects, start=1):
            offsets.append(len(out))
            out.extend(f"{obj_id} 0 obj\n".encode("ascii"))
            out.extend(obj_body)
            out.extend(b"\nendobj\n")

        xref_pos = len(out)
        out.extend(f"xref\n0 {len(objects) + 1}\n".encode("ascii"))
        out.extend(b"0000000000 65535 f \n")
        for off in offsets[1:]:
            out.extend(f"{off:010d} 00000 n \n".encode("ascii"))
        out.extend(
            f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref_pos}\n%%EOF\n".encode("ascii")
        )
        return bytes(out)


def build_bhe_sii_pdf_bytes(
    *,
    folio: Optional[int],
    fecha_emision: datetime,
    emisor_nombre: str,
    emisor_rut: str,
    emisor_giro: str,
    emisor_direccion: str,
    receptor_nombre: str,
    receptor_rut: str,
    receptor_direccion: str,
    glosa: str,
    monto_bruto: int,
    retencion_sii: int,
    monto_liquido: int,
    es_borrador: bool = False,
    tipo_documento: str = "bhe",
    tipo_retencion: str = "emisor",
    monto_neto: int = 0,
    monto_iva: int = 0,
) -> bytes:
    """Genera PDF de respaldo formato oficial 1:1 BHE (2ª Cat.) o e-Boleta (1ª Cat.) SII Chile."""
    doc_kind = (tipo_documento or "bhe").strip().lower()
    if doc_kind not in {"bhe", "eboleta_exenta", "eboleta_afecta"}:
        doc_kind = "bhe"
    es_eboleta = doc_kind in {"eboleta_exenta", "eboleta_afecta"}

    if doc_kind == "eboleta_afecta" and (monto_neto <= 0 or monto_neto + monto_iva != monto_bruto):
        calc = calcular_montos_tributarios(max(1, monto_bruto), tipo_documento="eboleta_afecta")
        neto_val = int(calc["monto_neto"])
        iva_val = int(calc["monto_iva"])
    elif doc_kind == "eboleta_exenta":
        neto_val = monto_bruto
        iva_val = 0
    else:
        neto_val = monto_neto or monto_bruto
        iva_val = monto_iva

    doc = _SimplePdfDoc(595.0, 792.0)
    box_x = 80.0
    box_w = 435.0
    box_top = 68.0
    tiene_retencion = (not es_eboleta) and (retencion_sii > 0)
    num_tot_rows = 3 if (tiene_retencion or doc_kind == "eboleta_afecta") else (2 if doc_kind == "eboleta_exenta" else 1)
    box_h = 392.0 if num_tot_rows == 3 else (377.0 if num_tot_rows == 2 else 362.0)

    # Marco exterior
    doc.rect_stroke(box_x, box_top, box_w, box_h, line_w=1.0)

    # Recuadro superior derecho con doble marco
    r_w = 138.0
    r_x = box_x + box_w - r_w
    r_h = 58.0
    doc.rect_stroke(r_x, box_top, r_w, r_h, line_w=1.0)
    doc.rect_stroke(r_x + 2.2, box_top + 2.2, r_w - 4.4, r_h - 4.4, line_w=0.6)
    doc.line(r_x, box_top + 37.0, r_x + r_w, box_top + 37.0, line_w=0.8)

    if doc_kind == "eboleta_exenta":
        doc.text("BOLETA NO AFECTA O", r_x, box_top + 8, size=8.0, bold=True, align="center", width=r_w)
        doc.text("EXENTA ELECTRONICA", r_x, box_top + 19, size=8.0, bold=True, align="center", width=r_w)
    elif doc_kind == "eboleta_afecta":
        doc.text("BOLETA DE VENTAS", r_x, box_top + 8, size=8.0, bold=True, align="center", width=r_w)
        doc.text("ELECTRONICA", r_x, box_top + 19, size=8.5, bold=True, align="center", width=r_w)
    else:
        doc.text("BOLETA DE HONORARIOS", r_x, box_top + 8, size=8.2, bold=True, align="center", width=r_w)
        doc.text("ELECTRONICA", r_x, box_top + 19, size=8.5, bold=True, align="center", width=r_w)
    folio_txt = "BORRADOR PREVIO" if es_borrador else f"N° {folio or 'S/N'}"
    doc.text(folio_txt, r_x, box_top + 42, size=9.0, bold=True, align="center", width=r_w)

    # Emisor
    emisor_x = box_x + 8
    emisor_w = r_x - emisor_x - 8
    doc.text((emisor_nombre or "EMISOR").upper()[:44], emisor_x, box_top + 16, size=10.5, bold=True, align="center", width=emisor_w)
    doc.text(f"RUT: {formatear_rut_visual(emisor_rut) or emisor_rut}", emisor_x, box_top + 38, size=9.0, bold=True, align="center", width=emisor_w)
    giro_clean = (emisor_giro or "SERVICIOS DE SALUD").upper()[:54]
    doc.text(f"GIRO: {giro_clean}", emisor_x, box_top + 54, size=8.0, align="center", width=emisor_w)
    dir_clean = (emisor_direccion or "SANTIAGO, CHILE").upper()[:56]
    doc.text(dir_clean, emisor_x, box_top + 70, size=8.0, align="center", width=emisor_w)

    # Fecha
    meses = [
        "Enero", "Febrero", "Marzo", "Abril", "Mayo", "Junio",
        "Julio", "Agosto", "Septiembre", "Octubre", "Noviembre", "Diciembre",
    ]
    mes_nombre = meses[max(0, min(11, fecha_emision.month - 1))]
    fecha_str = f"Fecha: {fecha_emision.day:02d} de {mes_nombre} de {fecha_emision.year}"
    doc.text(fecha_str, box_x + 10, box_top + 112, size=8.5, align="right", width=box_w - 18)

    # Receptor
    y_rec = box_top + 136
    doc.text("Señor(es):", box_x + 8, y_rec, size=8.5, bold=True)
    doc.text((receptor_nombre or "PACIENTE").upper()[:40], box_x + 66, y_rec, size=8.5)
    rut_vis = formatear_rut_visual(receptor_rut) if (receptor_rut or "").strip() else "No informado"
    doc.text("Rut:", r_x + 2, y_rec, size=8.5, bold=True)
    doc.text(rut_vis, r_x + 26, y_rec, size=8.5)
    doc.text("Domicilio:", box_x + 8, y_rec + 14, size=8.5, bold=True)
    doc.text((receptor_direccion or "SANTIAGO").upper()[:54], box_x + 66, y_rec + 14, size=8.5)

    # Detalle
    y_tbl_title = box_top + 178
    detalle_titulo = "Por prestación / servicio:" if es_eboleta else "Por atención profesional:"
    doc.text(detalle_titulo, box_x + 8, y_tbl_title, size=8.5)
    y_tbl = y_tbl_title + 13
    tbl_h = 34.0
    row_h = 15.0
    tot_h = row_h * num_tot_rows

    doc.rect_stroke(box_x, y_tbl, box_w, tbl_h, line_w=0.8)
    doc.rect_stroke(box_x, y_tbl + tbl_h, box_w, tot_h, line_w=0.8)
    doc.line(r_x, y_tbl, r_x, y_tbl + tbl_h + tot_h, line_w=0.8)

    glosa_lines = _wrap_text((glosa or "ATENCION PROFESIONAL").upper(), r_x - box_x - 14, 8.2)[:2]
    for idx_line, g_line in enumerate(glosa_lines):
        doc.text(g_line, box_x + 6, y_tbl + 5 + idx_line * 11, size=8.2)
    doc.text(_fmt_clp(monto_bruto), r_x + 4, y_tbl + 8, size=8.8, align="right", width=r_w - 10)

    y_f1 = y_tbl + tbl_h
    if doc_kind == "eboleta_exenta":
        doc.text("Monto Exento: $:", box_x + 4, y_f1 + 3, size=8.5, bold=True, align="right", width=r_x - box_x - 10)
        doc.text(_fmt_clp(monto_bruto), r_x + 4, y_f1 + 3, size=8.5, align="right", width=r_w - 10)
        doc.line(box_x, y_f1 + row_h, box_x + box_w, y_f1 + row_h, line_w=0.5)
        y_f2 = y_f1 + row_h
        doc.text("TOTAL: $:", box_x + 4, y_f2 + 3, size=8.5, bold=True, align="right", width=r_x - box_x - 10)
        doc.text(_fmt_clp(monto_bruto), r_x + 4, y_f2 + 3, size=8.5, bold=True, align="right", width=r_w - 10)
    elif doc_kind == "eboleta_afecta":
        doc.text("Monto Neto: $:", box_x + 4, y_f1 + 3, size=8.5, bold=True, align="right", width=r_x - box_x - 10)
        doc.text(_fmt_clp(neto_val), r_x + 4, y_f1 + 3, size=8.5, align="right", width=r_w - 10)
        doc.line(box_x, y_f1 + row_h, box_x + box_w, y_f1 + row_h, line_w=0.5)
        y_f2 = y_f1 + row_h
        doc.text("I.V.A. (19%): $:", box_x + 4, y_f2 + 3, size=8.5, bold=True, align="right", width=r_x - box_x - 10)
        doc.text(_fmt_clp(iva_val), r_x + 4, y_f2 + 3, size=8.5, align="right", width=r_w - 10)
        doc.line(box_x, y_f2 + row_h, box_x + box_w, y_f2 + row_h, line_w=0.5)
        y_f3 = y_f2 + row_h
        doc.text("TOTAL: $:", box_x + 4, y_f3 + 3, size=8.5, bold=True, align="right", width=r_x - box_x - 10)
        doc.text(_fmt_clp(monto_bruto), r_x + 4, y_f3 + 3, size=8.5, bold=True, align="right", width=r_w - 10)
    else:
        doc.text("Total Honorarios: $:", box_x + 4, y_f1 + 3, size=8.5, bold=True, align="right", width=r_x - box_x - 10)
        doc.text(_fmt_clp(monto_bruto), r_x + 4, y_f1 + 3, size=8.5, align="right", width=r_w - 10)
        if tiene_retencion:
            doc.line(box_x, y_f1 + row_h, box_x + box_w, y_f1 + row_h, line_w=0.5)
            y_f2 = y_f1 + row_h
            doc.text("15.25% Impuesto Retenido: $:", box_x + 4, y_f2 + 3, size=8.5, bold=True, align="right", width=r_x - box_x - 10)
            doc.text(_fmt_clp(retencion_sii), r_x + 4, y_f2 + 3, size=8.5, align="right", width=r_w - 10)
            doc.line(box_x, y_f2 + row_h, box_x + box_w, y_f2 + row_h, line_w=0.5)
            y_f3 = y_f2 + row_h
            doc.text("Total Líquido: $:", box_x + 4, y_f3 + 3, size=8.5, bold=True, align="right", width=r_x - box_x - 10)
            doc.text(_fmt_clp(monto_liquido), r_x + 4, y_f3 + 3, size=8.5, bold=True, align="right", width=r_w - 10)

    # Código de barras simulado determinístico + timbre
    y_timbre = y_tbl + tbl_h + tot_h + 14
    doc.text(f"Fecha / Hora Emisión: {fecha_emision.strftime('%d/%m/%Y %H:%M')}", box_x, y_timbre, size=8.2, align="center", width=box_w)

    rut_digits = re.sub(r"\D", "", emisor_rut or "0")
    timbre_prefix = "EBO" if es_eboleta else "SII"
    timbre_code = f"{rut_digits}{int(folio or 0):05d}{'BORR' if es_borrador else timbre_prefix}"
    bar_x = box_x + (box_w - 200.0) / 2.0
    bar_y = y_timbre + 15.0
    for idx_ch, ch in enumerate(timbre_code[:32]):
        val = ord(ch)
        w_bar = 1.5 + (val % 3) * 0.9
        if idx_ch % 2 == 0 or (val % 5 != 0):
            doc.rect_fill(bar_x + idx_ch * 6.0, bar_y, w_bar, 24.0, (0.05, 0.05, 0.05))

    y_tt = y_timbre + 44
    doc.text(timbre_code, box_x, y_tt, size=8.0, align="center", width=box_w)
    res_txt = (
        "Res. Ex. SII N° 74 / e-Boleta Primera Categoría"
        if es_eboleta
        else "Res. Ex. N° 83 de 30/08/2004"
    )
    doc.text(res_txt, box_x, y_tt + 11, size=8.0, align="center", width=box_w)
    doc.text("Documento respaldo formato SII · www.sii.cl", box_x, y_tt + 22, size=8.0, align="center", width=box_w)

    y_legal = box_top + box_h - 15
    doc.line(box_x, y_legal, box_x + box_w, y_legal, line_w=0.5)
    if doc_kind == "eboleta_exenta":
        legal_txt = "Boleta de Ventas y Servicios No Afecta o Exenta de IVA (DTE 41)."
    elif doc_kind == "eboleta_afecta":
        legal_txt = f"El IVA de esta boleta es de {_fmt_clp(iva_val)} (incluido en el total · DTE 39)."
    elif (tipo_retencion or "").lower() == "sin_retencion" or not tiene_retencion:
        legal_txt = "Sociedad de Profesionales / Emisor sin retención (Art. 42 N° 2 LIR)."
    elif (tipo_retencion or "").lower() == "receptor":
        legal_txt = "El contribuyente receptor debe retener y enterar el porcentaje legal vigente."
    else:
        legal_txt = "El contribuyente emisor debe declarar y enterar el PPM de Segunda Categoría."
    doc.text(legal_txt, box_x + 6, y_legal + 4, size=6.0)
    doc.text(fecha_emision.strftime("%m%Y%m%d%H%M"), box_x + box_w - 85, y_legal + 4, size=6.0, align="right", width=79)
    return doc.build_bytes()


build_boleta_sii_pdf_bytes = build_bhe_sii_pdf_bytes


def build_report_pdf_bytes(
    *,
    title: str,
    subtitle: str,
    kpis: list[tuple[str, str]],
    sections: list[tuple[str, list[str], list[list[str]]]],
) -> bytes:
    """Genera PDF tabular multipágina limpio para Reportes Analíticos y Respaldo de Contactos/Pagos."""
    doc = _SimplePdfDoc(595.0, 792.0)
    margin = 36.0
    content_w = 595.0 - margin * 2
    max_y = 746.0

    def draw_header() -> float:
        doc.rect_fill(margin, 28.0, content_w, 54.0, (0.52, 0.15, 0.87))
        doc.text(title[:62], margin + 14, 38.0, size=14.0, bold=True, rgb=(1, 1, 1))
        doc.text(subtitle[:88], margin + 14, 59.0, size=8.5, rgb=(0.95, 0.90, 1.0))
        return 96.0

    y = draw_header()

    if kpis:
        cols = min(4, len(kpis))
        gap = 8.0
        card_w = (content_w - gap * (cols - 1)) / cols
        for idx, (label, val) in enumerate(kpis[:4]):
            cx = margin + idx * (card_w + gap)
            doc.rect_fill(cx, y, card_w, 42.0, (0.96, 0.95, 0.99))
            doc.rect_stroke(cx, y, card_w, 42.0, line_w=0.6, rgb=(0.82, 0.78, 0.92))
            doc.text(label[:26], cx + 8, y + 7, size=7.5, bold=True, rgb=(0.40, 0.35, 0.50))
            doc.text(val[:22], cx + 8, y + 21, size=11.0, bold=True, rgb=(0.12, 0.10, 0.20))
        y += 56.0

    for sec_title, headers, rows in sections:
        if y + 48.0 > max_y:
            doc.new_page()
            y = 40.0
        doc.text(sec_title[:70], margin, y, size=11.0, bold=True, rgb=(0.35, 0.10, 0.60))
        y += 16.0

        num_cols = max(1, len(headers))
        col_w = content_w / num_cols

        def draw_table_header(curr_y: float) -> float:
            doc.rect_fill(margin, curr_y, content_w, 18.0, (0.93, 0.91, 0.97))
            for c_i, h in enumerate(headers):
                max_chars = max(8, int(col_w / 5.0))
                doc.text(str(h)[:max_chars], margin + c_i * col_w + 4, curr_y + 5, size=7.8, bold=True, rgb=(0.20, 0.15, 0.32))
            return curr_y + 18.0

        y = draw_table_header(y)

        if not rows:
            doc.text("Sin registros para este bloque.", margin + 6, y + 5, size=8.2, rgb=(0.45, 0.45, 0.52))
            y += 24.0
            continue

        for r_idx, row in enumerate(rows):
            if y + 17.0 > max_y:
                doc.new_page()
                y = 40.0
                y = draw_table_header(y)
            if r_idx % 2 == 1:
                doc.rect_fill(margin, y, content_w, 16.0, (0.985, 0.985, 0.995))
            doc.line(margin, y + 16.0, margin + content_w, y + 16.0, line_w=0.35, rgb=(0.88, 0.88, 0.92))
            for c_i in range(num_cols):
                val = str(row[c_i] if c_i < len(row) else "")
                max_chars = max(8, int(col_w / 4.7))
                doc.text(val[:max_chars], margin + c_i * col_w + 4, y + 4, size=7.6, rgb=(0.15, 0.15, 0.22))
            y += 16.0
        y += 14.0

    # Número de página en todas las páginas
    total_pages = len(doc.pages)
    for idx_p in range(total_pages):
        doc.pages[idx_p].append(
            (
                f"q 0.45 0.45 0.52 rg BT /F1 8.0 Tf 1 0 0 1 40 20 Tm (Sincronía Salud · Generado {datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M UTC')}) Tj "
                f"1 0 0 1 485 20 Tm (Página {idx_p + 1} de {total_pages}) Tj ET Q\n"
            ).encode("cp1252", errors="replace")
        )
    return doc.build_bytes()
