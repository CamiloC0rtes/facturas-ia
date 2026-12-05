# PR-01 — Auditoría y baseline

Fecha: 2026-12-04. Versión inspeccionada: 0.6.0, rama main. Auditoría estática; resultados de ejecución pendientes.

## Inventario
- src/facturas/api.py: pipeline global, POST /facturas async con llamadas síncronas, GET /health.
- src/facturas/pipeline.py: rutas XML/PDF/ZIP, deduplicación en memoria, decisión y borrador.
- src/facturas/paquete.py: ZIP en memoria, 20 entradas y 20 MiB por entrada, un nivel anidado; selecciona primer PDF y primer XML de factura. No es un procesador multif factura.
- src/facturas/texto.py: PyMuPDF, OpenCV, Tesseract, render 300 DPI, OCR alternativo; medir tiempo, memoria y paralelismo nativo.
- src/facturas/extractores.py: reglas, SDK síncronos OpenAI/Anthropic, visión opcional. La fábrica de API no habilita visión explícitamente.
- src/facturas/dian_xml.py: defusedxml, UBL, CUFE y respuesta DIAN. No confundir lectura de XML con verificación criptográfica de firma.
- src/facturas/validacion.py y models.py: evidencia, Decimal, reglas, consenso, decisiones.
- tests/test_pipeline.py: fixtures PDF, OCR, simulaciones de SDK, API y duplicados.
- .github/workflows/ci.yml: Python 3.12, Tesseract spa, pytest.
- pyproject.toml, Dockerfile: dependencias y ejecución.

## Riesgos
| Prioridad | Hallazgo | Evidencia |
|---|---|---|
| P0 | Event loop bloqueado | API llama pipeline síncrono directamente |
| P0 | Reintento puede perderse | _vistos se marca antes de procesar |
| P0 | Deduplicación no durable ni compartida | _vistos y _facturas son sets locales |
| P0 | Excepción XML demasiado amplia | procesar captura Exception y puede caer a PDF |
| P0 | Sin límite global de admisión | archivo.read() completo; sin control explícito en API |
| P1 | ZIP sin presupuesto agregado | límites por entrada y nivel, no presupuesto total |
| P1 | OCR sin timeout explícito ni límite de páginas | texto.py |
| P1 | LLM sin política explícita de timeout/reintentos | constructores SDK |
| P1 | API sin autenticación visible | api.py |

No cambiar reglas fiscales en PR-01. Las advertencias DIAN/CUFE y fallback XML requieren decisión de negocio antes de endurecerlas.

## Baseline
README reporta 54 facturas reales, 33 emisores; XML 100% automatización y cero falsos aprobados monetarios en esa muestra. No son métricas de carga. Dataset privado no disponible para esta auditoría; usar fixtures sintéticos, sin claves ni llamadas externas.

Protocolo: concurrencia 1/10/50/100, un proceso API, proveedor simulado 3 s, registrar p50/p95/p99, throughput, decisiones, fallos y latencia health. Separar carga simulada de OCR real. Registrar hardware, versiones, CPU/RSS y lag; no extrapolar a producción sin medición. Ejecutar pytest -q primero.

## PR-02 propuesto
1. Extraer contratos de etapas sin alterar resultado HTTP ni CLI.
2. Preservar ruta XML, evidencia y revisión; mantener adaptadores síncronos para CLI/UI.
3. Adaptadores async LLM con timeouts y retries explícitos; clientes inyectables.
4. Ejecutar PyMuPDF/OCR en procesos acotados, comparar alternativas y medir. No compartir objetos Document ni clientes SDK entre procesos.
5. Evitar carreras en deduplicación local durante transición; persistencia real queda en PR-03.
6. Tests de regresión, salud bajo carga, cancelación y límites.

Gate PR-01: CI existente y benchmark ejecutados, resultados registrados. Pendiente inventario exhaustivo, fixtures XML/ZIP, benchmark OCR y métricas de recursos. No se afirma que el gate esté aprobado.
