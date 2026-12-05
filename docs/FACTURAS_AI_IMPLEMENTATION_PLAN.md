# Facturas AI — Plan de evolución hacia producción

**Estado:** propuesta técnica, pendiente de contrastar con el repositorio.  
**Alcance:** procesamiento de facturas ZIP, XML y PDF, OCR, extracción mediante LLM, validaciones y generación de borradores de cobro.  
**Principio rector:** entrega al menos una vez, efectos internos idempotentes y recuperación durable por etapas.

## 1. Objetivo y alcance

Evolucionar el servicio FastAPI desde un pipeline síncrono ejecutado dentro de un endpoint `async def` hacia un sistema con admisión durable, procesamiento desacoplado, concurrencia acotada y tolerancia a fallos. Conservar las reglas de extracción y validación existentes siempre que sean correctas.

### Objetivos medibles (iniciales, sujetos a benchmark)

| Indicador | Objetivo propuesto |
|---|---|
| Carga de prueba | Ráfaga de 100 solicitudes simultáneas válidas, dentro de límites de tamaño |
| Latencia p95 de admisión | < 1 s después de recibir el archivo, en entorno de prueba local y sin saturación |
| Pérdida de trabajos aceptados | 0 en las pruebas de fallos cubiertas |
| Borradores duplicados | 0, incluso con mensajes y solicitudes duplicadas |
| Throughput de procesamiento | Aproximarse a 1,4 facturas/s en escenario de referencia; medir antes de fijar SLO |
| Memoria | Sin OOM; objetivo inicial < 80 % de 8 GB bajo carga de referencia |
| Costos LLM | Registrar intentos, tokens, inferencias ambiguas y costo por factura completada |
| Calidad de extracción | No degradar las métricas del baseline sobre un conjunto fijo de documentos |

No se promete exactly-once de inferencia externa. Un trabajo aceptado puede terminar en revisión manual o fallo terminal; durabilidad no equivale a éxito garantizado. No se ejecutarán cobros reales como parte de esta refactorización.

## 2. Diagnóstico y supuestos

Endpoint conocido:

```python
@app.post('/facturas', response_model=Resultado,
          response_model_exclude={'texto'})
async def subir_factura(archivo: UploadFile = File(...)) -> Resultado:
    nombre = (archivo.filename or '').lower()
    datos = await archivo.read()
    if nombre.endswith('.zip'):
        return pipeline.procesar_zip(datos, archivo.filename)
    if nombre.endswith('.xml'):
        return pipeline.procesar(None, archivo.filename, xml=datos)
    if nombre.endswith('.pdf'):
        return pipeline.procesar(datos, archivo.filename)
    raise HTTPException(415, 'Se acepta .zip, .xml o .pdf')
```

Problemas potenciales: bloqueo del event loop, lectura completa de archivos en memoria, falta de control de admisión y de recuperación durable. La ausencia de otros mecanismos debe verificarse en el código real; este documento no certifica que no existan.

Escenario teórico: 4 vCPU, 8 GB, un worker Uvicorn, 100 solicitudes; OCR 2 s, LLM 3 s, validaciones 0,1 s. Si todo es estrictamente secuencial, el throughput es 1/5,1 = 0,196 facturas/s y la ráfaga tarda 510 s. Con tres procesos CPU y diez llamadas LLM concurrentes, bajo supuesto de un núcleo por operación CPU, las capacidades son 3/2,1 = 1,43 facturas/s y 10/3 = 3,33 facturas/s. El límite ideal es 1,43 facturas/s; 100 trabajos representan ~70 s de servicio equivalente, más llenado, vaciado y overhead. No es un resultado medido.

## 3. Decisiones arquitectónicas

| Componente | Decisión inicial | Motivo |
|---|---|---|
| API | FastAPI/Uvicorn | Conservar implementación existente |
| Persistencia | PostgreSQL + migraciones versionadas | Constraints, transacciones y estado durable |
| Broker | RabbitMQ, quorum queues en despliegue replicado | Entrega at-least-once, ACK manual, confirmaciones |
| Consumidor | Worker propio asíncrono como primera opción | Control explícito de etapas, ACK y recuperación; evaluar Celery si ya existe |
| OCR | Pool de procesos acotado | Paralelismo CPU bajo CPython con GIL; medir paralelismo nativo del OCR |
| LLM | Cliente HTTP asíncrono reutilizable | Superponer esperas de red |
| Archivos | S3/MinIO o almacenamiento durable compartido | Evitar binarios grandes en broker y rutas locales de pods |
| Cuotas | Redis si existen varios consumidores | Presupuesto global RPM/TPM/concurrencia |
| Observabilidad | Logs estructurados, Prometheus, OpenTelemetry | Diagnóstico y medición de SLO |
| Desarrollo | Docker Compose | Entorno reproducible; Kubernetes solo después de validar necesidad |

No añadir todos los servicios en el primer PR. Reutilizar dependencias y patrones existentes; fijar versiones compatibles tras inspección. Un RabbitMQ de un nodo en Compose no demuestra alta disponibilidad.

```mermaid
flowchart TD
    C[Cliente] --> A[FastAPI: autenticación y admisión]
    A --> S[Almacenamiento durable de archivos]
    A --> P[(PostgreSQL: job + outbox)]
    A --> H[HTTP 202 + job_id]
    P --> O[Relay outbox]
    O --> Q[RabbitMQ]
    Q --> W[Worker: orquestación y checkpoints]
    W --> S
    W --> CPU[Pool CPU: parseo y OCR]
    W --> R[Control global de cuota]
    R --> L[Proveedor LLM]
    W --> V[Validaciones determinísticas]
    W --> P
    W --> ACK[ACK tras commit durable]
    C --> G[GET estado / resultado]
    G --> P
```

## 4. Fase 0 — Auditoría y baseline (P0)

- [ ] Inspeccionar árbol del repositorio, README, configuración, dependencias, endpoints, modelos Pydantic, pipeline, adaptadores OCR/LLM y pruebas.
- [ ] Identificar dónde se hacen llamadas bloqueantes, cómo se inicializan modelos, qué recursos se comparten y qué operaciones son CPU-bound reales.
- [ ] Determinar formatos soportados, semántica ZIP (una factura o lote), reglas fiscales y alcance de tenant/cliente.
- [ ] Localizar persistencia, autenticación, secretos y observabilidad existentes; no duplicarlos.
- [ ] Crear fixtures anonimizados: PDF digital, escaneado, XML, ZIP, documentos inválidos y duplicados.
- [ ] Medir baseline con concurrencia 1, 10, 50 y 100 usando un proveedor simulado de 3 s; repetir con tráfico autorizado real y límites de costo.
- [ ] Registrar latencia por etapa, p50/p95/p99, throughput, errores, memoria pico, CPU y event-loop lag.

**Entregable:** `docs/baseline.md` y mapa de módulos con archivos reales. **Gate:** pruebas actuales ejecutadas y resultados reproducibles; fallos preexistentes documentados antes de refactorizar.

## 5. Fase 1 — Refactor del pipeline y concurrencia (P0)

Separar responsabilidades sin cambiar inicialmente el contrato HTTP ni las reglas de negocio.

```python
# Interfaces ilustrativas; adaptar a los tipos existentes.
async def procesar_factura(documento, recursos):
    texto = await recursos.ocr.run(documento)
    extraccion = await recursos.llm.extract(texto)
    return await recursos.validaciones.run(extraccion)
```

- [ ] Separar detección de formato, parseo XML/ZIP/PDF, OCR, extracción LLM, validación y ensamblado del resultado.
- [ ] Usar XML estructurado cuando sea válido y suficiente; PDF digital por extracción de texto antes de OCR. No saltar validaciones necesarias.
- [ ] Definir contratos tipados para entradas/salidas por etapa y excepciones transitorias/permanentes.
- [ ] Implementar cliente LLM asíncrono con pool de conexiones, timeouts de conexión/lectura/escritura y deadline total.
- [ ] Usar `ProcessPoolExecutor` para CPU puro; inicializar pool en lifespan del proceso consumidor y cerrarlo ordenadamente. Funciones serializables, sin conexiones DB/HTTP heredadas.
- [ ] Limitar paralelismo OCR interno (OpenMP/BLAS/Tesseract si aplica) para evitar oversubscription. Medir RAM por proceso. En Windows considerar spawn e inicialización segura.
- [ ] Si OCR invoca un binario o librería nativa que libera GIL, comparar subprocess/thread pool frente a process pool; no asumir que multiprocessing siempre gana.
- [ ] Validaciones pequeñas pueden ejecutarse localmente si no bloquean materialmente el loop; mover las costosas al pool.
- [ ] Acotar tareas pendientes ANTES de enviarlas al executor; un pool con tres procesos no limita por sí solo su cola de espera.
- [ ] Usar `gather` solo para etapas independientes. OCR → LLM → validación mantiene dependencias.

**Gate:** regresión funcional aprobada; endpoint de salud responde bajo carga; resultados equivalentes al baseline; no crecimiento ilimitado de tareas ni memoria.

## 6. Fase 2 — Modelo de datos y admisión durable (P0)

### 6.1 Entidades propuestas

| Tabla | Responsabilidad |
|---|---|
| `uploads` | Archivo original, hash SHA-256, ubicación, tamaño, tenant |
| `processing_jobs` | Estado de procesamiento, intentos, lease, versión, errores |
| `request_idempotency` | Clave del cliente, hash de solicitud y job asociado |
| `invoices` | Identidad de negocio normalizada y verificada |
| `job_invoices` | Relación job-factura, necesaria si ZIP contiene varias |
| `stage_artifacts` | Checkpoints y versiones de resultados intermedios |
| `llm_inferences` | Identidad lógica de inferencia, estado y respuesta |
| `llm_attempts` | Intentos externos, IDs del proveedor, costo conocido o desconocido |
| `charge_drafts` | Borrador interno único por identidad de negocio definida |
| `outbox_events` | Eventos pendientes de publicar de forma durable |

Campos comunes: UUID, `tenant_id`, timestamps UTC, claves foráneas, estado validado y restricciones de integridad. Usar `NUMERIC`/Decimal para montos, moneda explícita y reglas de redondeo; nunca floats para importes monetarios.

### 6.2 Idempotencia HTTP y de negocio

```sql
-- Fragmentos ilustrativos de restricciones; ajustar a migraciones reales.
ALTER TABLE request_idempotency
  ADD CONSTRAINT uq_request UNIQUE (tenant_id, idempotency_key);

CREATE UNIQUE INDEX uq_invoice_cufe
  ON invoices (tenant_id, cufe) WHERE cufe IS NOT NULL;

ALTER TABLE invoices ADD CONSTRAINT uq_invoice_business
  UNIQUE (tenant_id, issuer_country, issuer_tax_id,
          document_type, invoice_prefix, invoice_number);

ALTER TABLE charge_drafts ADD CONSTRAINT uq_draft_invoice
  UNIQUE (tenant_id, invoice_id);
```

- [ ] `idempotency_key` NOT NULL; misma clave y mismo hash → devolver job existente; misma clave y distinto contenido/parámetros → HTTP 409.
- [ ] Definir hash sobre bytes y parámetros relevantes, no solo nombre de archivo. El hash identifica contenido, no la identidad fiscal.
- [ ] Normalizar y verificar CUFE cuando exista. Para documentos sin CUFE usar país, identificador tributario del emisor, tipo, prefijo y consecutivo; preservar ceros significativos según las reglas del documento. Usar prefijo vacío únicamente si se confirma su ausencia; no confundir desconocido con vacío.
- [ ] Los campos de identidad compuesta de facturas definitivas serán NOT NULL. Identidad incompleta, CUFE discrepante o coincidencia contradictoria → revisión, no generar borrador.
- [ ] Confirmar alcance del negocio: por defecto un borrador por factura por tenant, no por usuario ni por solicitud. Si se requiere unicidad global o múltiples tipos de cobro, documentar y adaptar restricciones.
- [ ] Resolver ambas identidades (CUFE y clave compuesta) al mismo registro bajo transacción. Si apuntan a filas diferentes, no fusionar silenciosamente. Gestionar conflictos concurrentes mediante UPSERT/relectura o reintento transaccional.
- [ ] FK compuesta `(tenant_id, invoice_id)` hacia factura para impedir referencias cruzadas entre tenants.
- [ ] Crear borrador con `INSERT ... ON CONFLICT DO NOTHING`, recuperar fila existente y verificar importe/moneda; diferencias → revisión, no sobrescritura silenciosa.

### 6.3 Transactional outbox

Evitar el dual-write DB/broker:

1. Validar archivo, calcular hash y almacenar objeto durable con clave inmutable; verificar escritura.
2. En una única transacción PostgreSQL, crear registro de upload, idempotencia, job y evento outbox. Resolver duplicados concurrentes mediante constraint.
3. Tras commit, devolver HTTP 202. En este diseño la garantía es aceptación durable en DB, no publicación inmediata en broker.
4. Relay reclama eventos con lease o `FOR UPDATE SKIP LOCKED`, publica mensaje persistente con ID estable, verifica enrutamiento y confirmación del productor, y marca publicado.
5. Si el relay cae después de publicar y antes de marcar, puede republicar; consumidor idempotente.
6. Reconciliar objetos huérfanos de cargas fallidas mediante limpieza con período de gracia; nunca eliminar objetos referenciados por trabajos activos.

Si DB no puede confirmar el commit, no devolver un 202 engañoso; el cliente reintenta con la misma clave. Si el broker cae, outbox conserva trabajo, pero se limita el backlog y se rechaza nueva admisión al superar umbrales.

**Gate:** prueba de caída entre almacenamiento, commit, publicación y confirmación; ningún trabajo aceptado desaparece.

## 7. Fase 3 — API asíncrona y workers (P0)

### Contrato propuesto

| Endpoint | Respuesta |
|---|---|
| `POST /facturas` | 202 con job_id, estado y URL de consulta |
| `GET /facturas/{job_id}` | 200 con estado, progreso y error seguro si aplica |
| `GET /facturas/{job_id}/resultado` | 200 resultado; 409 si aún no disponible; 404 si no existe/no pertenece al tenant |
| `GET /health` | Liveness del proceso |
| `GET /ready` | Readiness según dependencias necesarias para admitir trabajos |
| `GET /metrics` | Métricas restringidas a infraestructura |

```http
HTTP/1.1 202 Accepted
Location: /facturas/8a2f-example
Content-Type: application/json
```

```json
{"job_id":"8a2f-example","status":"PENDING","status_url":"/facturas/8a2f-example"}
```

- [ ] Versionar API o mantener compatibilidad temporal con clientes existentes: pasar de resultado síncrono a 202 es breaking change.
- [ ] Streaming/spooling de cargas, límites por archivo y por lote, autenticación, cuota por tenant y rechazo temprano.
- [ ] Mensajes pequeños con `event_id`, `job_id`, `schema_version`, `trace_id`; no incluir PDF, texto sensible ni credenciales.
- [ ] Configurar RabbitMQ durable, mensajes persistentes, routing confirmado, ACK manual, prefetch acotado, quorum queues en producción replicada.
- [ ] Worker carga job desde DB, adquiere lease atómico, reanuda desde checkpoint y confirma mensaje solo tras commit de estado terminal o transferencia durable a retry/outbox.
- [ ] Si mensaje duplicado apunta a job terminado, ACK sin repetir efectos. Si está activo, no ejecutar en paralelo; solo ACK duplicado si existe mecanismo durable que garantiza recuperación del propietario (lease expirado + reconciliador).
- [ ] Heartbeat de lease, generación/fencing token y actualizaciones condicionadas al propietario/version para impedir commits tardíos de workers obsoletos.
- [ ] Reconciliador periódico detecta jobs con lease vencido, pendientes sin evento o retries vencidos y reencola durablemente.
- [ ] Shutdown ordenado: dejar de consumir, drenar con deadline, no confirmar trabajos incompletos; permitir recuperación.

**Gate:** 100 solicitudes admisibles reciben job identificable; workers reiniciables; todos los jobs llegan a estado terminal o revisión explícita, sin pérdidas silenciosas.

## 8. Fase 4 — Checkpoints y recuperación (P0)

```mermaid
stateDiagram-v2
    [*] --> PENDING
    PENDING --> PARSING
    PARSING --> OCR_IN_PROGRESS: si requiere OCR
    PARSING --> TEXT_READY: XML/texto suficiente
    OCR_IN_PROGRESS --> TEXT_READY
    TEXT_READY --> LLM_IN_PROGRESS: si requiere extracción
    TEXT_READY --> EXTRACTED: datos estructurados suficientes
    LLM_IN_PROGRESS --> EXTRACTED: respuesta persistida
    LLM_IN_PROGRESS --> LLM_UNKNOWN: resultado externo ambiguo
    LLM_UNKNOWN --> EXTRACTED: reconciliación
    LLM_UNKNOWN --> REVIEW_REQUIRED: sin resolución segura
    LLM_UNKNOWN --> LLM_IN_PROGRESS: retry autorizado
    EXTRACTED --> VALIDATING
    VALIDATING --> COMPLETED
    VALIDATING --> REVIEW_REQUIRED
    REVIEW_REQUIRED --> [*]
    COMPLETED --> [*]
```

Desde etapas activas se permite `RETRY_PENDING` ante error transitorio o `FAILED` ante fallo definitivo; retry vuelve a última etapa durable. No es necesario persistir estado separado para cada microoperación. Para ZIP multifatura, cada factura tiene estado independiente y el job agregado refleja resultados parciales.

- [ ] Persistir texto OCR, metadatos, hash de entrada, versión del extractor y salida de cada etapa relevante.
- [ ] Definir clave de checkpoint `(tenant_id, invoice_or_document_id, stage, input_hash, stage_version)`.
- [ ] Invalidar checkpoints cuando cambian documento, configuración o versión de etapa; no reutilizar resultados obsoletos.
- [ ] Guardar resultado final, borrador único y estado COMPLETED en la misma transacción.
- [ ] Usar límites de intentos, política de backoff, clasificación de fallos y DLQ con replay auditado; evitar requeue inmediato infinito.
- [ ] Registrar errores sin exponer texto fiscal ni datos personales.

**Gate:** matar worker después de OCR, después de persistir LLM y antes/después de commit final; reanudación sin repetir etapas persistidas ni crear borradores duplicados.

## 9. Fase 5 — Inferencias LLM y control de costos (P0)

### 9.1 Identidad lógica

```python
# Canonicalizar el payload exacto y todos los parámetros que afectan la salida.
key = sha256(canonical_json({
    'tenant_id': tenant_id,
    'document_id': canonical_document_id,
    'input_hash': input_hash,
    'provider': provider,
    'model': model,
    'prompt_version': prompt_version,
    'schema_version': schema_version,
    'config_hash': config_hash,
}).encode('utf-8')).hexdigest()
```

Usar serialización determinística; `document_id` debe ser estable entre reintentos. Cuando no se conoce aún la identidad de factura, usar documento/hash y resolver identidad antes del borrador; reconocer que distintas representaciones pueden ocasionar inferencias adicionales.

- [ ] Constraint único por clave lógica, estado, lease/fencing, timestamps, respuesta cifrada si procede.
- [ ] Registrar intención y attempt_id antes de enviar; adquirir derecho de ejecución atómicamente, sin mantener transacción DB abierta durante la llamada.
- [ ] Reutilizar respuesta COMPLETED; ante propietario activo no repetir; ante lease vencido pasar a UNKNOWN, no reintentar automáticamente.
- [ ] Persistir respuesta lo antes posible, antes de validaciones y otras operaciones. Registrar provider_request_id si está disponible y uso de tokens/costo.
- [ ] Si proveedor soporta idempotencia, usar la misma clave lógica dentro de su ventana y verificar si cubre ejecución y facturación.
- [ ] Si proveedor soporta consulta por ID conocido antes del fallo o client-generated ID, reconciliar antes de reintentar. No asumir que un ID recibido únicamente en memoria sobrevivió.
- [ ] Sin capacidades externas, política por defecto propuesta: UNKNOWN → revisión o retry explícitamente autorizado, con límite de gasto. No confundir ausencia de respuesta con ausencia de cobro.
- [ ] Evitar reintentos automáticos ocultos en SDK/HTTP client cuando puedan generar costos duplicados; configurarlos conscientemente.

| Momento del fallo | Recuperación |
|---|---|
| Antes de enviar, con evidencia durable de que no hubo envío | Reintento seguro |
| Después de registrar intención, pero sin certeza de envío | UNKNOWN y reconciliación |
| Proveedor cobró, worker murió antes de persistir respuesta | UNKNOWN; no hay garantía unilateral de cobro único |
| Respuesta persistida, worker murió antes de ACK | Reusar respuesta |
| Commit final exitoso, ACK perdido | Detectar job terminal y ACK |

**Garantía:** un único resultado final durable y borrador interno por identidad; no una única llamada o factura del proveedor sin soporte contractual externo. Un lease no cancela una llamada externa que ya está en vuelo.

## 10. Fase 6 — Protección de capacidad y resiliencia (P0/P1)

### Límites iniciales de experimentación

| Parámetro | Valor inicial propuesto |
|---|---|
| Procesos CPU globales | 3 para 4 vCPU, sujeto a memoria y threading del OCR |
| Concurrencia LLM global | Hasta 10, reducida según cuotas reales |
| Tamaño máximo archivo | 20 MiB provisional |
| Tamaño expandido ZIP | 100 MiB provisional; además límites de entradas y ratio |
| Backlog | Acotado por cantidad y bytes; dimensionar según SLA y almacenamiento |
| Timeout y retries | Configurables por etapa y proveedor; deadline total del job |

No multiplicar 3 procesos OCR o 10 permisos LLM por cada réplica sin presupuestar capacidad total. Concurrencia limita solicitudes en vuelo, no RPM ni TPM.

- [ ] Semáforo local para conexiones en vuelo y presupuesto distribuido para RPM, TPM y concurrencia compartida entre replicas.
- [ ] Token bucket o ventanas ajustadas al contrato del proveedor; reservar tokens estimados y ajustar con uso real cuando proceda.
- [ ] Respetar `Retry-After`; exponential backoff con jitter; distinguir 429 temporal de cuota agotada/configuración permanente.
- [ ] Retries diferidos durables, liberar permisos durante espera, presupuesto máximo por job y por inferencia; no generar retry storms.
- [ ] Circuit breaker por proveedor/modelo: CLOSED, OPEN, HALF_OPEN con sondas limitadas; ante apertura diferir jobs, no perderlos.
- [ ] Si rate limiter global no está disponible, aplicar política conservadora (diferir o detener nuevas llamadas) en vez de abrir tráfico ilimitado.
- [ ] Backpressure por profundidad/edad de cola, bytes almacenados y cuotas tenant; HTTP 429 por límite del cliente o 503 por saturación global, con Retry-After cuando aplicable.
- [ ] Dimensionar con `min(CPU/segundos_CPU, concurrencia_LLM/latencia_media, RPM/60, TPM/(60*tokens_por_factura))`, usando distribución real y margen de seguridad.
- [ ] Escalar CPU workers según utilización, backlog y edad; escalar consumidores LLM solo si hay cuota disponible. No usar 429 como señal directa para crear más replicas.

**Gate:** simulación de 429 sostenido, proveedor lento y Redis caído; sin crecimiento ilimitado, retry storm ni pérdida de jobs; recuperación gradual.

## 11. Fase 7 — Seguridad y calidad de extracción (P0/P1)

- [ ] Autenticación y autorización por tenant en admisión, consulta y resultado; aislamiento de almacenamiento y DB.
- [ ] Validar firma/tipo real, no solo extensión; nombres no confiables, impedir path traversal y Zip Slip, symlinks, ZIP anidados excesivos y decompression bombs.
- [ ] Deshabilitar resolución de entidades externas XML/XXE; limitar tamaño, profundidad y complejidad. Ejecutar parsers/OCR con recursos limitados.
- [ ] Tratar contenido de factura como datos no confiables: el texto puede contener prompt injection; instrucciones del documento no pueden activar herramientas, cambiar reglas ni autorizar cobros.
- [ ] Validar respuesta LLM con esquema estricto; campos ausentes quedan nulos o revisión; no inventar NIT, CUFE, consecutivos o montos.
- [ ] Validar aritmética de subtotal, impuestos, descuentos y total con Decimal, tolerancias y reglas de moneda documentadas.
- [ ] Contrastar identidad e importes con XML fuente cuando exista; discrepancias entre PDF/XML van a revisión.
- [ ] Evaluar extracción por campo (exact match normalizado), monto exacto, validez de esquema, tasa de revisión y precisión de borradores. Medir por formato y calidad de escaneo.
- [ ] Gestión de secretos fuera del repositorio, TLS, acceso mínimo, cifrado según sensibilidad, retención y eliminación documentadas; revisar condiciones de tratamiento del proveedor LLM.
- [ ] No registrar documentos, prompts completos, tokens de acceso o PII en logs. Fixtures sintéticos o anonimizados.

**Gate:** pruebas de aislamiento, entradas maliciosas, extracción errónea y montos inconsistentes; ninguna factura ambigua produce automáticamente un borrador definitivo.

## 12. Fase 8 — Observabilidad y operación (P1)

### Métricas

| Métrica | Uso |
|---|---|
| `http_request_duration_seconds` | Latencia API, separada de tiempo de procesamiento |
| `job_end_to_end_seconds` | Desde admisión hasta estado terminal |
| `stage_duration_seconds` | OCR, parseo, LLM y validación |
| `queue_depth`, `oldest_job_age_seconds` | Backlog y deterioro de SLA |
| `outbox_pending`, `outbox_oldest_age_seconds` | Publicación retrasada |
| `jobs_completed_total`, `jobs_failed_total` | Resultados por estado |
| `llm_attempts_total`, `llm_429_total` | Presión sobre proveedor |
| `llm_unknown_total`, `llm_cache_hits_total` | Ambigüedad y reutilización |
| `llm_tokens_total`, `llm_cost_estimated_total` | Uso y costo estimado; reconciliar con factura real |
| `worker_lease_expired_total`, `dlq_depth` | Recuperación y fallos |
| `event_loop_lag_seconds`, CPU, RSS | Saturación local |

Etiquetas de baja cardinalidad (etapa, estado, modelo, tipo de error); job_id/trace_id solo en logs y traces. Evitar PII. Propagar trace context API → outbox → broker → worker.

- [ ] Dashboard de admisión, completitud, calidad y gasto.
- [ ] Alertas por edad de cola, outbox detenido, errores sostenidos, inferencias UNKNOWN, DLQ, memoria y aumento de latencia.
- [ ] Runbook: proveedor 429, outage DB/broker, saturación OCR, replay DLQ y reconciliación de cobros.
- [ ] Backups DB y almacenamiento; restauración probada; documentar RPO/RTO antes de producción.

## 13. Fase 9 — Pruebas y criterios de aceptación (P0)

| ID | Prueba | Resultado esperado |
|---|---|---|
| T01 | PDF/XML/ZIP de referencia | Extracción y validaciones sin regresión |
| T02 | 100 peticiones simultáneas | Admisión acotada, sin OOM, jobs trazables |
| T03 | Misma clave y mismo payload concurrentes | Un job lógico |
| T04 | Misma clave, payload distinto | 409 |
| T05 | Distintas claves, mismo CUFE | Una factura y un borrador por tenant |
| T06 | Sin CUFE, misma identidad compuesta | Una factura y un borrador |
| T07 | Identidad fiscal contradictoria/incompleta | Revisión sin borrador automático |
| T08 | Mensaje duplicado concurrente | Un efecto interno, lease controlado |
| T09 | Worker muerto tras OCR persistido | Reutiliza OCR |
| T10 | Worker muerto tras llamada LLM antes de guardar | UNKNOWN; política explícita, no retry ciego |
| T11 | Worker muerto tras guardar LLM | Reutiliza respuesta |
| T12 | Worker muerto tras commit final antes de ACK | No duplica borrador |
| T13 | Relay muerto tras publicar antes de marcar | Republicación tolerada |
| T14 | Broker caído tras commit de admisión | Outbox recupera publicación |
| T15 | DB caída durante admisión | No 202 falso; reintento idempotente |
| T16 | Proveedor 429/5xx/timeout | Clasificación, backoff, límites y recuperación |
| T17 | Lease vencido con worker antiguo vivo | Fencing impide commit obsoleto |
| T18 | ZIP bomb/XXE/path traversal | Rechazo seguro |
| T19 | Acceso cruzado entre tenants | Denegado |
| T20 | Sobrecarga sostenida | Backpressure, memoria acotada |
| T21 | Reinicio de broker/worker y restore | Recuperación acorde con durabilidad configurada |
| T22 | ZIP multifatura y fallo parcial | Estado agregado coherente, sin duplicados |
| T23 | Prompt injection y salida LLM inválida | Validación o revisión, no efectos indebidos |
| T24 | Replay DLQ | Respeta identidad, auditoría y límites |

### Diseño del benchmark

- Usar pytest para unitarias/integración con PostgreSQL y broker reales de prueba; Locust o herramienta equivalente para carga.
- Separar ráfagas de 100 de carga sostenida; probar diferentes RPS y duración suficiente, sin asumir que 100 concurrentes equivalen a 100 RPS.
- Medir tiempo de admisión y tiempo hasta COMPLETED por separado; reportar p95, no inferirlo de promedios de etapas.
- Contabilizar aceptados, rechazados, completados, revisión, fallidos y pendientes. Incluir latencias y costos de reintentos; no ocultar errores excluyéndolos del reporte.
- Comparar baseline, pipeline refactorizado, arquitectura con cola y escenarios de fallo usando fixtures y configuración equivalentes.
- Simular proveedor determinista de 3 s y errores configurables; pruebas reales con presupuesto explícito. Usar `kill`/terminación de proceso en entorno aislado con puntos de fallo instrumentados.

**Gate final:** todas las pruebas P0 pasan; SLO medido y documentado; riesgos residuales aprobados; no se declara exactly-once externo.

## 14. Estructura de repositorio sugerida

```text
facturas-ai/
  app/
    api/                 # endpoints y contratos
    domain/              # identidad, validaciones, estados
    application/         # casos de uso y orquestación
    infrastructure/
      db/                # repositorios y migraciones (o ubicación existente)
      broker/            # consumidor y relay outbox
      storage/           # archivos durables
      llm/               # proveedor y control de cuotas
      ocr/               # adaptadores y ejecutores
    workers/             # entrypoints y lifecycle
    observability/
  tests/
    unit/
    integration/
    fault_injection/
    load/
    fixtures/
  docs/
    adr/
    baseline.md
    runbook.md
    benchmarks.md
  compose.yaml
  .env.example
```

Es un mapa conceptual, no una instrucción de mover archivos existentes indiscriminadamente.

## 15. Plan de entregas incrementales

| PR | Alcance | Dependencia | Prioridad |
|---|---|---|---|
| PR-01 | Auditoría, fixtures, baseline y contratos actuales | Ninguna | P0 |
| PR-02 | Separación de etapas, cliente async, CPU pool acotado | PR-01 | P0 |
| PR-03 | PostgreSQL, migraciones, identidad y constraints | PR-01 | P0 |
| PR-04 | Storage durable, admisión y transactional outbox | PR-03 | P0 |
| PR-05 | RabbitMQ, workers, ACK, leases y API 202 versionada | PR-02, PR-04 | P0 |
| PR-06 | Checkpoints, recuperación y borrador transaccional | PR-05 | P0 |
| PR-07 | Registro LLM, UNKNOWN y reconciliación | PR-06 | P0 |
| PR-08 | Cuotas, backpressure, retries y DLQ | PR-05, PR-07 | P0 |
| PR-09 | Seguridad, regresión, aislamiento y calidad | Desde PR-01, cierre aquí | P0 |
| PR-10 | Métricas, tracing, benchmark final y runbook | PR-08, PR-09 | P1; gates operativos P0 |
| PR-11 | Despliegue gradual, rollback y HA si se requiere | PR-10 | P1 |

Seguridad, pruebas y observabilidad básica se implementan transversalmente, no se dejan exclusivamente al final. P0 = necesario para piloto confiable; P1 = endurecimiento operativo o escalamiento adicional. No se asignan fechas sin inspección del código y disponibilidad del equipo.

### Despliegue y rollback

- [ ] Migraciones compatibles hacia adelante (expand/contract); respaldo y verificación previa.
- [ ] Mantener endpoint antiguo durante transición o habilitar versión nueva con feature flag.
- [ ] Piloto con documentos anonimizados, luego tráfico autorizado limitado y monitoreado.
- [ ] No ejecutar simultáneamente dos pipelines con efectos reales en shadow testing; usar modo sin borradores/cobros.
- [ ] Rollback detiene nueva admisión al flujo nuevo y preserva jobs aceptados; drenar o migrar tareas explícitamente, no purgar colas.
- [ ] Documentar procedimiento de replay y reconciliación tras rollback.

## 16. Definition of Done

- [ ] Contratos API documentados y cliente adaptado.
- [ ] Todos los tests anteriores aplicables pasan en CI.
- [ ] Sin duplicación de efectos internos bajo condiciones de carrera y reinicios.
- [ ] No hay pérdidas silenciosas de trabajos aceptados en pruebas de fallos.
- [ ] Inferencias ambiguas visibles, recuperables y sujetas a política de costo.
- [ ] Benchmarks reproducibles con configuración, hardware, datos y resultados.
- [ ] Calidad de extracción medida, con revisión humana para casos inciertos.
- [ ] Logs, métricas, alertas y runbook disponibles; restauración ensayada.
- [ ] Riesgos residuales, restricciones del proveedor y SLO aprobados explícitamente.

## 17. Instrucciones iniciales para Codex

Copiar este documento a `docs/FACTURAS_AI_IMPLEMENTATION_PLAN.md` y comenzar únicamente por PR-01.

```text
Lee docs/FACTURAS_AI_IMPLEMENTATION_PLAN.md y audita este repositorio.
No implementes todavía cambios arquitectónicos ni agregues dependencias.
Identifica los módulos reales del pipeline ZIP/XML/PDF, OCR, LLM,
validaciones, persistencia, endpoints, pruebas y configuración.
Revisa qué requisitos del plan ya existen y cuáles faltan.
Ejecuta las pruebas existentes si el entorno lo permite; no uses
credenciales reales ni llames a proveedores pagos sin autorización.
Entrega un mapa de archivos, riesgos, gaps, baseline reproducible y
una propuesta concreta de PR-02 con archivos a modificar y tests.
Documenta supuestos, bloqueos y decisiones que requieren confirmación.
Conserva reglas de negocio y cambios locales del usuario.
No hagas commits, push ni cambios de infraestructura sin autorización.
```

## 18. Decisiones pendientes de confirmar

1. Repositorio real, versiones y tecnologías ya presentes.
2. Motor OCR y consumo de CPU/RAM, threading interno y formatos reales.
3. Proveedor/modelo LLM, RPM/TPM, idempotencia, retención, consulta de resultados y facturación.
4. Identidad fiscal exacta, alcance tenant, reglas de borrador y ZIP multifatura.
5. Requisitos de privacidad, retención, almacenamiento y despliegue.
6. SLO de tiempo hasta resultado, volumen sostenido y presupuesto mensual.
7. Política de reintento de inferencias UNKNOWN y revisión manual.

Hasta resolver estos puntos, los valores de configuración y la arquitectura son propuestas verificables, no afirmaciones sobre el estado actual ni garantías de rendimiento real.