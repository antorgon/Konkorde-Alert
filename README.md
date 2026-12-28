# Bot de alertas BTCUSDT — BitMan, Koncorde y ML RSI

**Documento de operación y referencia del bot BTCUSDT. Esta edición se actualiza para acompañar la versión corregida `koncorde_alert.py`, manteniendo la estructura completa del README de referencia.** Cuando una especificación histórica contradice el código actual, prevalece el comportamiento implementado en el script vigente y la contradicción queda señalada en este documento.

> Este bot genera avisos informativos. No ejecuta órdenes de compra ni de venta.

## 1. Descripción general

El bot consulta datos públicos de mercado de Binance para `BTCUSDT`, calcula indicadores y envía notificaciones a Telegram. Los tres sistemas son independientes:

| Sistema | Temporalidades | Función |
|---|---|---|
| BitMan | H1, H4, D1, 1W | Veredicto `COMPRAR`, `VENDER` o `ESPERAR`. |
| Koncorde | H1, H4, D1, 1W | Avisa cuando la curva que el HTML dibuja en verde entra o sale del relleno amarillo. |
| ML RSI | 15m y 1h | Clasifica el RSI suavizado en verde, rojo o gris mediante K-means 1D. |

El script separa las velas cerradas de la vela en curso usando los tiempos de Binance. Las transiciones detectadas en la vela viva pueden notificarse como provisionales y se resuelven cuando se dispone del cierre de esa vela.

## 2. Archivos del repositorio

Estructura actual verificada en `main`:

```text
.
├── koncorde_alert.py              # bot de alertas
├── .github/workflows/koncorde.yml # ejecución y relanzamiento
├── requirements.txt               # dependencias Python
├── README.md                      # este documento
├── state.json                     # estado persistente
└── signals_history.jsonl          # historial con retención diaria de 30 días
```

- **Script Python:** descarga velas, calcula indicadores, procesa BitMan/Koncorde/ML RSI y envía mensajes.
- **Workflow:** ejecuta `koncorde_alert.py`, sincroniza el repositorio y guarda los ficheros persistentes.
- **`requirements.txt`:** fija las versiones directas y transitivas del entorno Python 3.11 que completó correctamente la ejecución #756; incluye `numpy`, que usa el script.
- **`state.json`:** conserva candidaturas, marcas de deduplicación, alertas pendientes, errores de datos y estado del resumen diario.
- **`signals_history.jsonl`:** registra ciclos, señales, errores, entregas y resultados. Se añaden eventos durante la operación y una tarea diaria elimina registros fuera de la retención acordada.

Conserva `state.json` al actualizar el script; reiniciarlo puede perder candidaturas, deduplicación y entregas pendientes. La retención automática modifica únicamente `signals_history.jsonl`.

## 3. Configuración y credenciales

El script lee estas variables de entorno:

- `TELEGRAM_TOKEN`: token del bot de Telegram.
- `TELEGRAM_CHAT_ID`: chat o grupo destinatario.

Guárdalas como GitHub Actions Secrets; no las escribas en el código ni en el README. El script usa los endpoints públicos de klines (`/api/v3/klines`) y operaciones agregadas (`/api/v3/aggTrades`) de Binance, en `data-api.binance.vision`; no necesita claves privadas de Binance.

`send_telegram()` marca un envío como correcto únicamente si la respuesta de Telegram contiene `ok: true`. Si faltan credenciales o Telegram rechaza el mensaje, el error queda registrado sin guardar la URL que contiene el token.

El workflow usa Python 3.11 e instala el conjunto fijado en `requirements.txt`. Las versiones reflejan el entorno instalado en la ejecución correcta #756; cualquier actualización debe revisarse y confirmarse con una ejecución posterior.

## 4. Obtención de datos y temporalidades

- Símbolo: `BTCUSDT`.
- Endpoints: Binance public market data, klines (`/api/v3/klines`) para los indicadores y operaciones agregadas (`/api/v3/aggTrades`) para medir resultados.
- El ciclo usa `MARKET_LOOKBACK = 1000` para intervalos normales y solicita 3031 velas para M15/H1. `get_klines()` divide las solicitudes en lotes de hasta 1000 velas.
- Para obtener el histórico adicional, `get_klines()` encadena lotes hacia atrás mediante `endTime`.
- BitMan y Koncorde procesan H1, H4, D1 y 1W.
- ML RSI procesa 15m y 1h. Solicita 3031 velas: hasta 3001 valores RSI para clustering y 30 velas anteriores para iniciar RSI(27) y SMA(4).
- Se exige un mínimo de 100 velas cerradas válidas para procesar una temporalidad.
- Cuando vence un horizonte de resultado, se hace una consulta a `aggTrades` con `endTime` igual al objetivo y `limit=1`; esto no cambia la frecuencia de los ciclos del workflow.

Las velas cerradas y la vela viva se separan por `close_time`. Los indicadores se calculan sobre la serie que incluye la vela viva cuando está disponible.

## 5. Koncorde: cálculo y disparador

### 5.1 Series que aparecen en la captura

En el HTML, la curva que se ve verde es `media`, la EMA(15) de `marron`. Las series `verde`, `marron` y `azul` se rellenan en amarillo hasta la línea base cero (el HTML suma 100 solo para dibujarlas).

El área amarilla visible es la unión de esos tres rellenos. Para cada vela, el bot obtiene sus límites a partir de las series HTML:

```python
limite_inferior = min(0, html_verde, html_marron, html_azul)
limite_superior = max(0, html_verde, html_marron, html_azul)
dentro = limite_inferior <= html_media <= limite_superior
```

Así, el aviso sigue la curva verde dibujada en el HTML y comprueba si esa curva queda dentro o fuera del relleno amarillo. Las series calculadas para estas alertas se guardan por separado; no reemplazan las series de Konkorde que usa BITMAN.
  
### 5.2 Avisos de entrada y salida

| Cambio observado | Aviso |
|---|---|
| Fuera por arriba → dentro | Línea verde entra en el área amarilla desde arriba |
| Fuera por abajo → dentro | Línea verde entra en el área amarilla desde abajo |
| Dentro → fuera por arriba | Línea verde sale del área amarilla por arriba |
| Dentro → fuera por abajo | Línea verde sale del área amarilla por abajo |

El bot evalúa la vela en curso y envía el cambio como provisional. Permanecer dentro o fuera no genera avisos repetidos. Al iniciar o migrar la fórmula, guarda una línea base sin notificar el estado que ya estaba activo.

### 5.3 Oscilaciones intravela

Cada vela puede crear como máximo una candidatura Koncorde. Si la curva visual vuelve a la posición anterior antes del cierre, la candidatura se marca como invalidada y no se envía otra candidatura en esa misma vela aunque vuelva a cruzar el borde.

Al cerrar la vela, el bot compara el estado final con la candidatura:

- **CONFIRMADA:** la línea verde mantiene al cierre la posición objetivo respecto al área amarilla.
- **INVALIDADA:** la línea verde revierte la transición antes del cierre o termina en otra posición.
- **NO VERIFICABLE:** no está disponible la vela exacta que originó el aviso.

### 5.4 Filtros e información adicional

La entrada o salida geométrica es el disparador. TSA, ADX/DI y BBWP se calculan y aparecen como contexto; no bloquean la alerta ni exigen una puntuación mínima.

### 5.5 Mensajes y precios

Los mensajes indican la temporalidad, si la línea verde entra o sale y por qué lado, además de volatilidad BBWP, TS e interpretación ADX/DI.

- **Provisional:** el precio es el `close` disponible en el ciclo que detecta el cambio; puede variar antes del cierre definitivo.
- **Resolución:** el precio es el `close` de la vela cerrada que resuelve la candidatura.

## 6. Fórmulas e indicadores

Los parámetros siguientes se leen del script vigente. Las referencias al Pine original proceden de la documentación técnica anterior del proyecto.

### 6.1 Koncorde

Las alertas usan las series del panel Koncorde de `index.html`, calculadas sobre las velas Spot de Binance. Se mantienen aparte de las series `compute_koncorde()` que BITMAN utiliza.

- OHLC4 para RSI, Bollinger y estocástico. PVI/NVI parten de 1000 en el HTML; el bot parte de 100 y escala por 10, lo que conserva los osciladores normalizados.
- EMA(15) de PVI/NVI; sus osciladores usan rangos móviles de 90 muestras.
- `xmf`: razón sin escalar entre los flujos positivos y negativos de HLC3 en 14 barras. Si el flujo negativo es cero, el HTML deja `xmf` sin dato; no lo convierte a MFI 0–100 ni a 50.
- RSI Wilder(14), Bollinger de 25 barras con desviación poblacional y estocástico OHLC4(21, 3), con las mismas reglas de valores ausentes que el HTML.
- `marron = (xrsi + xmf + boll + stoc/3) / 2`; `verde = marron + oscp`; `azul` usa el oscilador NVI; `media` es EMA(15) de `marron`.

La alerta compara `media`, que es la curva verde visible, con la envolvente amarilla formada por los rellenos desde cero de `verde`, `marron` y `azul`. Los valores de la curva y los límites del área se registran en el historial para auditar cada transición.

### 6.2 Trend Speed Analyzer (TS/TSA)

El script mantiene el Trend Speed Analyzer documentado como adaptación del indicador de Zeiierman. Parámetros configurados:

- `TSA_MAX_LENGTH = 118`.
- `TSA_ACCEL_MULT = 2.8`.
- La clasificación es alcista cuando `WMA(close, 2) > dyn_ema`; en caso contrario es bajista.

TS se presenta como información separada y no interviene en la confirmación de eventos Koncorde.

### 6.3 ADX/DMI

- DI Length: 14.
- ADX Smoothing: 14.
- Suavizado Wilder/RMA.
- Sin EMA(3) adicional.
- `_adx_interpretacion()` usa los umbrales 20 y 25; el script actual no define una constante `ADX_MEDIO`.

ADX expresa fuerza de tendencia; DI+ frente a DI− determina la dirección interpretada en el texto de las alertas. La implementación de BitMan usa además si ADX está subiendo, que es una condición distinta.

### 6.4 AO y BitMan

AO se calcula como `SMA(HL2, 5) - SMA(HL2, 34)`. `ao_estado` usa el signo del AO **sin escalar** y el signo de su cambio: `ao >= 0` y subiendo = `alcista`; `ao >= 0` y bajando = `retroceso_alcista`; `ao < 0` y bajando = `bajista`; `ao < 0` y subiendo = `retroceso_bajista`. Si el cambio es cero o falta el dato, no asigna estado. `ao_scaled` se conserva como dato auxiliar, pero no interviene en los estados ni en el veredicto.

El valor Koncorde usado por BitMan se obtiene del mayor valor entre verde y marrón; si ambos son negativos, toma el más negativo.

Veredicto:

- **COMPRAR:** AO alcista, ADX subiendo y valor Koncorde positivo.
- **VENDER:** AO bajista, ADX subiendo y valor Koncorde negativo.
- **ESPERAR:** cualquier otra combinación. El resumen presenta el motivo y cada componente una sola vez; AO, ADX y Koncorde describen qué criterio falta.

BitMan es un sistema independiente de las alertas de transición de Koncorde.

### 6.5 BBWP / volatilidad

BBWP se calcula sobre `close`, con SMA(13), desviación poblacional y comparación percentil con las 252 barras anteriores; la barra actual no se incluye en la muestra de comparación.

Categorías mostradas en los resúmenes:

| BBWP | Clasificación |
|---|---|
| ≤ 2 | Compresión extrema |
| > 2 y < 25 | Volatilidad baja |
| ≥ 25 y < 75 | Volatilidad normal |
| ≥ 75 y < 98 | Volatilidad alta |
| ≥ 98 | Volatilidad extrema |

BBWP es informativo; no determina dirección ni bloquea las señales.

### 6.6 ML RSI

ML RSI se ejecuta en 15m y 1h con los parámetros que has indicado:

- Fuente `low`, RSI Wilder(27), suavizado SMA(4). El Pine adjunto trae otros valores por defecto, pero el bot usa estos parámetros.
- K-means unidimensional de tres grupos, con semillas en los percentiles 25, 50 y 75.
- `maxData=3000`: hasta 3001 valores RSI, incluyendo la barra clasificada; `maxIter=1000`, con el límite inclusivo del bucle Pine.
- RSI por encima del centroide superior: `verde`; por debajo del inferior: `rojo`; entre ambos: `gris`.

La función clasifica las tres últimas filas por separado: cierres recientes y vela viva, usando solo la información disponible hasta cada fila. Si una candidatura pendiente sigue dentro del histórico, se calcula su clasificación exacta aunque ya no esté entre las tres últimas filas. Si no se recupera su vela, queda como NO VERIFICABLE.

El Pine declara `minThresh`, `maxThresh`, `step` y `perfAlpha`, pero no los utiliza para formar los centroides ni decidir el color. El código corrige la inicialización de arrays defectuosa del Pine y conserva el centroide anterior cuando un grupo queda vacío.

Se solicitan 3031 velas para mantener hasta 3001 valores RSI completos y las 30 velas anteriores necesarias para inicializar RSI(27) y el suavizado SMA(4). Como Binance limita cada petición a 1000 velas, son cuatro peticiones de klines por cada intervalo ML: dos más por ciclo que con el límite anterior de 2031 velas. La cadencia del workflow sigue igual.

Telegram avisa cada cambio observado de estado rojo, verde o gris en la vela viva. La primera lectura tras cambiar la fórmula solo fija la nueva línea base, para que el reajuste no parezca una transición real.

## 7. Resumen diario Telegram

El script envía una fotografía del estado actual una vez al día, en la primera ejecución que alcanza o supera las 08:00 en la zona `Europe/Madrid`. No es un informe de rendimiento del día anterior.

Contenido implementado:

- Precio actual BTCUSDT.
- BitMan H1/H4/D1/1W: veredicto, motivo, AO, ADX subiendo/sin subir, estado positivo/negativo/neutro o cruce de Koncorde y BBWP.
- Koncorde H1/H4/D1/1W: posición de la serie `verde` respecto al área amarilla y TS.
- ML RSI 15m y 1h: color, RSI y posible candidatura provisional pendiente.
- Si faltan datos de una temporalidad, se informa en esa línea.

El resumen Koncorde actual **no** presenta puntuación de filtros ni desglose de tres filtros; esa descripción pertenece a una versión anterior y está superada por el código vigente.

El workflow actual se programa cada hora (minuto 13) como vigilante y ejecuta el bucle durante 20 400 segundos. El resumen diario se envía en la primera vuelta que alcanza las 08:00 en `Europe/Madrid`.

## 8. Estado, histórico, deduplicación y resultados

### `state.json`

Guarda el estado que debe sobrevivir entre ciclos:

- Posiciones vivas de Koncorde y candidaturas pendientes por sistema/temporalidad.
- Hasta 5000 identificadores recientes para deduplicar tras reinicios.
- Alertas de datos pendientes de entrega en `pending_telegram_alerts`.
- Errores y recuperaciones de datos, seguimiento de resultados y `daily_summary_sent`.
- `history_retention_day`, que evita ejecutar la limpieza más de una vez por día UTC.
- `indicator_revision`, que registra qué fórmulas están activas y evita avisos falsos al migrar las líneas base.

El archivo se guarda de forma atómica. La limpieza del historial no borra ni reinicia este estado.

### `signals_history.jsonl`

Cada línea es un objeto JSON independiente. El historial incluye ciclos, señales, resultados, errores, recuperaciones, avisos Telegram y registros de retención. Durante el ciclo normal se añaden registros; una vez por día UTC se reescribe de forma atómica para conservar 30 días.

La retención conserva los registros con una fecha interpretable dentro de los últimos 30 días. Elimina registros anteriores al corte, líneas sin fecha interpretable, líneas vacías y JSON inválido. El evento `history_retention` deja constancia de la fecha y de cuántos registros se conservaron o eliminaron.

El código registra como envíos confirmados solo las respuestas Telegram con `ok: true`. Para revisar fallos, busca `processing_error`, `telegram_alert_queued` y `telegram_delivery_error`; para una limpieza, busca `history_retention`.

El seguimiento de resultados mide a 1, 3, 6, 12 y 24 horas las señales direccionales emitidas por BitMan, ML RSI y eventos Koncorde cuando corresponde. Para cada horizonte usa el precio de la última operación agregada de Binance con hora igual o anterior al objetivo (`endTime=target_time_ms`, `limit=1`); no usa el precio del primer ciclo posterior. `observed_time_ms` guarda la hora de esa operación y `observation_delay_ms` indica cuánto precede al objetivo. Como no siempre hay una operación en el milisegundo exacto, ese desfase permite evaluar la precisión temporal de cada medición. Si falla la consulta, el resultado queda pendiente y se reintenta en el siguiente ciclo. Los registros anteriores a este cambio no tienen `observation_method` y conservan la medición del primer ciclo posterior; filtra por ese campo al comparar resultados de ambos métodos. Es un histórico, no una predicción. ML RSI también registra una clasificación por cada nueva vela M15/H1 cerrada que procesa.

No borres ni sustituyas manualmente los ficheros persistentes mientras el workflow está activo. Mantén `state.json` para conservar las líneas base, candidaturas y entregas pendientes.

## 9. Workflow y operación programada

El workflow activo es `.github/workflows/koncorde.yml`:

- `schedule`: `13 * * * *` (cada hora, minuto 13) y también permite `workflow_dispatch`.
- Grupo de concurrencia `koncorde-loop`, con `cancel-in-progress: false`.
- Ubuntu y Python 3.11; `timeout-minutes: 350`.
- El bucle dura hasta 20 400 segundos. Antes de cada ciclo hace `git pull --rebase`, ejecuta `python koncorde_alert.py`, guarda `state.json` y `signals_history.jsonl` en un commit si cambiaron, y espera 300 segundos.
- El intervalo entre ejecuciones del script es el tiempo de proceso más la pausa de 300 segundos.
- Los permisos `contents: write` y `actions: write` permiten persistir los ficheros y solicitar el siguiente workflow.

Al terminar correctamente, el paso final solicita otra ejecución con `retry_attempt` reiniciado a 0. Si falla el job, hace hasta tres reintentos automáticos con esperas de 5, 10 y 20 minutos. Tras agotarlos, la cadena se detiene hasta el cron horario o un lanzamiento manual.

Un fallo de una señal o de una entrega de Telegram se registra y se maneja dentro del ciclo. Un error fatal distinto puede cerrar el job y activar la política de reintentos del workflow.

## 10. Diagnóstico

Si no llega un mensaje o un ciclo termina con error:

1. Abre GitHub → Actions → la ejecución más reciente y revisa el resultado del job.
2. Comprueba los logs de instalación y que el workflow invoque `koncorde_alert.py`.
3. Verifica los nombres de los secretos `TELEGRAM_TOKEN` y `TELEGRAM_CHAT_ID` sin copiar sus valores a logs o comentarios.
4. Revisa `processing_error` para fallos de procesamiento; los errores de datos y sus recuperaciones quedan como `data_error` y `data_recovery`.
5. Para avisos de datos pendientes, comprueba `pending_telegram_alerts` en `state.json` y los registros `telegram_alert_queued`, `telegram_delivery` y `telegram_delivery_error`.
6. Para el resumen diario, `daily_summary_sent` solo se actualiza tras una confirmación; si falla, el siguiente ciclo vuelve a intentarlo.
7. Comprueba que el workflow guardó los cambios mediante `git push`.
8. Para la limpieza diaria, revisa `history_retention_day` en el estado y el evento `history_retention` en el JSONL.

Telegram confirma el envío solo cuando devuelve `ok: true`. El código reintenta errores transitorios hasta tres veces. Para HTTP 429 lee `retry_after`, pero limita la espera a 5 segundos; si Telegram solicita más, un reintento dentro del mismo ciclo puede ser prematuro.

Una alerta provisional puede invalidarse antes del cierre; no equivale a una confirmación.

## 11. Seguridad y límites

- Mantén `TELEGRAM_TOKEN` y `TELEGRAM_CHAT_ID` exclusivamente en GitHub Secrets.
- Los errores de requests no se registran con la URL del endpoint, que contiene el token; se conserva el tipo de error, el estado HTTP y, cuando existe, la descripción de Telegram.
- Si la llamada termina en timeout, puede quedar ambiguo si Telegram aceptó el mensaje antes de perderse la respuesta. El reintento prioriza no perder el aviso y puede producir un duplicado excepcional.
- El bot usa datos públicos de mercado de Binance y no ejecuta órdenes.
- Los indicadores son descriptivos y no garantizan resultados; BBWP no predice por sí solo la dirección del precio.
- El envío se confirma en el código con `ok: true`; no hay una prueba de integración que envíe mensajes automáticamente.

## 12. Historial de cambios funcionales documentados

Este apartado conserva la evolución funcional y aclara qué especificación prevalece:

1. **Sistemas y temporalidades:** BitMan H1/H4/D1/1W, Koncorde H1/H4/D1/1W y ML RSI M15/H1.
2. **Disparador Koncorde:** se sigue la serie `verde` frente al área entre cero y `marron`; se avisa al entrar o salir del área amarilla.
3. **Filtros Koncorde:** las versiones anteriores describieron filtros y puntuaciones que el script vigente no aplica como requisito de alerta. TS, ADX/DI y BBWP son informativos.
4. **Cambio de signo de marrón:** se mantiene la protección para evitar eventos artificiales al invertirse el lado de la montaña.
5. **Eventos intravela:** se conserva una sola candidatura por vela; si se revierte, se invalida y no se crea otra candidatura en esa misma vela.
6. **Mensajes y precio:** los mensajes se simplificaron; el precio provisional corresponde a la detección y el precio de resolución al cierre de la vela.
7. **ML RSI – clasificación y resolución:** RSI(27) sobre `low`, SMA(4) y K-means con `maxData=3000`; se avisa cada cambio observado a rojo, verde o gris y se clasifica bajo demanda una candidatura pendiente si su vela sigue disponible.
8. **Seguimiento de resultados:** las señales direccionales enviadas se incorporan a `tracked_events`; estados neutros no se consideran direccionales. Cada horizonte usa el último trade agregado hasta la hora objetivo y registra su desfase.
9. **Confirmación Telegram:** faltan secretos o una respuesta distinta de `ok: true` ya no se tratan como envío correcto.
10. **Protección del token:** los errores ya no guardan la URL completa del bot en los logs o en el JSONL.
11. **Continuidad de ciclo:** los errores al enviar el aviso de datos o el resumen diario no terminan el ciclo; los avisos de datos quedan pendientes y se reintentan.
12. **Retención:** `signals_history.jsonl` conserva 30 días y elimina líneas sin fecha interpretable; la limpieza se ejecuta una vez al día y mantiene `state.json`.
13. **Workflow vigente:** se verificaron el cron, el bucle, la sincronización Git y los reintentos en `.github/workflows/koncorde.yml`.

## 13. Lista de comprobación de actualización

Al actualizar el bot o su configuración:

- Conserva `state.json` y `signals_history.jsonl`; no reinicies el estado para desplegar una nueva versión.
- Mantén las credenciales como GitHub Secrets y nunca copies sus valores en logs.
- Conserva las versiones fijadas de `requirements.txt`; actualízalas de forma intencional y confirma la instalación en Actions.
- Comprueba que el workflow y el script sigan usando la ruta `koncorde_alert.py`.
- Después de un cambio, confirma en Actions el resultado del ciclo y el `git push` de los ficheros persistentes.
- Si esperas un aviso, busca la confirmación correspondiente en el historial; los errores quedan registrados para diagnóstico.
- Comprueba periódicamente `history_retention` y que no haya registros sin fecha o anteriores a 30 días.

## Nota de alcance de esta reconstrucción

Este README se comparó con `koncorde_alert.py`, `requirements.txt` y `.github/workflows/koncorde.yml` de la rama `main`. La configuración del workflow descrita aquí corresponde al YAML inspeccionado. El repositorio no incluye el Pine Script original; las fórmulas se describen según el código Python y la documentación técnica conservada.

## 14. Correcciones de auditoría incorporadas

La revisión del script incluye:

- **Candidaturas antiguas:** `_resolve_pending()` resuelve como NO VERIFICABLE una candidatura cuya vela exacta ya no está disponible y limpia la clave pendiente.
- **Cambio ML RSI a GRIS:** la marca de vela evita volver a enviar en el cierre una transición ya notificada durante la vela viva.
- **Reintento ML RSI:** el cursor de la última vela cerrada avanza después de procesar el evento; un fallo de envío no queda marcado como vela procesada.
- **Seguimiento de resultados:** `_send_transition()` registra señales direccionales enviadas; estados neutros no se consideran direccionales. El precio se consulta por hora objetivo en `aggTrades`; si falla, el horizonte permanece pendiente para reintento.
- **Telegram:** hasta tres intentos ante fallos transitorios; validación de `ok: true`; errores con detalles útiles y token/URL redactados.
- **Alertas pendientes:** los avisos de datos que fallan permanecen en `state.json` y se reintentan; si falla el resumen diario, no se marca como enviado.
- **Retención JSONL:** poda diaria, atómica, de registros anteriores a 30 días, sin fecha interpretable, vacíos o inválidos; mantiene intacto el estado operativo.
- **Migración de indicadores:** `indicator_revision` rebasa solo los sistemas cuyas fórmulas cambiaron. Si se ajusta únicamente ML RSI, conserva las líneas base y candidaturas de Koncorde/BitMan; el historial y `tracked_events` se mantienen.
- **Workflow:** la configuración y el mecanismo de reintentos se documentan a partir del YAML actual.
- **Dependencias:** `requirements.txt` fija las versiones directas y transitivas resueltas en una ejecución correcta con Python 3.11.

Revisión de indicadores de esta entrega: `xmf` ya sigue la fórmula del Pine Bitacor; Koncorde vigila la serie `verde` frente al área amarilla; ML RSI usa RSI(27) de `low`, SMA(4) y `maxData=3000`. Las candidaturas ML antiguas se clasifican si su vela continúa en el histórico. Una migración registra el cambio de fórmula, rebasa las líneas base y conserva el historial y los resultados previos.

Este repositorio no incluye una suite de pruebas automatizadas ni una prueba que envíe mensajes de Telegram por sí sola. La validación de la entrega se revisa en los resultados del workflow y en los registros de confirmación.


## Reintentos de avisos y frecuencia de guardado

- Si Telegram no confirma un aviso de señal, queda en cola y se reintenta en los ciclos siguientes, en orden y durante un máximo de 24 horas.
- El estado se sube al momento cuando hay algo relevante y, si no, una vez por hora y al terminar el bucle. Si la máquina se cae de golpe, puede perderse hasta una hora de registros rutinarios.
