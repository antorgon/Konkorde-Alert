# Bot de alertas BTCUSDT — BitMan, Koncorde y ML RSI

**Documento de operación y referencia del bot BTCUSDT. Esta edición se actualiza para acompañar la versión corregida `koncorde_alert.py`, manteniendo la estructura completa del README de referencia.** Cuando una especificación histórica contradice el código actual, prevalece el comportamiento implementado en el script vigente y la contradicción queda señalada en este documento.

> Este bot genera avisos informativos. No ejecuta órdenes de compra ni de venta.

## 1. Descripción general

El bot consulta datos públicos de mercado de Binance para `BTCUSDT`, calcula indicadores y envía notificaciones a Telegram. Los tres sistemas son independientes:

| Sistema | Temporalidades | Función |
|---|---|---|
| BitMan | H1, H4, D1, 1W | Veredicto `COMPRAR`, `VENDER` o `ESPERAR`. |
| Koncorde | H1, H4, D1, 1W | Detecta transiciones de la serie `media` respecto al área de volumen. |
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
- El ciclo usa `MARKET_LOOKBACK = 1000` para intervalos normales y solicita 2031 velas para M15/H1, que participan en ML RSI. Binance sirve como máximo 1000 velas por petición; `get_klines()` divide solicitudes mayores en lotes.
- Binance limita cada petición de klines a 1000 velas. Para solicitudes superiores, `get_klines()` encadena lotes hacia atrás mediante `endTime`.
- BitMan y Koncorde procesan H1, H4, D1 y 1W.
- ML RSI procesa 15m y 1h. Solicita 2031 velas: 2000 de ventana de clustering, más las velas necesarias para inicializar RSI(27) y SMA(4).
- Se exige un mínimo de 100 velas cerradas válidas para procesar una temporalidad.
- Cuando vence un horizonte de resultado, se hace una consulta a `aggTrades` con `endTime` igual al objetivo y `limit=1`; esto no cambia la frecuencia de los ciclos del workflow.

Las velas cerradas y la vela viva se separan por `close_time`. Los indicadores se calculan sobre la serie que incluye la vela viva cuando está disponible.

## 5. Koncorde: cálculo y disparador vigente

### 5.1 Qué línea genera el evento

El único disparador de las alertas Koncorde es la serie `media` (EMA de `marron`) cuando cambia de posición respecto al área delimitada por cero y `marron`. La serie `verde` no dispara eventos; tampoco lo hace el cruce entre `verde` y `media`.

El área se calcula geométricamente como:

```python
limite_inferior = min(0, marron)
limite_superior = max(0, marron)
```

La posición de la serie `media` se clasifica en:

- `dentro`: está entre ambos límites, incluidos.
- `fuera_arriba`: está por encima del límite superior.
- `fuera_abajo`: está por debajo del límite inferior.

### 5.2 Eventos

| Transición | Texto de alerta |
|---|---|
| Fuera por arriba → dentro | **Entrada en el área de volumen desde arriba** |
| Fuera por abajo → dentro | **Entrada en el área de volumen desde abajo** |
| Dentro → fuera por arriba | **Salida del área de volumen por arriba** |
| Dentro → fuera por abajo | **Salida del área de volumen por abajo** |

Permanecer dentro o fuera no genera eventos nuevos. Un cambio directo de `fuera_arriba` a `fuera_abajo` (o viceversa) sin transición observada por el interior no genera una entrada/salida.

Al iniciar el seguimiento, si no existe posición anterior guardada, el bot establece una línea base y no emite una alerta inicial. Si la línea marrón cambia de signo, se actualiza la referencia sin generar un evento artificial por inversión de la montaña.

### 5.3 Candidatura por vela y prevención de duplicados

Una misma vela puede generar como máximo una candidatura de evento Koncorde. Si la posición intravela revierte después de la primera transición:

1. La candidatura se marca como invalidada en el estado/histórico.
2. Se actualiza la posición viva observada.
3. No se permite generar una segunda candidatura en esa misma vela, aunque la posición vuelva a cruzar el límite.

Esta protección evita alertas repetidas por oscilaciones intravela alrededor de un límite móvil (incluido el movimiento de la línea marrón).

### 5.4 Resolución al cierre

La candidatura guarda el identificador de la vela, la posición objetivo, el evento, el lado y el ID del evento original. Si la vela exacta ya no está disponible en el histórico descargado, se resuelve como NO VERIFICABLE y se elimina la candidatura para evitar que quede bloqueada.

- **CONFIRMADA:** la serie `media` termina al cierre en la posición objetivo de la candidatura y esta no fue invalidada.
- **INVALIDADA:** la candidatura se revirtió intravela o la media no terminó en la posición esperada.
- **NO VERIFICABLE:** no se pudo recuperar la vela exacta para comprobar el resultado.

TS y ADX/DI son informativos: no intervienen en la decisión de confirmar o invalidar el evento.

### 5.5 Filtros: especificación histórica y comportamiento actual

En documentación intermedia existieron referencias a tres filtros (valor verde, TSA y ADX/DI), así como a una puntuación de 2/3 filtros. Otras revisiones posteriores especificaron expresamente la eliminación de esos filtros como condición de disparo.

**En el script vigente inspeccionado, `_process_koncorde()` no aplica filtros ni una puntuación mínima para generar el evento.** La transición geométrica de `media` es suficiente. TSA, ADX/DI y BBWP se calculan y se muestran como información, pero no bloquean ni generan la alerta Koncorde. La serie `verde` se calcula y se conserva para BitMan, pero no dispara el evento Koncorde.

### 5.6 Mensajes Telegram y precio

Las alertas provisionales y las resoluciones Koncorde contienen:

- Cabecera `KONCORDE BTCUSDT` y temporalidad.
- Descripción explícita de entrada/salida y lado.
- Precio en negrita.
- Volatilidad BBWP.
- TS alcista/bajista.
- Interpretación textual de ADX/DI.

Precio:

- **Provisional:** `Precio en detección`, tomado del `close` de la vela viva en el ciclo que detecta la transición. Es el último precio disponible en esa vela en ese instante, no necesariamente el precio de cierre definitivo.
- **Confirmada/invalidada/no verificable:** `Precio de cierre`, tomado del `close` de la vela cerrada que resuelve la candidatura.

La interpretación ADX/DI implementada es:

| Condición | Texto |
|---|---|
| ADX < 20 | `Tendencia débil: sin dirección clara.` |
| 20 ≤ ADX < 25 y DI+ > DI− | `Tendencia moderada: alcista.` |
| 20 ≤ ADX < 25 y DI− > DI+ | `Tendencia moderada: bajista.` |
| ADX ≥ 25 y DI+ > DI− | `Tendencia fuerte: alcista.` |
| ADX ≥ 25 y DI− > DI+ | `Tendencia fuerte: bajista.` |
| DI+ = DI− con ADX ≥ 20 | `sin dirección definida` |

Si faltan datos, se muestra `Tendencia: datos no disponibles`. TS es un indicador separado y se comunica como `TS: alcista` o `TS: bajista`; no debe confundirse con la interpretación ADX/DI.

## 6. Fórmulas e indicadores

Los parámetros siguientes se leen del script vigente. Las referencias al Pine original proceden de la documentación técnica anterior del proyecto.

### 6.1 Koncorde

El código implementa:

- Precio típico `OHLC4`.
- PVI/NVI.
- EMA de periodo 15 para suavizar PVI/NVI; `media` es la EMA(15) de `marron`.
- Ventanas rolling de 90 para máximos/mínimos de PVI/NVI suavizados.
- `xmf`: ratio de flujo positivo/negativo (longitud 14), sin convertirlo a MFI 0–100 en el código actual y devuelve NaN cuando el flujo negativo es cero. Esto difiere de la fórmula de MFI estándar y de una variante pública de Koncorde, que aplican `100 - 100/(1 + ratio)` ([TradingView](https://www.tradingview.com/support/solutions/43000502348-money-flow-mfi/), [Pine de Koncorde](https://github.com/ferromariano/pinecode-scripts/blob/main/koncorde.md)). El Pine exacto usado como referencia del bot no está en el repositorio; queda pendiente confirmar si el ratio bruto fue una decisión intencional.
- RSI Wilder de OHLC4, longitud 14.
- Bollinger sobre OHLC4: SMA(25), desviación poblacional (`ddof=0`) ×2.
- Estocástico (21, 3).
- `marron` combina RSI, `xmf`, oscilador Bollinger y estocástico; `verde` es `marron` más el oscilador PVI; `azul` es el oscilador NVI; `media` es EMA(15) de `marron`. Se usan los nombres de las series para evitar ambigüedad con los colores de cada variante visual.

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
- **ESPERAR:** cualquier otra combinación. El resumen explica el motivo, por ejemplo falta de impulso del ADX, retroceso, falta de confirmación Koncorde o señales no alineadas.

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

ML RSI se ejecuta solo en 15m y 1h:

- Fuente: mínimo (`low`).
- RSI Wilder de longitud 27.
- Suavizado SMA(4).
- K-means unidimensional de tres grupos.
- Semillas iniciales en percentiles 25, 50 y 75.
- Ventana de hasta 2001 valores RSI (maxData=2000, incluyendo la barra actual) y hasta 1001 iteraciones del bucle (parámetro máximo 1000 más la iteración inclusiva del código).
- RSI por encima del centroide superior (`long_S = centroids[2]`): `verde`.
- RSI por debajo del centroide inferior (`short_S = centroids[0]`): `rojo`.
- Entre ambos centroides: `gris`.

La función calcula la clasificación como máximo para las tres últimas filas: las dos velas cerradas más recientes y la viva; el procesador consume la última cerrada y la viva. Cada fila usa una ventana histórica que termina en ella, por lo que la clasificación de la vela cerrada no utiliza información de la vela viva posterior (sin *lookahead*). No se reclasifica todo el histórico.

Esta corrección evita que la última vela cerrada llegue al procesador con `ml_señal = None` por haber clasificado únicamente la vela viva. También permite buscar la vela exacta asociada a una candidatura. Si la vela no está descargada o no tiene una clasificación válida, la resolución se registra como no verificable. **Límite detectado:** si la vela pendiente sigue descargada pero queda fuera de las tres filas clasificadas, tendrá `ml_señal = None` y se resolverá como NO VERIFICABLE igualmente; el código no la clasifica bajo demanda.

La implementación conserva los parámetros solicitados para el bot (fuente `low`, RSI 27 y SMA(4)) y aplica el resto de la configuración algorítmica del Pine: `maxData=2000`, `maxIter=1000`, semillas en percentiles 25/50/75 y clasificación verde por el centroide superior y roja por el inferior. El Pine declara `minThresh=10`, `maxThresh=90`, `step=5` y `perfAlpha=10`, pero esas entradas no intervienen en el cálculo de centroides ni en la clasificación del código compartido. Se corrige además la inicialización de arrays del Pine (`array.new_float(3)` seguida de `array.push()`), que introduce tres elementos `na` antes de los valores calculados. Los grupos vacíos conservan su centroide anterior como protección frente a `NaN`; por ello, esta es una implementación Python robusta de la lógica pretendida, no una reproducción de los efectos del defecto de arrays del Pine.

## 7. Resumen diario Telegram

El script envía una fotografía del estado actual una vez al día, en la primera ejecución que alcanza o supera las 08:00 en la zona `Europe/Madrid`. No es un informe de rendimiento del día anterior.

Contenido implementado:

- Precio actual BTCUSDT.
- BitMan H1/H4/D1/1W: veredicto, motivo, AO, ADX subiendo/sin subir, estado positivo/negativo/neutro o cruce de Koncorde y BBWP.
- Koncorde H1/H4/D1/1W: posición de la serie `media` respecto al área de volumen y TS.
- ML RSI 15m y 1h: color, RSI y posible candidatura provisional pendiente.
- Si faltan datos de una temporalidad, se informa en esa línea.

El resumen Koncorde actual **no** presenta puntuación de filtros ni desglose de tres filtros; esa descripción pertenece a una versión anterior y está superada por el código vigente.

El workflow actual se dispara a las 04:13 UTC y ejecuta el bucle durante 20 400 segundos. El resumen diario se envía en la primera vuelta que alcanza las 08:00 en `Europe/Madrid`.

## 8. Estado, histórico, deduplicación y resultados

### `state.json`

Guarda el estado que debe sobrevivir entre ciclos:

- Posiciones vivas de Koncorde y candidaturas pendientes por sistema/temporalidad.
- Hasta 5000 identificadores recientes para deduplicar tras reinicios.
- Alertas de datos pendientes de entrega en `pending_telegram_alerts`.
- Errores y recuperaciones de datos, seguimiento de resultados y `daily_summary_sent`.
- `history_retention_day`, que evita ejecutar la limpieza más de una vez por día UTC.

El archivo se guarda de forma atómica. La limpieza del historial no borra ni reinicia este estado.

### `signals_history.jsonl`

Cada línea es un objeto JSON independiente. El historial incluye ciclos, señales, resultados, errores, recuperaciones, avisos Telegram y registros de retención. Durante el ciclo normal se añaden registros; una vez por día UTC se reescribe de forma atómica para conservar 30 días.

La retención conserva los registros con una fecha interpretable dentro de los últimos 30 días. Elimina registros anteriores al corte, líneas sin fecha interpretable, líneas vacías y JSON inválido. El evento `history_retention` deja constancia de la fecha y de cuántos registros se conservaron o eliminaron.

El código registra como envíos confirmados solo las respuestas Telegram con `ok: true`. Para revisar fallos, busca `processing_error`, `telegram_alert_queued` y `telegram_delivery_error`; para una limpieza, busca `history_retention`.

El seguimiento de resultados mide a 1, 3, 6, 12 y 24 horas las señales direccionales emitidas por BitMan, ML RSI y eventos Koncorde cuando corresponde. Para cada horizonte usa el precio de la última operación agregada de Binance con hora igual o anterior al objetivo (`endTime=target_time_ms`, `limit=1`); no usa el precio del primer ciclo posterior. `observed_time_ms` guarda la hora de esa operación y `observation_delay_ms` indica cuánto precede al objetivo. Como no siempre hay una operación en el milisegundo exacto, ese desfase permite evaluar la precisión temporal de cada medición. Si falla la consulta, el resultado queda pendiente y se reintenta en el siguiente ciclo. Los registros anteriores a este cambio no tienen `observation_method` y conservan la medición del primer ciclo posterior; filtra por ese campo al comparar resultados de ambos métodos. Es un histórico, no una predicción. ML RSI también registra una clasificación por cada nueva vela M15/H1 cerrada que procesa.

No borres ni sustituyas manualmente los ficheros persistentes mientras el workflow está activo. Mantén `state.json` para conservar las líneas base, candidaturas y entregas pendientes.

## 9. Workflow y operación programada

El workflow activo es `.github/workflows/koncorde.yml`:

- `schedule`: `13 4 * * *` (04:13 UTC) y también permite `workflow_dispatch`.
- Grupo de concurrencia `koncorde-loop`, con `cancel-in-progress: false`.
- Ubuntu y Python 3.11; `timeout-minutes: 350`.
- El bucle dura hasta 20 400 segundos. Antes de cada ciclo hace `git pull --rebase`, ejecuta `python koncorde_alert.py`, guarda `state.json` y `signals_history.jsonl` en un commit si cambiaron, y espera 300 segundos.
- El intervalo entre ejecuciones del script es el tiempo de proceso más la pausa de 300 segundos.
- Los permisos `contents: write` y `actions: write` permiten persistir los ficheros y solicitar el siguiente workflow.

Al terminar correctamente, el paso final solicita otra ejecución con `retry_attempt` reiniciado a 0. Si falla el job, hace hasta tres reintentos automáticos con esperas de 5, 10 y 20 minutos. Tras agotarlos, la cadena se detiene hasta el cron diario o un lanzamiento manual.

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
2. **Disparador Koncorde:** se consolidó en la transición de la serie `media` respecto al área entre cero y `marron`. La serie `verde` y su cruce con `media` no disparan el evento.
3. **Filtros Koncorde:** las versiones anteriores describieron filtros y puntuaciones que el script vigente no aplica como requisito de alerta. TS, ADX/DI y BBWP son informativos.
4. **Cambio de signo de marrón:** se mantiene la protección para evitar eventos artificiales al invertirse el lado de la montaña.
5. **Eventos intravela:** se conserva una sola candidatura por vela; si se revierte, se invalida y no se crea otra candidatura en esa misma vela.
6. **Mensajes y precio:** los mensajes se simplificaron; el precio provisional corresponde a la detección y el precio de resolución al cierre de la vela.
7. **ML RSI – clasificación y resolución:** se procesan la última vela cerrada y la viva con datos hasta cada vela; las candidaturas se resuelven contra su vela exacta o como NO VERIFICABLE si ya no está disponible.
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
- **Workflow:** la configuración y el mecanismo de reintentos se documentan a partir del YAML actual.
- **Dependencias:** `requirements.txt` fija las versiones directas y transitivas resueltas en una ejecución correcta con Python 3.11.

Primera revisión de indicadores: se detectó una diferencia material en la fórmula de `xmf`, una descripción antigua de los estados AO en este README y una limitación de clasificación de velas ML RSI pendientes que quedan fuera de las tres filas calculadas. La fórmula de `xmf` aún necesita confirmación antes de alterar señales en producción.

Este repositorio no incluye una suite de pruebas automatizadas ni una prueba que envíe mensajes de Telegram por sí sola. La validación de la entrega se revisa en los resultados del workflow y en los registros de confirmación.

