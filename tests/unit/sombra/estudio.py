"""The functions of the study of the portfolio, as they are (``02`` §12.9.2, SB1): the reference that
the signals of the program are compared with. They are from ``estudio_estrategias``, which is not in
the repository: ``tendencia_diaria_2026-12-27``, ``tendencia_diaria_kraken_2026-12-27`` and
``cartera_caja_unica_2027-01-02``. Nobody should tidy them up: they only have the format changed."""
# ruff: noqa: E501, E741

import numpy as np

N = (5, 10, 20, 30, 60, 90, 150, 250, 360)
FINANCIACION, CASTIGO = 0.11, 0.10


def senales(C):
    T, M = C.shape
    S = np.zeros((T, M))
    for j in range(M):
        ok = np.flatnonzero(~np.isnan(C[:, j]))
        if len(ok) < 6:
            continue
        a = ok[0]
        c = C[a : ok[-1] + 1, j].copy()
        for i in range(1, len(c)):
            if np.isnan(c[i]):
                c[i] = c[i - 1]
        for n in N:
            if len(c) < n:
                continue
            w = np.lib.stride_tricks.sliding_window_view(c, n)
            hi, lo = w.max(1), w.min(1)
            dentro, stop = False, 0.0
            for k in range(len(hi)):
                i = k + n - 1
                mid = (hi[k] + lo[k]) / 2
                if dentro:
                    if c[i] < stop:
                        dentro = False
                    else:
                        stop = max(stop, mid)
                elif c[i] >= hi[k]:
                    dentro, stop = True, mid
                if dentro:
                    S[a + i, j] += 1 / len(N)
    return S


def universo(dias, C, V, k=20, historia=90):
    T, M = C.shape
    U = np.zeros((T, M), bool)
    hay = np.cumsum(~np.isnan(C), 0)
    ahora = np.zeros(M, bool)
    for t in range(1, T):
        if dias[t].day == 1 or t == 31:  # chosen with the days before t
            v = np.nanmedian(np.where(np.isnan(V[max(0, t - 30) : t]), 0, V[max(0, t - 30) : t]), 0)
            v = np.where((hay[t - 1] >= historia) & ~np.isnan(C[t - 1]), v, -1)
            o = np.argsort(-v)[:k]
            ahora = np.zeros(M, bool)
            ahora[o[v[o] > 0]] = True
        U[t] = ahora
    return U


def volatilidad(C, n=90):
    r = np.diff(np.log(C), axis=0, prepend=np.nan)
    out = np.full(C.shape, np.nan)
    for t in range(n, len(C)):
        w = r[t - n + 1 : t + 1]
        m = (~np.isnan(w)).sum(0)
        with np.errstate(all="ignore"):
            out[t] = np.where(m >= 60, np.nanstd(w, 0) * np.sqrt(365), np.nan)
    return out


def corre(O, C, objetivo, coste, tasa, umbral=0.2, entrada=None):
    """Decided at the close of t, done at the open of t+1; the longs pay `tasa` a year on what they hold."""
    T, M = C.shape
    caja, q = 1.0, np.zeros(M)
    curva = np.ones(T)
    giro = gasto = fin = 0.0
    ult = np.zeros(M)
    inv = np.zeros(T)
    for t in range(1, T):
        o = O[t]
        vive = ~np.isnan(o)
        muere = (q > 0) & ~vive
        if muere.any():
            caja += (q[muere] * ult[muere]).sum() * (1 - 0.10 - coste)
            q[muere] = 0
        p = np.where(vive, o, 0)
        valor = caja + (q * p).sum()
        w = np.where(vive, objetivo[t - 1], 0.0)
        s = w.sum()
        w = w / s if s > 1 else w
        ahora = q * p / valor
        cambia = np.where(w == 0, ahora > 0, np.abs(w - ahora) > umbral * w)
        d = np.where(cambia, w - ahora, 0) * valor
        k = entrada if entrada is not None else coste
        caja -= d.sum() + np.abs(d).sum() * k
        giro += np.abs(d).sum() / valor
        gasto += np.abs(d).sum() * k / valor
        q = q + np.divide(d, p, out=np.zeros(M), where=p > 0)
        ult = np.where(np.isnan(C[t]), ult, C[t])
        pos = (q * ult).sum()
        f = pos * tasa / 365
        caja -= f
        fin += f / valor
        curva[t] = caja + pos
        inv[t] = pos / curva[t]
    return curva, giro, gasto, fin, inv


def elegidas(O, C, U_, vol, t):
    """C's weights for the opening of t, with what was known at the close of t-1."""
    w = np.zeros(O.shape[1])
    J = np.flatnonzero(
        U_[t] & ~np.isnan(C[t - 1]) & ~np.isnan(C[t - 8]) & ~np.isnan(O[t]) & ~np.isnan(vol[t - 1])
    )
    if len(J) >= 12:
        o = J[np.argsort(vol[t - 1, J], kind="stable")]
        w[o[:4]], w[o[-4:]] = 0.125, -0.125
    return w


def tranquilas_sola(dias, O, C, U_, vol, coste):
    """C on its own, only to measure how much it moves. What is delisted is punished first."""
    T, M = O.shape
    cap, q, curva = 1.0, np.zeros(M), np.ones(T)
    for t in range(31, T):
        dead = (q != 0) & np.isnan(O[t])
        cap -= float(np.sum(np.abs(q[dead]) * C[t - 1][dead])) * (CASTIGO + coste)
        q[dead] = 0
        cap += float(np.nansum(q * (O[t] - C[t - 1])))
        if dias[t].weekday() == 0:
            px = np.nan_to_num(O[t])
            n = np.divide(elegidas(O, C, U_, vol, t) * cap, px, out=np.zeros(M), where=px > 0)
            cap -= float(np.sum(np.abs(n - q) * px)) * coste
            q = n
        cap += (
            float(np.nansum(q * (C[t] - O[t])))
            - float(np.nansum(np.maximum(q, 0) * O[t])) * FINANCIACION / 365
        )
        curva[t] = cap
    return curva
