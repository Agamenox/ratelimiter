# Plan de auditoría y mejora del Rate Limiter para agentes de IA

**Objetivo.** Conseguir que Hermes, Pi, Claude Code y OpenCode compartan las cuotas que realmente tengan en común, esperen lo necesario ante un bloqueo temporal y puedan continuar sin duplicar trabajo. Cuando el plazo del agente sea insuficiente, devolver una indicación útil de cuándo reintentar.

**Arquitectura propuesta.** Conservar la biblioteca Python como motor de decisión. Para agentes en procesos distintos, probar un único servicio HTTP local opcional que aplique las mismas reglas antes de enviar cada solicitud. Validar primero los protocolos y tiempos de espera de cada cliente. El servicio solo coordinará tráfico que pase por él.

**Base técnica.** Revisión `910d5c3a4004`, versión 0.1.0, Python ≥3.9, PyYAML, unittest, asyncio y threading. Fecha de referencia 31 de diciembre de 2026. El encargo y los criterios de aceptación están incluidos en este documento. Todas las tareas pendientes se ejecutan en orden, con una revisión al cerrar cada etapa.

## Resultado esperado en un caso realista

Hermes recibe un 429 a las 10:00:00 con una espera de 120 segundos. Pi pide usar la misma cuota a las 10:00:05 y solo puede esperar 20 segundos. El limitador devuelve de inmediato una espera restante de 115 segundos sin enviar esa solicitud al proveedor. Claude Code puede continuar con otra cuota independiente. OpenCode, si comparte la primera cuota y tiene plazo suficiente, espera hasta las 10:02:00 como mínimo. Al reabrir, sale una solicitud de prueba tomada de la cola. Si tiene éxito, la cola recupera el ritmo gradualmente. Un segundo 429 prolonga la pausa.

Si el agente cerró la conexión o canceló su turno, se retira la solicitud pendiente. Reanudar una sesión terminada depende del agente. Queda fuera del alcance reproducir conversaciones o herramientas por cuenta propia.

## Restricciones y prioridades

- **P0** protege la exactitud de las cuotas y evita reintentos indebidos. **P1** habilita diferentes ventanas y la coordinación de los cuatro agentes. **P2** cubre optimizaciones que requieran medición previa.
- Mantener las firmas públicas existentes, los campos de `status()` y los planes válidos actuales. Toda modificación de comportamiento debe figurar en la guía de migración. Mantener opcionales las dependencias del servicio.
- Respetar las restricciones del proveedor. No rotar credenciales ni cambiar automáticamente de proveedor o modelo. Los valores del registro son hipótesis de configuración hasta validar su fuente y alcance.
- Usar relojes simulados, servicios locales y claves ficticias en CI. No lanzar ráfagas a proveedores externos para descubrir límites. No guardar claves, prompts, respuestas o argumentos de herramientas en registros.
- En cada corrección, escribir primero la regresión, comprobar que falla por la causa prevista, aplicar el cambio mínimo, repetir la prueba y ejecutar la suite completa. Separar los cambios por tarea para facilitar revisión y reversión.

## Evidencia preliminar

Se ejecutaron `python3 -B -m unittest discover -v -s tests` y comprobaciones en memoria sin llamadas a modelos. Pasaron las **20 pruebas** en Python 3.14.11 con PyYAML 6.0.3. Se cargaron **15 entradas de 7 proveedores**. Esto no certifica las cuotas remotas ni las integraciones.

| Prioridad | Evidencia y ubicación en la revisión base | Consecuencia |
|---|---|---|
| P0 | En `ratelimiter/limiter.py`, `try_consume` y `commit` toman el bloqueo por separado. Al sincronizar dos hilos entre esas operaciones, ambos obtuvieron permiso con RPM = 1. | Se pueden enviar dos solicitudes con un solo cupo. |
| P0 | En `_Bucket.refund`, reservar 10 y 40 tokens y devolver la primera reserva dejó 10 en uso. Debían quedar 40. | Una solicitud puede devolver el consumo de otra. |
| P0 | En `ratelimiter/wrappers.py`, un 429 con espera de 120 s y cero reintentos permitió otra adquisición inmediata en la misma instancia. | La pausa afecta únicamente al flujo que reintenta. |
| P0 | Un 429 de urllib sin cabecera devolvió 60 s. Con reloj Unix 1700000000, el valor de reinicio 1700000030 se leyó como 1700000030 s de espera. | La espera fija desplaza al retroceso exponencial y el analizador no distingue unidades. El envoltorio tampoco aplica el análisis completo de cabeceras. |
| P1 | Con `rpm=10, burst=1` se concedieron tres permisos al mismo instante. `_evict` usa 60 y 86400 s. | El campo de ráfaga no se aplica. Otras ventanas y reinicios de calendario requieren reglas explícitas. |
| P1 | `_buckets` pertenece a cada instancia y usa proveedor y modelo. `acquire_async` existe, pero el envoltorio de reintentos es síncrono. | Compartir un YAML entre procesos no coordina los consumos. `opencode-go` en el YAML identifica un proveedor, sin demostrar integración con el agente. |

### Cinco casos críticos que deben quedar cubiertos

1. Dos clientes compiten por el último permiso y solo uno lo obtiene.
2. Una petición falla después de otra y la devolución conserva el consumo ajeno.
3. Un 429 sin instrucciones o con fecha ambigua no causa esperas infinitas ni reintentos inmediatos en bucle.
4. El plazo del agente vence durante una pausa y la cola descarta la solicitud sin enviarla después.
5. Una transmisión se corta tras un evento de herramienta y el servicio no la reproduce.

## Etapa 1 · Auditoría y diagnóstico reproducible

### 1.1 Inventariar el comportamiento actual · P0

**Archivos de entrada** — `ratelimiter/{__init__,plans,limiter,wrappers}.py`, `plans.yaml`, `tests/test_limiter.py`, `examples/`, `README.md`, `pyproject.toml` y `.github/workflows/ci.yml`. **Entregable** — `docs/auditoria.md`.

- [ ] Registrar revisión, entorno y resultados de la suite. Trazar configuración → selección del plan → reserva → HTTP → uso real → decisión de reintento → liberación. Identificar quién controla los reintentos en cada capa.
- [ ] Revisar la precedencia de comodines, actualizaciones de planes activos, proveedores desconocidos, límites no positivos, estimaciones mayores que la capacidad, fronteras temporales, cancelaciones y retención de memoria por modelo.
- [ ] Clasificar cada cuota de `plans.yaml` por fuente, fecha, plan comercial, dimensión, periodicidad, zona horaria y ámbito compartido. Marcar los datos sin respaldo como provisionales. Confirmar los contratos con documentación oficial y muestras anonimizadas antes de activar reglas específicas.
- [ ] Revisar rutas locales de credenciales en los ejemplos, enlaces ausentes en `references/` y pasos de CI que imprimen errores sin hacer fallar la ejecución. Abrir un registro por hallazgo con evidencia, impacto, severidad, prueba y solución propuesta.

### 1.2 Reproducir fallos y validar la vía de integración · P0

**Crear** `tests/support.py`, `tests/test_regressions.py` y `docs/compatibilidad-agentes.md`.

- [ ] Ampliar el reloj simulado con tiempo monotónico, hora UTC, esperas síncronas y asíncronas y fuente de aleatoriedad determinista. Reproducir las seis filas anteriores. En la base, usar una barrera entre comprobación y registro para forzar la carrera. Tras el cambio conservar una prueba pública de contención sin depender de métodos internos eliminados.
- [ ] Medir por agente y versión qué ruta solicita, qué formato de error entiende, cómo transmite eventos, qué plazo admite antes del primer byte y cuántos reintentos propios realiza. Usar perfiles temporales aislados y un proveedor simulado en localhost. Evitar modificar los perfiles cotidianos.
- [ ] Registrar para cada combinación agente/proveedor un resultado de **verificado**, **incompatible** o **pendiente**. Si el cliente ignora la URL personalizada, evaluar un adaptador oficial o una extensión antes de construir una integración específica. Evitar interceptar TLS.
- [ ] Ejecutar `python3 -B -m unittest discover -v -s tests -p 'test_regressions.py'` y conservar la evidencia inicial. Separar defectos actuales de funcionalidades nuevas.

**Salida exigida.** Diagnóstico con reproducciones, matriz de compatibilidad y protocolo prioritario elegido por cobertura observada. Corregir el núcleo antes de implementar el servicio.

## Etapa 2 · Correcciones del núcleo y recuperación ante 429

### 2.1 Hacer atómicas las reservas y las devoluciones · P0

**Modificar** `ratelimiter/limiter.py`, `ratelimiter/wrappers.py` y `tests/test_limiter.py`. **Crear** `tests/test_reservations.py`.

- [x] Escribir `test_last_slot` con 50 competidores, un cupo y `timeout=0`. Exigir un solo éxito. Añadir hilos y tareas async sobre la misma instancia y la devolución fuera de orden de 10 y 40 tokens.
- [x] Introducir una operación interna `try_reserve(scope, estimated_tokens, now) -> Decision` que devuelva un identificador de reserva o una espera con motivo. Expirar, validar todas las restricciones y registrar en una sola sección crítica. Dormir fuera del bloqueo. Compartir la operación entre `acquire` y `acquire_async`.
- [x] Usar `refund(reservation_id)` idempotente en los envoltorios y `settle(reservation_id, actual_tokens)` para conciliar uso confirmado. Distinguir cancelación previa al envío de fallo remoto que puede consumir cuota. Mantener la API antigua de `release` para uso secuencial, documentar su ambigüedad y ofrecer devolución explícita por ID para concurrencia.
- [x] Verificar que una devolución doble no altera el saldo, que la cancelación no deja permisos pendientes y que una estimación imposible falla inmediatamente. Repetir la contención 100 veces. Ejecutar la suite completa.

**Resultado local.** La interfaz usa un objeto `Reservation` como identificador. Las pruebas de `tests/test_reservations.py` cubren concurrencia, devoluciones, conciliación y pausas compartidas. La coordinación se limita a cada instancia y par proveedor/modelo. Véase la [guía de migración](../../../references/api.md).

### 2.2 Normalizar las señales del proveedor · P0

**Modificar** `ratelimiter/wrappers.py`. **Crear** `ratelimiter/feedback.py` y `tests/test_feedback.py`.

- [ ] Cubrir errores lanzados y respuestas HTTP devueltas, cabeceras sin distinción de mayúsculas, segundos, fechas HTTP, valores faltantes, negativos, infinitos y formatos inválidos. Probar que un reinicio Unix a 30 s se convierte en 30 s si el perfil usa esa unidad.
- [ ] Implementar `parse_feedback(response_or_error, profile, now_utc) -> Feedback`. Separar límites, saldos y reinicios de solicitudes y tokens. Interpretar segundos relativos, milisegundos, fechas y marcas Unix según el contrato del perfil. Conservar las funciones públicas anteriores como adaptadores.
- [ ] Distinguir saturación temporal, agotamiento hasta una fecha conocida, saldo o facturación agotados y errores no reintentables. Ante información ambigua, evitar inferir una fecha precisa. Pasar la ausencia de señal como `None` al motor de reintentos.
- [ ] Verificar que los códigos de autenticación y los errores permanentes no entren en el ciclo de 429. Confirmar que un 200 con saldo cero y reinicio conocido previene el siguiente envío en el ámbito afectado.

### 2.3 Compartir la pausa y limitar los reintentos · P0

**Modificar** `ratelimiter/{limiter,wrappers,__init__}.py`. **Crear** `tests/test_recovery.py`.

- [ ] Simular un 429 de 120 s, un segundo cliente a los 5 s, otro ámbito independiente y un segundo 429 que extiende el reinicio. Verificar que incluso el último intento fallido deja registrada la pausa.
- [ ] Implementar `observe(scope, feedback, now)`. Registrar el fin de la pausa en tiempo monotónico. Para restricciones simultáneas usar el máximo entre la disponibilidad local y las instrucciones válidas del proveedor. Una respuesta tardía nunca acorta una pausa vigente.
- [ ] Sin instrucciones utilizables, aplicar retroceso exponencial con dispersión aleatoria acotada. Limitar únicamente el retraso calculado localmente con `max_backoff`. Una indicación remota de 120 s prevalece sobre un máximo local de 60 s.
- [ ] Incorporar `call_with_retry_async` con la misma política que `call_with_retry`. Compartir un plazo total entre cola y reintentos, pasar el tiempo restante al transporte cuando lo admita y distinguir el tiempo de una llamada síncrona ya iniciada. Si la espera no cabe, devolver `RateLimitedHTTPError` con tiempo restante y motivo. Nunca acortar el bloqueo para cumplir el plazo.
- [ ] Verificar como máximo `1 + max_retries` envíos, cancelación sin reenvío, espera sin bloquear el bucle de eventos y una sola solicitud de prueba al vencer la pausa. Ninguna solicitud nueva del grupo debe salir antes de tiempo.

**Salida exigida.** Regresiones P0 resueltas en biblioteca, suite original en verde y diferencias de comportamiento documentadas. La coordinación todavía se limita a una instancia.

## Etapa 3 · Ventanas configurables y adaptación al proveedor

### 3.1 Representar cuotas simultáneas · P1

**Modificar** `ratelimiter/{plans,limiter}.py`. **Crear** `ratelimiter/windows.py`, `examples/plans.windows.yaml` y `tests/test_windows.py`.

- [ ] Añadir un esquema opcional de reglas. Traducir `rpm`, `tpm` y `rpd` a ventanas móviles de 60, 60 y 86400 s. Una regla fija debe declarar su origen temporal o el calendario de reinicio. Distinguir un día móvil de un reinicio diario a medianoche.
- [ ] Definir `burst` explícito como máximo permitido en un intervalo corto documentado, con duración configurable. Para planes antiguos sin ese campo, evitar introducir restricciones nuevas. Validar enteros positivos, unidades, conflictos y prioridad de coincidencias exactas.
- [ ] Permitir grupos de cuota compartida por cuenta, proyecto o alias de credencial, además de restricciones por modelo. Aplicar las reglas del grupo y del modelo de forma atómica con orden estable de bloqueos. No usar la clave real como identificador.
- [ ] Probar las fronteras en `W − 1 ms`, `W` y `W + 1 ms`. Con 2 permisos cada 10 s y 3 cada minuto, conceder dos en t=0 y uno en t=10. El cuarto solo se admite en t=60. Si una regla falla, ninguna otra debe consumir cupo.
- [ ] Cargar, exportar y volver a cargar las 15 entradas actuales. Verificar que un modelo desconocido conserve el aviso original en la biblioteca. En el servicio rechazar rutas sin configurar y ofrecer un plan predeterminado explícito si se desea.

Ejemplo propuesto para pruebas locales. Los valores son ficticios y el esquema todavía no está implementado.

```yaml
simulado:
  "modelo-*":
    rpm: 3
    tpm: 1000
    quota_group: proyecto-a
    windows:
      - {metric: requests, limit: 2, seconds: 10, mode: sliding, scope: model}
      - {metric: requests, limit: 50, seconds: 18000, mode: sliding, scope: group}
      - {metric: requests, limit: 100, mode: calendar, reset: "00:00", timezone: UTC, scope: group}
```

### 3.2 Adaptar el ritmo sin cambiar el plan contratado · P1

**Crear** `ratelimiter/pacing.py` y `tests/test_pacing.py`. **Modificar** `ratelimiter/limiter.py`.

- [ ] Comparar límites estáticos y control adaptativo con una misma traza simulada que reduce la capacidad a mitad de la ejecución, omite cabeceras y luego se recupera.
- [ ] Tras un 429 temporal sin datos de cuota, ensayar una reducción del 50 % en el ritmo efectivo. Tras una ventana estable sin rechazos, recuperar un 10 % del ritmo configurado por ventana hasta el máximo autorizado. Tratar estos porcentajes como parámetros experimentales. Mantener independiente la pausa obligatoria.
- [ ] Evitar que una mala estimación de tokens o un 429 aislado cambien permanentemente `plans.yaml`. Conciliar el consumo real cuando exista y mantener una estimación conservadora si falta. No confundir tokens por minuto con solicitudes por minuto.
- [ ] Medir solicitudes útiles por minuto, 429 por cada mil envíos, reintentos por operación, latencia p50/p95 de cola y cancelaciones. Activar el ajuste por defecto solo si reduce rechazos sin reducir operaciones completadas dentro de plazo frente al control en las trazas acordadas.

## Etapa 4 · Coordinación entre agentes

### 4.1 Prototipo de servicio local · P1

**Crear** `ratelimiter/gateway/{__init__,app,queue,transport}.py`, `tests/test_gateway.py` y `tests/fake_provider.py`. **Modificar** `pyproject.toml` para una dependencia HTTP opcional seleccionada tras la prueba de protocolos.

- [ ] Montar un proveedor local programable con respuestas 200, 429, errores permanentes y flujos SSE. Registrar las horas de llegada al proveedor simulado como fuente de verdad.
- [ ] Ejecutar un único proceso con un único motor de cuota en memoria. Escuchar en loopback, autenticar clientes locales y permitir únicamente destinos configurados. Mantener la ruta y la semántica del protocolo nativo, incluidas las herramientas. Evitar conversión de protocolos en la primera versión.
- [ ] Aplicar cola acotada, orden justo por agente dentro del grupo y cancelación por desconexión. Si el plazo no admite la espera, responder con 429, `Retry-After` redondeado hacia arriba y cuerpo compatible con el cliente. Evitar enviar una petición cancelada después de liberar la cuota.
- [ ] Asignar a una sola capa la decisión de reintentar. Si el cliente no permite desactivar reintentos, el servicio aplica admisión y pausa compartida sin repetir automáticamente esa operación. Reintentar únicamente rechazos seguros antes de iniciar la transmisión. Nunca repetir una respuesta parcialmente emitida, una herramienta o un envío de resultado incierto.
- [ ] Probar cuatro procesos externos simultáneos, un grupo con cuota común y otro independiente. Medir la espera de cada cliente y verificar que el total respete todas las ventanas. Documentar que reiniciar el proceso borra su estado. Antes de usar ventanas largas en producción, probar persistencia local de cuotas y pausas o una política conservadora de arranque.

### 4.2 Certificación por cliente · P1

**Crear** `examples/agents/{hermes,pi,claude-code,opencode}.md` y `tests/test_agent_contracts.py`. **Actualizar** `docs/compatibilidad-agentes.md`.

| Cliente | Evidencia local inicial | Hipótesis que se debe comprobar con proveedor simulado |
|---|---|---|
| Hermes | Código local en revisión `76445649619`. El lanzador requiere escribir un bloqueo de instalación y no se pudo leer su versión. | Proveedor personalizado, URL base y modo de API. Examinar la interacción con la lógica de 429 de `agent/retry_utils.py`. |
| Pi | CLI 1.12.0 | Registrar proveedor de prueba y detectar el protocolo seleccionado. Verificar transmisión, cancelación y herramientas. |
| Claude Code | CLI 2.1.358 | Probar una ruta compatible con Messages, autenticación admitida, eventos de herramientas y límites de espera antes del primer evento. |
| OpenCode | CLI 2.2.6 | Probar proveedor configurable, ruta del modelo, tiempos de espera y reintentos del adaptador elegido. |

- [ ] Confirmar con la versión instalada qué opciones existen y preparar por cliente una configuración mínima reversible, sin credenciales de producción. Registrar ruta, formato de error, versión, plazo, reintentos y resultado observado.
- [ ] Ejecutar por cliente un turno normal, un 429 breve seguido de éxito, un bloqueo mayor que su plazo, una cancelación en cola y un corte de transmisión tras una herramienta ficticia. Contar envíos reales y efectos de la herramienta.
- [ ] Ejecutar el caso de las 10:00 del inicio con los cuatro clientes, primero con procesos de prueba y después con los ejecutables reales. Exigir continuidad del turno cuando quepa en el plazo y error recuperable cuando no quepa. Conservar evidencia anonimizada de cada combinación.
- [ ] Seleccionar como primer piloto el cliente con ruta configurable y pruebas completas. Dar preferencia a Hermes con TokenRouter/MiniMax por el ejemplo existente si la prueba de integración resulta viable. Extender después a los otros tres. No declarar compatible un cliente probado únicamente mediante simulación de su protocolo.

## Etapa 5 · Verificación, despliegue gradual y reversión

**Modificar** `.github/workflows/ci.yml`, `README.md`, `CHANGELOG.md`, `examples/{basic_usage,integration_test}.py`. **Crear** `references/api.md` y `docs/operacion.md`. Corregir el enlace a `references/tokenrouter.md` o añadir la metodología con evidencia verificable.

- [ ] Hacer que CI falle ante errores de compilación y configuración. Eliminar rutas personales de los ejemplos y cargar credenciales solo cuando se ejecute expresamente el ejemplo externo. Ejecutar pruebas offline en la matriz declarada de Python 3.9–3.13 y comprobar 3.14 por separado.
- [ ] Comparar la revisión inicial y la candidata bajo las mismas trazas, semilla y plazo. Simular 10 s, 60 s, 15 min, 5 h, 24 h y reinicio diario. Incluir errores intermitentes, saturación sostenida, reinicio del servicio y cancelaciones masivas.
- [ ] Exponer diagnóstico por alias de cuota con motivo, tiempo de reapertura, profundidad de cola, solicitudes en curso, consumo estimado y real, 429 y reintentos. Medir memoria y coste de sumar tokens antes de introducir optimizaciones P2. Considerar coordinación distribuida solo si se necesitan varias máquinas o procesos de servicio.
- [ ] Habilitar primero el servicio con perfiles de prueba, luego un agente y finalmente el grupo. Comparar los indicadores con la línea base en cada paso. Para revertir, pausar admisiones, drenar o cancelar la cola, conservar las pausas pendientes, restaurar la configuración anterior y comprobar que exista una sola ruta de envío.
- [ ] Conservar una tabla antes/después y la guía de instalación y reversión por cliente. Separar los resultados del simulador de cualquier prueba remota posterior con presupuesto autorizado.

### Criterios de cierre

| Prueba | Resultado exigido |
|---|---|
| 50 competidores y un cupo | Exactamente un permiso en cada una de 100 repeticiones. |
| Dos reservas y devolución fuera de orden | 40 tokens pendientes tras devolver 10 de 50. Una segunda devolución del mismo ID no cambia el saldo. |
| Bloqueo de 120 s con presupuesto de 20 s a los 5 s | Cero envíos prematuros y espera restante de 115 s con reloj simulado. El grupo independiente sigue operativo. |
| Cuotas combinadas | Ningún exceso en ventanas conocidas, incluido el instante exacto del reinicio. |
| Fallo permanente, cancelación o transmisión parcial | Cero reenvíos automáticos de la operación afectada y cero herramientas duplicadas. |
| Integración | Cuatro fichas de compatibilidad con pruebas reales de cliente contra el simulador. Cualquier resultado pendiente impide declarar soporte completo. |
| Eficacia | Comparación de 429, trabajo completado a tiempo y espera p95 por escenario. Mantener el ajuste adaptativo desactivado si no mejora el resultado. |

**Orden de entrega recomendado.** Primero, diagnóstico y correcciones P0 en la biblioteca. Después, ventanas y control de ritmo. Finalmente, servicio local y certificación por agente. El éxito se mide por el trabajo que los agentes terminan dentro del plazo y por cómo se recuperan cuando el proveedor cambia sus límites.
