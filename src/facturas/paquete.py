"""Lectura segura del ZIP que llega por correo con cada factura electrónica.

El ZIP es un archivo externo: se lee en memoria con límites de cantidad y tamaño
(evita zip bombs) y nunca se extrae a disco ni se ejecuta nada de su contenido.

PR-08a: además de los límites por archivo se valida el tamaño real descomprimido
(sin confiar en el encabezado), el total acumulado incluido un ZIP anidado, la
razón de compresión, rutas absolutas o con `..`, enlaces simbólicos, entradas
cifradas, nombres duplicados y la política de una sola factura por paquete: un
ZIP con dos PDF o dos facturas XML se rechaza en lugar de elegir una.
"""
from __future__ import annotations

import io
import stat
import zipfile
from dataclasses import dataclass, field

from .dian_xml import es_factura_xml

MAX_ARCHIVOS = 20
MAX_BYTES = 20 * 1024 * 1024  # por archivo, descomprimido
MAX_TOTAL = 40 * 1024 * 1024  # todo el paquete (incluido un ZIP anidado), descomprimido
MAX_RAZON = 100  # descomprimido / comprimido, por archivo
MAX_PROFUNDIDAD = 1  # un ZIP dentro del ZIP, como envían algunos proveedores


class PaqueteInvalido(Exception):
    pass


@dataclass
class Paquete:
    pdf: bytes | None = None
    xml_factura: bytes | None = None
    otros_xml: list[bytes] = field(default_factory=list)  # p. ej. respuesta DIAN aparte


def _validar_entrada(info: zipfile.ZipInfo, vistos: set[str]) -> None:
    nombre = info.filename
    normal = nombre.replace("\\", "/")
    partes = [p for p in normal.split("/") if p]
    if normal.startswith("/") or (len(normal) > 1 and normal[1] == ":") or ".." in partes:
        raise PaqueteInvalido("ruta no permitida dentro del ZIP")
    if "\x00" in nombre:
        raise PaqueteInvalido("nombre de archivo inválido dentro del ZIP")
    if stat.S_ISLNK(info.external_attr >> 16):
        raise PaqueteInvalido("el ZIP contiene enlaces simbólicos")
    if info.flag_bits & 0x1:
        raise PaqueteInvalido("el ZIP contiene archivos cifrados")
    if info.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED):
        raise PaqueteInvalido("método de compresión no soportado")
    clave = normal.lower()
    if clave in vistos:
        raise PaqueteInvalido("el ZIP contiene nombres de archivo duplicados")
    vistos.add(clave)
    if info.file_size > MAX_BYTES:
        raise PaqueteInvalido(f"{nombre} es demasiado grande")
    if info.compress_size and info.file_size / info.compress_size > MAX_RAZON:
        raise PaqueteInvalido("razón de compresión sospechosa (posible zip bomb)")


def _leer_acotado(zf: zipfile.ZipFile, info: zipfile.ZipInfo, disponible: int) -> bytes:
    """Lee como mucho lo permitido: el encabezado puede mentir sobre el tamaño."""
    tope = min(MAX_BYTES, disponible)
    with zf.open(info) as f:
        contenido = f.read(tope + 1)
    if len(contenido) > tope:
        raise PaqueteInvalido("el contenido descomprimido excede el límite")
    return contenido


def leer_zip(datos: bytes, profundidad: int = 0, _presupuesto: list[int] | None = None) -> Paquete:
    presupuesto = _presupuesto if _presupuesto is not None else [MAX_TOTAL, MAX_ARCHIVOS]
    try:
        zf = zipfile.ZipFile(io.BytesIO(datos))
        infos = [i for i in zf.infolist() if not i.is_dir()]
    except (zipfile.BadZipFile, zipfile.LargeZipFile, NotImplementedError, ValueError) as e:
        raise PaqueteInvalido("no es un ZIP válido") from e
    if len(infos) > MAX_ARCHIVOS:
        raise PaqueteInvalido(f"el ZIP trae {len(infos)} archivos (máx. {MAX_ARCHIVOS})")

    vistos: set[str] = set()
    for info in infos:
        _validar_entrada(info, vistos)

    p = Paquete()
    pdfs = facturas = 0
    for info in infos:
        presupuesto[1] -= 1
        if presupuesto[1] < 0:
            raise PaqueteInvalido(f"demasiados archivos en el paquete (máx. {MAX_ARCHIVOS})")
        try:
            contenido = _leer_acotado(zf, info, presupuesto[0])
        except (zipfile.BadZipFile, EOFError, OSError, RuntimeError) as e:
            raise PaqueteInvalido(f"{info.filename} no se puede leer") from e
        presupuesto[0] -= len(contenido)
        nombre = info.filename.lower()
        if contenido[:5] == b"%PDF-":
            pdfs += 1
            p.pdf = p.pdf or contenido
        elif nombre.endswith(".zip") or contenido[:4] == b"PK\x03\x04":
            if profundidad >= MAX_PROFUNDIDAD:
                raise PaqueteInvalido("demasiados niveles de ZIP anidado")
            interno = leer_zip(contenido, profundidad + 1, presupuesto)
            pdfs += interno.pdf is not None
            facturas += interno.xml_factura is not None
            p.pdf = p.pdf or interno.pdf
            p.xml_factura = p.xml_factura or interno.xml_factura
            p.otros_xml += interno.otros_xml
        elif contenido.lstrip(b"\xef\xbb\xbf \r\n\t")[:1] == b"<":  # XML con cualquier extensión (.xml, .fe, .dian)
            if es_factura_xml(contenido):
                facturas += 1
                p.xml_factura = p.xml_factura or contenido
            else:
                p.otros_xml.append(contenido)
    if pdfs > 1 or facturas > 1:
        # Política: una factura por paquete. Elegir una sería suponer.
        raise PaqueteInvalido("el ZIP trae más de una factura (multifactura no soportado)")
    return p
