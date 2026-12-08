# Plantilla de agente autónomo

Agente en Python 3.11+ sin dependencias externas: recolecta tareas, las prioriza, las valida contra cuotas y presupuesto, y las ejecuta sin duplicar envíos.

## Inicio rápido

```bash
cp config.example.env .env      # PowerShell: Copy-Item config.example.env .env
python -m unittest              # tests, sin red
python -m agent --once          # un ciclo (dry run por defecto)
python -m agent                 # loop continuo
```

Para enviar de verdad: `AGENT_DRY_RUN=0` en `.env`. El flag `--dry-run` fuerza la simulación aunque la config diga lo contrario.

## Arquitectura

```
watcher ──ciclo──> app.collect (+ monitor) ──tareas──> runner ──check──> guard
                                             │
                                             ├── ledger (data/ledger.json)
                                             └──> app.execute ──> client (HTTP / JSON-RPC)
```

| Módulo | Responsabilidad |
|---|---|
| `agent/app.py` | **Tu lógica.** `setup`, `collect_tasks` y `execute` |
| `agent/guard.py` | `Task`, cuotas, presupuesto diario, cooldown, kill switch, `RateLimiter` |
| `agent/runner.py` | Prioridad, deduplicación, idempotencia, `Result` |
| `agent/watcher.py` | Loop, backoff exponencial con jitter, lock de instancia única |
| `agent/monitor.py` | Detección de cambios en endpoints y páginas |
| `agent/client.py` | `HttpClient` y `JsonRpcClient` asíncronos |
| `agent/state.py` | Escritura atómica, ledger, locks (Windows y POSIX) |
| `agent/logs.py` | JSON por línea en `logs/agent.jsonl` (rotado) y stderr |
| `agent/config.py` | Variables de entorno y `.env` |

## Escribir tu agente

Una tarea:

| Campo | Uso |
|---|---|
| `id` | Estable entre ciclos. Un `id` ya terminado no se repite |
| `target` | Endpoint, cuenta o programa. Tiene tope diario propio |
| `payload` | Serializable a JSON. Mismo `target` + `payload` = duplicado, aunque cambie el `id` |
| `priority` | Mayor primero; empates por vencimiento más cercano |
| `cost` | `Decimal`, en la unidad del presupuesto |
| `expires_at` | `datetime` con zona horaria, opcional |
| `retry_safe` | `True` solo si enviar dos veces equivale a enviar una. Por defecto `False` |

Si una operación debe repetirse a propósito (por ejemplo, un pago mensual), incluí en el `payload` algo que la distinga (el período).

Ejemplo para `agent/app.py`, contra una API REST que soporta `Idempotency-Key`:

```python
from decimal import Decimal
from .guard import Task
from .runner import result_from_reply

def setup(config, root):
    api = api_client(config)

    async def collect():
        items = (await api.get("/jobs")).json()
        return [Task(f"job-{i['id']}", "jobs", {"job": i["id"]}, priority=i["score"],
                     cost=Decimal("1"), retry_safe=True) for i in items]

    async def execute(task, key):
        return result_from_reply(await api.post("/submissions", task.payload, idempotency_key=key))

    return collect, execute
```

### Solana / EVM

```python
await rpc.read("eth_getBalance", [address, "latest"])        # sin efectos: se reintenta
await rpc.read("getBalance", [pubkey])
await rpc.send("eth_sendRawTransaction", [signed_hex])       # con efectos: una sola vez
await rpc.send("sendTransaction", [signed_b64, {"encoding": "base64"}])
```

La plantilla **no firma transacciones** ni maneja claves privadas. Puntos a tener en cuenta:

- Los nodos ignoran `Idempotency-Key`. Dejá `retry_safe=False` salvo que el `payload` contenga la transacción **ya firmada**: reenviar los mismos bytes no la ejecuta dos veces; volver a firmar (nonce o blockhash nuevo) puede pagar dos veces.
- Que el nodo acepte una transacción no significa que se haya confirmado. Si te importa, consultá el recibo (`eth_getTransactionReceipt`, `getSignatureStatuses`) antes de devolver `Result("done")`; si no podés confirmarlo, devolvé `Result("unknown")`.
- Un `RpcError` que sale de `execute` se trata como resultado desconocido. Convertilo en `Result("rejected")` solo para códigos que garanticen que nada se ejecutó.

## Monitoreo de cambios

```bash
AGENT_MONITOR_URLS=https://api.example.com/status https://example.com/changelog
AGENT_MONITOR_IGNORE_KEYS=timestamp,requestId
```

En cada ciclo se descarga cada URL, se normaliza (JSON canónico, texto visible del HTML o texto plano) y se compara su SHA-256 con `data/monitor_state.json`. La primera lectura es la línea base. Cada cambio genera una `Task` (`url`, `sha256`, `previous`, `version`) que pasa por el guard y el ledger como cualquier otra. Reaccioná al cambio en `execute`.

- Un cambio frenado por cuotas o en dry run se vuelve a ofrecer en los ciclos siguientes.
- Si la URL cambia otra vez antes de que se ejecute la tarea, solo queda la versión más nueva.
- El estado del monitor se actualiza también en dry run.
- La tarea tiene `retry_safe=False`: si `execute` falla, queda pendiente hasta `--resolve`.
- 401, 403 y 451 marcan la URL como bloqueada y no se vuelve a pedir (borrá su entrada del estado para reintentar). Un `Retry-After` largo se respeta.
- No se siguen redirecciones: configurá la URL final.
- No ejecuta JavaScript: en páginas que se renderizan en el navegador, monitoreá su API JSON.
- La query y las credenciales de la URL no llegan al ledger ni a los logs; lo que vaya en el path sí.

## Garantías de envío

La fila del ledger y su clave de idempotencia se escriben (con `fsync`) **antes** de que salga la solicitud.

| `Result` en el primer intento | Fila | Cuenta en cuotas | Se vuelve a enviar |
|---|---|---|---|
| `done` | `done` | sí | no |
| `rejected` | `rejected` | no | no |
| `rate_limited` | se borra, y arranca un cooldown | no | sí, tras el cooldown |
| `not_sent` | se borra | no | sí |
| `unknown`, excepción o caída del proceso | `pending` | sí | solo si `retry_safe`, con la misma clave, hasta `AGENT_MAX_ATTEMPTS` |

Después de un intento desconocido, ningún resultado posterior salvo `done` cambia la fila: el primer envío pudo haber llegado.

Para cerrar una fila pendiente, después de verificar del lado remoto:

```bash
python -m agent --resolve job-42 done     # sí se ejecutó
python -m agent --resolve job-42 forget   # no se ejecutó: puede reintentarse
```

## Operación

- **Frenar:** crear un archivo `STOP` en la raíz. Bloquea los envíos y termina el loop. Borralo para volver a arrancar.
- **Instancia única:** un segundo loop sobre la misma raíz sale con código 2.
- **Fallos:** un ciclo con excepción se reintenta con espera creciente (2, 4, 8 s… hasta 300 s, con jitter). Un éxito reinicia la cuenta.
- **Segundo plano en Windows:** `Start-Process pythonw -ArgumentList '-m','agent' -WorkingDirectory $PWD`
- **Segundo plano en Linux/macOS:** `nohup python -m agent >/dev/null 2>&1 &`

La plantilla no se registra como servicio ni se reinicia tras un reboot; usá el Programador de tareas, systemd o similar.

## Límites conocidos

- El ledger es un JSON que se reescribe entero y no se purga. Para miles de envíos por día, pasalo a SQLite. No borres filas a mano: se pierde la deduplicación.
- Las tareas se ejecutan en serie, para que las cuotas sean exactas.
- El rate limiter es por cliente y no se persiste; el cooldown sí.
- `Retry-After` solo se interpreta en segundos.
- Las URL de RPC con la clave incluida no aparecen en `repr` ni en los errores propios del cliente, pero no loguees `config.rpc_url`.
