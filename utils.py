"""Utilidades de texto y nombres compartidas por el bot."""

from __future__ import annotations

import re
import unicodedata
from pathlib import PurePosixPath, PureWindowsPath

TAG_NAME_MAX_LEN = 32


def normalize_tag_name(name: str) -> str:
    """Clave de comparación de etiquetas para un mismo usuario."""
    normalized = unicodedata.normalize("NFKC", name).strip().casefold()
    return " ".join(normalized.split())


def clean_tag_name(raw: str) -> tuple[str | None, str | None]:
    """Limpia y valida el nombre de una etiqueta.

    Devuelve (nombre_limpio, None) si es válido o (None, mensaje_error).
    """
    if raw is None:
        return None, "El nombre no puede estar vacío."

    text = raw.replace("\r", " ").replace("\n", " ").replace("\t", " ").strip()
    while text.startswith("#"):
        text = text[1:].strip()
    text = " ".join(text.split())

    if not text:
        return None, "El nombre no puede estar vacío."
    if len(text) > TAG_NAME_MAX_LEN:
        return None, "El nombre es demasiado largo (máximo 32 caracteres)."
    if "/" in text or "#" in text:
        return None, "El nombre no puede contener '/' ni '#'."
    if any(unicodedata.category(ch).startswith("C") for ch in text):
        return None, "El nombre contiene caracteres no permitidos."

    return text, None


def split_text(text: str, limit: int) -> list[str]:
    """Divide texto en trozos de longitud <= limit intentando respetar párrafos.

    No pierde caracteres visibles; solo recorta espacios en los bordes de cada trozo.
    """
    if limit < 1:
        raise ValueError("limit debe ser positivo")
    remaining = (text or "").strip()
    if not remaining:
        return []
    if len(remaining) <= limit:
        return [remaining]

    chunks: list[str] = []
    while len(remaining) > limit:
        window = remaining[:limit]
        cut = 0
        for separator in ("\n\n", "\n", ". ", "! ", "? ", "; ", ", ", " "):
            pos = window.rfind(separator)
            if pos >= 0:
                candidate = pos + len(separator)
                if candidate <= limit and candidate > cut:
                    cut = candidate
        if cut < limit // 3:
            cut = limit
        chunk = remaining[:cut].strip()
        if chunk:
            chunks.append(chunk)
        remaining = remaining[cut:].lstrip()
    if remaining:
        chunks.append(remaining)
    return chunks


def preview_text(text: str, max_len: int = 80) -> str:
    """Vista previa de una línea para listados de ejemplos."""
    compact = " ".join((text or "").split())
    if len(compact) <= max_len:
        return compact
    return compact[: max_len - 1].rstrip() + "…"


def sanitize_filename(file_name: str | None, suffix: str = "_transcrito", default_ext: str = "") -> tuple[str, str]:
    """Devuelve (nombre_salida, extensión en minúsculas) a partir del nombre original."""
    raw = (file_name or "").strip()
    # Acepta tanto separadores Windows como POSIX.
    cleaned = PureWindowsPath(PurePosixPath(raw).name).name
    cleaned = cleaned.replace("\x00", "").strip().strip(".")
    if not cleaned:
        return f"documento{suffix}{default_ext}", default_ext.lower()

    stem, dot, ext = cleaned.rpartition(".")
    if not dot:
        stem, ext = cleaned, default_ext.lstrip(".")
    ext = ext.lower()
    if not stem:
        stem = "documento"
    stem = " ".join(stem.split())[:80].rstrip() or "documento"
    output = f"{stem}{suffix}.{ext}" if ext else f"{stem}{suffix}"
    return output, (f".{ext}" if ext else "")


def extension_of(file_name: str | None) -> str:
    """Extensión en minúsculas con punto, o cadena vacía."""
    _, ext = sanitize_filename(file_name)
    return ext
