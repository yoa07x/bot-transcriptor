"""Lectura y generación de documentos TXT, DOCX y PDF sin dependencias pesadas.

- TXT: texto plano UTF-8.
- DOCX: lectura/escritura con zipfile + XML (WordprocessingML mínimo).
- PDF: extracción con pypdf; generación con un escritor PDF propio (Helvetica).
"""

from __future__ import annotations

import io
import re
import zipfile
from dataclasses import dataclass
from xml.etree import ElementTree as ET
from xml.sax.saxutils import escape as xml_escape

from pypdf import PdfReader

from config import ALLOWED_EXTENSIONS
from utils import extension_of, normalize_tag_name  # noqa: F401  (normalize_tag_name se usa en pruebas)


class DocumentError(Exception):
    """Error de documento con mensaje apto para el usuario."""

    def __init__(self, user_message: str):
        super().__init__(user_message)
        self.user_message = user_message


class UnsupportedFormatError(DocumentError):
    pass


class EmptyDocumentError(DocumentError):
    pass


class CorruptDocumentError(DocumentError):
    pass


# --------------------------------------------------------------------- texto
def normalize_text(text: str) -> str:
    if text is None:
        return ""
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = text.replace("\u00a0", " ").replace("\u202f", " ")
    text = text.replace("\u200b", "").replace("\ufeff", "")
    lines = [line.rstrip() for line in text.split("\n")]
    text = "\n".join(lines)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


# ------------------------------------------------------------------ Markdown
_INLINE_LINK_RE = re.compile(r"\[([^\]]+)\]\(([^)]+)\)")


def strip_inline_md(text: str) -> str:
    text = text.replace("**", "").replace("__", "").replace("`", "")
    text = _INLINE_LINK_RE.sub(r"\1", text)
    return " ".join(text.split())


@dataclass
class Block:
    kind: str  # heading, paragraph, bullet, numbered, quote
    text: str
    level: int = 0
    marker: str = ""


def parse_blocks(text: str) -> list[Block]:
    """Convierte texto (posiblemente con Markdown básico) en bloques de salida."""
    text = normalize_text(text)
    blocks: list[Block] = []
    para: list[str] = []

    def flush_para() -> None:
        if para:
            joined = " ".join(part for part in para if part).strip()
            if joined:
                blocks.append(Block("paragraph", strip_inline_md(joined)))
            para.clear()

    heading_re = re.compile(r"^(#{1,6})\s+(.+?)\s*#*\s*$")
    bullet_re = re.compile(r"^\s*[-*+•]\s+(.+)$")
    numbered_re = re.compile(r"^\s*(\d{1,3})[.)]\s+(.+)$")
    quote_re = re.compile(r"^\s*>\s?(.*)$")
    hr_re = re.compile(r"^\s*([-*_])(\s*\1){2,}\s*$")

    for raw_line in text.split("\n"):
        line = raw_line.rstrip()
        stripped = line.strip()
        if not stripped:
            flush_para()
            continue
        if hr_re.match(line):
            flush_para()
            continue
        m = heading_re.match(line)
        if m:
            flush_para()
            content = strip_inline_md(m.group(2))
            if content:
                blocks.append(Block("heading", content, level=min(len(m.group(1)), 3)))
            continue
        m = bullet_re.match(line)
        if m:
            flush_para()
            content = strip_inline_md(m.group(1))
            if content:
                blocks.append(Block("bullet", content))
            continue
        m = numbered_re.match(line)
        if m:
            flush_para()
            content = strip_inline_md(m.group(2))
            if content:
                blocks.append(Block("numbered", content, marker=f"{m.group(1)}."))
            continue
        m = quote_re.match(line)
        if m:
            flush_para()
            content = strip_inline_md(m.group(1))
            if content:
                blocks.append(Block("quote", content))
            continue
        para.append(stripped)

    flush_para()
    if not blocks and text.strip():
        blocks.append(Block("paragraph", strip_inline_md(text)))
    return blocks


# ------------------------------------------------------------------ extracción
def extract_text(data: bytes, file_name: str | None) -> str:
    ext = extension_of(file_name)
    if ext not in ALLOWED_EXTENSIONS:
        raise UnsupportedFormatError("Formato no admitido. Solo acepto documentos PDF, DOCX o TXT.")
    if not data:
        raise EmptyDocumentError("El archivo está vacío.")
    if ext == ".pdf":
        text = _extract_pdf(data)
        # Un PDF escaneado puede no tener texto o solo números de página sueltos.
        if len(re.sub(r"\s+", "", text)) < 5:
            raise EmptyDocumentError(
                "El PDF no contiene texto seleccionable (puede ser un documento escaneado)."
            )
    else:
        text = _extract_txt(data) if ext == ".txt" else _extract_docx(data)
    if not text or not text.strip():
        if ext == ".pdf":
            raise EmptyDocumentError("El PDF no contiene texto seleccionable (puede ser un documento escaneado).")
        raise EmptyDocumentError("El documento no contiene texto.")
    return text


def _extract_txt(data: bytes) -> str:
    if data.startswith((b"\xff\xfe", b"\xfe\xff")):
        try:
            return normalize_text(data.decode("utf-16"))
        except UnicodeError as exc:
            raise CorruptDocumentError("No se pudo leer el archivo TXT.") from exc
    if b"\x00" in data[:2048]:
        raise CorruptDocumentError("No se pudo leer el archivo TXT (parece binario).")
    # UTF-16 sin BOM no se intenta: unos bytes pares cualesquiera se decodificarían
    # como basura. Se prueba UTF-8 y luego codificaciones de un byte.
    for encoding in ("utf-8-sig", "cp1252", "latin-1"):
        try:
            return normalize_text(data.decode(encoding))
        except UnicodeDecodeError:
            continue
    raise CorruptDocumentError("No se pudo leer el archivo TXT.")


# ---------------------------------------------------------------------- DOCX
W_NS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
W = f"{{{W_NS}}}"


def _docx_paragraph_text(p: ET.Element) -> str:
    parts: list[str] = []
    for node in p.iter():
        if node.tag == W + "t":
            parts.append(node.text or "")
        elif node.tag == W + "tab":
            parts.append("\t")
        elif node.tag in (W + "br", W + "cr"):
            parts.append("\n")
    return "".join(parts)


def _docx_style_id(p: ET.Element) -> str:
    style = p.find(f"{W}pPr/{W}pStyle")
    if style is None:
        return ""
    return style.get(W + "val") or ""


def _docx_has_numbering(p: ET.Element) -> bool:
    return p.find(f"{W}pPr/{W}numPr") is not None


def _docx_paragraph_prefix(p: ET.Element) -> str:
    style = _docx_style_id(p).strip()
    low = style.lower()
    compact = low.replace(" ", "").replace("-", "").replace("_", "")
    if compact in ("title", "título", "titulo"):
        return "# "
    if compact in ("subtitle", "subtítulo", "subtitulo"):
        return "## "
    m = re.match(r"^(heading|título|titulo|encabezado)(\d+)?$", compact)
    if m:
        level = int(m.group(2)) if m.group(2) else 1
        return "#" * max(1, min(level, 3)) + " "
    if "listbullet" in compact or "listnumber" in compact or _docx_has_numbering(p):
        return "- "
    return ""


def _iter_docx_blocks(container: ET.Element):
    for child in container:
        tag = child.tag
        if tag in (W + "p", W + "tbl"):
            yield child
        elif tag == W + "sdt":
            content = child.find(W + "sdtContent")
            if content is not None:
                yield from _iter_docx_blocks(content)


def _extract_docx(data: bytes) -> str:
    try:
        zf = zipfile.ZipFile(io.BytesIO(data))
    except (zipfile.BadZipFile, OSError) as exc:
        raise CorruptDocumentError("No se pudo leer el documento DOCX (archivo dañado o no es un DOCX).") from exc
    try:
        with zf:
            try:
                xml_bytes = zf.read("word/document.xml")
            except KeyError as exc:
                raise CorruptDocumentError("No se pudo leer el documento DOCX (falta el contenido principal).") from exc
            try:
                root = ET.fromstring(xml_bytes)
            except ET.ParseError as exc:
                raise CorruptDocumentError("No se pudo leer el documento DOCX (XML inválido).") from exc
    except CorruptDocumentError:
        raise
    except Exception as exc:  # zip con cifrado, etc.
        raise CorruptDocumentError("No se pudo leer el documento DOCX.") from exc

    body = root.find(W + "body")
    if body is None:
        raise EmptyDocumentError("El documento DOCX no contiene texto.")

    blocks: list[str] = []
    list_lines: list[str] = []

    def flush_list() -> None:
        if list_lines:
            blocks.append("\n".join(list_lines))
            list_lines.clear()

    for child in _iter_docx_blocks(body):
        if child.tag == W + "p":
            text = _docx_paragraph_text(child).replace("\n", " ").strip()
            if not text:
                continue
            prefix = _docx_paragraph_prefix(child)
            compact = " ".join(text.split())
            if prefix == "- ":
                list_lines.append("- " + compact)
            elif prefix:
                flush_list()
                blocks.append(prefix + compact)
            elif compact[:2] in ("• ", "· ", "▪ ", "◦ ", "‣ ", "– "):
                # Viñetas escritas como texto (así las genera este bot).
                list_lines.append("- " + compact[2:].lstrip())
            else:
                flush_list()
                blocks.append(compact)
        elif child.tag == W + "tbl":
            flush_list()
            rows: list[str] = []
            for tr in child.findall(W + "tr"):
                cells: list[str] = []
                for tc in tr.findall(W + "tc"):
                    paras = [
                        " ".join(_docx_paragraph_text(p).split())
                        for p in tc.findall(W + "p")
                    ]
                    cell_text = " ".join(part for part in paras if part).strip()
                    cells.append(cell_text)
                if any(cells):
                    rows.append(" | ".join(cells))
            if rows:
                blocks.append("\n".join(rows))

    flush_list()
    return normalize_text("\n\n".join(blocks))


def _docx_run(text: str, rpr: str = "") -> str:
    text = (text or "").replace("\n", " ")
    if text == "":
        return ""
    props = f"<w:rPr>{rpr}</w:rPr>" if rpr else ""
    return f'<w:r>{props}<w:t xml:space="preserve">{xml_escape(text)}</w:t></w:r>'


def _render_docx(text: str) -> bytes:
    blocks = parse_blocks(text)
    if not blocks:
        blocks = [Block("paragraph", " ")]
    paragraphs: list[str] = []
    for block in blocks:
        content = block.text.replace("\n", " ").strip()
        if not content:
            continue
        if block.kind == "heading":
            level = max(1, min(block.level, 3))
            sizes = {1: 36, 2: 30, 3: 26}
            colors = {1: "1F3864", 2: "1F3864", 3: "2F5597"}
            after = 120 if level > 1 else 160
            ppr = (
                f'<w:pPr><w:pStyle w:val="Heading{level}"/>'
                f'<w:spacing w:before="240" w:after="{after}" w:line="276" w:lineRule="auto"/>'
                f"</w:pPr>"
            )
            rpr = (
                f'<w:rFonts w:ascii="Calibri" w:hAnsi="Calibri" w:cs="Calibri"/>'
                f'<w:b/><w:color w:val="{colors[level]}"/><w:sz w:val="{sizes[level]}"/>'
                f'<w:szCs w:val="{sizes[level]}"/>'
            )
            paragraphs.append(f"<w:p>{ppr}{_docx_run(content, rpr)}</w:p>")
        elif block.kind in ("bullet", "numbered"):
            marker = "•" if block.kind == "bullet" else (block.marker or "-")
            ppr = '<w:pPr><w:spacing w:after="60" w:line="276" w:lineRule="auto"/><w:ind w:left="420" w:hanging="240"/></w:pPr>'
            rpr = '<w:rFonts w:ascii="Calibri" w:hAnsi="Calibri" w:cs="Calibri"/><w:sz w:val="22"/><w:szCs w:val="22"/>'
            paragraphs.append(f"<w:p>{ppr}{_docx_run(f'{marker} {content}', rpr)}</w:p>")
        elif block.kind == "quote":
            ppr = '<w:pPr><w:spacing w:before="60" w:after="120" w:line="276" w:lineRule="auto"/><w:ind w:left="420"/></w:pPr>'
            rpr = '<w:rFonts w:ascii="Calibri" w:hAnsi="Calibri" w:cs="Calibri"/><w:i/><w:color w:val="555555"/><w:sz w:val="22"/><w:szCs w:val="22"/>'
            paragraphs.append(f"<w:p>{ppr}{_docx_run(content, rpr)}</w:p>")
        else:
            ppr = '<w:pPr><w:spacing w:after="140" w:line="276" w:lineRule="auto"/></w:pPr>'
            rpr = '<w:rFonts w:ascii="Calibri" w:hAnsi="Calibri" w:cs="Calibri"/><w:sz w:val="22"/><w:szCs w:val="22"/>'
            paragraphs.append(f"<w:p>{ppr}{_docx_run(content, rpr)}</w:p>")
    if not paragraphs:
        paragraphs.append("<w:p/>")

    sect = (
        '<w:sectPr><w:pgSz w:w="11906" w:h="16838"/>'
        '<w:pgMar w:top="1134" w:right="1134" w:bottom="1134" w:left="1134" '
        'w:header="708" w:footer="708" w:gutter="0"/></w:sectPr>'
    )
    document_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        f'<w:document xmlns:w="{W_NS}"><w:body>'
        + "".join(paragraphs)
        + sect
        + "</w:body></w:document>"
    )
    content_types = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        '<Default Extension="xml" ContentType="application/xml"/>'
        '<Override PartName="/word/document.xml" '
        'ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>'
        '<Override PartName="/word/styles.xml" '
        'ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.styles+xml"/>'
        "</Types>"
    )
    root_rels = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" '
        'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" '
        'Target="word/document.xml"/>'
        "</Relationships>"
    )
    doc_rels = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" '
        'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" '
        'Target="styles.xml"/>'
        "</Relationships>"
    )
    styles_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        f'<w:styles xmlns:w="{W_NS}">'
        "<w:docDefaults><w:rPrDefault><w:rPr>"
        '<w:rFonts w:ascii="Calibri" w:hAnsi="Calibri" w:cs="Calibri"/>'
        '<w:sz w:val="22"/><w:szCs w:val="22"/>'
        "</w:rPr></w:rPrDefault></w:docDefaults>"
        '<w:style w:type="paragraph" w:default="1" w:styleId="Normal">'
        '<w:name w:val="Normal"/><w:qFormat/></w:style>'
        '<w:style w:type="paragraph" w:styleId="Heading1">'
        '<w:name w:val="heading 1"/><w:basedOn w:val="Normal"/><w:next w:val="Normal"/>'
        '<w:qFormat/><w:pPr><w:outlineLvl w:val="0"/></w:pPr>'
        '<w:rPr><w:b/><w:sz w:val="36"/></w:rPr></w:style>'
        '<w:style w:type="paragraph" w:styleId="Heading2">'
        '<w:name w:val="heading 2"/><w:basedOn w:val="Normal"/><w:next w:val="Normal"/>'
        '<w:qFormat/><w:pPr><w:outlineLvl w:val="1"/></w:pPr>'
        '<w:rPr><w:b/><w:sz w:val="30"/></w:rPr></w:style>'
        '<w:style w:type="paragraph" w:styleId="Heading3">'
        '<w:name w:val="heading 3"/><w:basedOn w:val="Normal"/><w:next w:val="Normal"/>'
        '<w:qFormat/><w:pPr><w:outlineLvl w:val="2"/></w:pPr>'
        '<w:rPr><w:b/><w:sz w:val="26"/></w:rPr></w:style>'
        "</w:styles>"
    )

    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", content_types)
        zf.writestr("_rels/.rels", root_rels)
        zf.writestr("word/document.xml", document_xml)
        zf.writestr("word/styles.xml", styles_xml)
        zf.writestr("word/_rels/document.xml.rels", doc_rels)
    return out.getvalue()


# ----------------------------------------------------------------------- PDF
def _extract_pdf(data: bytes) -> str:
    try:
        reader = PdfReader(io.BytesIO(data))
    except Exception as exc:
        raise CorruptDocumentError("No se pudo leer el PDF (archivo dañado o no es un PDF válido).") from exc
    try:
        if reader.is_encrypted:
            try:
                ok = reader.decrypt("")
            except Exception:
                ok = 0
            if not ok:
                raise EmptyDocumentError("El PDF está protegido con contraseña y no se puede leer.")
    except EmptyDocumentError:
        raise
    except Exception as exc:
        raise CorruptDocumentError("No se pudo leer el PDF.") from exc

    pages_text: list[str] = []
    errors = 0
    for page in reader.pages:
        try:
            pages_text.append(page.extract_text() or "")
        except Exception:
            errors += 1
            pages_text.append("")
    if errors and not any(t.strip() for t in pages_text):
        raise CorruptDocumentError("No se pudo extraer el texto del PDF.")
    return normalize_text("\n\n".join(pages_text))


# Anchos aproximados de Helvetica (unidades /1000) para ASCII imprimible.
_HELV_WIDTHS = {
    " ": 278, "!": 278, '"': 355, "#": 556, "$": 556, "%": 889, "&": 667, "'": 191,
    "(": 333, ")": 333, "*": 389, "+": 584, ",": 278, "-": 333, ".": 278, "/": 278,
    "0": 556, "1": 556, "2": 556, "3": 556, "4": 556, "5": 556, "6": 556, "7": 556,
    "8": 556, "9": 556, ":": 278, ";": 278, "<": 584, "=": 584, ">": 584, "?": 556,
    "@": 1015, "A": 667, "B": 667, "C": 722, "D": 722, "E": 667, "F": 611, "G": 778,
    "H": 722, "I": 278, "J": 500, "K": 667, "L": 556, "M": 833, "N": 722, "O": 778,
    "P": 667, "Q": 778, "R": 722, "S": 667, "T": 611, "U": 722, "V": 667, "W": 944,
    "X": 667, "Y": 667, "Z": 611, "[": 278, "\\": 278, "]": 278, "^": 469, "_": 556,
    "`": 333, "a": 556, "b": 556, "c": 500, "d": 556, "e": 556, "f": 278, "g": 556,
    "h": 556, "i": 222, "j": 222, "k": 500, "l": 222, "m": 833, "n": 556, "o": 556,
    "p": 556, "q": 556, "r": 333, "s": 500, "t": 278, "u": 556, "v": 500, "w": 722,
    "x": 500, "y": 500, "z": 500, "{": 334, "|": 260, "}": 334, "~": 584,
}
_PDF_PAGE_W = 595.28
_PDF_PAGE_H = 841.89
_PDF_MARGIN = 56.0
_PDF_CONTENT_W = _PDF_PAGE_W - 2 * _PDF_MARGIN


def _pdf_safe(text: str) -> str:
    text = (text or "").replace("\t", "    ")
    text = text.replace("\u2011", "-").replace("\u2010", "-").replace("\u2013", "-")
    text = text.replace("\u2014", "-").replace("\u2212", "-").replace("\u2026", "...")
    try:
        text = text.encode("cp1252", errors="replace").decode("cp1252")
    except Exception:
        text = text.encode("ascii", errors="replace").decode("ascii")
    return text


def _pdf_escape(text: str) -> str:
    return text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")


def _text_width(text: str, size: float, bold: bool = False) -> float:
    total = 0
    for ch in text:
        w = _HELV_WIDTHS.get(ch)
        if w is None:
            w = 556 if ord(ch) >= 128 else 500
        total += w
    factor = 1.04 if bold else 1.0
    return total / 1000.0 * size * factor


def _wrap_pdf_text(text: str, size: float, max_width: float, bold: bool = False) -> list[str]:
    text = _pdf_safe(text).strip()
    if not text:
        return []
    words = text.split()
    lines: list[str] = []
    current = ""
    for word in words:
        candidate = word if not current else f"{current} {word}"
        if _text_width(candidate, size, bold) <= max_width:
            current = candidate
            continue
        if current:
            lines.append(current)
            current = ""
        if _text_width(word, size, bold) <= max_width:
            current = word
        else:
            piece = ""
            for ch in word:
                if piece and _text_width(piece + ch, size, bold) > max_width:
                    lines.append(piece)
                    piece = ch
                else:
                    piece += ch
            current = piece
    if current:
        lines.append(current)
    return lines


def _render_pdf(text: str) -> bytes:
    blocks = parse_blocks(text)
    if not blocks:
        blocks = [Block("paragraph", " ")]

    pages: list[list[str]] = [[]]
    y = _PDF_PAGE_H - _PDF_MARGIN

    def new_page() -> None:
        nonlocal y
        pages.append([])
        y = _PDF_PAGE_H - _PDF_MARGIN

    def draw(x: float, font: str, size: float, line: str) -> None:
        nonlocal y
        if y - size - 6 < _PDF_MARGIN:
            new_page()
        y -= size + 4
        safe = _pdf_escape(line)
        pages[-1].append(f"BT /{font} {size:.1f} Tf 1 0 0 1 {x:.2f} {y:.2f} Tm ({safe}) Tj ET")

    for block in blocks:
        content = block.text.replace("\n", " ").strip()
        if not content:
            continue
        if block.kind == "heading":
            level = max(1, min(block.level, 3))
            size = {1: 18.0, 2: 14.0, 3: 12.0}[level]
            y -= 8 if level == 1 else 6
            lines = _wrap_pdf_text(content, size, _PDF_CONTENT_W, bold=True)
            for line in lines:
                draw(_PDF_MARGIN, "F2", size, line)
            y -= 4
        elif block.kind == "bullet":
            marker = "•"
            lines = _wrap_pdf_text(content, 11.0, _PDF_CONTENT_W - 18.0)
            for idx, line in enumerate(lines):
                if idx == 0:
                    if y - 20 < _PDF_MARGIN:
                        new_page()
                    y -= 15.0
                    pages[-1].append(
                        f"BT /F1 11.0 Tf 1 0 0 1 {_PDF_MARGIN + 4:.2f} {y:.2f} Tm ({_pdf_escape(marker)}) Tj ET"
                    )
                    pages[-1].append(
                        f"BT /F1 11.0 Tf 1 0 0 1 {_PDF_MARGIN + 18:.2f} {y:.2f} Tm ({_pdf_escape(line)}) Tj ET"
                    )
                else:
                    draw(_PDF_MARGIN + 18.0, "F1", 11.0, line)
            y -= 2
        elif block.kind == "numbered":
            marker = block.marker or "-"
            indent = 22.0
            lines = _wrap_pdf_text(content, 11.0, _PDF_CONTENT_W - indent)
            for idx, line in enumerate(lines):
                if idx == 0:
                    if y - 20 < _PDF_MARGIN:
                        new_page()
                    y -= 15.0
                    pages[-1].append(
                        f"BT /F1 11.0 Tf 1 0 0 1 {_PDF_MARGIN + 4:.2f} {y:.2f} Tm ({_pdf_escape(marker)}) Tj ET"
                    )
                    pages[-1].append(
                        f"BT /F1 11.0 Tf 1 0 0 1 {_PDF_MARGIN + indent:.2f} {y:.2f} Tm ({_pdf_escape(line)}) Tj ET"
                    )
                else:
                    draw(_PDF_MARGIN + indent, "F1", 11.0, line)
            y -= 2
        elif block.kind == "quote":
            lines = _wrap_pdf_text(content, 11.0, _PDF_CONTENT_W - 18.0)
            for line in lines:
                draw(_PDF_MARGIN + 18.0, "F3", 11.0, line)
            y -= 2
        else:
            lines = _wrap_pdf_text(content, 11.0, _PDF_CONTENT_W)
            for line in lines:
                draw(_PDF_MARGIN, "F1", 11.0, line)
            y -= 6

    # Construir objetos PDF.
    # 1: Catalog, 2: Pages, 3..6: fuentes, luego pares (Page, Contents).
    font_objs = {
        3: "<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /Encoding /WinAnsiEncoding >>",
        4: "<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica-Bold /Encoding /WinAnsiEncoding >>",
        5: "<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica-Oblique /Encoding /WinAnsiEncoding >>",
        6: "<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica-BoldOblique /Encoding /WinAnsiEncoding >>",
    }
    page_ids: list[int] = []
    objects: dict[int, bytes] = {}
    objects[1] = b"<< /Type /Catalog /Pages 2 0 R >>"
    next_id = 7
    for page_ops in pages:
        page_id = next_id
        content_id = next_id + 1
        next_id += 2
        page_ids.append(page_id)
        content = ("\n".join(page_ops) + "\n").encode("cp1252", errors="replace")
        objects[content_id] = (
            f"<< /Length {len(content)} >>\nstream\n".encode("ascii") + content + b"endstream"
        )
        objects[page_id] = (
            f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 {_PDF_PAGE_W:.2f} {_PDF_PAGE_H:.2f}] "
            "/Resources << /Font << /F1 3 0 R /F2 4 0 R /F3 5 0 R /F4 6 0 R >> >> "
            f"/Contents {content_id} 0 R >>"
        ).encode("ascii")
    kids = " ".join(f"{pid} 0 R" for pid in page_ids)
    objects[2] = f"<< /Type /Pages /Kids [{kids}] /Count {len(page_ids)} >>".encode("ascii")
    for obj_id, body in font_objs.items():
        objects[obj_id] = body.encode("ascii")

    total_objects = max(objects.keys())
    out = bytearray(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")
    offsets: dict[int, int] = {}
    for obj_id in range(1, total_objects + 1):
        offsets[obj_id] = len(out)
        out += f"{obj_id} 0 obj\n".encode("ascii")
        out += objects[obj_id]
        out += b"\nendobj\n"
    xref_pos = len(out)
    out += f"xref\n0 {total_objects + 1}\n".encode("ascii")
    out += b"0000000000 65535 f \n"
    for obj_id in range(1, total_objects + 1):
        out += f"{offsets[obj_id]:010d} 00000 n \n".encode("ascii")
    out += (
        f"trailer\n<< /Size {total_objects + 1} /Root 1 0 R >>\nstartxref\n{xref_pos}\n%%EOF\n"
    ).encode("ascii")
    return bytes(out)


# ------------------------------------------------------------------- público
def render_document(text: str, ext: str) -> bytes:
    ext = (ext or "").lower()
    if ext == ".txt":
        return (normalize_text(text) + "\n").encode("utf-8")
    if ext == ".docx":
        return _render_docx(text)
    if ext == ".pdf":
        return _render_pdf(text)
    raise UnsupportedFormatError("Formato no admitido. Solo puedo generar PDF, DOCX o TXT.")
