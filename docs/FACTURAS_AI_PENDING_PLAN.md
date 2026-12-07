# Facturas AI — Plan de trabajo pendiente (PR-05 a PR-11)

**Fecha de corte:** 5 de diciembre de 2026  
**Repositorio:** [CamiloC0rtes/facturas-ia](https://github.com/CamiloC0rtes/facturas-ia)  
**Base verificada:** `main` en `ee6523199414a3a5df134cc3bc7ba820266d8c9f` (7 dic 2026, tras fusionar #5, #6 y #7)  
**Avance por entregas:** 6/11 integradas (PR-05 se entregó en dos partes, 05a y 05b). No equivale a porcentaje de esfuerzo ni a preparación productiva.  
**Próximo paso:** fusionar #9 → #10 → PR-08a (apilados); luego PR-08b (identidad, acceso y revisión humana) y PR-08c (autenticidad fiscal y datos).

Este documento es el handoff operativo actualizado. Complementa el plan original `docs/FACTURAS_AI_IMPLEMENTATION_PLAN.md`. La numeración del plan original difiere de la ejecución real porque admisión/outbox se incorporaron en PR-03 y RabbitMQ/API de resultados en PR-04. Para las entregas futuras prevalece la numeración de este documento. No repetir PR-01 a PR-06.

## 1. Estado comprobado y evidencia

| PR | Entrega | Estado |
|---|---|---|
| [#1](https://github.com/CamiloC0rtes/facturas-ia/pull/1) | Auditoría, fixtures y baseline | Integrado |
| [#2](https://github.com/CamiloC0rtes/facturas-ia/pull/2) | Pipeline async, clientes async y pool OCR | Integrado |
| [#3](https://github.com/CamiloC0rtes/facturas-ia/pull/3) | PostgreSQL, admisión durable, identidad fiscal y outbox | Integrado |
| [#4](https://github.com/CamiloC0rtes/facturas-ia/pull/4) | RabbitMQ, relay, worker, fencing y consulta de resultados | Integrado |
| [#5](https://github.com/CamiloC0rtes/facturas-ia/pull/5) | PR-05a: checkpoints, intención LLM, reintento seguro y presupuesto | Integrado |
| [#6](https://github.com/CamiloC0rtes/facturas-ia/pull/6) | PR-05b: finalización transaccional e identidad verificada | Integrado |
| [#7](https://github.com/CamiloC0rtes/facturas-ia/pull/7) | PR-06: ledger de inferencias y control de ambigüedad | Integrado |
| PR-07a | Límites RPM/TPM/concurrencia, circuit breaker, Retry-After, presupuesto de tiempo | En revisión (draft) |
| PR-07b | Backpressure de admisión, reconciliador, DLQ, timeouts DB, apagado | En revisión (draft, sobre PR-07a) |
| PR-08a | Entradas hostiles: HTTP, ZIP, XML, PDF/OCR, prompt injection | En revisión (draft, sobre PR-07b) |
| PR-08b | Autenticación por tenant, RLS, revisión humana auditada, v1 restringida | Pendiente |
| PR-08c | Firma XAdES y respuesta DIAN, retención, BYTEA vs S3, evaluación por campo | Pendiente |
| PR-09 | Observabilidad y operación | Pendiente |
| PR-10 | Carga, fallos reales y validación final | Pendiente |
| PR-11 | Despliegue gradual, rollback y recuperación | Pendiente |

**Corte 7 dic 2026:** #5, #6 y #7 fusionados con merge commit; sin PR abiertos. CI de `main` en `ee65231`: [run 47720907897](https://github.com/CamiloC0rtes/facturas-ia/actions/runs/47720907897), exitoso (test, postgres, delivery). CI de cada rama antes de fusionar: test, postgres, delivery y benchmark offline exitosos. Suite local con PostgreSQL 16 y RabbitMQ 4 reales: 141 passed, 0 skipped. No repetir PR-01 a PR-06.

Corte anterior (5 dic 2026): no había PR abiertos al verificar el corte. CI final del PR-04: [#111](https://github.com/CamiloC0rtes/facturas-ia/actions/runs/47558528010), [#112](https://github.com/CamiloC0rtes/facturas-ia/actions/runs/47558534141) y [benchmark #15](https://github.com/CamiloC0rtes/facturas-ia/actions/runs/47558534152), todos exitosos. Suite tradicional: 89 passed, 5 skipped; PostgreSQL: 6 passed; delivery: 6 passed. Son 94 pruebas distintas ejecutadas exitosamente, con solapamiento entre suites.

### Evidencia de rendimiento anterior

PR-02, [benchmark #12](https://github.com/CamiloC0rtes/facturas-ia/actions/runs/47552705664): 100 solicitudes concurrentes con espera artificial de 3 s, 0,333 a 3,325 solicitudes/s, p95 285,27 a 30,08 s, health 119/119 exitosos (antes 133/135 timeouts). Aproximadamente 10x en la simulación, no en facturas reales. OCR real sobre un escaneo sintético repetido: 2 procesos × 1 thread, 0,406 documentos/s y RSS agregada muestreada ~1065 MiB; 4 × 1, 0,426 documentos/s y ~1653 MiB. Mantener 2 × 1 como configuración inicial y volver a medir con documentos representativos. La RSS agregada cuenta memoria compartida más de una vez; no es memoria privada ni evidencia de un SLO productivo.

### Arquitectura actual

```mermaid
flowchart LR
    C[Cliente] --> A[FastAPI v2]
    A --> P[(PostgreSQL: upload BYTEA, job, clave, outbox)]
    A --> H[202 + job_id]
    P --> R[Relay: claim y confirmación]
    R --> Q[RabbitMQ quorum]
    Q --> W[Worker: lease y heartbeat]
    W --> X[Pipeline async / pool OCR]
    W --> P
    W --> K[ACK tras commit]
    P --> G[GET estado y resultado]
    J[Reconciliador] --> P
```

El endpoint legado POST /facturas continúa retornando Resultado y mantiene su deduplicación local. La API /v2 está desactivada sin configuración explícita. Su admisión es transaccional, con credencial temporal asociada a un tenant del servidor. El worker usa reglas por defecto, procesa un trabajo por consumidor y no genera borradores durables automáticos: convierte decisiones automáticas en revisión. El repositorio fiscal existe, pero no está conectado al procesamiento normal.

### Módulos reales a conservar y ampliar

| Archivo | Responsabilidad actual |
|---|---|
| src/facturas/api.py, api_durable.py | API legado y v2, pool y admisión |
| src/facturas/db.py, migrations/001_initial.sql, 002_delivery.sql | Migraciones con checksums y locking |
| src/facturas/admission.py | Upload, job, clave idempotente y outbox atómicos |
| src/facturas/invoice_repository.py | Identidad y borrador único por tenant; inputs verificados |
| src/facturas/outbox.py, broker.py, relay.py | Claims, fencing, publicación confirmada y backoff |
| src/facturas/jobs.py, worker.py | Claim, heartbeat, commit, reconciliación y consumo |
| src/facturas/pipeline.py, pipeline_async.py | Extracción y validación; estado local por pipeline |
| src/facturas/ocr_pool.py, texto.py | OCR y pool spawn |
| src/facturas/extractores.py, extractores_async.py | Adaptadores LLM y reglas |
| src/facturas/dian_xml.py, paquete.py, validacion.py, models.py | Dominio y parseo |
| tests/test_postgres.py, test_api_durable.py, test_worker.py, test_delivery_integration.py | Pruebas durables |
| .github/workflows/ci.yml, benchmark.yml | CI tradicional, PostgreSQL, delivery y benchmark offline |
| compose.postgres.yml, compose.rabbitmq.yml | Infra local |
| docs/baseline.md, durable-admission.md, durable-delivery.md | Documentación existente |

## 2. PR-05 — Checkpoints durables y finalización transaccional (P0)

**Rama propuesta:** `feature/pr-05-durable-checkpoints`. Partir de main actual tras comprobar SHA y PR abiertos. Prioridad inmediata.

PR-05 se divide en dos entregas: **PR-05a** (checkpoints, intención, reconciliador, presupuesto; ver `docs/checkpoints.md`) y **PR-05b** (finalización transaccional e identidad verificada). Marcados abajo los puntos cubiertos por PR-05a. Decisiones de PR-05a: se persisten solo las etapas costosas (TEXT_READY, LLM_INTENT, EXTRACTED); parseo XML y validación se recalculan por ser locales y deterministas. Fallo local con presupuesto disponible pasa a RETRY_PENDING con backoff; agotado, a REVIEW_REQUIRED (`ATTEMPTS_EXHAUSTED`) para que una persona lo vea.

### Diseño

- [x] Crear migración 003 (o siguiente número libre) para `stage_artifacts`, con tenant/job, etapa, hash de entrada, versión de algoritmo/esquema, resultado tipado, timestamp y constraint único. FK compuesta al job. No editar migraciones aplicadas.
- [~] (Parcial en PR-05a: TEXT_READY y EXTRACTED; PARSED/VALIDATED se recalculan) Definir contratos para PARSED, TEXT_READY, EXTRACTED, VALIDATED y resultado terminal; usar un artefacto o referencia durable para cada salida relevante. Para ZIP conservar hash/orden de componentes, semántica actual de una factura por paquete.
- [x] Clave de reutilización basada en bytes, parámetros, versiones y dependencias previas. No reutilizar outputs entre tenants ni con inputs incompatibles. Decimal/date mediante representación exacta.
- [x] Repositorio de lectura y escritura con verificación de lease_owner, version y vigencia; comprobar fencing y guardar dentro de una única transacción. Un worker obsoleto no puede escribir ni checkpoint ni resultado. No mantener transacciones durante OCR/LLM.
- [x] (Mediante hooks opcionales `stages`; sin ellos el comportamiento es idéntico) Refactorizar PipelineProcessor/AsyncPipeline para separar etapas sin cambiar reglas del dominio; preservar API v1, CLI, Streamlit y benchmarks. Reutilizar OCRPool y clientes.
- [x] Reanudar desde último artefacto compatible; una etapa incompleta puede repetirse si es local y determinista.
- [x] Distinguir durablemente tramo seguro de posible llamada externa. Antes de enviar una inferencia registrar marcador de intención en transacción. Si cae después de intención y antes de respuesta persistida, revisión conservadora (PR-06 implementará ledger completo). No habilitar retries pagos ciegos ni inferir que falta de checkpoint significa que no hubo llamada.
- [x] Cambiar reconciliador: recuperar trabajos con etapas locales seguras o extracción ya persistida mediante transición fenced a RETRY_PENDING/PENDING y creación de outbox en misma transacción; los ambiguos continúan REVIEW_REQUIRED. Mantener presupuesto de intentos para evitar bucles.
- [x] Finalización: bloqueo del job, validación de fencing, identidad fiscal, borrador, asociación y resultado/estado en una transacción. Ante conflicto fiscal/monetario, rollback del intento de borrador y persistir revisión mediante savepoint o transacción segura. No generar un borrador únicamente por decisión automática del extractor.
- [x] Introducir interfaz para identidad verificada (país, tipo, NIT, prefijo explícito, consecutivo, CUFE opcional, moneda, deudor, importe y vencimiento). No inventar estos valores. Verificación criptográfica y política fiscal productiva se cierran en PR-08; hasta entonces usar fixtures/verificación explícita y revisión para identidades no verificadas.
- [x] Guardar resultado final sin OCR completo en respuesta pública; proteger también evidencia y artefactos persistidos. No loguear contenido.

### Archivos sugeridos

`migrations/003_checkpoints.sql`, `checkpoints.py`, `jobs.py`, `worker.py`, `pipeline_async.py`, `invoice_repository.py`, `tests/test_checkpoints.py`, `tests/test_delivery_integration.py`, `docs/checkpoints.md`. Ajustar a módulos reales, no reorganizar el árbol gratuitamente.

### Gates

- [x] Caída después de OCR persistido: reanudación sin repetir OCR.
- [x] Caída después de extracción persistida: sin repetir inferencia.
- [x] Intención externa sin respuesta: revisión/ambigüedad, no retry automático.
- [x] Dos workers, lease expirado o hash/versión cambiada: no escrituras obsoletas; invalidación correcta.
- [x] Commit final perdido o ACK perdido: un borrador para identidad verificada, sin duplicado.
- [x] Conflicto de CUFE, monto, moneda o deudor: revisión sin sobrescritura.
- [x] Regresión PDF/XML/ZIP y pipeline legado; CI PostgreSQL/RabbitMQ y offline completos.

## 3. PR-06 — Ledger durable de inferencias (P0)

**Rama:** `feature/pr-06-inference-ledger`. Depende de PR-05.

- [x] Migrar `llm_inferences` y `llm_attempts`: tenant, documento estable, fingerprint lógico, proveedor/modelo, prompt y esquema versionados, config_hash, estado, lease y fencing, attempt_id, timestamps, provider_request_id, uso, costo conocido/estimado/desconocido y respuesta durable.
- [x] Canonicalizar payload exacto, versión de prompts/esquema, parámetros, configuración, imágenes y hashes de inputs. Unique por identidad lógica de inferencia dentro de tenant.
- [x] Registrar intención/attempt antes de invocar proveedor. No mantener transacción abierta durante I/O. Reusar respuesta COMPLETED; bloquear ejecución concurrente con claim/fencing.
- [x] Persistir respuesta original estructurada lo antes posible, antes de validaciones. Integrarla con checkpoint sin ventana de duplicación evitable.
- [x] Clasificar NOT_SENT solo con evidencia fiable; timeout, desconexión o caída con envío incierto => UNKNOWN. Lease expirado no autoriza una nueva llamada.
- [x] Reconciliar UNKNOWN mediante API de estado o clave idempotente del proveedor únicamente cuando su contrato lo soporte y se haya comprobado la ventana. Si no, revisión manual o retry expresamente autorizado, con presupuesto y auditoría.
- [x] Mantener max_retries=0 en SDK si no hay garantía de idempotencia; medir tokens y costos por intento, sin confundir costo desconocido con cero.
- [x] Adaptar repositorios, worker, extracción texto/visión y pruebas con proveedores falsos deterministas; no llamar a OpenAI/Anthropic de pago sin aprobación.

Implementado en `feature/pr-06-inference-ledger` (ver `docs/inference-ledger.md`). OpenAI y Anthropic no ofrecen clave idempotente ni consulta de estado para estas llamadas: UNKNOWN se resuelve solo con autorización humana auditada (`python -m facturas.ledger authorize-retry`). Costo estimado con tabla de precios del operador; desconocido se guarda NULL, nunca 0.

**Gate (cubierto en `tests/test_ledger.py`):** caída antes del envío, después del envío, después de recibir respuesta y después de persistir; exclusión de intentos concurrentes, reuso tras reinicio, UNKNOWN sin doble gasto automático, trazabilidad de costos. No prometer exactly-once externo.

## 4. PR-07 — Resiliencia, cuotas y backpressure (P0)

**Rama:** `feature/pr-07-resilience`. Depende de PR-05/06.

Dividido en **PR-07a** (`feature/pr-07a-provider-protection`, ver `docs/provider-protection.md`: límites y breaker en PostgreSQL, no Redis, dentro de la transacción del ledger; los aplazamientos no consumen intentos y los acota un presupuesto global de tiempo por job) y **PR-07b** (`feature/pr-07b-system-backpressure`, ver `docs/system-backpressure.md`). PR-07a incluye además el arreglo de una carrera READ COMMITTED (dos sondas half-open) detectada al probar PR-07b, con prueba de regresión determinista. Deadlines por etapa: se mantienen el timeout del proveedor y el deadline del intento; se añadió el presupuesto global de tiempo.

- [x] Establecer deadlines por etapa, máximo de intentos y presupuesto temporal global; clasificar errores permanentes, transitorios, cuota agotada y ambiguos.
- [x] Retry durable con available_at, backoff exponencial con jitter, Retry-After y outbox atómico; liberar capacidad durante espera.
- [x] Presupuesto distribuido de RPM, TPM y concurrencia por proveedor/modelo y tenant; evaluar Redis con operación atómica. Concurrencia no equivale a rate limit. Fail-closed/conservador si control global indisponible.
- [x] Circuit breaker compartido, sondas limitadas HALF_OPEN y recuperación gradual; no escalar por 429.
- [x] Backpressure por backlog, edad, bytes y cuotas tenant; rechazo 429/503 documentado; admisión idempotente debe poder devolver job existente incluso bajo saturación cuando sea seguro.
- [x] Revisar reconciliación actual: renotificaciones periódicas pueden amplificar tráfico bajo backlog; usar generaciones, intervalos y límites; reconciliar outbox y jobs sin tormentas.
- [x] DLQ diagnóstica con replay autenticado/auditado, no requeue infinito. Evaluar política de dead-letter confiable y topología de quorum replicada.
- [~] (PR-07b: apagado con plazo; el slot OCR solo se libera cuando el proceso termina. Límites de CPU/memoria por contenedor quedan para PR-10/11) Límites de CPU, memoria y OCR; cierre con deadline y supervisión de procesos. Cancelar un Future no detiene OCR nativo: no liberar capacidad ficticia.
- [x] Configurar pool DB, timeouts de queries, lock/statement timeouts y readiness. No multiplicar cuotas/OCR por réplica sin calcular capacidad.

**Gate:** 429 sostenido, timeout ambiguo, broker/DB/limitador indisponibles, cola llena y shutdown; sin retry storm ni pérdida de trabajos aceptados; uso acotado y recuperación gradual.

## 5. PR-08 — Seguridad, privacidad y calidad fiscal (P0)

**Rama:** `feature/pr-08-security-quality`.

Dividido en **PR-08a** (`feature/pr-08a-input-hardening`, ver `docs/input-hardening.md`: entradas hostiles), **PR-08b** (identidad, acceso, revisión humana) y **PR-08c** (autenticidad fiscal, retención, almacenamiento, evaluación). Decisión de PR-08a: ZIP con más de una factura se rechaza (no se elige una); el texto del prompt no cambió (una versión con cláusula anti-inyección debe medirse antes en la evaluación).

- [ ] Autenticación de producción y autorización por tenant (identidad del token, no headers arbitrarios); mínimo privilegio de DB/broker, TLS, secretos fuera del repo, rotación. Considerar RLS y probar aislamiento también de artefactos e inferencias. Restringir o desactivar v1 en exposición pública.
- [x] Limitar cuerpo HTTP ANTES de parsear multipart, por bytes reales/chunks y Content-Length cuando válido; limitar concurrencia de recepción, tamaño y tipo real de archivo.
- [x] PDF/OCR: máximos de páginas, resolución, memoria, tiempo y subprocesos; PDF inválido/protegido; ZIP: tamaño expandido acumulado, ratio, cantidad, niveles, rutas, symlinks y política multifatura. XML: defusedxml, profundidad y tamaño; no XXE.
- [x] Tratar contenido de factura y evidencia como datos no confiables. Prompt injection no autoriza cambios de reglas, herramientas, salida de datos ni cobros. Esquema estricto y grounding/validación determinista.
- [ ] Validar firma electrónica y correspondencia de respuesta DIAN con factura, CUFE, emisor, tipo/prefijo/consecutivo, moneda y discrepancias PDF/XML; definir política de identidad y alcance tenant con negocio. Formato CUFE correcto no equivale a autenticidad.
- [ ] Validar importes con Decimal, moneda y redondeo explícitos, subtotal, descuentos, impuestos y cargos. No inventar campos críticos ni asumir COP/prefijo vacío. Borrador únicamente para identidad y monto verificados; nunca cargo real.
- [ ] Flujo de revisión humana autenticado, auditado, con revalidación y unicidad; no sobrescribir silenciosamente un borrador existente.
- [ ] Cifrado y minimización, retención/eliminación de payloads, OCR, evidencia, outputs LLM, backups y logs; política de datos del proveedor. No exponer PII a métricas/logs.
- [ ] Evaluar BYTEA frente a S3/MinIO con datos representativos. Si se migra, almacenamiento inmutable y reconciliación de huérfanos; mantener 202 solo tras persistencia verificable y commit.
- [ ] Evaluación offline por campo, formato y calidad; falsos aprobados monetarios, cobertura, revisión y casos ambiguos. No usar la muestra histórica como garantía poblacional.

**Gate:** ataques ZIP/XXE/path traversal/multipart, prompt injection, credenciales inválidas, aislamiento cruzado y casos fiscales contradictorios; ninguna entrada ambigua produce borrador automático. Autorización explícita para activar borradores automáticos con datos reales.

## 6. PR-09 — Observabilidad y operación (P1; gates operativos P0)

**Rama:** `feature/pr-09-observability`.

- [ ] Métricas Prometheus: admisión p50/p95/p99, end-to-end por estado, duración por etapa, profundidad/edad de cola y outbox, lease expirado, DLQ, retries, LLM UNKNOWN/cache/429/tokens/costo, CPU/RSS y event-loop lag.
- [ ] Logs estructurados y OpenTelemetry; trace context API → outbox → broker → worker → proveedor, sin documentos, prompts, tokens de acceso ni PII. Job ID en traces/logs, no etiqueta de alta cardinalidad.
- [ ] Separar liveness /health de readiness /ready: dependencias necesarias, capacidad y modo degradado. /metrics restringido.
- [ ] Dashboards y alertas por backlog, outbox detenido, errores, latencia, gasto, UNKNOWN, memoria y saturación; umbrales calibrados.
- [ ] Runbook de DB/broker/LLM, DLQ, revisión, restauración, rollback, seguridad y reconciliación.
- [ ] Evidencia reproducible de métricas y alertas sobre fallos simulados; no secretos en exportaciones.

**Gate:** diagnosticar un job fallido de extremo a extremo sin leer contenido sensible; alertas reproducibles, dashboards útiles y runbook ensayado.

## 7. PR-10 — Carga, fallos reales y calidad integral (P0)

**Rama:** `feature/pr-10-load-fault-testing`.

- [ ] Harness con servicios reales aislados y proveedor falso configurable (3 s, 429, 5xx, desconexiones), fixtures sintéticos/anónimos, reportes JSON/CSV reproducibles. Ejecutar pruebas reales pagadas solo con aprobación y límites.
- [ ] Comparar ráfagas 1/10/50/100 concurrentes, luego carga sostenida por RPS y duración, con mezcla PDF digital/escaneado/XML/ZIP. Medir admisión y tiempo a estado terminal por separado.
- [ ] Registrar p50/p95/p99, throughput, CPU, memoria pico, disco/WAL, backlog/edad, revisión, fallos, rechazos, costos y recuperación. Contabilizar todos los aceptados; no excluir fallos para mejorar métricas.
- [ ] Terminar procesos reales con fault hooks: después de OCR, intención LLM, respuesta persistida, commit final/antes de ACK; relay tras confirmación/antes de marcar; broker caído/reinicio, DB caída/commit ambiguo, lease expirado y worker antiguo vivo.
- [ ] Comprobar no pérdida silenciosa, borradores únicos, rollback atómico, UNKNOWN visible, recuperación de checkpoints, retries acotados y reintentos HTTP idempotentes.
- [ ] Probar restauración DB y almacenamiento, reconciliación de objetos si aplica, replay DLQ y aislamiento cross-tenant.
- [ ] Comparar calidad de extracción con baseline fijo; medir exactitud de monto, falsos automáticos y tasa de revisión por segmento. No confundir ausencia de fallos en muestra pequeña con garantía universal.
- [ ] Corregir fragilidad conocida de tests Streamlit/spawn (restaurar __main__ o aislar proceso; ejecutar orden alternado). Revisar pruebas asíncronas evitando basic_get inmediato cuando entrega sea eventual.
- [ ] Conservar evidencia de cada gate y repetir escenarios; actualizar docs/benchmarks.md y tabla de riesgos.

### Objetivos iniciales (no SLO productivos aprobados)

| Indicador | Gate propuesto |
|---|---|
| Admisión | p95 < 1 s después de recibir archivo, dentro de capacidad |
| Ráfaga | 100 solicitudes ofrecidas; admitidas/rechazadas trazables |
| Trabajos aceptados | 0 pérdidas silenciosas en escenarios cubiertos |
| Borradores | 0 duplicados en escenarios cubiertos |
| Memoria | Sin OOM; referencia < 80% de 8 GiB en entorno de 4 vCPU |
| Throughput real | Medir; no fijar 1,4 facturas/s como garantía (hipótesis original) |
| LLM | No retry ciego de UNKNOWN, costo y tokens trazables |
| Calidad | No degradación no explicada respecto a baseline; casos ambiguos a revisión |

**Gate:** toda la matriz P0 aplicable del plan original más fallos reales, resultados documentados y SLO propuestos a partir de medición.

## 8. PR-11 — Despliegue gradual, rollback y continuidad (P0/P1)

**Rama:** `feature/pr-11-rollout`.

- [ ] Seleccionar entorno objetivo y dimensionar CPU/RAM, almacenamiento, conexiones, cuotas y réplicas a partir de PR-10.
- [ ] Infra reproducible, configuración validada, contenedores no-root cuando aplique, healthchecks y supervisión; versiones fijadas y estrategia de actualización. No asumir Kubernetes si Compose basta para piloto.
- [ ] Alta disponibilidad según RPO/RTO aprobados: PostgreSQL, backups, broker quorum de varios nodos, persistencia y recuperación. Un único nodo no es HA.
- [ ] Migraciones expand/contract, backup y restore probados, compatibilidad temporal. Nunca resetear datos ni editar migraciones aplicadas.
- [ ] Piloto sin efectos reales, luego tráfico autorizado limitado por tenant/feature flag; shadow sin duplicar borradores/cobros. Comparar resultados y calidad.
- [ ] Plan de rollback: detener nueva admisión, preservar trabajos existentes, drenar o migrar explícitamente, no purgar colas ni revertir esquema destructivamente. Reconciliar después.
- [ ] Runbook de operación, responsables, alertas, límites de costo, RPO/RTO y pruebas de restauración.
- [ ] Aprobación explícita para exposición pública, datos reales, presupuesto, borradores automáticos productivos y cualquier efecto monetario real (fuera del alcance actual).

**Gate:** piloto controlado, rollback y restauración ensayados, riesgos residuales aceptados por responsable; ninguna promesa de exactly-once externo.

## 9. Riesgos y decisiones todavía abiertas

| Riesgo o decisión | Tratamiento |
|---|---|
| Worker perdido tras LLM | Ledger PR-06: UNKNOWN a revisión, retry solo con autorización auditada y presupuesto |
| Identidad fiscal/moneda no verificadas | Interfaz y finalización en PR-05b; verificación estructural sin firma solo para fixtures. Firma/DIAN en PR-08; no activar borrador automático con datos reales sin aprobación |
| Dedup v1 en memoria y v1 sin auth productiva | Mantener compatibilidad local; restringir antes de exposición |
| BYTEA y WAL/backups | Medir tamaño, definir retención y evaluar object storage |
| Reconciliador puede amplificar notificaciones bajo backlog | PR-07 límites/generaciones |
| Auth single-tenant temporal y multipart sin límite temprano | PR-08, no exponer públicamente |
| OCR nativo no termina al cancelar Future | PR-07/10 supervisión y límites reales |
| Quorum de un nodo y sin pruebas de kill real | PR-10/11 |
| Cuotas, presupuesto, proveedor y política UNKNOWN | Confirmar antes de activar inferencia paga |
| ZIP multifatura, alcance de unicidad y moneda | Confirmar reglas de negocio; no suponer soporte |
| SLO, volumen, RPO/RTO y entorno | Medir y aprobar antes de producción |

## 10. Instrucciones de continuación para el agente que siga

```text
Lee docs/FACTURAS_AI_PENDING_PLAN.md y los archivos reales de main.
Verifica HEAD, git status, PR abiertos y CI. PR-01 a PR-06 ya fueron
integrados: no los reimplementes. Comienza por PR-07.
Respeta cambios locales; no hagas reset, force push ni borres datos.
Crea una rama por fase, migraciones nuevas, tests y documentación.
Implementa en orden de dependencias. Si CI está corriendo y es seguro,
puedes adelantar una rama dependiente sin integrar cambios no validados.
Revisa logs de fallos y corrige la causa; no elimines aserciones.
Antes de merge verifica CI tradicional, postgres, delivery y benchmark
aplicables del SHA final. Si no puedes verificar, deja el PR en draft.
Registra commits, resultados medidos, decisiones y limitaciones.
Conserva el contrato legado, evita secretos y llamadas pagadas.
No habilites efectos fiscales automáticos, tráfico público, gastos,
infra de pago ni cambios destructivos sin aprobación expresa.
Continúa con tareas técnicas autorizadas hasta un gate que requiera
decisión del usuario o una validación todavía no disponible.
Actualiza este MD al cerrar cada PR y agrega evidencia de CI/merge.
```

## 11. Definition of Done para cada fase y cierre

- [ ] Cambios pequeños, revisión del diff y compatibilidad documentada.
- [ ] Migraciones nuevas, reproducibles y sin edición de migraciones aplicadas.
- [ ] Tests unitarios, integración y regresión relevantes exitosos; sin llamadas pagas en CI.
- [ ] Fallos y ambigüedades visibles; ninguna duplicación de efectos internos.
- [ ] CI final del SHA exacto validado y merge confirmado.
- [ ] Evidencia técnica, riesgos y limitaciones documentados.
- [ ] Actualización de este handoff y siguiente acción concreta.

**Actualización PR-06:** ledger durable en `feature/pr-06-inference-ledger` (migración 004). Suite local con PostgreSQL y RabbitMQ reales: 141 passed, 0 skipped.

**Actualización PR-05b:** finalización transaccional en `feature/pr-05b-fiscal-finalization` (ver `docs/fiscal-finalization.md`). Política de verificación explícita: por defecto `none` (todo a revisión); `xml-structural-unsigned` solo para fixtures porque no valida firma ni consulta la DIAN. Sin migración nueva. Suite local con PostgreSQL y RabbitMQ reales: 129 passed, 0 skipped.

**Actualización PR-05a:** implementado en `feature/pr-05-durable-checkpoints`; suite completa local con PostgreSQL 16 y RabbitMQ reales: 103 passed, 0 skipped. Pendiente: CI del SHA final y merge.

**Estado al guardar este documento (7 dic 2026):** PR-01 a PR-06 integrados. El sistema durable reanuda desde checkpoints, registra cada inferencia en el ledger y puede terminar en `COMPLETED` con borrador único solo si se activa explícitamente la verificación estructural sin firma (solo fixtures). No está autorizado para producción pública, inferencias pagadas con datos reales ni cobros reales.
