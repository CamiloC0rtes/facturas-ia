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


## Evidencia de ejecución — 2026-12-05

Commit evaluado: `53753644f4753b7a6ab72c29a62f157d24d976f8`.
- [CI #36](https://github.com/CamiloC0rtes/facturas-ia/actions/runs/47483526055): success.
- [Offline baseline #3](https://github.com/CamiloC0rtes/facturas-ia/actions/runs/47483526034): success; 68 tests passed en 48.03 s; ambos benchmarks y subida de artefactos exitosos.
- Entorno: Linux Azure, Python 3.12.16, 4 CPU lógicas, OpenCV 4 threads, Tesseract 5.5.0.

| Concurrencia nominal | Tiempo lote (s) | req/s | p95 medido (s) | Lag máximo (s) | HTTP 200 |
|---:|---:|---:|---:|---:|---:|
| 1 | 3.005 | 0.3328 | 3.0045 | 2.955 | 1 |
| 10 | 30.012 | 0.3332 | 3.0013 | 29.962 | 10 |
| 50 | 150.058 | 0.3332 | 3.0012 | 150.008 | 50 |
| 100 | 300.117 | 0.3332 | 3.0014 | 300.067 | 100 |

**Limitación crítica:** ASGITransport comparte el event loop de la aplicación. El cronómetro individual comienza dentro de cada corrutina, después de posibles esperas de scheduling; por eso el p95 ~3 s no representa la latencia de una ráfaga simultánea externa. El tiempo total y throughput sí caracterizan la serialización en esta prueba. Los 200 corresponden a respuestas HTTP simuladas, no a facturas aprobadas. No se midió /health bajo carga. Para una comparación válida, añadir un reloj común de llegada para latencia desde oferta y un benchmark independiente contra Uvicorn real con sondas /health; conservar esta medición histórica.

| Caso sintético (3 repeticiones) | Media | Decisión |
|---|---:|---|
| PDF nativo | 3.87 ms | automático |
| PDF escaneado | 2.972 s | automático |
| PDF borroso | 3.025 s | rechazado |
| PDF inconsistente | 2.19 ms | revisión |
| XML | 0.365 ms | automático |
| ZIP | 2.23 ms | automático |

RSS máximo del proceso: 470396 KiB (~459 MiB). RSS de hijos reportado por separado, no sumar máximos como si fueran simultáneos. CPU del proceso Python en OCR: ~9.75 s por ~3 s de reloj, compatible con paralelismo nativo; no es consumo total del árbol de procesos. Medir escalado con límites de threads nativos antes de fijar número de procesos. Tres repeticiones por fixture no estiman percentiles de producción; sin dataset privado ni LLM real.

### Gate actualizado
- [x] Auditoría estática e inventario inicial.
- [x] CI y suite de pruebas existentes exitosos en el commit evaluado.
- [x] Benchmarks simulados y OCR real ejecutados, con fixtures XML/ZIP y recursos básicos.
- [x] Resultados y limitaciones documentados.
- [x] Medir latencias de llegada externas y /health durante carga, con cliente separado de Uvicorn.
- [x] Validar métricas básicas de recursos durante concurrencia simulada.
- [x] Revisar los módulos y puntos de entrada conocidos del sistema; inventario ampliado abajo.

Estado histórico: PR-01 avanzado; ver actualización de evidencia HTTP abajo. No se modificaron reglas fiscales ni código productivo.


## Baseline HTTP independiente — 2026-12-05

Commit evaluado: `02cb6ce510905900b20d27073c99233fbe6195f8`.
[CI #42](https://github.com/CamiloC0rtes/facturas-ia/actions/runs/47548193828) y [Offline baseline #6](https://github.com/CamiloC0rtes/facturas-ia/actions/runs/47548193847) exitosos; 68 tests passed en 47.36 s. [Artefactos JSON](https://github.com/CamiloC0rtes/facturas-ia/actions/runs/47548193847/artifacts/15945775803).

| Ráfaga | Lote (s) | p50 (s) | p95 (s) | p99 (s) | req/s | Health 200/intentos | RSS pico KiB | CPU servidor (s) |
|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| 1 | 3.007 | 3.007 | 3.007 | 3.007 | 0.3326 | 1/2 | 252120 | 0.00 |
| 10 | 30.016 | 16.513 | 28.666 | 29.746 | 0.3332 | 1/14 | 252356 | 0.00 |
| 50 | 150.078 | 76.559 | 142.727 | 148.608 | 0.3332 | 2/68 | 253592 | 0.06 |
| 100 | 300.126 | 151.590 | 285.273 | 297.156 | 0.3332 | 2/135 | 255464 | 0.10 |

Todos los POST devolvieron 200 con resultados simulados; health tuvo 133 ReadTimeout de 135 intentos a concurrencia 100 (98.52%). La latencia ahora incluye la espera desde la oferta común y confirma el defecto de scheduling. CPU casi nula por sleep artificial, no extrapolable al OCR; RSS del servidor solamente, no árbol de procesos. Health es una sonda secuencial con timeout de 2 s; su tasa describe este protocolo, no un SLO de producción. No hubo inferencias pagadas. Una sola ráfaga por configuración, sin evaluación de tráfico sostenido.

Las mediciones HTTP pendientes quedan realizadas. El inventario de los módulos conocidos queda revisado en la sección siguiente; el dimensionamiento de OCR concurrente real debe medirse antes de seleccionar el tamaño definitivo del pool en PR-02. No se ha aprobado ni integrado main en esta actualización.


## Cierre de revisión estática — alcance PR-01

Se revisaron API, pipeline, texto/OCR, extractores, paquete ZIP, DIAN XML, modelos, validación, evaluación, CLI, resaltado, Streamlit, scripts de generación/degradación, Dockerfile y documentación. No se dispone de listado recursivo del árbol vía el conector: el alcance es el inventario conocido, no una certificación de todos los archivos.

| Componente | Contrato a preservar / riesgo |
|---|---|
| pipeline.py | XML preferente; PDF adjunto puede activar OCR para contrastar CUFE; visión puede activar OCR alternativo; las validaciones y el cobro determinístico deben conservarse. |
| texto.py | PyMuPDF, OpenCV y Tesseract; gestionar documentos y recursos explícitamente; medir concurrencia de procesos y threads nativos antes de fijar pool. |
| extractores.py | OpenAI y Claude texto/visión, clientes inyectables; mantener interfaces síncronas para CLI/eval/UI y añadir async sin alterar prompts ni esquema. |
| models.py / validacion.py | Decimal, evidencia, roles, fechas, rótulos, consenso y decisiones; no relajar reglas. |
| dian_xml.py / paquete.py | XML no implica verificación criptográfica; respuesta DIAN debe vincularse al documento; presupuesto agregado de ZIP y excepciones específicas son trabajo posterior. |
| eval.py | Evaluación con XML como etiqueta, caché de extracciones, métricas de falsos aprobados y revisión; preservar reutilización de caché sin llamadas pagadas. |
| cli.py / app.py / resaltado.py | Consumidores síncronos, revisión humana y renderizado/OCR de evidencia; no asumir que usan el mismo ciclo de vida de FastAPI. |
| scripts / Dockerfile | Fixtures sintéticos y degradación de imágenes; contenedor Python 3.12 con Tesseract spa. |

PR-01 es una caracterización offline, no una certificación de producción. Sus pruebas de caracterización documentan defectos y deberán invertirse cuando se corrijan. Las métricas de OCR concurrente real, datos privados, seguridad fiscal y cuotas LLM permanecen pendientes en fases posteriores. Recomendación: pasar PR-01 a revisión y mantener cambios productivos en una rama separada. No se requiere cambiar reglas de negocio para cerrar esta auditoría.
