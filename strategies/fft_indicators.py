"""
Pure indicator functions for FFT + VMA + Aroon strategy.
No side effects — pure numpy/pandas. Safe to unit-test independently.
"""

from __future__ import annotations

import numpy as np


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def ohlc4(open_: np.ndarray, high: np.ndarray,
          low: np.ndarray, close: np.ndarray) -> np.ndarray:
    """Return element-wise (open + high + low + close) / 4."""
    return (open_ + high + low + close) / 4.0


# ---------------------------------------------------------------------------
# FFT band-pass filter
# ---------------------------------------------------------------------------

def fft_band_pass(series: np.ndarray, n: int,
                  n_first: int, n_last: int,
                  standardize: bool) -> float:
    """
    Pine FFT band-pass filter (vovas_stuff lines 137-178).

    Parameters
    ----------
    series      : source array. The last *n* elements are used.
    n           : window size (must be a power of 2).
    n_first     : lowest allowed frequency component index.
    n_last      : highest allowed frequency component index.
    standardize : if True, subtract mean and divide by std before FFT.

    Returns
    -------
    real(ifft(filtered))[-1] — the last value of the reconstructed series.
    Returns 0.0 when n < 2 or (standardize and std == 0).
    """
    if n < 2 or len(series) < n:
        return 0.0

    # Take the last n points (Pine collects src[0]..src[N-1] where [0] = current)
    window = series[-n:].astype(np.float64)

    if standardize:
        mu = window.mean()
        sigma = window.std()
        if sigma == 0.0:
            return 0.0
        window = (window - mu) / sigma

    # Forward FFT
    freq = np.fft.fft(window)

    # Clamp n_first / n_last to valid range
    n_first = int(min(max(n_first, 0), n_last, n // 2))
    n_last = int(min(n_last, n // 2))

    # Build band-pass mask: keep components [n_first..n_last] and mirrors
    filt = np.zeros(n, dtype=complex)
    for i in range(n_first, n_last + 1):
        filt[i] = freq[i]
        if i != 0:
            filt[n - i] = freq[n - i]

    # Inverse FFT → real part
    result = np.fft.ifft(filt).real

    # Pine's dat_re_filt[0] is the *current* (last) bar value because Pine
    # fills the array as src[0]=current, src[1]=prev, … so index 0 maps to
    # the most recent bar. In our numpy array the most recent bar is at [-1].
    return float(result[-1])


# ---------------------------------------------------------------------------
# Variable Moving Average (LazyBear)
# ---------------------------------------------------------------------------

def vma_lazybear_series(close: np.ndarray,
                         length: int) -> tuple[np.ndarray, np.ndarray]:
    """
    LazyBear's Variable Moving Average (vovas_stuff lines 226-253).

    Parameters
    ----------
    close  : close-price array (dtype float64).
    length : VMA length (smoothing period).

    Returns
    -------
    (vma_values, vma_colors)
    vma_colors: int array where 1 = green, -1 = red, 0 = blue.
    Both arrays have length == len(close).
    """
    n = len(close)
    vma_values = np.zeros(n, dtype=np.float64)
    vma_colors = np.zeros(n, dtype=np.int8)

    if n == 0 or length <= 0:
        return vma_values, vma_colors

    k = 1.0 / length

    # Initialise recursive state
    pdmS = mdmS = pdiS = mdiS = iS = 0.0
    vma = float(close[0])
    vma_values[0] = vma
    vma_colors[0] = 0  # blue (no previous bar)

    # Rolling buffer for iS to compute highest/lowest over *length* bars
    iS_buf: list[float] = [0.0]

    for i in range(1, n):
        pdm = max(float(close[i]) - float(close[i - 1]), 0.0)
        mdm = max(float(close[i - 1]) - float(close[i]), 0.0)

        pdmS = (1.0 - k) * pdmS + k * pdm
        mdmS = (1.0 - k) * mdmS + k * mdm

        s = pdmS + mdmS
        if s == 0.0:
            pdi, mdi = 0.5, 0.5
        else:
            pdi = pdmS / s
            mdi = mdmS / s

        pdiS = (1.0 - k) * pdiS + k * pdi
        mdiS = (1.0 - k) * mdiS + k * mdi

        d = abs(pdiS - mdiS)
        s1 = pdiS + mdiS
        if s1 == 0.0:
            ratio = 0.0
        else:
            ratio = d / s1

        iS = (1.0 - k) * iS + k * ratio
        iS_buf.append(iS)

        # Highest / lowest iS over last *length* values
        window = iS_buf[-length:] if len(iS_buf) >= length else iS_buf
        hhv = max(window)
        llv = min(window)
        d1 = hhv - llv
        vI = (iS - llv) / d1 if d1 != 0.0 else 0.0

        vma = (1.0 - k * vI) * vma + k * vI * float(close[i])
        vma_values[i] = vma

        # Color: 1=green, -1=red, 0=blue
        prev_vma = vma_values[i - 1]
        if vma > prev_vma:
            vma_colors[i] = 1
        elif vma < prev_vma:
            vma_colors[i] = -1
        else:
            vma_colors[i] = 0

    return vma_values, vma_colors


# ---------------------------------------------------------------------------
# Aroon indicator
# ---------------------------------------------------------------------------

def aroon(high: np.ndarray, low: np.ndarray, length: int) -> tuple[float, float]:
    """
    Pine Aroon for the last bar (vovas_stuff lines 64-68).

    Pine formula:
        aroon_upper = 100 * (highestbars(high, length+1) + length) / length
        aroon_lower = 100 * (lowestbars(low,  length+1) + length) / length

    highestbars returns a *non-positive* integer: 0 if the high of the
    current bar is the highest in the window, -1 if one bar ago, etc.

    Parameters
    ----------
    high, low : arrays of at least length+1 elements.
    length    : Aroon period.

    Returns
    -------
    (aroon_upper, aroon_lower) for the most recent bar.
    """
    if len(high) < length + 1 or len(low) < length + 1:
        return 0.0, 0.0

    # Window: last (length+1) bars. Current bar is at index -1.
    h_window = high[-(length + 1):]
    l_window = low[-(length + 1):]

    # Index of the max within the window (0-based from left)
    max_idx = int(np.argmax(h_window))
    min_idx = int(np.argmin(l_window))

    # Pine's highestbars = -(length - max_idx): 0 if at rightmost position
    hb = max_idx - length   # e.g. max at last bar → max_idx=length → hb=0
    lb = min_idx - length

    aroon_upper = 100.0 * (hb + length) / length
    aroon_lower = 100.0 * (lb + length) / length

    return float(aroon_upper), float(aroon_lower)
