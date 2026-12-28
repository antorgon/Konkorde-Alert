"""
Alertas BTCUSDT: BitMan, Koncorde y ML RSI
=========================================
El workflow consulta Binance cada cinco minutos y procesa de forma
independiente H1, H4, D1 y 1W para BitMan/Koncorde y M15/H1 para ML RSI.

Los cambios detectados en la vela viva se notifican como provisionales y
se resuelven al cierre. Los candidatos pendientes y los avisos enviados
se conservan en state.json; signals_history.jsonl mantiene 30 días de historial.
Las alertas Koncorde siguen la curva que el HTML pinta en verde (media) respecto
a la zona amarilla formada por los rellenos de verde, marrón y azul. TS y ADX/DI son
informativos, no filtros de esas alertas.

Variables de entorno: TELEGRAM_TOKEN y TELEGRAM_CHAT_ID.
"""

import os
import json
import sys
import tempfile
import hashlib
import time
from collections import deque
from datetime import datetime, timezone
from zoneinfo import ZoneInfo
from pathlib import Path

import requests
import pandas as pd
import numpy as np

SYMBOL = "BTCUSDT"
MARKET_LOOKBACK = 1000




TELEGRAM_TOKEN = os.environ.get("TELEGRAM_TOKEN", "")
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "")

# data-api.binance.vision es el dominio de Binance dedicado a datos publicos
# de mercado; a diferencia de api.binance.com, no bloquea peticiones desde
# IPs de EEUU (como las que usa GitHub Actions), asi que evita el error 451.
BINANCE_KLINES_URL = "https://data-api.binance.vision/api/v3/klines"
BINANCE_AGG_TRADES_URL = "https://data-api.binance.vision/api/v3/aggTrades"

# Sesion compartida: al revisar varias temporalidades en cada pasada se
# hacen varias peticiones seguidas al mismo host (Binance), y una Session
# reutiliza la conexion TCP/TLS entre ellas en vez de abrir una nueva por
# cada peticion.
_session = requests.Session()


# --------------------------- DATOS DE MERCADO ---------------------------
def get_klines(symbol=SYMBOL, interval="1h", limit=MARKET_LOOKBACK) -> pd.DataFrame:
    if limit <= 1000:
        params = {"symbol": symbol, "interval": interval, "limit": limit}
        resp = _session.get(BINANCE_KLINES_URL, params=params, timeout=15)
        resp.raise_for_status()
        raw = resp.json()
    else:
        # Binance limita cada peticion a 1000 velas -- para pedir mas (el ML
        # RSI necesita más de 1000) hay que encadenar varias yendo hacia
        # atras en el tiempo con 'endTime'.
        raw = []
        end_time = None
        restante = limit
        while restante > 0:
            lote = min(restante, 1000)
            params = {"symbol": symbol, "interval": interval, "limit": lote}
            if end_time is not None:
                params["endTime"] = end_time
            resp = _session.get(BINANCE_KLINES_URL, params=params, timeout=15)
            resp.raise_for_status()
            chunk = resp.json()
            if not chunk:
                break
            raw = chunk + raw
            end_time = chunk[0][0] - 1  # open_time de la primera vela del lote, menos 1ms
            restante -= len(chunk)
            if len(chunk) < lote:
                break

    df = pd.DataFrame(raw, columns=[
        "open_time", "open", "high", "low", "close", "volume",
        "close_time", "quote_asset_volume", "trades",
        "taker_buy_base", "taker_buy_quote", "ignore",
    ])
    for col in ["open", "high", "low", "close", "volume"]:
        df[col] = df[col].astype(float)
    df["close_time"] = pd.to_datetime(df["close_time"], unit="ms", utc=True)
    return df[["close_time", "open", "high", "low", "close", "volume"]]


def _get_agg_trade_at_or_before(target_time_ms: int) -> tuple[float, int]:
    """Devuelve el ultimo trade agregado de Binance hasta la hora objetivo."""
    response = _session.get(
        BINANCE_AGG_TRADES_URL,
        params={"symbol": SYMBOL, "endTime": int(target_time_ms), "limit": 1},
        timeout=10,
    )
    response.raise_for_status()
    trades = response.json()
    if not isinstance(trades, list) or not trades:
        raise ValueError("Binance no devolvio operaciones para la hora objetivo")

    candidates = []
    for trade in trades:
        if not isinstance(trade, dict):
            continue
        try:
            trade_time_ms = int(trade["T"])
        except (KeyError, TypeError, ValueError):
            continue
        trade_price = _safe_float(trade.get("p"))
        if trade_time_ms <= int(target_time_ms) and trade_price is not None and trade_price > 0:
            try:
                trade_id = int(trade.get("a", 0))
            except (TypeError, ValueError):
                trade_id = 0
            candidates.append((trade_time_ms, trade_id, trade_price))

    if not candidates:
        raise ValueError("Binance no devolvio un trade valido anterior al horizonte")
    trade_time_ms, _, trade_price = max(candidates)
    return trade_price, trade_time_ms


# --------------------------- CALCULO KONCORDE ---------------------------
def _rma(series: pd.Series, length: int) -> pd.Series:
    """ta.rma de Pine: semilla SMA(length) y recurrencia Wilder."""
    x = series.astype(float)
    out = pd.Series(np.nan, index=x.index, dtype=float)
    valid = x.first_valid_index()
    if valid is None:
        return out
    first_pos = x.index.get_loc(valid)
    seed_pos = first_pos + length - 1
    if seed_pos >= len(x):
        return out
    seed = x.iloc[first_pos:seed_pos + 1]
    if seed.isna().any():
        # Pine propaga na hasta reunir length observaciones válidas consecutivas.
        for j in range(first_pos, len(x) - length + 1):
            w = x.iloc[j:j + length]
            if w.notna().all():
                seed_pos = j + length - 1
                seed = w
                break
        else:
            return out
    out.iloc[seed_pos] = float(seed.mean())
    for i in range(seed_pos + 1, len(x)):
        if pd.isna(x.iloc[i]):
            out.iloc[i] = out.iloc[i - 1]
        else:
            out.iloc[i] = (out.iloc[i - 1] * (length - 1) + x.iloc[i]) / length
    return out


def _ema_sma_seeded(series: pd.Series, length: int) -> pd.Series:
    """EMA de Bitacor: primera salida con SMA completa y luego recurrencia EMA."""
    values = series.astype(float)
    arr = values.to_numpy(dtype=float)
    out = np.full(len(arr), np.nan, dtype=float)
    if length <= 0 or len(arr) < length:
        return pd.Series(out, index=values.index, dtype=float)

    alpha = 2.0 / (length + 1.0)
    for i in range(len(arr)):
        previous = out[i - 1] if i > 0 else np.nan
        if not np.isfinite(previous):
            if i >= length - 1:
                window = arr[i - length + 1:i + 1]
                if np.isfinite(window).all():
                    out[i] = float(window.mean())
        elif np.isfinite(arr[i]):
            out[i] = alpha * arr[i] + (1.0 - alpha) * previous
    return pd.Series(out, index=values.index, dtype=float)


def _rsi_wilder(series: pd.Series, length: int) -> pd.Series:
    """RSI Wilder con RMA inicializada mediante SMA, como ta.rsi de Pine."""
    delta = series.astype(float).diff()
    gain = _rma(delta.clip(lower=0), length)
    loss = _rma((-delta).clip(lower=0), length)
    rs = gain / loss.replace(0, np.nan)
    result = 100 - (100 / (1 + rs))
    return result.where(loss != 0, 100.0)


def _mfi(df: pd.DataFrame, length: int = 14) -> pd.Series:
    """XMF del Pine: MFI normalizado, con 50 cuando el flujo negativo es cero."""
    hlc3 = (df["high"] + df["low"] + df["close"]) / 3.0
    volume = df["volume"].fillna(0.0)
    flow_change = hlc3.diff().fillna(0.0)
    positive_flow = (volume * hlc3.where(flow_change > 0, 0.0)).rolling(
        length, min_periods=1
    ).sum()
    negative_flow = (volume * hlc3.where(flow_change < 0, 0.0)).rolling(
        length, min_periods=1
    ).sum()
    ratio = positive_flow / negative_flow.replace(0, np.nan)
    xmf = 100.0 - 100.0 / (1.0 + ratio)
    return xmf.where(negative_flow != 0, 50.0)


def _stoch(series, high, low, length=21, smooth=3):
    """Estocástico OHLC4: primera muestra tras length barras; rango cero = 0."""
    ll = low.rolling(length, min_periods=1).min()
    hh = high.rolling(length, min_periods=1).max()
    value_range = hh - ll
    raw_k = 100.0 * (series - ll) / value_range.replace(0, np.nan)
    raw_k = raw_k.where(value_range != 0, 0.0)
    raw_k.iloc[:length - 1] = np.nan
    return raw_k.rolling(smooth, min_periods=smooth).mean()


def _pvi_nvi(df: pd.DataFrame):
    """PVI/NVI recursivos, ambos con valor inicial 100 como en el Pine."""
    close = df["close"].astype(float)
    previous_close = close.shift(1)
    ret = (close - previous_close) / previous_close.replace(0, np.nan)
    ret = ret.replace([np.inf, -np.inf], np.nan).fillna(0.0)
    volume = df["volume"].fillna(0.0)
    volume_change = volume.diff()
    pvi_factor = (1.0 + ret).where(volume_change > 0, 1.0)
    nvi_factor = (1.0 + ret).where(volume_change < 0, 1.0)
    if len(df):
        pvi_factor.iloc[0] = 1.0
        nvi_factor.iloc[0] = 1.0
    df["pvi"] = 100.0 * pvi_factor.cumprod()
    df["nvi"] = 100.0 * nvi_factor.cumprod()
    return df


def compute_koncorde(df: pd.DataFrame, m: int = 15, copy: bool = True) -> pd.DataFrame:
    """Replica las series del Pine Bitacor: verde, montaña amarilla y media."""
    if copy:
        df = df.copy()
    tprice = (df["open"] + df["high"] + df["low"] + df["close"]) / 4.0
    df = _pvi_nvi(df)

    pvim = _ema_sma_seeded(df["pvi"], m)
    nvim = _ema_sma_seeded(df["nvi"], m)
    p_range = pvim.rolling(90, min_periods=1).max() - pvim.rolling(90, min_periods=1).min()
    n_range = nvim.rolling(90, min_periods=1).max() - nvim.rolling(90, min_periods=1).min()
    oscp = ((df["pvi"] - pvim) * 100.0 / p_range.replace(0, np.nan)).where(
        p_range != 0, 0.0
    )
    azul = ((df["nvi"] - nvim) * 100.0 / n_range.replace(0, np.nan)).where(
        n_range != 0, 0.0
    )

    xmf = _mfi(df, 14)
    xrsi = _rsi_wilder(tprice, 14)
    basis = tprice.rolling(25, min_periods=25).mean()
    band_width = 4.0 * tprice.rolling(25, min_periods=25).std(ddof=0)
    boll_osc = ((tprice - basis) * 100.0 / band_width.replace(0, np.nan)).where(
        band_width != 0, 0.0
    )
    stoc = _stoch(tprice, df["high"], df["low"], 21, 3)

    marron = (xrsi + xmf + boll_osc + stoc / 3.0) / 2.0
    df["pvim"] = pvim
    df["nvim"] = nvim
    df["xmf"] = xmf
    df["xrsi"] = xrsi
    df["boll_osc"] = boll_osc
    df["stoc"] = stoc
    df["oscp"] = oscp
    df["marron"] = marron
    df["verde"] = marron + oscp
    df["azul"] = azul
    df["media"] = _ema_sma_seeded(marron, m)
    return df


def _ema_html_seeded(series: pd.Series, length: int) -> pd.Series:
    """Replica la EMA del helper ema() del HTML, incluidos sus huecos null."""
    values = series.astype(float).to_numpy(dtype=float)
    out = np.full(len(values), np.nan, dtype=float)
    if length <= 0:
        return pd.Series(out, index=series.index, dtype=float)

    alpha = 2.0 / (length + 1.0)
    seed_total = 0.0
    seed_count = 0
    seeded = False
    for i, value in enumerate(values):
        if not np.isfinite(value):
            continue
        if not seeded:
            seed_total += value
            seed_count += 1
            if seed_count == length:
                out[i] = seed_total / length
                seeded = True
        else:
            # JavaScript null * (1 - alpha) vale cero en el helper del HTML.
            previous = out[i - 1] if i > 0 and np.isfinite(out[i - 1]) else 0.0
            out[i] = alpha * value + (1.0 - alpha) * previous
    return pd.Series(out, index=series.index, dtype=float)


def compute_koncorde_html_visual(df: pd.DataFrame, copy: bool = True) -> pd.DataFrame:
    """Calcula exactamente las series del panel KONCORDE de index.html.

    La curva que el HTML pinta en verde es kon_html_media. Su área amarilla
    es la unión de los rellenos desde cero de kon_html_verde, kon_html_marron
    y kon_html_azul. Se mantienen aparte las series estándar usadas por BitMan.
    """
    if copy:
        df = df.copy()
    if "pvi" not in df or "nvi" not in df:
        df = _pvi_nvi(df)

    tprice = (df["open"] + df["high"] + df["low"] + df["close"]) / 4.0
    hlc3 = (df["high"] + df["low"] + df["close"]) / 3.0
    volume = df["volume"].fillna(0.0)

    # El HTML inicia PVI/NVI en 1000; la normalización por su rango hace que
    # multiplicar las series del bot, iniciadas en 100, por 10 sea equivalente.
    pvi_html = df["pvi"].astype(float) * 10.0
    nvi_html = df["nvi"].astype(float) * 10.0
    pvim = _ema_sma_seeded(pvi_html, 15)
    nvim = _ema_sma_seeded(nvi_html, 15)
    p_range = pvim.rolling(90, min_periods=90).max() - pvim.rolling(90, min_periods=90).min()
    n_range = nvim.rolling(90, min_periods=90).max() - nvim.rolling(90, min_periods=90).min()
    oscp = ((pvi_html - pvim) * 100.0 / p_range).where(p_range > 0)
    azul = ((nvi_html - nvim) * 100.0 / n_range).where(n_range > 0)

    flow_change = hlc3.diff().fillna(0.0)
    positive_flow = (volume * hlc3.where(flow_change > 0, 0.0)).rolling(
        14, min_periods=1
    ).sum()
    negative_flow = (volume * hlc3.where(flow_change < 0, 0.0)).rolling(
        14, min_periods=1
    ).sum()
    # calcKon() del HTML usa la razón de flujos sin escalarla a MFI 0–100.
    xmf = positive_flow / negative_flow.replace(0.0, np.nan)

    xrsi = _rsi_wilder(tprice, 14)
    basis = tprice.rolling(25, min_periods=25).mean()
    band_width = 4.0 * tprice.rolling(25, min_periods=25).std(ddof=0)
    boll_osc = ((tprice - basis) * 100.0 / band_width).where(band_width != 0)

    hh = df["high"].rolling(21, min_periods=21).max()
    ll = df["low"].rolling(21, min_periods=21).min()
    stoch_range = hh - ll
    raw_k = ((tprice - ll) * 100.0 / stoch_range).where(stoch_range != 0)
    smooth_k = raw_k.rolling(3, min_periods=3).mean()

    marron = (xrsi + xmf + boll_osc + smooth_k / 3.0) / 2.0
    verde = marron + oscp
    media = _ema_html_seeded(marron, 15)

    df["kon_html_xmf"] = xmf
    df["kon_html_verde"] = verde
    df["kon_html_marron"] = marron
    df["kon_html_azul"] = azul
    df["kon_html_media"] = media
    return df


# --------------------------- TREND SPEED ANALYZER (Zeiierman) ---------------------------
# Replica fiel del indicador "Trend Speed Analyzer (Zeiierman)" (codigo Pine
# abierto, licencia CC BY-NC-SA 4.0), usado como confirmacion de tendencia:
# verde/alcista cuando wma(close,2) > dyn_ema, rojo/bajista en caso contrario.
TSA_MAX_LENGTH = 118       # Maximum Length configurado en el bot
TSA_ACCEL_MULT = 2.8       # 'Accelerator Multiplier' -- idem, valor por defecto es 5.0


def _wma2(series: pd.Series) -> pd.Series:
    """WMA(2) usada por Trend Speed: pesos 1 y 2."""
    return (series.shift(1) + 2.0 * series) / 3.0


def compute_trend_speed(df: pd.DataFrame, max_length: int = TSA_MAX_LENGTH,
                         accel_multiplier: float = TSA_ACCEL_MULT,
                         copy: bool = True) -> pd.DataFrame:
    if copy:
        df = df.copy()
    close = df["close"]

    # Longitud dinamica en funcion del nivel de precio normalizado
    max_abs_counts_diff = close.abs().rolling(200, min_periods=1).max()
    counts_diff_norm = (close + max_abs_counts_diff) / (2 * max_abs_counts_diff)
    dyn_length = 5 + counts_diff_norm * (max_length - 5)

    # Factor acelerador en funcion de la variacion de precio
    delta_counts_diff = close.diff().abs().fillna(0)
    max_delta = delta_counts_diff.rolling(200, min_periods=1).max().replace(0, 1)
    accel_factor = delta_counts_diff / max_delta

    alpha = (2 / (dyn_length + 1)) * (1 + accel_factor * accel_multiplier)
    alpha = alpha.clip(upper=1.0).to_numpy()

    # El calculo de dyn_ema es recursivo (cada valor depende del anterior),
    # asi que no se puede vectorizar del todo, pero usar arrays de numpy en
    # vez de acceder con .iloc fila a fila sobre la Series acelera bastante
    # el bucle al evitar el overhead de pandas en cada iteracion.
    close_arr = close.to_numpy()
    dyn_ema = np.empty(len(df))
    dyn_ema[0] = close_arr[0]
    for i in range(1, len(df)):
        dyn_ema[i] = alpha[i] * close_arr[i] + (1 - alpha[i]) * dyn_ema[i - 1]
    df["dyn_ema"] = dyn_ema

    df["tsa_bullish"] = _wma2(close) > df["dyn_ema"]
    return df


# --------------------------- ADX (DMI/ADX del Pine adjunto) ---------------------------
# DI Length 14 y ADX Smoothing 14; suavizado Wilder/RMA, sin EMA adicional.
ADX_DI_LENGTH = 14
ADX_SMOOTHING = 14


def compute_adx(df: pd.DataFrame, di_length: int = ADX_DI_LENGTH,
                 adx_smoothing: int = ADX_SMOOTHING, ema_smooth: int = 0,
                 copy: bool = True) -> pd.DataFrame:
    """Replica el DMI/ADX del Pine: RMA Wilder(14), sin EMA adicional."""
    if copy:
        df = df.copy()
    high, low, close = df["high"], df["low"], df["close"]
    prev_close = close.shift(1)
    up, down = high.diff(), -low.diff()
    plus_dm = pd.Series(np.where(up.isna(), np.nan,
                         np.where((up > down) & (up > 0), up, 0.0)), index=df.index)
    minus_dm = pd.Series(np.where(down.isna(), np.nan,
                          np.where((down > up) & (down > 0), down, 0.0)), index=df.index)
    tr = pd.concat([high - low, (high - prev_close).abs(), (low - prev_close).abs()], axis=1).max(axis=1)
    tr.iloc[0] = high.iloc[0] - low.iloc[0]
    trur = _rma(tr, di_length)
    plus = (100.0 * _rma(plus_dm, di_length) / trur).replace([np.inf, -np.inf], np.nan).ffill()
    minus = (100.0 * _rma(minus_dm, di_length) / trur).replace([np.inf, -np.inf], np.nan).ffill()
    total = plus + minus
    adx = 100.0 * _rma((plus - minus).abs() / total.where(total != 0, 1.0), adx_smoothing)
    df["di_plus"] = plus
    df["di_minus"] = minus
    df["adx"] = adx
    return df


# --------------------------- SISTEMA 2: VEREDICTO (COMPRAR/VENDER/ESPERAR) ---------------------------
# Segunda via de aviso, INDEPENDIENTE del sistema de cruces de mas arriba.
# Replica el panel de trading compartido por el usuario (AO + ADX + Koncorde
# "todo el valor", criterio Bitman). Igual que el sistema de cruces, mira
# la vela EN CURSO (no espera al cierre) para avisar al instante -- la
# diferencia entre los dos sistemas no es "instantaneo vs no instantaneo"
# (los dos lo son), sino QUE disparan el aviso: el sistema de cruces avisa
# cuando la serie verde entra o sale del área amarilla; este avisa cuando cambia el
# ESTADO combinado (de ESPERAR/VENDER a COMPRAR, o de COMPRAR a
# VENDER/ESPERAR).
#
# Nota: aqui se implementa la version "Base" del panel (sin el filtro
# solo-largo ni el filtro de temporalidad superior de la version "Pro", ni
# el modelo de asignacion de capital) para mantener el alcance similar al
# resto del sistema, que ya revisa 1h/1d de forma independiente.


def compute_ao(df: pd.DataFrame, copy: bool = True) -> pd.DataFrame:
    """Awesome Oscillator: cuatro estados según signo y dirección del AO original."""
    if copy:
        df = df.copy()
    hl2 = (df["high"] + df["low"]) / 2.0
    ao = hl2.rolling(5, min_periods=5).mean() - hl2.rolling(34, min_periods=34).mean()
    diff = ao.diff()

    conditions = [
        (ao >= 0) & (diff > 0),
        (ao >= 0) & (diff < 0),
        (ao < 0) & (diff < 0),
        (ao < 0) & (diff > 0),
    ]
    states = ["alcista", "retroceso_alcista", "bajista", "retroceso_bajista"]
    df["ao"] = ao
    # Se conserva ao_scaled solo como dato auxiliar/compatibilidad; no determina estados.
    ao_max = ao.rolling(50, min_periods=50).max()
    ao_min = ao.rolling(50, min_periods=50).min()
    ao_range = ao_max - ao_min
    df["ao_scaled"] = (ao / ao_range.replace(0, np.nan)) * 100.0
    df["ao_scaled"] = df["ao_scaled"].where(ao_range != 0, 0.0)
    df["ao_diff"] = diff
    df["ao_estado"] = np.select(conditions, states, default=None)
    df.loc[ao.isna() | diff.isna() | (diff == 0), "ao_estado"] = None
    return df


def compute_bbwp(df: pd.DataFrame, length: int = 13, lookback: int = 252,
                 copy: bool = True) -> pd.DataFrame:
    """BBWP según f_bbwp del Pine: SMA(13), stdev poblacional y rango previo."""
    if copy:
        df = df.copy()
    price = df["close"].astype(float)
    basis = price.rolling(length, min_periods=length).mean()
    dev = price.rolling(length, min_periods=length).std(ddof=0)
    width = (2.0 * dev) / basis.replace(0, np.nan)
    # Pine compara con las barras anteriores (1..lookback), no incluye la actual.
    vals = width.to_numpy(dtype=float)
    out = np.full(len(vals), np.nan)
    for i in range(len(vals)):
        n = min(i, lookback)
        if i >= lookback and n == lookback and np.isfinite(vals[i]):
            hist = vals[i-n:i]
            hist = hist[np.isfinite(hist)]
            if len(hist) == n:
                out[i] = np.sum(hist <= vals[i]) / n * 100.0
    df["bbwp"] = out
    return df


def bbwp_texto(bbwp_val: float) -> str:
    """Clasificacion identica a la del panel original (5 niveles, no una
    simplificacion): <=2 Extremo bajo, <25 Baja, <75 Media, <98 Alta,
    resto Extremo alto."""
    if pd.isna(bbwp_val):
        return "BBWP: sin datos suficientes todavia"
    if bbwp_val <= 2:
        return f"BBWP: {bbwp_val:.0f}% (extremo bajo -- compresion muy fuerte, expansion probablemente inminente)"
    elif bbwp_val < 25:
        return f"BBWP: {bbwp_val:.0f}% (baja -- compresion, posible expansion proxima)"
    elif bbwp_val < 75:
        return f"BBWP: {bbwp_val:.0f}% (media -- volatilidad normal)"
    elif bbwp_val < 98:
        return f"BBWP: {bbwp_val:.0f}% (alta -- volatilidad ya elevada antes de la señal, posible entrada tardia)"
    else:
        return f"BBWP: {bbwp_val:.0f}% (extremo alto -- volatilidad extrema, alto riesgo de entrada muy tardia)"



# --------------------------- VEREDICTO BITMAN ---------------------------
def compute_veredicto(df: pd.DataFrame, copy: bool = True) -> pd.DataFrame:
    """Requiere que el df ya tenga 'verde', 'marron' (de compute_koncorde) y
    'adx' (de compute_adx) calculados. Añade 'kon_val' (criterio Bitman:
    el mayor entre verde/marron, o el mas negativo si ambos son negativos),
    'bbwp' (informativo, no cuenta) y 'veredicto' (COMPRAR / VENDER / ESPERAR)."""
    # Una sola copia para todo el pipeline Bitman cuando se usa de forma
    # independiente; el pipeline principal puede pasar copy=False.
    if copy:
        df = df.copy()
    df = compute_ao(df, copy=False)
    df = compute_bbwp(df, copy=False)
    mx = df[["verde", "marron"]].max(axis=1)
    mn = df[["verde", "marron"]].min(axis=1)
    df["kon_val"] = np.where(mx < 0, mn, mx)

    adx_subiendo = df["adx"] > df["adx"].shift(1)
    ko_bull = df["kon_val"] > 0
    ko_bear = df["kon_val"] < 0

    # Solo la continuación de AO confirma entrada; los dos retrocesos esperan.
    es_compra = (df["ao_estado"] == "alcista") & adx_subiendo & ko_bull
    es_venta = (df["ao_estado"] == "bajista") & adx_subiendo & ko_bear
    df["veredicto"] = np.select([es_compra, es_venta], ["COMPRAR", "VENDER"], default="ESPERAR")
    return df


def motivo_espera(row) -> str:
    """Motivo granular de por que el veredicto es ESPERAR (replica
    baseVerdictAt del panel original)."""
    adx_subiendo = row.get("_adx_subiendo", False)
    if not adx_subiendo:
        return "Sin impulso: el ADX no esta subiendo"
    if row["ao_estado"] == "retroceso_alcista":
        return "Retroceso alcista: AO sigue sobre cero pero pierde impulso; esperar reanudacion"
    if row["ao_estado"] == "retroceso_bajista":
        return "Retroceso bajista: AO sigue bajo cero pero recupera impulso; esperar reanudacion"
    if row["ao_estado"] == "alcista" and not row["kon_val"] > 0:
        return "AO alcista pero Koncorde aun no confirma"
    if row["ao_estado"] == "bajista" and not row["kon_val"] < 0:
        return "AO bajista pero Koncorde aun no confirma"
    return "Señales sin alineacion clara"



# --------------------------- SISTEMA 3: ML RSI (BackQuant) ---------------------------
# Algoritmo BackQuant con los parámetros indicados para el bot:
# RSI(27) sobre low, SMA(4), K-means 1D y maxData=3000 (3001 valores).
# Se corrige el defecto de arrays del Pine y se mantienen centroides robustos.
# Se corrige el uso de array.new_float(3) + array.push() del Pine:
# las distancias y centroides se construyen con exactamente tres elementos.
# Los grupos vacíos conservan su centroide anterior para evitar NaN.
#
# La clasificación se calcula para la última vela cerrada y la vela viva,
# cada una usando únicamente los datos disponibles hasta esa misma vela.
ML_RSI_SOURCE = "low"
ML_RSI_LENGTH = 27
ML_RSI_SMOOTH_PERIOD = 4
ML_RSI_MAX_DATA = 3000  # Ventana inclusiva de hasta 3001 valores RSI.
ML_RSI_MAX_ITER = 1000
# 3001 muestras clasificables más 30 velas para iniciar RSI(27) y SMA(4).
ML_RSI_FETCH_LIMIT = ML_RSI_MAX_DATA + 1 + ML_RSI_LENGTH + ML_RSI_SMOOTH_PERIOD - 1
# El Pine declara minThresh=10, maxThresh=90 y step=5, pero el array
# factors resultante no se utiliza en el clustering ni en los umbrales.
# perfAlpha=10 también está declarado, pero no interviene en el algoritmo.
# Se mantiene la clasificación del Pine: verde sobre centroids[2],
# rojo bajo centroids[0] y gris entre ambos.


def _kmeans_1d_3(values: np.ndarray, max_iter: int = ML_RSI_MAX_ITER) -> np.ndarray | None:
    """
    K-means 1D de tres grupos, siguiendo la lógica prevista por BackQuant.

    - Semillas: percentiles lineales 25/50/75.
    - Distancia absoluta y desempate a favor del primer centroide.
    - Centroide nuevo: media de los miembros del grupo.
    - Grupo vacío: conserva su centroide previo (protección frente a NaN).
    - Comparación exacta de centroides y bucle inclusivo 0..max_iter.

    En el Pine recibido, `array.new_float(3)` seguido de `array.push()`
    crea primero tres elementos NA y después añade los valores calculados.
    Aquí se usan listas/arrays vacíos para que los índices 0, 1 y 2
    correspondan realmente a los tres centroides/distancias.
    """
    values = np.asarray(values, dtype=np.float64)
    values = values[np.isfinite(values)]
    if values.size < 4:
        return None

    centroids = np.percentile(values, [25.0, 50.0, 75.0], method="linear")
    if centroids.size != 3 or not np.isfinite(centroids).all():
        return None

    for _ in range(int(max_iter) + 1):
        # np.argmin devuelve la primera posición en caso de empate,
        # igual que array.indexof(array.min(...)) en Pine.
        distances = np.abs(values[:, None] - centroids[None, :])
        assignments = np.argmin(distances, axis=1)

        updated = centroids.copy()
        for cluster_idx in range(3):
            members = values[assignments == cluster_idx]
            if members.size:
                updated[cluster_idx] = float(np.mean(members))

        if not np.isfinite(updated).all():
            return None
        if np.array_equal(updated, centroids):
            break
        centroids = updated

    # Los centroides permanecen ordenados al estar los grupos definidos
    # por semillas ordenadas y asignación por distancia en una dimensión.
    return np.sort(centroids)


def _ml_rsi_classification(rsi_arr: np.ndarray, target_idx: int,
                           max_data: int = ML_RSI_MAX_DATA,
                           max_iter: int = ML_RSI_MAX_ITER,
                           window_start: int | None = None) -> dict | None:
    """Clasifica una barra con el mismo inicio de ventana que usa el Pine."""
    if target_idx < 0 or target_idx >= len(rsi_arr):
        return None
    current_rsi = float(rsi_arr[target_idx])
    if not np.isfinite(current_rsi):
        return None

    if window_start is None:
        window_start = max(0, target_idx - max_data)
    if target_idx < window_start:
        return None
    window = np.asarray(rsi_arr[window_start:target_idx + 1], dtype=float)
    window = window[np.isfinite(window)]
    if len(window) < 4:
        return None

    centroids = _kmeans_1d_3(window, max_iter)
    if centroids is None or len(centroids) != 3:
        return None

    short_s, mid_s, high_s = map(float, centroids)
    signal = (
        "verde" if current_rsi > high_s
        else "rojo" if current_rsi < short_s
        else "gris"
    )
    return {
        "signal": signal,
        "short": short_s,
        "mid": mid_s,
        "high": high_s,
    }


def compute_ml_rsi(df: pd.DataFrame, rsi_length: int = ML_RSI_LENGTH,
                    smooth_period: int = ML_RSI_SMOOTH_PERIOD,
                    max_data: int = ML_RSI_MAX_DATA, max_iter: int = ML_RSI_MAX_ITER,
                    copy: bool = True) -> pd.DataFrame:
    """RSI(27) sobre low, SMA(4) y clasificación K-means sin lookahead."""
    if copy:
        df = df.copy()
    rsi = _rsi_wilder(df[ML_RSI_SOURCE], rsi_length)
    rsi = rsi.rolling(smooth_period, min_periods=smooth_period).mean()
    df["ml_rsi"] = rsi

    df["ml_long_s"] = np.nan
    df["ml_short_s"] = np.nan
    df["ml_mid_s"] = np.nan
    df["ml_high_s"] = np.nan
    df["ml_señal"] = None

    rsi_arr = rsi.to_numpy(dtype=float)
    if len(rsi_arr) == 0:
        return df

    # Pine fija el inicio en last_bar_index - maxData; la última vela usa
    # 3001 valores y la vela cerrada anterior, 3000.
    pine_window_start = max(0, len(rsi_arr) - 1 - max_data)
    first_target = max(0, len(rsi_arr) - 3)
    for target_idx in range(first_target, len(rsi_arr)):
        classification = _ml_rsi_classification(
            rsi_arr, target_idx, max_data=max_data, max_iter=max_iter,
            window_start=pine_window_start
        )
        if classification is None:
            continue
        df.iloc[target_idx, df.columns.get_loc("ml_long_s")] = classification["high"]
        df.iloc[target_idx, df.columns.get_loc("ml_short_s")] = classification["short"]
        df.iloc[target_idx, df.columns.get_loc("ml_mid_s")] = classification["mid"]
        df.iloc[target_idx, df.columns.get_loc("ml_high_s")] = classification["high"]
        df.iloc[target_idx, df.columns.get_loc("ml_señal")] = classification["signal"]

    return df


# --------------------------- ESTADO (anti-duplicados) ---------------------------
def load_state() -> dict:
    """Carga el estado persistido; un JSON inválido se trata como vacío."""
    if not os.path.exists(STATE_FILE):
        return {}
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError) as exc:
        print(f"[AVISO] No se pudo cargar {STATE_FILE}: {exc}. Se inicia estado vacío.")
        return {}


def _restore_history_event_ids(state: dict, max_ids: int = 5000):
    """Recupera IDs recientes del histórico para reducir duplicados tras reinicio."""
    path = Path(HISTORY_FILE)
    if not path.exists():
        return
    recent_lines = deque(maxlen=max_ids)
    try:
        with path.open("r", encoding="utf-8") as history:
            recent_lines.extend(history)
    except OSError as exc:
        print(f"[AVISO] No se pudo recuperar la deduplicación del histórico: {exc}")
        return

    recovered = []
    for line in recent_lines:
        try:
            record = json.loads(line)
        except json.JSONDecodeError:
            continue
        event_id = record.get("event_id") if isinstance(record, dict) else None
        if event_id:
            recovered.append(str(event_id))
    merged = list(dict.fromkeys([*state.get("history_event_ids", []), *recovered]))
    state["history_event_ids"] = merged[-max_ids:]


def save_state(state: dict):
    """Guarda el estado de forma atómica para evitar un JSON incompleto."""
    state_path = Path(STATE_FILE)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{state_path.name}.", dir=str(state_path.parent), text=True)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(state, f, ensure_ascii=False, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_name, state_path)
    finally:
        if os.path.exists(tmp_name):
            os.remove(tmp_name)




# --------------------------- TELEGRAM ---------------------------
def _telegram_failure_message(exc: Exception | None = None, response=None) -> str:
    """Describe el fallo sin incluir la URL, que contiene el token del bot."""
    if response is None and exc is not None:
        response = getattr(exc, "response", None)

    details = []
    status_code = getattr(response, "status_code", None)
    if status_code is not None and status_code >= 400:
        details.append(f"HTTP {status_code}")

    try:
        result = response.json() if response is not None else None
    except (ValueError, TypeError, AttributeError):
        result = None

    if isinstance(result, dict):
        error_code = result.get("error_code")
        if error_code is not None and error_code != status_code:
            details.append(f"código Telegram {error_code}")
        description = result.get("description")
        if description:
            details.append(str(description)[:250])

    if not details:
        details.append(type(exc).__name__ if exc is not None else "respuesta no válida")

    message = "; ".join(details)
    if TELEGRAM_TOKEN:
        message = message.replace(TELEGRAM_TOKEN, "[redacted]")
    return f"Telegram no confirmó el envío ({message})."


def send_telegram(message: str):
    if not TELEGRAM_TOKEN or not TELEGRAM_CHAT_ID:
        raise RuntimeError("Faltan TELEGRAM_TOKEN / TELEGRAM_CHAT_ID; no se puede enviar a Telegram.")
    url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage"
    payload = {"chat_id": TELEGRAM_CHAT_ID, "text": message, "parse_mode": "HTML"}
    last_error = None
    for attempt in range(3):
        try:
            response = _session.post(url, json=payload, timeout=10)
            if response.status_code == 429:
                try:
                    retry_after = int(response.json().get("parameters", {}).get("retry_after", 1))
                except (ValueError, TypeError, AttributeError):
                    retry_after = 1
                if attempt < 2:
                    time.sleep(min(max(retry_after, 1), 5))
                    continue
            response.raise_for_status()
            result = response.json()
            if not isinstance(result, dict) or result.get("ok") is not True:
                raise RuntimeError(_telegram_failure_message(response=response)) from None
            return
        except (requests.Timeout, requests.ConnectionError, requests.HTTPError) as exc:
            last_error = exc
            status_code = getattr(getattr(exc, "response", None), "status_code", None)
            if status_code is not None and status_code < 500 and status_code != 429:
                raise RuntimeError(_telegram_failure_message(exc)) from None
            if attempt < 2:
                time.sleep(1 + attempt)
        except requests.RequestException as exc:
            raise RuntimeError(_telegram_failure_message(exc)) from None
    if last_error:
        raise RuntimeError(_telegram_failure_message(last_error)) from None


# --------------------------- PROCESAMIENTO MULTITEMPORALIDAD ---------------------------

# ============================================================================
# NUEVA ARQUITECTURA INDEPENDIENTE (BitMan / Koncorde / ML RSI)
# ============================================================================
# Separa temporalidades, cierres de vela e histórico.
STATE_FILE = "state.json"
HISTORY_FILE = "signals_history.jsonl"

BITMAN_INTERVALS = ("1h", "4h", "1d", "1w")
KONCORDE_INTERVALS = ("1h", "4h", "1d", "1w")
ML_RSI_INTERVALS = ("15m", "1h")
INDICATOR_REVISION = "koncorde-html-media-yellow-union-rsi27-low-sma4-v3"

INTERVAL_MS = {
    "15m": 15 * 60 * 1000,
    "1h": 60 * 60 * 1000,
    "4h": 4 * 60 * 60 * 1000,
    "1d": 24 * 60 * 60 * 1000,
    "1w": 7 * 24 * 60 * 60 * 1000,
}
OUTCOME_HORIZONS_MS = {
    "1h": 60 * 60 * 1000,
    "3h": 3 * 60 * 60 * 1000,
    "6h": 6 * 60 * 60 * 1000,
    "12h": 12 * 60 * 60 * 1000,
    "24h": 24 * 60 * 60 * 1000,
}


def _utc_now_ms() -> int:
    return int(datetime.now(timezone.utc).timestamp() * 1000)


def _iso_utc(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).isoformat()


def _candle_id(row) -> str:
    return str(int(pd.Timestamp(row["close_time"]).timestamp() * 1000))


def split_closed_live(df: pd.DataFrame, interval: str):
    """Devuelve (cerradas, viva). Usa close_time de Binance, no el reloj local
    del runner, para no tratar una vela en formación como cerrada."""
    if df.empty:
        raise ValueError(f"Binance no devolvió velas para {interval}")
    now = pd.Timestamp.now(tz="UTC")
    closed_mask = df["close_time"] < now
    closed = df.loc[closed_mask].copy().reset_index(drop=True)
    live = df.loc[~closed_mask].copy().reset_index(drop=True)
    return closed, live


def _append_history(record: dict):
    """Append-only, con fsync para reducir el riesgo de perder eventos."""
    path = Path(HISTORY_FILE)
    path.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(record, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    with path.open("a", encoding="utf-8") as f:
        f.write(line + "\n")
        f.flush()
        os.fsync(f.fileno())



def _history_record_time_ms(record: dict) -> int | None:
    """Obtiene el instante del registro a partir de sus campos de fecha conocidos."""
    for key in (
        "event_time_ms", "observed_time_ms", "sent_time_ms",
        "detected_time_ms", "candle_time_ms", "target_time_ms", "timestamp_ms",
    ):
        value = record.get(key)
        if value is None or isinstance(value, bool):
            continue
        try:
            return int(float(value))
        except (TypeError, ValueError, OverflowError):
            continue

    for key in ("event_time_utc", "timestamp", "date", "created_at"):
        value = record.get(key)
        if value is None or value == "":
            continue
        if isinstance(value, str):
            text = value.strip()
            if not text:
                continue
            try:
                parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
                if parsed.tzinfo is None:
                    parsed = parsed.replace(tzinfo=timezone.utc)
                return int(parsed.timestamp() * 1000)
            except (ValueError, OverflowError):
                pass
        try:
            numeric = float(value)
            return int(numeric * 1000 if abs(numeric) < 100_000_000_000 else numeric)
        except (TypeError, ValueError, OverflowError):
            continue
    return None


def _prune_history(now_ms: int, retention_days: int = 30) -> int:
    """Conserva únicamente registros fechados dentro de la ventana acordada."""
    path = Path(HISTORY_FILE)
    cutoff_ms = now_ms - retention_days * 24 * 60 * 60 * 1000
    kept_lines = []
    removed = 0

    with path.open("r", encoding="utf-8") as history_file:
        for raw_line in history_file:
            line = raw_line.strip()
            if not line:
                removed += 1
                continue
            try:
                record = json.loads(line)
            except (json.JSONDecodeError, TypeError):
                removed += 1
                continue
            if not isinstance(record, dict):
                removed += 1
                continue
            record_time_ms = _history_record_time_ms(record)
            if record_time_ms is None or record_time_ms < cutoff_ms:
                removed += 1
                continue
            try:
                kept_lines.append(json.dumps(
                    record, ensure_ascii=False, separators=(",", ":"), allow_nan=False
                ))
            except (TypeError, ValueError):
                removed += 1

    if removed:
        fd, tmp_name = tempfile.mkstemp(
            prefix=f".{path.name}.", dir=str(path.parent), text=True
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as history_file:
                if kept_lines:
                    history_file.write("\n".join(kept_lines) + "\n")
                history_file.flush()
                os.fsync(history_file.fileno())
            os.replace(tmp_name, path)
        finally:
            if os.path.exists(tmp_name):
                os.remove(tmp_name)

    _append_history({
        "record_type": "history_retention",
        "event_time_ms": now_ms,
        "retention_days": retention_days,
        "kept_records": len(kept_lines),
        "removed_records": removed,
    })
    return removed


def _event_id(system: str, interval: str, kind: str, event_time_ms: int, signal: str) -> str:
    raw = f"{SYMBOL}|{system}|{interval}|{kind}|{event_time_ms}|{signal}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]


def _record_event(state: dict, *, system: str, interval: str, kind: str,
                  signal: str, price: float, event_time_ms: int,
                  status: str, indicators: dict | None = None,
                  telegram_sent: bool = False,
                  candle_time_ms: int | None = None) -> str:
    event_id = _event_id(system, interval, kind, event_time_ms, signal)
    seen = state.setdefault("history_event_ids", [])
    if event_id not in seen:
        record = {
            "record_type": "signal",
            "event_id": event_id,
            "symbol": SYMBOL,
            "system": system,
            "interval": interval,
            "kind": kind,
            "signal": signal,
            "status": status,
            "event_time_ms": int(event_time_ms),
            "event_time_utc": _iso_utc(int(event_time_ms)),
            "detected_time_ms": _utc_now_ms(),
            "sent_time_ms": _utc_now_ms() if telegram_sent else None,
            "candle_time_ms": int(candle_time_ms) if candle_time_ms is not None else None,
            "price": float(price),
            "telegram_sent": bool(telegram_sent),
            "indicators": indicators or {},
            "indicator_revision": state.get("indicator_revision"),
        }
        _append_history(record)
        seen.append(event_id)
        # Mantener state acotado: los IDs históricos completos permanecen en
        # JSONL; en state basta una ventana amplia para deduplicar reinicios.
        if len(seen) > 5000:
            del seen[:-5000]
    return event_id


def _safe_float(value):
    try:
        v = float(value)
        return v if np.isfinite(v) else None
    except (TypeError, ValueError):
        return None


def _track_outcomes(state: dict, now_ms: int):
    """Mide cada horizonte con el ultimo trade agregado hasta su hora objetivo."""
    events = state.setdefault("tracked_events", {})
    for event_id, item in list(events.items()):
        outcomes = item.setdefault("outcomes", {})
        event_time_ms = int(item.get("event_time_ms", 0))
        entry = _safe_float(item.get("price"))
        direction = item.get("direction")
        if entry is None or entry <= 0 or direction not in ("bullish", "bearish"):
            events.pop(event_id, None)
            continue
        for label, horizon_ms in OUTCOME_HORIZONS_MS.items():
            target_time_ms = event_time_ms + horizon_ms
            if label in outcomes or now_ms < target_time_ms:
                continue
            try:
                observed_price, observed_time_ms = _get_agg_trade_at_or_before(target_time_ms)
            except Exception as exc:
                print(
                    f"[RESULTADOS] No se pudo medir {label} para {event_id[:8]}: "
                    f"{type(exc).__name__}: {str(exc)[:250]}"
                )
                continue

            ret = (observed_price / entry - 1.0) * 100.0
            observation_delay_ms = target_time_ms - observed_time_ms
            outcome = {
                "record_type": "outcome",
                "event_id": event_id,
                "symbol": SYMBOL,
                "system": item["system"],
                "interval": item["interval"],
                "horizon": label,
                "target_time_ms": target_time_ms,
                "observed_time_ms": observed_time_ms,
                "observation_delay_ms": observation_delay_ms,
                "price_source": "binance_aggTrades",
                "observation_method": "last_agg_trade_at_or_before_target",
                "entry_price": entry,
                "observed_price": observed_price,
                "return_pct": round(ret, 6),
                "directional_success": (
                    ret > 0 if direction == "bullish"
                    else ret < 0 if direction == "bearish"
                    else None
                ),
            }
            _append_history(outcome)
            outcomes[label] = {
                "observed_time_ms": observed_time_ms,
                "observation_delay_ms": observation_delay_ms,
                "observed_price": observed_price,
                "return_pct": round(ret, 6),
            }
        if all(label in outcomes for label in OUTCOME_HORIZONS_MS):
            events.pop(event_id, None)






def _indicators_for_history(row):
    fields = ("close", "verde", "marron", "media", "xmf", "xrsi",
              "kon_html_xmf", "kon_html_verde", "kon_html_marron",
              "kon_html_azul", "kon_html_media",
              "boll_osc", "stoc", "oscp", "tsa_bullish",
              "adx", "di_plus", "di_minus", "ao", "ao_estado",
              "kon_val", "bbwp", "ml_rsi", "ml_long_s", "ml_mid_s", "ml_high_s", "ml_short_s",
              "ml_señal")
    result = {}
    for key in fields:
        if key in row.index:
            value = row[key]
            if isinstance(value, (np.bool_, bool)):
                result[key] = bool(value)
            elif isinstance(value, (str,)) or value is None:
                result[key] = value
            else:
                result[key] = _safe_float(value)
    return result




def _format_event_id(eid: str) -> str:
    return eid[:8].upper()


SIGNAL_ALERT_MAX_AGE_MS = 24 * 60 * 60 * 1000


def _send_or_queue(state: dict, message: str) -> bool:
    """Envía un aviso de señal; si no se puede, lo guarda para reintentarlo.

    Devuelve True solo si Telegram lo ha confirmado. Si ya hay señales en cola,
    el aviso nuevo se encola detrás para conservar el orden.
    """
    pending = state.get("pending_telegram_alerts")
    if not isinstance(pending, list):
        pending = []
    if not any(isinstance(a, dict) and a.get("context") == "signal" for a in pending):
        try:
            send_telegram(message)
            return True
        except Exception as exc:
            print(f"[TELEGRAM signal] [ERROR] {str(exc)[:500]}")
    now_ms = _utc_now_ms()
    event_id = f"signal:{now_ms}:{len(pending)}"
    pending.append({
        "event_id": event_id, "context": "signal", "created_ms": now_ms,
        "attempts": 0, "message": message,
    })
    state["pending_telegram_alerts"] = pending
    _append_history({
        "record_type": "telegram_alert_queued", "context": "signal",
        "event_id": event_id, "event_time_ms": now_ms,
    })
    return False


def _send_transition(system: str, interval: str, label: str, old: str,
                     new: str, row, indicators: dict, state: dict,
                     kind: str, status: str, event_ms: int | None = None,
                     direction: str | None = None):
    """Registra y envía una transición; el ID permite enlazar su resolución."""
    event_ms = int(event_ms or _utc_now_ms())
    price = float(row["close"])
    eid = _record_event(
        state, system=system, interval=interval, kind=kind,
        signal=str(new), price=price, event_time_ms=event_ms,
        status=status, indicators=indicators, telegram_sent=False,
        candle_time_ms=int(pd.Timestamp(row["close_time"]).timestamp() * 1000)
        if "close_time" in row.index else None,
    )
    upper_new = str(new).upper()
    icon = "🟢" if any(x in upper_new for x in ("COMPRAR", "VERDE", "ALZA", "ALCISTA")) else \
           "🔴" if any(x in upper_new for x in ("VENDER", "ROJO", "BAJA", "BAJISTA")) else "⚪"
    transition_title = (
        f"{str(new).upper()} · {status.upper()}"
        if system == "koncorde" else f"{status.upper()} · {old} → {icon} {new}"
    )
    block = (
        f"<b>{label} {SYMBOL} {interval.upper()}</b>\n"
        f"<b>{transition_title}</b>"
        + (f"\nPrecio en detección: <b>{price:.2f} USDT</b>" if system == "koncorde"
           else f"\nPrecio: <b>{price:.2f}</b>")
    )
    if system not in ("bitman", "koncorde", "ml_rsi"):
        block += (
            f"\nReferencia: {_iso_utc(event_ms)}"
            f"\nID: <code>{_format_event_id(eid)}</code>"
        )
    if indicators:
        hidden_ml_rsi_fields = {
            "RSI", "Umbral rojo", "Umbral verde",
            "Centroide medio", "Centroide superior",
        }
        visible_indicators = [
            (k, v) for k, v in indicators.items()
            if v is not None and not (
                system == "ml_rsi" and k in hidden_ml_rsi_fields
            )
        ]
        if visible_indicators:
            block += "\n" + "\n".join(
                (str(v) if k == "Tendencia" else
                 f"{k}: {v:.2f}" if isinstance(v, (float, np.floating)) else f"{k}: {v}")
                for k, v in visible_indicators
            )
    if _send_or_queue(state, block):
        _record_event(
            state, system=system, interval=interval, kind="telegram_sent",
            signal=f"{new}:{eid}", price=price, event_time_ms=event_ms,
            status=status, indicators={"source_event_id": eid}, telegram_sent=True,
        )

    # Registrar únicamente señales direccionales para el seguimiento posterior.
    if direction is None:
        upper = str(new).upper()
        if system == "bitman":
            direction = "bullish" if "COMPRAR" in upper else "bearish" if "VENDER" in upper else None
        elif system == "ml_rsi":
            direction = "bullish" if upper == "VERDE" else "bearish" if upper == "ROJO" else None
    if direction in ("bullish", "bearish"):
        state.setdefault("tracked_events", {}).setdefault(eid, {
            "system": system,
            "interval": interval,
            "event_time_ms": int(event_ms),
            "price": price,
            "direction": direction,
            "outcomes": {},
        })
    return eid


def _adx_interpretacion(adx_value, di_plus, di_minus) -> str:
    """Resume fuerza y dirección de la tendencia a partir de ADX/DI."""
    adx = _safe_float(adx_value)
    plus = _safe_float(di_plus)
    minus = _safe_float(di_minus)
    if adx is None or plus is None or minus is None:
        return "Tendencia: datos no disponibles"
    if adx >= 25:
        fuerza = "fuerte"
    elif adx >= 20:
        fuerza = "moderada"
    else:
        fuerza = "débil"
    if adx < 20:
        return "Tendencia débil: sin dirección clara."
    if plus > minus:
        direccion = "alcista"
    elif minus > plus:
        direccion = "bajista"
    else:
        direccion = "sin dirección definida"
    return f"Tendencia {fuerza}: {direccion}."


def _resolve_pending(system: str, interval: str, row, state: dict,
                     final_signal: str, valid: bool = True):
    """Resuelve una única candidatura pendiente cuando cierra su vela."""
    key = f"pending_{system}_{interval}"
    pending = state.get(key)
    candle = _candle_id(row)
    if not pending:
        return
    # Si la vela exacta está disponible, los identificadores deben coincidir.
    # Si no está disponible (valid=False), se cierra como NO VERIFICABLE
    # usando la última vela cerrada recuperable.
    if valid and pending.get("candle") != candle:
        return
    candidate = pending.get("candidate")
    if candidate:
        if candidate.get("invalidated") or (valid and final_signal != candidate.get("signal")):
            outcome = "INVALIDADA"
            detail = ("El evento provisional se revirtió antes del cierre o la línea verde "
                      "no terminó en la posición esperada respecto al área amarilla." if system == "koncorde" else
                      "La señal provisional dejó de cumplirse antes del cierre.")
        elif not valid:
            outcome = "NO VERIFICABLE"
            detail = ("No se pudo recuperar la vela exacta del candidato; "
                      "no es posible determinar si se mantuvo al cierre.")
        else:
            outcome = "CONFIRMADA"
            detail = ("La línea verde mantuvo la posición del evento respecto al área amarilla al cierre."
                      if system == "koncorde" else
                      "La señal se mantuvo al cierre." if system == "bitman" else
                      "El estado se mantuvo al cierre.")
        event_ms = int(pd.Timestamp(row["close_time"]).timestamp() * 1000)
        eid = candidate.get("event_id", "")
        if system == "koncorde":
            event_name = str(candidate.get("event", "evento")).capitalize()
            event_side = str(candidate.get("side", ""))
            if event_name.lower() == "entrada":
                description = f"Línea verde entra en el área amarilla {event_side}"
            elif event_name.lower() == "salida":
                description = f"Línea verde sale del área amarilla {event_side}"
            else:
                description = f"Evento de volumen {event_side}".strip()
            outcome_line = f"{description} · {outcome.lower()}"
        elif system == "bitman":
            outcome_line = f"Señal {candidate.get('signal', final_signal)} {outcome.lower()}"
        else:
            outcome_line = f"Señal {candidate.get('signal', final_signal)} {outcome.lower()}"
        if system == "koncorde":
            volatility = _volatilidad_resumen(row.get("bbwp"))
            ts_text = "alcista" if bool(row.get("tsa_bullish")) else "bajista"
            adx_text = _adx_interpretacion(
                row.get("adx"), row.get("di_plus"), row.get("di_minus")
            )
            block = (f"<b>KONCORDE {SYMBOL} {interval.upper()}</b>\n"
                     f"<b>{outcome_line}</b>\n"
                     f"Precio de cierre: <b>{float(row['close']):.2f} USDT</b>\n"
                     f"Volatilidad: {volatility}\nTS: {ts_text}\n{adx_text}")
        else:
            block = (
                f"<b>{system.upper()} {SYMBOL} {interval.upper()}</b>\n"
                f"<b>{outcome_line}</b>\n"
                f"{detail}\nPrecio de cierre: <b>{float(row['close']):.2f}</b>"
            )
        sent = _send_or_queue(state, block)
        _record_event(
            state, system=system, interval=interval, kind="candle_resolution",
            signal=outcome, price=float(row["close"]), event_time_ms=event_ms,
            status=outcome.lower().replace(" ", "_"),
            indicators={
                "source_event_id": eid,
                "final_signal": final_signal,
                **(_koncorde_audit_indicators(row) if system == "koncorde" else {}),
            },
            telegram_sent=sent,
        )
    state.pop(key, None)



def _pending_close_row(system: str, interval: str, df_closed: pd.DataFrame,
                       state: dict):
    """Busca la vela pendiente aunque el bot haya estado varias velas parado."""
    if df_closed.empty:
        return None, True
    pending = state.get(f"pending_{system}_{interval}")
    if not pending:
        return df_closed.iloc[-1], True
    target = str(pending.get("candle"))
    matches = df_closed[df_closed["close_time"].map(
        lambda value: str(int(pd.Timestamp(value).timestamp() * 1000)) == target
    )]
    if not matches.empty:
        return matches.iloc[-1], True
    latest = df_closed.iloc[-1]
    latest_id = int(pd.Timestamp(latest["close_time"]).timestamp() * 1000)
    if latest_id >= int(target):
        return latest, False
    return None, True

def _process_bitman(interval: str, df_live: pd.DataFrame, df_closed: pd.DataFrame,
                    state: dict):
    """BitMan intravela: avisa cambios una vez y resuelve al cierre."""
    if len(df_live) < 2:
        return
    row = df_live.iloc[-1]
    candle = _candle_id(row)
    key = f"pending_bitman_{interval}"
    last_key = f"bitman_live_signal_{interval}"
    previous = state.get(last_key)
    signal = str(row["veredicto"])

    # Resolver la vela anterior cuando aparece su cierre en los datos.
    if not df_closed.empty:
        pending_close, pending_valid = _pending_close_row("bitman", interval, df_closed, state)
        if pending_close is not None:
            _resolve_pending("bitman", interval, pending_close, state,
                            str(pending_close["veredicto"]), pending_valid)
        closed_row = df_closed.iloc[-1]
        closed_candle_key = f"bitman_last_closed_{interval}"
        if state.get(closed_candle_key) != _candle_id(closed_row):
            state[closed_candle_key] = _candle_id(closed_row)
            _record_event(
                state, system="bitman", interval=interval,
                kind="closed_bar_state", signal=str(closed_row["veredicto"]),
                price=float(closed_row["close"]),
                event_time_ms=int(pd.Timestamp(closed_row["close_time"]).timestamp()*1000),
                status="closed", indicators=_indicators_for_history(closed_row),
                telegram_sent=False,
            )

    if previous is None:
        state[last_key] = signal
        state[f"bitman_live_candle_{interval}"] = candle
        print(f"[BITMAN {interval}] Línea base: {signal}; sin aviso inicial.")
        return

    if state.get(f"bitman_live_candle_{interval}") != candle:
        state[f"bitman_live_candle_{interval}"] = candle
        # Al cambiar de vela, el estado previo sirve como referencia; no se
        # genera una transición artificial por el mero cambio de timestamp.

    if signal != previous:
        old_pending = state.get(key, {}).get("candidate")
        if signal == "ESPERAR":
            eid = old_pending.get("event_id", "") if old_pending else ""
            event_kind = "signal_withdrawn" if old_pending else "state_transition"
            title = "SEÑAL RETIRADA" if old_pending else "CAMBIO DE ESTADO"
            detail = (f"La señal provisional {old_pending.get('signal')} vuelve a ESPERAR."
                      if old_pending else f"El estado {previous} pasa a ESPERAR.")
            sent = _send_or_queue(
                state,
                f"<b>BITMAN {SYMBOL} {interval.upper()}</b>\n"
                f"<b>{title}</b> · {previous} → ESPERAR\n{detail}\n"
                f"Precio: <b>{float(row['close']):.2f}</b>"
            )
            _record_event(
                state, system="bitman", interval=interval, kind=event_kind,
                signal="ESPERAR", price=float(row["close"]), event_time_ms=_utc_now_ms(),
                status="withdrawn" if old_pending else "state_change",
                indicators={"source_event_id": eid or None}, telegram_sent=sent,
            )
            if old_pending:
                state[key]["candidate"] = None
        else:
            old = previous
            indicators = {
                "AO": _safe_float(row.get("ao")),
                "AO estado": str(row.get("ao_estado")),
                "Koncorde": _safe_float(row.get("kon_val")),
                "ADX": _safe_float(row.get("adx")),
                "BBWP": (bbwp_texto(row.get("bbwp")).replace("BBWP: ", "", 1)
                         if _safe_float(row.get("bbwp")) is not None else None),
            }
            eid = _send_transition(
                "bitman", interval, "BITMAN", old, signal, row, indicators,
                state, "intrabar_transition", "provisional",
            )
            if old_pending:
                _record_event(
                    state, system="bitman", interval=interval,
                    kind="candidate_superseded", signal=signal,
                    price=float(row["close"]), event_time_ms=_utc_now_ms(),
                    status="superseded", indicators={"previous_event_id": old_pending.get("event_id"),
                                                        "new_event_id": eid},
                    telegram_sent=False,
                )
            state[key] = {"candle": candle, "candidate": {
                "signal": signal, "event_id": eid, "detected_ms": _utc_now_ms()
            }}
        state[last_key] = signal

    # If the provisional state remains active, do not repeat it.
    if state.get(key, {}).get("candle") == candle and state[key].get("candidate"):
        state[key]["final_filter_count"] = 3 if signal == state[key]["candidate"].get("signal") else 0


def _process_koncorde(interval: str, df_live: pd.DataFrame, df_closed: pd.DataFrame,
                      state: dict):
    """Detecta entradas/salidas de la curva verde y del relleno del HTML."""
    if len(df_live) < 3:
        return

    row = df_live.iloc[-1]
    candle = _candle_id(row)
    key = f"pending_koncorde_{interval}"
    # La curva dibujada en verde es kon_html_media; el relleno amarillo agrupa
    # kon_html_verde, kon_html_marron y kon_html_azul desde la línea base.
    pos_key = f"koncorde_live_html_position_{interval}"

    current_position = _koncorde_estado_volumen(row)

    # Resolver la candidatura de la vela anterior al disponer de su cierre.
    if not df_closed.empty:
        pending_close, pending_valid = _pending_close_row("koncorde", interval, df_closed, state)
        if pending_close is not None:
            close_position = _koncorde_estado_volumen(pending_close)
            _resolve_pending(
                "koncorde", interval, pending_close, state,
                close_position, pending_valid and close_position != "sin_datos"
            )

        closed_row = df_closed.iloc[-1]
        closed_position = _koncorde_estado_volumen(closed_row)
        closed_key = f"koncorde_last_closed_{interval}"
        closed_id = _candle_id(closed_row)
        if state.get(closed_key) != closed_id:
            state[closed_key] = closed_id
            _record_event(
                state, system="koncorde", interval=interval,
                kind="closed_bar_volume_position", signal=closed_position,
                price=float(closed_row["close"]),
                event_time_ms=int(pd.Timestamp(closed_row["close_time"]).timestamp() * 1000),
                status="closed",
                indicators={
                    **_indicators_for_history(closed_row),
                    **_koncorde_audit_indicators(closed_row),
                },
                telegram_sent=False,
            )

    if current_position == "sin_datos":
        state.pop(pos_key, None)
        print(f"[KONCORDE {interval}] Curva HTML sin dato; se omite esta pasada.")
        return

    previous_position = state.get(pos_key)

    # Primera lectura: establecer referencia sin generar alerta.
    if previous_position is None:
        state[pos_key] = current_position
        # No se arrastra una candidatura antigua al iniciar una línea base nueva.
        state.pop(key, None)
        print(
            f"[KONCORDE {interval}] Línea base verde: "
            f"{current_position}; sin aviso inicial."
        )
        return

    # La zona amarilla reproduce la unión de los tres rellenos del HTML
    # (verde, marrón y azul) desde el nivel base cero. La curva seguida es media,
    # que es la serie que el HTML pinta en verde.

    # Una vela solo puede generar una candidatura de evento. La posición viva
    # puede oscilar alrededor del límite (especialmente si marrón se mueve) en
    # los ciclos de 5 minutos. Si la primera transición se revierte, se invalida
    # esa candidatura y no se permite una segunda entrada/salida en la misma
    # vela. Así evitamos avisos repetidos por el mismo vaivén intravela.
    pending = state.get(key)
    pending_candidate = (
        pending.get("candidate")
        if pending and pending.get("candle") == candle else None
    )
    if pending_candidate:
        if current_position != pending_candidate.get("signal") and not pending_candidate.get("invalidated"):
            pending_candidate["invalidated"] = True
            _record_event(
                state, system="koncorde", interval=interval,
                kind="candidate_invalidated",
                signal=f"reversion_{current_position}",
                price=float(row["close"]), event_time_ms=_utc_now_ms(),
                status="invalidated",
                indicators={
                    "previous_event_id": pending_candidate.get("event_id"),
                    "candidate_position": pending_candidate.get("signal"),
                    "current_position": current_position,
                    "reason": "La curva visual del HTML volvió al estado anterior antes del cierre.",
                },
                telegram_sent=False,
            )
        state[pos_key] = current_position
        return

    # Solo hay evento al cambiar entre dentro y fuera. Cambiar de fuera-arriba
    # a fuera-abajo sin pasar por dentro no genera entrada/salida.
    was_inside = previous_position == "dentro"
    is_inside = current_position == "dentro"
    if was_inside == is_inside:
        state[pos_key] = current_position
        return

    if not was_inside and is_inside:
        event_type = "entrada"
        side = "desde arriba" if previous_position == "fuera_arriba" else "desde abajo"
        direction = "baja" if previous_position == "fuera_arriba" else "alza"
        event_label = f"Línea verde entra en el área amarilla {side}"
    else:
        event_type = "salida"
        side = "por arriba" if current_position == "fuera_arriba" else "por abajo"
        direction = "alza" if current_position == "fuera_arriba" else "baja"
        event_label = f"Línea verde sale del área amarilla {side}"

    event_ms = _utc_now_ms()
    tsa_bullish = bool(row.get("tsa_bullish"))
    adx_value = _safe_float(row.get("adx"))
    di_plus = _safe_float(row.get("di_plus"))
    di_minus = _safe_float(row.get("di_minus"))
    ts_text = "alcista" if tsa_bullish else "bajista"
    adx_text = _adx_interpretacion(
        row.get("adx"), row.get("di_plus"), row.get("di_minus")
    )

    _record_event(
        state, system="koncorde", interval=interval, kind=f"intrabar_{event_type}",
        signal=f"{event_type}_{side.replace(' ', '_')}",
        price=float(row["close"]), event_time_ms=event_ms,
        status="candidate",
        indicators={
            **_indicators_for_history(row),
            **_koncorde_audit_indicators(row),
            "event": event_type,
            "side": side,
            "informative": {"ts": ts_text, "adx": adx_value,
                            "di_plus": di_plus, "di_minus": di_minus},
        },
        telegram_sent=False,
    )

    indicators = {
        "Volatilidad": _volatilidad_resumen(row.get("bbwp")),
        "TS": ts_text,
        "Tendencia": adx_text,
    }
    new_eid = _send_transition(
        "koncorde", interval, "KONCORDE", previous_position,
        event_label, row, indicators, state,
        f"intrabar_{event_type}", "provisional", event_ms,
        direction="bullish" if direction == "alza" else "bearish",
    )
    state[key] = {
        "candle": candle,
        "candidate": {
            # signal es el estado objetivo al cierre: dentro/fuera.
            "signal": current_position,
            "event": event_type,
            "side": side,
            "direction": direction,
            "event_id": new_eid,
            "detected_ms": event_ms,
        },
    }
    state[pos_key] = current_position


def _process_ml_rsi(interval: str, df_live: pd.DataFrame, df_closed: pd.DataFrame,
                    state: dict):
    if df_live.empty or len(df_live) < 5:
        return

    row = df_live.iloc[-1]
    signal = row.get("ml_señal")
    if signal not in ("verde", "rojo", "gris"):
        print(f"[ML RSI {interval}] Clasificación viva no disponible; se omite esta pasada.")
        return
    if any(_safe_float(row.get(name)) is None
           for name in ("ml_rsi", "ml_long_s", "ml_short_s", "close")):
        print(f"[ML RSI {interval}] Indicadores incompletos; se omite esta pasada.")
        return

    candle = _candle_id(row)
    key = f"pending_ml_rsi_{interval}"
    live_key = f"ml_rsi_live_signal_{interval}"
    gray_notified_key = f"ml_rsi_gray_notified_candle_{interval}"

    # Resolver la candidatura de la vela que realmente estaba pendiente.
    # Si el bot perdió varias ejecuciones, no se debe comparar una candidatura
    # antigua con la última vela cerrada de forma indiscriminada.
    if not df_closed.empty:
        pending_close, pending_valid = _pending_close_row(
            "ml_rsi", interval, df_closed, state
        )
        if (pending_close is not None and pending_valid
                and pending_close.get("ml_señal") not in ("verde", "rojo", "gris")):
            pending_id = _candle_id(pending_close)
            target_idx = next((
                i for i, close_time in enumerate(df_live["close_time"])
                if str(int(pd.Timestamp(close_time).timestamp() * 1000)) == pending_id
            ), None)
            if target_idx is not None:
                live_rsi = df_live["ml_rsi"].to_numpy(dtype=float)
                classification = _ml_rsi_classification(
                    live_rsi, target_idx,
                    window_start=max(0, len(live_rsi) - 1 - ML_RSI_MAX_DATA)
                )
                if classification is not None:
                    pending_close = pending_close.copy()
                    pending_close["ml_señal"] = classification["signal"]
                    pending_close["ml_short_s"] = classification["short"]
                    pending_close["ml_mid_s"] = classification["mid"]
                    pending_close["ml_high_s"] = classification["high"]
                    pending_close["ml_long_s"] = classification["high"]

        pending_item_before_resolve = state.get(key) or {}
        pending_for_resolved_candle = bool(
            pending_close is not None
            and pending_valid
            and pending_item_before_resolve.get("candle") == _candle_id(pending_close)
        )
        if pending_close is not None:
            closed_signal_value = pending_close.get("ml_señal")
            closed_signal = (
                str(closed_signal_value)
                if closed_signal_value in ("verde", "rojo", "gris") else None
            )
            _resolve_pending(
                "ml_rsi", interval, pending_close, state,
                closed_signal, pending_valid and closed_signal is not None
            )

        # Registrar la última vela cerrada una sola vez, con su clasificación
        # calculada usando exclusivamente el histórico disponible hasta ella.
        closed_row = df_closed.iloc[-1]
        closed_signal_value = closed_row.get("ml_señal")
        closed_signal = (
            str(closed_signal_value)
            if closed_signal_value in ("verde", "rojo", "gris") else None
        )
        closed_key = f"ml_rsi_last_closed_candle_{interval}"
        closed_candle = _candle_id(closed_row)
        if state.get(closed_key) != closed_candle:
            closed_state_key = f"ml_rsi_last_closed_signal_{interval}"
            previous_closed_signal = state.get(closed_state_key)
            pending_for_this_close = (
                pending_for_resolved_candle
                or state.get(gray_notified_key) == closed_candle
            )

            prior_signal = previous_closed_signal
            if prior_signal is None and len(df_closed) >= 2:
                prior_value = df_closed.iloc[-2].get("ml_señal")
                if prior_value in ("verde", "rojo", "gris"):
                    prior_signal = str(prior_value)

            if (prior_signal in ("verde", "rojo")
                    and closed_signal == "gris"
                    and not pending_for_this_close):
                closed_alert_sent = _send_or_queue(
                    state,
                    f"<b>ML RSI {SYMBOL} {interval.upper()}</b>\n"
                    f"<b>CAMBIO DE ESTADO A GRIS</b> · "
                    f"{prior_signal.upper()} → GRIS\n"
                    f"Precio de cierre: <b>{float(closed_row['close']):.2f}</b>"
                )
            else:
                closed_alert_sent = False

            if closed_signal in ("verde", "rojo", "gris"):
                state[closed_state_key] = closed_signal

            _record_event(
                state, system="ml_rsi", interval=interval,
                kind="closed_bar_classification",
                signal=closed_signal or "sin_clasificar",
                price=float(closed_row["close"]),
                event_time_ms=int(pd.Timestamp(closed_row["close_time"]).timestamp()*1000),
                status="closed" if closed_signal else "classification_unavailable",
                indicators=_indicators_for_history(closed_row),
                telegram_sent=closed_alert_sent,
            )
            state[closed_key] = closed_candle
            print(
                f"[ML RSI {interval}] Vela cerrada {_iso_utc(int(pd.Timestamp(closed_row['close_time']).timestamp()*1000))}: "
                f"{closed_signal or 'SIN CLASIFICAR'} · "
                f"RSI={_safe_float(closed_row.get('ml_rsi'))} · "
                f"umbral_rojo={_safe_float(closed_row.get('ml_short_s'))} · "
                f"umbral_verde={_safe_float(closed_row.get('ml_long_s'))}"
            )

    print(
        f"[ML RSI {interval}] Vela viva: {signal.upper()} · "
        f"RSI={_safe_float(row.get('ml_rsi')):.2f} · "
        f"umbral_rojo={_safe_float(row.get('ml_short_s')):.2f} · "
        f"umbral_verde={_safe_float(row.get('ml_long_s')):.2f}"
    )

    previous = state.get(live_key)
    if previous is None:
        # Una migración de fórmulas usa esta primera lectura solo como línea base.
        suppress_initial = bool(state.pop(f"ml_rsi_suppress_initial_{interval}", False))
        if signal in ("verde", "rojo") and not suppress_initial:
            event_ms = _utc_now_ms()
            indicators = {
                "RSI": _safe_float(row.get("ml_rsi")),
                "Umbral rojo": _safe_float(row.get("ml_short_s")),
                "Umbral verde": _safe_float(row.get("ml_long_s")),
                "Centroide medio": _safe_float(row.get("ml_mid_s")),
                "Centroide superior": _safe_float(row.get("ml_high_s")),
            }
            eid = _send_transition(
                "ml_rsi", interval, "ML RSI", "INICIO",
                signal.upper(), row, indicators, state,
                "initial_classification", "provisional", event_ms,
            )
            state[key] = {"candle": candle, "candidate": {
                "signal": signal, "event_id": eid, "detected_ms": event_ms
            }}
        state[live_key] = signal
        return

    if previous != signal:
        event_ms = _utc_now_ms()
        if signal in ("verde", "rojo"):
            indicators = {
                "RSI": _safe_float(row.get("ml_rsi")),
                "Umbral rojo": _safe_float(row.get("ml_short_s")),
                "Umbral verde": _safe_float(row.get("ml_long_s")),
                "Centroide medio": _safe_float(row.get("ml_mid_s")),
                "Centroide superior": _safe_float(row.get("ml_high_s")),
            }
            eid = _send_transition(
                "ml_rsi", interval, "ML RSI", previous,
                signal.upper(), row, indicators, state,
                "intrabar_transition", "provisional", event_ms,
            )
            previous_candidate = state.get(key, {}).get("candidate")
            if previous_candidate:
                _record_event(
                    state, system="ml_rsi", interval=interval,
                    kind="candidate_superseded", signal=signal,
                    price=float(row["close"]), event_time_ms=event_ms,
                    status="superseded", indicators={
                        "previous_event_id": previous_candidate.get("event_id"),
                        "new_event_id": eid,
                    }, telegram_sent=False,
                )
            state[key] = {"candle": candle, "candidate": {
                "signal": signal, "event_id": eid, "detected_ms": event_ms
            }}
        elif signal == "gris":
            pending = state.get(key, {}).get("candidate")
            eid = pending.get("event_id", "") if pending else ""
            indicators = {
                "RSI": _safe_float(row.get("ml_rsi")),
                "Umbral rojo": _safe_float(row.get("ml_short_s")),
                "Umbral verde": _safe_float(row.get("ml_long_s")),
                "source_event_id": eid or None,
                "previous_signal": previous,
                "new_signal": "gris",
            }

            # El cambio a gris también es un cambio de estado que el usuario
            # debe recibir, aunque no exista una candidatura provisional activa.
            # Si había candidatura, se retira; en cualquier caso se notifica.
            message_type = (
                "SEÑAL PROVISIONAL RETIRADA" if pending
                else "CAMBIO DE ESTADO"
            )
            sent = _send_or_queue(
                state,
                f"<b>ML RSI {SYMBOL} {interval.upper()}</b>\n"
                f"<b>{message_type}</b> · {previous} → GRIS\n"
                f"Precio: <b>{float(row['close']):.2f}</b>"
            )
            state[gray_notified_key] = candle
            if pending:
                state[key]["candidate"] = None

            _record_event(
                state, system="ml_rsi", interval=interval,
                kind="signal_withdrawn" if pending else "neutral_state_change",
                signal="gris", price=float(row["close"]), event_time_ms=event_ms,
                status="withdrawn" if pending else "neutral",
                indicators=indicators, telegram_sent=sent,
            )
        state[live_key] = signal


def _log_data_error(state: dict, interval: str, exc: Exception, now_ms: int):
    key = f"data_error_{interval}"
    item = state.get(key, {})
    first_ms = item.get("first_ms", now_ms)
    count = int(item.get("count", 0)) + 1
    alert_sent = bool(item.get("telegram_alert_sent", False))
    state[key] = {
        "first_ms": first_ms, "last_ms": now_ms, "count": count,
        "message": str(exc)[:500], "telegram_alert_sent": alert_sent,
    }
    _append_history({
        "record_type": "data_error", "symbol": SYMBOL, "interval": interval,
        "event_time_ms": now_ms, "message": str(exc)[:500], "consecutive_count": count,
    })
    if count >= 3 and not alert_sent:
        event_id = f"data_error:{interval}:{first_ms}"
        pending = state.get("pending_telegram_alerts", [])
        if not isinstance(pending, list):
            pending = []
        if not any(
            isinstance(alert, dict) and alert.get("event_id") == event_id
            for alert in pending
        ):
            pending.append({
                "event_id": event_id,
                "context": "data_error",
                "interval": interval,
                "first_ms": first_ms,
                "created_ms": now_ms,
                "attempts": 0,
                "message": (
                    f"<b>AVISO DE DATOS · {SYMBOL} {interval.upper()}</b>\n"
                    "Tres ciclos consecutivos sin datos válidos. "
                    "Se omiten señales de esta temporalidad.\n"
                    f"Error: {str(exc)[:300]}"
                ),
            })
            _append_history({
                "record_type": "telegram_alert_queued", "context": "data_error",
                "event_id": event_id, "interval": interval, "event_time_ms": now_ms,
            })
        state["pending_telegram_alerts"] = pending


def _flush_pending_telegram_alerts(state: dict, now_ms: int):
    pending = state.get("pending_telegram_alerts", [])
    if not isinstance(pending, list) or not pending:
        return

    remaining = []
    signal_blocked = False
    for alert in pending:
        if not isinstance(alert, dict) or not alert.get("message"):
            continue
        context = str(alert.get("context", "unknown"))
        message = str(alert["message"])
        if context == "signal":
            created_ms = int(alert.get("created_ms", now_ms))
            if now_ms - created_ms > SIGNAL_ALERT_MAX_AGE_MS:
                _append_history({
                    "record_type": "telegram_alert_expired", "context": context,
                    "event_id": alert.get("event_id"), "event_time_ms": now_ms,
                })
                continue
            if signal_blocked:
                remaining.append(alert)
                continue
            if alert.get("attempts") or now_ms - created_ms > 2 * 60 * 1000:
                message = f"⏱ Aviso retrasado, generado {_iso_utc(created_ms)}\n{message}"
        try:
            send_telegram(message)
        except Exception as exc:
            try:
                attempts = int(alert.get("attempts", 0)) + 1
            except (TypeError, ValueError):
                attempts = 1
            alert["attempts"] = attempts
            alert["last_attempt_ms"] = now_ms
            error_message = str(exc)
            if TELEGRAM_TOKEN:
                error_message = error_message.replace(TELEGRAM_TOKEN, "[redacted]")
            _append_history({
                "record_type": "telegram_delivery_error", "context": context,
                "event_id": alert.get("event_id"), "event_time_ms": now_ms,
                "attempt": attempts, "message": error_message[:500],
            })
            print(f"[TELEGRAM {context}] [ERROR] {error_message[:500]}")
            remaining.append(alert)
            signal_blocked = signal_blocked or context == "signal"
        else:
            _append_history({
                "record_type": "telegram_delivery", "context": context,
                "event_id": alert.get("event_id"), "event_time_ms": now_ms,
                "status": "sent", "attempt": int(alert.get("attempts", 0)) + 1,
            })
            if context == "data_error":
                interval = alert.get("interval")
                data_error = state.get(f"data_error_{interval}")
                if (isinstance(data_error, dict)
                        and str(data_error.get("first_ms")) == str(alert.get("first_ms"))):
                    data_error["telegram_alert_sent"] = True

    if remaining:
        state["pending_telegram_alerts"] = remaining
    else:
        state.pop("pending_telegram_alerts", None)


def _clear_data_error(state: dict, interval: str):
    key = f"data_error_{interval}"
    item = state.pop(key, None)
    if item:
        now_ms = _utc_now_ms()
        _append_history({
            "record_type": "data_recovery", "interval": interval,
            "event_time_ms": now_ms, "first_error_ms": item.get("first_ms"),
            "last_error_ms": item.get("last_ms"),
            "duration_ms": now_ms - int(item.get("first_ms", now_ms)),
            "failed_cycles": item.get("count", 0),
        })


def _volatilidad_resumen(value) -> str:
    """Etiqueta informativa del BBWP sin intervenir en las señales."""
    value = _safe_float(value)
    if value is None:
        return "sin dato"
    if value <= 2:
        label = "compresión extrema"
    elif value < 25:
        label = "baja"
    elif value < 75:
        label = "normal"
    elif value < 98:
        label = "alta"
    else:
        label = "extrema"
    return f"{label} ({value:.0f}%)"


def _bitman_resumen(interval: str, item: dict, state: dict) -> str:
    df = item["live"]
    row = df.iloc[-1]
    previous_row = df.iloc[-2]
    signal = str(row["veredicto"])
    ao_state = str(row.get("ao_estado") or "sin clasificar")
    ao_labels = {
        "alcista": "impulso alcista",
        "retroceso_alcista": "retroceso alcista",
        "bajista": "impulso bajista",
        "retroceso_bajista": "retroceso bajista",
    }
    ao_text = ao_labels.get(ao_state, ao_state.replace("_", " "))
    adx_rising = float(row["adx"]) > float(previous_row["adx"])
    kon_value = float(row["kon_val"])
    previous_kon = float(previous_row["kon_val"])

    if previous_kon <= 0 < kon_value:
        kon_state = "valor Koncorde cruza a positivo"
    elif previous_kon >= 0 > kon_value:
        kon_state = "valor Koncorde cruza a negativo"
    elif kon_value > 0:
        kon_state = "valor Koncorde positivo"
    elif kon_value < 0:
        kon_state = "valor Koncorde negativo"
    else:
        kon_state = "valor Koncorde neutro"

    if signal == "ESPERAR":
        wait_reason = motivo_espera({**dict(row), "_adx_subiendo": adx_rising})
        if not adx_rising:
            components = [wait_reason, f"AO {ao_text}", kon_state]
        elif ao_state in ("retroceso_alcista", "retroceso_bajista"):
            components = [wait_reason, "ADX subiendo", kon_state]
        elif (ao_state == "alcista" and kon_value <= 0) or (
            ao_state == "bajista" and kon_value >= 0
        ):
            components = [f"{wait_reason} ({kon_state})", "ADX subiendo"]
        else:
            components = [
                wait_reason, f"AO {ao_text}",
                f"ADX {'subiendo' if adx_rising else 'sin subir'}", kon_state,
            ]
        icon = "⚪"
    else:
        components = [
            f"AO {ao_text}",
            f"ADX {'subiendo' if adx_rising else 'sin subir'}",
            kon_state,
        ]
        icon = "🟢" if signal == "COMPRAR" else "🔴"

    pending = state.get(f"pending_bitman_{interval}", {}).get("candidate")
    if pending:
        components.append(f"provisional: {pending.get('signal', 'sin detalle')}")

    return (
        f"{interval.upper()}: {icon} <b>{signal}</b> · "
        + " · ".join(components)
        + f" · Volatilidad {_volatilidad_resumen(row.get('bbwp'))}"
    )



def _koncorde_estado_volumen(row) -> str:
    """Clasifica la curva que el HTML pinta en verde respecto al relleno amarillo."""
    linea_verde = _safe_float(row.get("kon_html_media"))
    if linea_verde is None:
        return "sin_datos"

    area_series = [0.0]
    for name in ("kon_html_verde", "kon_html_marron", "kon_html_azul"):
        value = _safe_float(row.get(name))
        if value is not None:
            area_series.append(value)

    lower, upper = min(area_series), max(area_series)
    if lower <= linea_verde <= upper:
        return "dentro"
    return "fuera_arriba" if linea_verde > upper else "fuera_abajo"


def _koncorde_posicion_volumen(row) -> str:
    """Devuelve la posición de la curva verde del HTML respecto al relleno amarillo."""
    state = _koncorde_estado_volumen(row)
    return {
        "dentro": "dentro del área amarilla",
        "fuera_arriba": "fuera por arriba del área amarilla",
        "fuera_abajo": "fuera por abajo del área amarilla",
        "sin_datos": "curva verde sin dato",
    }[state]


def _koncorde_audit_indicators(row) -> dict:
    """Guarda la geometría del relleno HTML usada para el aviso."""
    linea_verde = _safe_float(row.get("kon_html_media"))
    html_verde = _safe_float(row.get("kon_html_verde"))
    html_marron = _safe_float(row.get("kon_html_marron"))
    html_azul = _safe_float(row.get("kon_html_azul"))
    position = _koncorde_posicion_volumen(row)
    area_series = [0.0] + [
        value for value in (html_verde, html_marron, html_azul)
        if value is not None
    ]
    return {
        "green_line_value": linea_verde,
        "green_line_source": "HTML media (curva dibujada en verde)",
        "green_line_volume_position": position,
        "green_line_inside_yellow_area": position == "dentro del área amarilla",
        "yellow_area_lower": min(area_series),
        "yellow_area_upper": max(area_series),
        "html_kon_verde": html_verde,
        "html_kon_marron": html_marron,
        "html_kon_azul": html_azul,
        "html_kon_media": linea_verde,
        "marron": _safe_float(row.get("marron")),
        "verde": _safe_float(row.get("verde")),
        "media": _safe_float(row.get("media")),
    }


def _koncorde_resumen(interval: str, item: dict, state: dict) -> str:
    row = item["live"].iloc[-1]
    try:
        position = _koncorde_posicion_volumen(row)
    except (ValueError, TypeError):
        position = "curva verde sin dato"
    event_text = position
    ts_text = "alcista" if bool(row.get("tsa_bullish")) else "bajista"
    return f"{interval.upper()}: <b>{event_text}</b> · TS {ts_text}"



def _send_daily_summary(state: dict, now_ms: int, market: dict, current_price: float | None):
    """Envía a las 08:00 una fotografía compacta de los estados actuales."""
    madrid = ZoneInfo("Europe/Madrid")
    now = datetime.fromtimestamp(now_ms / 1000, tz=timezone.utc).astimezone(madrid)
    if now.hour < 8:
        return
    day_key = now.date().isoformat()
    if state.get("daily_summary_sent") == day_key:
        return

    price_text = (f"{current_price:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".") + " USDT") if current_price is not None else "no disponible"
    lines = [
        f"<b>ESTADO ACTUAL · {SYMBOL}</b> · Precio: <b>{price_text}</b>",
        "",
        "<b>BITMAN · ESTADO Y MOTIVO</b>",
    ]
    for interval in BITMAN_INTERVALS:
        item = market.get(interval)
        if item is None:
            lines.append(f"{interval.upper()}: ⚠️ sin datos válidos en este ciclo")
        else:
            lines.append(_bitman_resumen(interval, item, state))

    lines.extend(["", "<b>KONCORDE · EVENTO Y TS</b>"])
    for interval in KONCORDE_INTERVALS:
        item = market.get(interval)
        if item is None:
            lines.append(f"{interval.upper()}: ⚠️ sin datos válidos en este ciclo")
        else:
            lines.append(_koncorde_resumen(interval, item, state))

    lines.extend(["", "<b>ML RSI</b>"])
    for interval in ML_RSI_INTERVALS:
        item = market.get(interval)
        if item is None or item.get("ml_live") is None or item["ml_live"].empty:
            lines.append(f"{interval.upper()}: ⚠️ sin datos válidos en este ciclo")
            continue
        row = item["ml_live"].iloc[-1]
        signal = str(row.get("ml_señal", "sin clasificación"))
        icon = "🟢" if signal == "verde" else "🔴" if signal == "rojo" else "⚪"
        candidate = state.get(f"pending_ml_rsi_{interval}", {}).get("candidate")
        suffix = f" · provisional pendiente: {candidate.get('signal')}" if candidate else ""
        lines.append(f"{interval.upper()}: {icon} <b>{signal.upper()}</b>{suffix}")

    send_telegram("\n".join(lines))
    state["daily_summary_sent"] = day_key
    _append_history({
        "record_type": "daily_status_snapshot_sent", "event_time_ms": now_ms,
        "day": day_key,
        "snapshot": {"market_intervals": sorted(market.keys()),
                     "price": current_price},
    })


def _migrate_indicator_state(state: dict, now_ms: int):
    """Rebasa una sola vez las señales dependientes de fórmulas corregidas."""
    previous_revision = state.get("indicator_revision")
    if previous_revision == INDICATOR_REVISION:
        return

    discarded = []

    def discard_pending(system: str, interval: str):
        key = f"pending_{system}_{interval}"
        pending = state.pop(key, None)
        if not pending:
            return
        candidate = pending.get("candidate") or {}
        _append_history({
            "record_type": "indicator_rebase",
            "system": system,
            "interval": interval,
            "event_time_ms": int(now_ms),
            "previous_revision": previous_revision,
            "indicator_revision": INDICATOR_REVISION,
            "result": "NO VERIFICABLE",
            "reason": "La fórmula del indicador cambió antes de poder resolver la vela pendiente.",
            "pending_candle": pending.get("candle"),
            "previous_event_id": candidate.get("event_id"),
            "candidate_signal": candidate.get("signal"),
            "candidate_invalidated": bool(candidate.get("invalidated")),
        })
        discarded.append({
            "system": system,
            "interval": interval,
            "event_id": candidate.get("event_id"),
        })

    # Un cambio exclusivo de Koncorde vuelve a baselinar sus alertas sin
    # reiniciar BitMan ni ML RSI. El cambio RSI anterior conserva el flujo propio.
    rsi_only_migration = (
        previous_revision == "koncorde-verde-backquant-rsi14-close-ema4-v1"
    )
    koncorde_html_only_migration = (
        previous_revision == "koncorde-verde-backquant-rsi27-low-sma4-v2"
    )
    if not rsi_only_migration and not koncorde_html_only_migration:
        for interval in BITMAN_INTERVALS:
            discard_pending("bitman", interval)
            state.pop(f"bitman_live_signal_{interval}", None)
            state.pop(f"bitman_live_candle_{interval}", None)
            state.pop(f"bitman_last_signal_{interval}", None)

    if not rsi_only_migration:
        for interval in KONCORDE_INTERVALS:
            discard_pending("koncorde", interval)
            for key in list(state):
                if (key.startswith("koncorde_live_")
                        and key.endswith(f"_{interval}")
                        and "position" in key):
                    state.pop(key, None)
            state.pop(f"koncorde_live_marron_sign_{interval}", None)

    if not koncorde_html_only_migration:
        for interval in ML_RSI_INTERVALS:
            had_ml_baseline = any(
                key in state for key in (
                    f"ml_rsi_live_signal_{interval}",
                    f"ml_rsi_last_closed_signal_{interval}",
                    f"ml_rsi_last_closed_candle_{interval}",
                    f"pending_ml_rsi_{interval}",
                )
            )
            discard_pending("ml_rsi", interval)
            state.pop(f"ml_rsi_live_signal_{interval}", None)
            state.pop(f"ml_rsi_last_closed_signal_{interval}", None)
            state.pop(f"ml_rsi_gray_notified_candle_{interval}", None)
            if previous_revision is not None or had_ml_baseline:
                state[f"ml_rsi_suppress_initial_{interval}"] = True
            else:
                state.pop(f"ml_rsi_suppress_initial_{interval}", None)

    # Se conservan history_event_ids y tracked_events: la migración rebasa
    # las referencias de señal, no borra el historial ni sus resultados.
    state["indicator_revision"] = INDICATOR_REVISION
    _append_history({
        "record_type": "indicator_revision",
        "event_time_ms": int(now_ms),
        "previous_revision": previous_revision,
        "indicator_revision": INDICATOR_REVISION,
        "discarded_pending": discarded,
        "rebase_scope": (
            "koncorde" if koncorde_html_only_migration
            else "ml_rsi" if rsi_only_migration
            else "all_indicators"
        ),
        "tracked_events_preserved": True,
    })


def main():
    state = load_state()
    Path(HISTORY_FILE).touch(exist_ok=True)
    now_ms = _utc_now_ms()
    retention_day = datetime.fromtimestamp(
        now_ms / 1000, tz=timezone.utc
    ).date().isoformat()
    if state.get("history_retention_day") != retention_day:
        removed = _prune_history(now_ms, retention_days=30)
        state["history_retention_day"] = retention_day
        print(f"[HISTORY] Retención de 30 días; eliminados: {removed}")
    _restore_history_event_ids(state)
    _migrate_indicator_state(state, now_ms)
    previous_cycle = state.get("last_cycle_ms")
    if previous_cycle is not None and now_ms - int(previous_cycle) > 10 * 60 * 1000:
        _append_history({
            "record_type": "interruption", "event_time_ms": now_ms,
            "gap_start_ms": int(previous_cycle),
            "gap_duration_ms": now_ms - int(previous_cycle),
        })
    state["last_cycle_ms"] = now_ms
    _append_history({"record_type": "bot_cycle", "event_time_ms": now_ms})
    current_price = None
    required = sorted(set(BITMAN_INTERVALS + KONCORDE_INTERVALS + ML_RSI_INTERVALS),
                      key=lambda x: INTERVAL_MS[x])
    market = {}

    for interval in required:
        try:
            fetch_limit = ML_RSI_FETCH_LIMIT if interval in ML_RSI_INTERVALS else MARKET_LOOKBACK
            raw = get_klines(interval=interval, limit=fetch_limit)
            closed_raw, live_raw = split_closed_live(raw, interval)
            if len(closed_raw) < 100:
                raise ValueError(f"Solo {len(closed_raw)} velas cerradas válidas")
            # Indicadores calculados sobre la misma serie que incluye la vela viva.
            combined = pd.concat([closed_raw, live_raw], ignore_index=True) if not live_raw.empty else closed_raw.copy()
            df_all = compute_koncorde(combined.copy())
            df_all = compute_koncorde_html_visual(df_all, copy=False)
            df_all = compute_trend_speed(df_all)
            df_all = compute_adx(df_all)
            df_all = compute_veredicto(df_all)
            required_values = ["close", "verde", "marron", "media", "tsa_bullish", "adx",
                               "di_plus", "di_minus", "ao", "kon_val", "bbwp", "veredicto"]
            last_values = df_all.iloc[-1]
            invalid = [name for name in required_values
                       if name not in last_values.index or
                       (name != "veredicto" and pd.isna(last_values[name]))]
            if invalid:
                raise ValueError("Indicadores incompletos en última vela: " + ", ".join(invalid))
            # La clasificación ML RSI usa el histórico largo original, también con la viva.
            df_ml_all = compute_ml_rsi(combined.copy()) if interval in ML_RSI_INTERVALS else None
            n_closed = len(closed_raw)
            df_closed = df_all.iloc[:n_closed].copy().reset_index(drop=True)
            df_live = df_all.copy().reset_index(drop=True)
            df_ml_closed = None
            df_ml_live = None
            if df_ml_all is not None:
                df_ml_closed = df_ml_all.iloc[:n_closed].copy().reset_index(drop=True)
                df_ml_live = df_ml_all.copy().reset_index(drop=True)
            market[interval] = {"closed": df_closed, "live": df_live,
                                "ml_closed": df_ml_closed, "ml_live": df_ml_live}
            state[f"last_data_ok_{interval}"] = now_ms
            _clear_data_error(state, interval)
            if interval == "1h":
                current_price = float((live_raw if not live_raw.empty else closed_raw).iloc[-1]["close"])
        except Exception as exc:
            print(f"[{interval}] [ERROR] No se procesa esta temporalidad: {exc}")
            _log_data_error(state, interval, exc, now_ms)

    for interval in BITMAN_INTERVALS:
        if interval in market:
            try:
                _process_bitman(interval, market[interval]["live"], market[interval]["closed"], state)
            except Exception as exc:
                print(f"[BITMAN {interval}] [ERROR] {exc}")
                _append_history({"record_type": "processing_error", "system": "bitman",
                                 "interval": interval, "event_time_ms": _utc_now_ms(), "message": str(exc)[:500]})

    for interval in KONCORDE_INTERVALS:
        if interval in market:
            try:
                _process_koncorde(interval, market[interval]["live"], market[interval]["closed"], state)
            except Exception as exc:
                print(f"[KONCORDE {interval}] [ERROR] {exc}")
                _append_history({"record_type": "processing_error", "system": "koncorde",
                                 "interval": interval, "event_time_ms": _utc_now_ms(), "message": str(exc)[:500]})

    for interval in ML_RSI_INTERVALS:
        if interval in market:
            try:
                _process_ml_rsi(interval, market[interval]["ml_live"],
                                market[interval]["ml_closed"], state)
            except Exception as exc:
                print(f"[ML RSI {interval}] [ERROR] {exc}")
                _append_history({"record_type": "processing_error", "system": "ml_rsi",
                                 "interval": interval, "event_time_ms": _utc_now_ms(), "message": str(exc)[:500]})

    _track_outcomes(state, now_ms)
    _flush_pending_telegram_alerts(state, now_ms)
    try:
        _send_daily_summary(state, now_ms, market, current_price)
    except Exception as exc:
        error_message = str(exc)
        if TELEGRAM_TOKEN:
            error_message = error_message.replace(TELEGRAM_TOKEN, "[redacted]")
        print(f"[RESUMEN DIARIO] [ERROR] {error_message[:500]}")
        _append_history({
            "record_type": "telegram_delivery_error", "context": "daily_summary",
            "event_time_ms": _utc_now_ms(), "message": error_message[:500],
        })
    save_state(state)


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        print(f"[ERROR FATAL] {e}")
        sys.exit(1)
