# Servicio de cola de urgencias

Servicio API para procesar eventos ficticios de urgencias, consultar la cola, registrar alertas y probar la asignación de boxes.

## Requisitos

- Python 3.11 o superior.
- PowerShell (Windows) o una shell compatible.

## Instalación y ejecución

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -e ".[dev]"
```

Iniciar el simulador de camas en una terminal:

```powershell
uvicorn urgencias.infrastructure.beds_simulator.api:app --port 8001
```

Iniciar la API en otra terminal:

```powershell
uvicorn urgencias.main:app --reload
```

La documentación interactiva de FastAPI queda disponible en `http://127.0.0.1:8000/docs`. La base SQLite del servicio se conserva entre reinicios; su ubicación se configura con `URGENCIAS_DB_PATH`. El simulador también conserva sus asignaciones en SQLite, en `BEDS_SIMULATOR_DB_PATH` (por defecto `data/beds_simulator.sqlite3`). Su comportamiento reproducible se configura con `BEDS_SIM_SEED` (por defecto `0`) y `BEDS_SIM_FAST_MODE` (por defecto `false`).

## API prevista

- `POST /events`: recibe un evento.
- `POST /reconciliation/import`: importa eventos registrados durante una contingencia.
- `GET /queue`: consulta la cola para un corte temporal.
- `POST /patients/{paciente_id}/box-assignment`: solicita box para una persona seleccionada.
- `POST /assignments/pending/retry`: reintenta asignaciones que continúan pendientes.
- `GET /alerts`: consulta alertas registradas.
- `GET /audit/state-changes`: consulta el historial de cambios de estado.
- `GET /events/rejections`: consulta eventos rechazados y conflictos de IDs.
- `GET /metrics`: consulta métricas de procesamiento, reintentos y esperas excedidas.

El simulador expone `POST /asignar`, `DELETE /asignar/{paciente_id}` y `GET /estado`. Su latencia y fallos son reproducibles mediante semilla; el modo rápido reduce las esperas para las pruebas. Los eventos `alta` y `hospitalizacion` liberan automáticamente el box asignado para que pueda reutilizarse. Si la liberación falla, se registra una alerta y se puede reintentar enviando de nuevo el evento terminal.

Con la API en ejecución, se puede importar un lote JSONL:

```powershell
python scripts/import_events.py tests\fixtures\seed_events.jsonl
```

Para importar registros de contingencia, añade `--outage-id turno-noche-01`.

## Estados y reglas

El ciclo de atención es `arrived -> waiting -> in_care -> discharged|hospitalized`. La asignación de box y el estado `pending_box` son operativos y no sustituyen el ciclo clínico: una persona continúa en la cola hasta que se registra `inicio_atencion`.

### Modelo de priorización

Los objetivos de espera se cuentan desde el triage:

| Categoría | Objetivo |
|---|---:|
| C1 | Inmediato (0 minutos) |
| C2 | 10 minutos |
| C3 | 60 minutos |
| C4 | 120 minutos |
| C5 | 240 minutos |

La cola se ordena primero por categoría efectiva ascendente (C1 antes que C2, etc.) y, dentro de la misma categoría, por mayor tiempo de espera. Si aún hay empate, se usa la hora de triage más antigua y luego el identificador de paciente como desempate estable. Una persona de C3, C4 o C5 que supera estrictamente el doble de su objetivo sube una categoría una sola vez; C1 y C2 no escalan. El motivo del escalamiento queda registrado. Se marca espera excedida al superar estrictamente el objetivo correspondiente. No se introducen desempates por edad, discapacidad, embarazo, lactancia, prioridad legal ni signos vitales.

La saturación se activa cuando hay al menos cinco personas esperando con categoría efectiva C3 y genera como máximo una alerta por cada intervalo de 60 minutos.

Cada asignación usa timeout máximo de 3 segundos por intento, un intento inicial y hasta dos reintentos con la misma clave de idempotencia. Si falla, queda pendiente y la persona permanece en la cola. Al registrar `alta` o `hospitalizacion`, se solicita la liberación del box; un box liberado queda disponible para otra persona.

## Modo de contingencia

Si la aplicación no está disponible, el equipo puede seguir operando manualmente y conservar los hechos en un registro de contingencia con identificador estable, paciente, tipo de evento, hora de ocurrencia y los datos propios del evento.

Al recuperar el servicio se importan los eventos con sus horas originales, se deduplican y ordenan temporalmente, se reconstruye el estado y se reconcilian los boxes antes de reintentar asignaciones. Los registros conflictivos quedan informados para revisión; no se resuelven silenciosamente. La importación se puede repetir sin duplicar efectos.

## Pruebas

```powershell
python -m pytest
```

La suite cubre reglas unitarias, integración con SQLite y el simulador, criterios de aceptación y reconciliación de eventos de contingencia.
Los conjuntos de datos sintéticos usados por las pruebas se mantienen en `tests/fixtures/`.

### Casos límite verificados

- **Cola y escalamiento:** `test_ca1_ca2_queue_order_and_reason` compara orden, categoría escalada y motivo con los resultados esperados; `test_all_events_through_noon_match_acceptance_and_saturation_alerts` procesa el lote completo y compara duplicados, rechazos, cola y alertas.
- **Idempotencia y eventos inválidos:** `test_ca3_repeated_event_id_has_no_repeated_effects` comprueba que repetir un evento no altera la cola, auditoría ni alertas; `test_ca4_out_of_order_event_is_rejected_and_informed` comprueba el rechazo persistido de un alta prematura.
- **Límites de alerta:** `test_saturation_alert_threshold_and_one_per_hour` comprueba que no se repite a los 59 minutos y sí puede repetirse al cumplirse 60 minutos.
- **Orden y concurrencia:** `test_same_timestamp_arrival_precedes_triage_and_survives_sqlite_restart` entrega triage antes que llegada con igual hora y verifica el replay tras reiniciar SQLite; `test_concurrent_distinct_triages_accept_only_one_and_remain_replayable` verifica que solo un triage concurrente se acepta.
- **Contingencia y conflictos:** `test_recovery_conflict_is_reported_without_aborting_valid_events_and_audits_times` verifica que un ID reutilizado con otro contenido se informa, sin impedir importar eventos válidos, y distingue hora de ocurrencia de recepción.
- **Timeout, reintentos y boxes:** en `test_beds.py` se comprueban dos fallos seguidos de éxito, agotamiento de tres intentos, timeout y clave idempotente; también se comprueba persistencia, conflicto entre pacientes, liberación y reutilización del box tras alta u hospitalización.


## Decisiones técnicas y uso de IA

### Decisiones técnicas

- **Monolito modular con arquitectura hexagonal/Clean Architecture:** separa reglas del dominio, casos de uso, puertos y adaptadores. El dominio (`domain/`) contiene entidades, transiciones y reglas de cola; aplicación (`application/`) coordina casos de uso detrás de puertos; infraestructura (`infrastructure/`) implementa persistencia SQLite y comunicación con el simulador; API (`api/`) adapta HTTP a los casos de uso. `main.py` compone las dependencias. Esto mantiene las reglas de urgencias independientes de FastAPI, SQLite y del sistema de camas.
- **Python 3.11+ y FastAPI:** se eligieron para construir una API HTTP sencilla de ejecutar y documentar con OpenAPI/Swagger, sin añadir una interfaz gráfica.
- **SQLite:** almacena eventos, auditoría, alertas, asignaciones y estado del simulador para conservarlos después de reiniciar los servicios.
- **Idempotencia y recuperación:** `event_id` evita repetir los efectos de un evento; los registros de contingencia conservan la hora de ocurrencia para reconstruir y reconciliar el estado.
- **Integración de camas acotada:** el conector usa un timeout máximo de 3 segundos por intento, hasta dos reintentos y la misma clave de idempotencia. Si no logra asignar un box, la persona queda pendiente y se alerta.
- **Simulador independiente:** expone su propia API, tiene latencia y fallos reproducibles y permite liberar boxes al finalizar la atención para que puedan reutilizarse.
- **Alcance deliberado:** no incluye frontend, autenticación ni conexión a un sistema real de camas, de acuerdo con los requisitos del proyecto.

### Herramientas de IA y proceso

Se utilizó **GitHub Copilot en VS Code mediante Copilot SDK**, además de agentes especializados coordinados en paralelo:

- **Analista de requisitos:** extrajo reglas, invariantes y criterios de aceptación desde los requisitos aprobados del proyecto.
- **Arquitecto de software:** revisó la estructura del proyecto y propuso los límites de módulos.
- **Implementador de dominio:** apoyó las reglas de eventos, idempotencia y cola.
- **Integraciones y resiliencia:** apoyó el conector y el simulador de camas.
- **QA de aceptación:** preparó y ejecutó pruebas de criterios de aceptación y regresión.
- **Revisor de código:** buscó errores de lógica, persistencia y resiliencia en los cambios.

La IA apoyó el análisis, la propuesta arquitectónica, la implementación y las pruebas; sus resultados se integraron y verificaron en el proyecto. Las decisiones clínicas y los umbrales se basaron en los requisitos aprobados; no se inventaron ni delegaron al modelo. La validación final incluyó `python -m pytest` y `python -m compileall -q src tests`.
