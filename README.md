# Servicio de cola de urgencias

Servicio API para procesar eventos ficticios de urgencias, consultar la cola, registrar alertas y probar la asignación de boxes. Las reglas funcionales principales están en `Caso/caso.md`; no se añaden prioridades clínicas fuera de esa especificación.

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
python scripts/import_events.py ruta\al\lote.jsonl
```

Para importar registros de contingencia, añade `--outage-id turno-noche-01`.

## Estados y reglas

El ciclo de atención es `arrived -> waiting -> in_care -> discharged|hospitalized`. La asignación de box y el estado `pending_box` son operativos y no sustituyen el ciclo clínico: una persona continúa en la cola hasta que se registra `inicio_atencion`.

La cola ordena por categoría efectiva ascendente, espera descendente, hora de triage más antigua y, finalmente, identificador estable. El escalamiento, el umbral de espera y la saturación siguen `Caso/caso.md`. La saturación requiere cinco o más personas esperando en C3 y se alerta como máximo una vez cada 60 minutos. Los empates no usan edad, discapacidad, embarazo, lactancia, prioridad legal ni signos vitales.

Cada asignación usa timeout máximo de 3 segundos por intento, un intento inicial y hasta dos reintentos con la misma clave de idempotencia. Si falla, queda pendiente y la persona permanece en la cola. Al registrar `alta` o `hospitalizacion`, se solicita la liberación del box; un box liberado queda disponible para otra persona.

## Modo de contingencia

Si la aplicación no está disponible, el equipo puede seguir operando manualmente y conservar los hechos en un registro de contingencia con identificador estable, paciente, tipo de evento, hora de ocurrencia y los datos propios del evento.

Al recuperar el servicio se importan los eventos con sus horas originales, se deduplican y ordenan temporalmente, se reconstruye el estado y se reconcilian los boxes antes de reintentar asignaciones. Los registros conflictivos quedan informados para revisión; no se resuelven silenciosamente. La importación se puede repetir sin duplicar efectos.

## Pruebas

```powershell
python -m pytest
```

La suite cubre reglas unitarias, integración con SQLite y el simulador, criterios de aceptación y reconciliación de eventos de contingencia.


## Uso de IA

Se usó asistencia de IA para analizar requisitos, proponer la arquitectura y apoyar la implementación y las pruebas. Las reglas de dominio se contrastan con `Caso/caso.md`; no se delega a la IA la definición de prioridades clínicas ni umbrales no especificados.
