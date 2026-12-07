"""Obtención de texto: PDF nativo primero, OCR solo si hace falta.

Incluye el *gate de calidad*: si la imagen está demasiado borrosa
no se intenta adivinar, se rechaza y se pide reenvío.
"""
from __future__ import annotations

import os
from dataclasses import dataclass

import cv2
import pymupdf as fitz
import numpy as np
import pytesseract

# MuPDF imprime avisos de fuentes embebidas que no afectan la extracción
# (p. ej. "FT_New_Memory_Face(Calibri): unknown file format").
fitz.TOOLS.mupdf_display_errors(False)

MIN_CHARS_NATIVO = 50
DPI_RENDER = 300
# PR-08a: limits for untrusted PDFs (env-tunable). A4 at 300 dpi is ~8.7 Mpx.
MAX_PAGINAS = int(os.getenv("FACTURAS_MAX_PDF_PAGES", "20"))
MAX_PAGINAS_OCR = int(os.getenv("FACTURAS_MAX_OCR_PAGES", "5"))
MAX_PIXELES_PAGINA = int(os.getenv("FACTURAS_MAX_PAGE_PIXELS", str(40_000_000)))
OCR_TIMEOUT_PAGINA = float(os.getenv("FACTURAS_OCR_PAGE_TIMEOUT", "60"))


@dataclass
class TextoDocumento:
    texto: str
    metodo: str  # "nativo" | "ocr"
    calidad: float | None = None  # varianza del Laplaciano (solo OCR)
    confianza_ocr: float | None = None  # promedio 0-100 (solo OCR)


def nitidez(gris: np.ndarray) -> float:
    """Varianza del Laplaciano: valores bajos = imagen borrosa."""
    return float(cv2.Laplacian(gris, cv2.CV_64F).var())


def preprocesar(gris: np.ndarray) -> np.ndarray:
    """Limpieza básica para OCR: denoise + binarización adaptativa + deskew."""
    limpio = cv2.fastNlMeansDenoising(gris, h=10)
    binaria = cv2.adaptiveThreshold(
        limpio, 255, cv2.ADAPTIVE_THRESH_GAUSSIAN_C, cv2.THRESH_BINARY, 31, 15
    )
    return _enderezar(binaria)


def _enderezar(binaria: np.ndarray) -> np.ndarray:
    coords = np.column_stack(np.where(binaria < 128))
    if len(coords) < 100:
        return binaria
    angulo = cv2.minAreaRect(coords.astype(np.float32))[-1]
    if angulo > 45:
        angulo -= 90
    if abs(angulo) < 0.3 or abs(angulo) > 15:
        return binaria
    h, w = binaria.shape
    m = cv2.getRotationMatrix2D((w / 2, h / 2), angulo, 1.0)
    return cv2.warpAffine(binaria, m, (w, h), flags=cv2.INTER_CUBIC, borderValue=255)


def _pagina_a_gris(pagina: fitz.Page) -> np.ndarray:
    _verificar_pixeles(pagina, DPI_RENDER)
    pix = pagina.get_pixmap(dpi=DPI_RENDER, colorspace=fitz.csGRAY)
    return np.frombuffer(pix.samples, dtype=np.uint8).reshape(pix.height, pix.width)


class PDFProtegido(Exception):
    """El PDF pide contraseña (p. ej. facturas de telecomunicaciones con la cédula)."""


class PDFInvalido(Exception):
    """PDF ilegible o fuera de límites (páginas, tamaño de página, tiempo de OCR).
    Determinista: se rechaza y se pide reenvío; reintentar no ayuda."""


def abrir_pdf(pdf_bytes: bytes, password: str | None = None):
    """Única forma de abrir un PDF no confiable."""
    if pdf_bytes[:5] != b"%PDF-":
        raise PDFInvalido("el archivo no es un PDF")
    try:
        doc = fitz.open(stream=pdf_bytes, filetype="pdf")
    except Exception as exc:  # noqa: BLE001 - MuPDF raises several types
        raise PDFInvalido("el PDF está dañado o no se puede leer") from exc
    if doc.needs_pass and not doc.authenticate(password or ""):
        raise PDFProtegido("el PDF está protegido con contraseña")
    if doc.page_count == 0:
        raise PDFInvalido("el PDF no tiene páginas")
    if doc.page_count > MAX_PAGINAS:
        raise PDFInvalido(f"el PDF tiene {doc.page_count} páginas (máx. {MAX_PAGINAS})")
    return doc


def _verificar_pixeles(pagina, dpi: int) -> None:
    ancho = pagina.rect.width / 72 * dpi
    alto = pagina.rect.height / 72 * dpi
    if ancho * alto > MAX_PIXELES_PAGINA:
        raise PDFInvalido("página demasiado grande para procesarla como imagen")


def _texto_de_datos(datos: dict) -> str:
    """Reconstruye el texto por líneas a partir de image_to_data (evita un segundo OCR)."""
    lineas: dict[tuple, list[str]] = {}
    for i, palabra in enumerate(datos["text"]):
        if palabra.strip():
            clave = (datos["block_num"][i], datos["par_num"][i], datos["line_num"][i])
            lineas.setdefault(clave, []).append(palabra)
    return "\n".join(" ".join(p) for _, p in sorted(lineas.items()))


def _ocr(img, config: str, lang: str) -> dict:
    try:
        return pytesseract.image_to_data(img, lang=lang, config=config, timeout=OCR_TIMEOUT_PAGINA,
                                         output_type=pytesseract.Output.DICT)
    except RuntimeError as exc:  # pytesseract raises RuntimeError on timeout
        raise PDFInvalido("el OCR de una página excedió el tiempo máximo") from exc


def extraer_texto(pdf_bytes: bytes, lang: str = "spa", password: str | None = None) -> TextoDocumento:
    doc = abrir_pdf(pdf_bytes, password)

    nativo = "\n".join(p.get_text() for p in doc)
    if len(nativo.strip()) >= MIN_CHARS_NATIVO:
        return TextoDocumento(texto=nativo, metodo="nativo")
    if doc.page_count > MAX_PAGINAS_OCR:
        raise PDFInvalido(f"el PDF escaneado tiene {doc.page_count} páginas "
                          f"(máx. {MAX_PAGINAS_OCR} con OCR)")

    textos, calidades, confs = [], [], []
    for pagina in doc:
        gris = _pagina_a_gris(pagina)
        calidades.append(nitidez(gris))
        img = preprocesar(gris)
        # una sola pasada de Tesseract: texto y confianza salen del mismo resultado
        datos = _ocr(img, "--psm 6", lang)
        confs += [float(c) for c in datos["conf"] if float(c) >= 0]
        textos.append(_texto_de_datos(datos))

    return TextoDocumento(
        texto="\n".join(textos),
        metodo="ocr",
        calidad=min(calidades) if calidades else 0.0,
        confianza_ocr=sum(confs) / len(confs) if confs else 0.0,
    )


def imagenes_pdf(pdf_bytes: bytes, dpi: int = 200, max_paginas: int = 3) -> list[bytes]:
    """Páginas como PNG para un modelo con visión (máx. `max_paginas`, para acotar costo)."""
    doc = abrir_pdf(pdf_bytes)
    paginas = [doc[i] for i in range(min(len(doc), max_paginas))]
    for pagina in paginas:
        _verificar_pixeles(pagina, dpi)
    return [pagina.get_pixmap(dpi=dpi).tobytes("png") for pagina in paginas]


def ocr_alternativo(pdf_bytes: bytes, lang: str = "spa") -> str:
    """Tercera lectura (v0.6): Tesseract sobre la imagen en gris SIN binarizar y con otros
    modos de segmentación. Se usa solo cuando el OCR principal no confirma un número que
    leyó el modelo con visión. Medido en el set «foto»: confirma 40 de 44 campos correctos
    (antes 5) y ninguno de los valores de una factura alucinada."""
    doc = abrir_pdf(pdf_bytes)
    textos = []
    for pagina in list(doc)[:MAX_PAGINAS_OCR]:
        gris = _pagina_a_gris(pagina)
        for cfg in ("--psm 11", "--psm 6", "--psm 4"):
            datos = _ocr(gris, cfg, lang)
            textos.append(_texto_de_datos(datos))
    return "\n".join(textos)
