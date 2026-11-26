"""Cálculo de índices bioclimáticos vitícolas a partir de datos diarios de NASA POWER.

Todas las agregaciones por campaña exigen una cobertura mínima de días válidos
dentro de la ventana correspondiente; si no se alcanza, el valor queda en NaN.
"""
from dataclasses import dataclass, field

import numpy as np
import pandas as pd
from scipy import stats

from .config import (
    COOL_NIGHT_CLASSES, DRYNESS_CLASSES, GST_CLASSES, HUGLIN_CLASSES, MONTHS_ES, SEASONS,
    UTAH_WEIGHTS, WINKLER_CLASSES, Seasons,
)


@dataclass
class Settings:
    base_temp: float = 10.0
    frost_temp: float = 0.0
    heat_temp: float = 35.0
    winter_temp: float = -15.0     # frío invernal severo (daño en yemas latentes)
    budbreak_gdd: float = 60.0     # GDD base 10 °C acumulados desde el inicio del año vitícola
    min_coverage: float = 0.95
    harvest_months: tuple = field(default_factory=tuple)  # vacío → por defecto del hemisferio


# ---------------------------------------------------------------- utilidades
def classify(value, classes) -> str:
    if value is None or pd.isna(value):
        return "Sin datos"
    for upper, label in classes:
        if upper is None or value < upper:
            return label
    return classes[-1][1]


def season_year(index: pd.DatetimeIndex, hemisphere: str) -> np.ndarray:
    """Campaña = año de vendimia. Hemisferio sur: julio–junio se asigna al año siguiente."""
    years = index.year.to_numpy()
    if hemisphere == "S":
        years = years + (index.month.to_numpy() >= 7)
    return years


def window_dates(year: int, months, hemisphere: str) -> pd.DatetimeIndex:
    """Fechas esperadas de una ventana (meses) para una campaña."""
    parts = []
    for m in months:
        cal_year = year - 1 if (hemisphere == "S" and m >= 7) else year
        start = pd.Timestamp(cal_year, m, 1)
        parts.append(pd.date_range(start, start + pd.offsets.MonthEnd(0), freq="D"))
    return parts[0].append(parts[1:]).sort_values() if parts else pd.DatetimeIndex([])


def dormancy_dates(year: int, hemisphere: str) -> pd.DatetimeIndex:
    """Reposo invernal que precede a la vendimia `year` (N: 1 nov año−1 – 31 mar; S: 1 may – 30 sep año−1)."""
    if hemisphere == "S":
        return pd.date_range(f"{year - 1}-05-01", f"{year - 1}-09-30", freq="D")
    return pd.date_range(f"{year - 1}-11-01", f"{year}-03-31", freq="D")


def campaign_dates(year: int, hemisphere: str) -> pd.DatetimeIndex:
    """Los 12 meses de la campaña (N: año natural; S: 1 jul año−1 – 30 jun)."""
    if hemisphere == "S":
        return pd.date_range(f"{year - 1}-07-01", f"{year}-06-30", freq="D")
    return pd.date_range(f"{year}-01-01", f"{year}-12-31", freq="D")


def hourly_temps(tmin, tmax) -> np.ndarray:
    """Curva horaria sinusoidal a partir de Tmín/Tmáx diarias (mínimo a las 3 h, máximo a las 15 h).

    Devuelve una matriz (días × 24). Aproximación estándar cuando no hay datos horarios.
    """
    tmin, tmax = np.asarray(tmin, float), np.asarray(tmax, float)
    h = np.arange(24)
    shape = np.sin(np.pi * (h - 9) / 12)  # −1 a las 3 h, +1 a las 15 h
    return ((tmax + tmin) / 2)[:, None] + ((tmax - tmin) / 2)[:, None] * shape[None, :]


def chill_hours(tmin, tmax) -> float:
    """Horas de frío (0–7,2 °C, Weinberger) estimadas a partir de Tmín/Tmáx diarias."""
    t = hourly_temps(tmin, tmax)
    return float(((t >= 0) & (t <= 7.2)).sum())


def utah_units(tmin, tmax) -> float:
    """Unidades de frío del modelo Utah (Richardson et al., 1974), estimadas a partir de Tmín/Tmáx."""
    t = hourly_temps(tmin, tmax)
    out = np.zeros_like(t)
    assigned = np.zeros(t.shape, bool)
    for upper, w in UTAH_WEIGHTS:
        sel = ~assigned if upper is None else (~assigned & (t <= upper))
        out[sel] = w
        assigned |= sel
    return float(out.sum())


def estimate_budbreak(t2m: pd.Series, threshold: float, base: float = 10.0):
    """Primera fecha en que los GDD (base 10 °C) acumulados alcanzan `threshold`. NaT si no se alcanza."""
    cum = (t2m - base).clip(lower=0).cumsum()
    hit = cum[cum >= threshold]
    return hit.index.min() if len(hit) else pd.NaT


def huglin_k(lat: float) -> float:
    """Coeficiente de longitud del día de Huglin (Tonietto y Carbonneau, 2004)."""
    a = abs(lat)
    if a <= 40:
        return 1.00
    if a <= 42:
        return 1.02
    if a <= 44:
        return 1.03
    if a <= 46:
        return 1.04
    if a <= 48:
        return 1.05
    return 1.06


# ------------------------------------------------------------ ET0 FAO-56
def extraterrestrial_radiation(index: pd.DatetimeIndex, lat: float) -> np.ndarray:
    j = index.day_of_year.to_numpy()
    phi = np.radians(lat)
    dr = 1 + 0.033 * np.cos(2 * np.pi * j / 365)
    dec = 0.409 * np.sin(2 * np.pi * j / 365 - 1.39)
    ws = np.arccos(np.clip(-np.tan(phi) * np.tan(dec), -1, 1))
    return 24 * 60 / np.pi * 0.0820 * dr * (ws * np.sin(phi) * np.sin(dec) + np.cos(phi) * np.cos(dec) * np.sin(ws))


def et0_fao56(df: pd.DataFrame, lat: float, elevation: float) -> pd.Series:
    """ET0 Penman-Monteith FAO-56 diaria (mm). Hargreaves-Samani como respaldo."""
    z = 0.0 if pd.isna(elevation) else float(elevation)
    t, tx, tn = df["T2M"], df["T2M_MAX"], df["T2M_MIN"]
    ra = pd.Series(extraterrestrial_radiation(df.index, lat), index=df.index)

    def sat(temp):
        return 0.6108 * np.exp(17.27 * temp / (temp + 237.3))

    pressure = 101.3 * ((293 - 0.0065 * z) / 293) ** 5.26
    gamma = 0.000665 * pressure
    es = (sat(tx) + sat(tn)) / 2
    if "T2MDEW" in df:
        ea = sat(df["T2MDEW"])
    else:
        ea = pd.Series(np.nan, index=df.index)
    if "RH2M" in df:
        ea = ea.fillna(df["RH2M"] / 100 * es)
    delta = 4098 * sat(t) / (t + 237.3) ** 2

    rs = df.get("ALLSKY_SFC_SW_DWN", pd.Series(np.nan, index=df.index))
    u2 = df.get("WS2M", pd.Series(np.nan, index=df.index))
    rso = (0.75 + 2e-5 * z) * ra
    ratio = (rs / rso).clip(0.25, 1.0)
    rnl = 4.903e-9 * ((tx + 273.16) ** 4 + (tn + 273.16) ** 4) / 2 * (0.34 - 0.14 * np.sqrt(ea.clip(lower=0))) * (1.35 * ratio - 0.35)
    rn = 0.77 * rs - rnl
    pm = (0.408 * delta * rn + gamma * 900 / (t + 273) * u2 * (es - ea)) / (delta + gamma * (1 + 0.34 * u2))
    hs = 0.0023 * 0.408 * ra * (t + 17.8) * np.sqrt((tx - tn).clip(lower=0))
    return pm.fillna(hs).clip(lower=0)


# --------------------------------------------------------------- diario
def enrich_daily(raw: pd.DataFrame, lat: float, elevation: float, s: Settings) -> pd.DataFrame:
    hemisphere = "N" if lat >= 0 else "S"
    df = raw.copy()
    df = df.asfreq("D")
    df["ET0"] = et0_fao56(df, lat, elevation)
    df["GDD"] = (df["T2M"] - s.base_temp).clip(lower=0)
    df["Campaña"] = season_year(df.index, hemisphere)
    df["Mes"] = df.index.month
    return df


# -------------------------------------------------------------- campaña
def _cov(part: pd.Series, expected: int) -> float:
    return part.notna().sum() / expected if expected else 0.0


def _riou(df_w: pd.DataFrame, months, year, hemisphere, min_cov) -> float:
    """Índice de sequía (Riou; Tonietto y Carbonneau, 2004), reserva inicial 200 mm."""
    w = 200.0
    for i, m in enumerate(months):
        cal_year = year - 1 if (hemisphere == "S" and m >= 7) else year
        sel = df_w[(df_w.index.month == m) & (df_w.index.year == cal_year)]
        n = pd.Timestamp(cal_year, m, 1).days_in_month
        if _cov(sel["PRECTOTCORR"], n) < min_cov or _cov(sel["ET0"], n) < min_cov:
            return np.nan
        p, etp = sel["PRECTOTCORR"].sum(), sel["ET0"].sum()
        k = 0.1 if i == 0 else 0.3 if i == 1 else 0.5
        tv = etp * k
        jpm = min(p / 5, n)
        es = etp / n * (1 - k) * jpm
        w = min(w + p - tv - es, 200.0)
    return w


def _doy_label(doy: float) -> str:
    if pd.isna(doy):
        return "—"
    d = pd.Timestamp(2001, 1, 1) + pd.Timedelta(days=int(round(doy)) - 1)
    return f"{d.day} {MONTHS_ES[d.month - 1]}"


def campaign_indices(daily: pd.DataFrame, lat: float, s: Settings) -> pd.DataFrame:
    hemisphere = "N" if lat >= 0 else "S"
    se: Seasons = SEASONS[hemisphere]
    harvest = tuple(s.harvest_months) or se.harvest
    k = huglin_k(lat)
    rows = []
    for year, part in daily.groupby("Campaña"):
        def win(months):
            dates = window_dates(year, months, hemisphere)
            return part.reindex(dates), len(dates)

        g, n_g = win(se.winkler)
        h, n_h = win(se.huglin)
        cn, n_cn = win((se.cool_night,))
        bb, n_bb = win(se.budbreak)
        hv, n_hv = win(harvest)
        full = part.reindex(campaign_dates(year, hemisphere))
        # El reposo empieza antes que la campaña: se toma de la serie completa, no del grupo.
        dz_dates = dormancy_dates(year, hemisphere)
        dz = daily.reindex(dz_dates)

        cov_g = _cov(g["T2M"], n_g)
        ok_g = cov_g >= s.min_coverage
        ok_h = _cov(h["T2M_MAX"], n_h) >= s.min_coverage and _cov(h["T2M"], n_h) >= s.min_coverage
        ok_cn = _cov(cn["T2M_MIN"], n_cn) >= s.min_coverage
        ok_bb = _cov(bb["T2M_MIN"], n_bb) >= s.min_coverage
        ok_hv = _cov(hv["PRECTOTCORR"], n_hv) >= s.min_coverage
        ok_pg = _cov(g["PRECTOTCORR"], n_g) >= s.min_coverage
        ok_full_p = _cov(full["PRECTOTCORR"], len(full)) >= s.min_coverage
        ok_full_t = _cov(full["T2M_MIN"], len(full)) >= s.min_coverage

        gdd = g["GDD"].sum() if ok_g else np.nan
        hi = (((h["T2M"] - 10).clip(lower=0) + (h["T2M_MAX"] - 10).clip(lower=0)) / 2).sum() * k if ok_h else np.nan
        gst = g["T2M"].mean() if ok_g else np.nan
        bedd = (g["T2M"] - 10).clip(lower=0, upper=9).sum() if ok_g else np.nan
        ci = cn["T2M_MIN"].mean() if ok_cn else np.nan
        di = _riou(h, se.huglin, year, hemisphere, s.min_coverage) if ok_h else np.nan
        p_g = g["PRECTOTCORR"].sum() if ok_pg else np.nan
        et0_g = g["ET0"].sum() if ok_g and _cov(g["ET0"], n_g) >= s.min_coverage else np.nan

        # Heladas: última primaveral y primera otoñal (por fecha real).
        frost = full["T2M_MIN"] <= s.frost_temp
        spring_dates = full.index[frost & full.index.month.isin(se.spring)]
        autumn_dates = full.index[frost & full.index.month.isin(se.autumn)]
        last_spring = spring_dates.max() if ok_full_t and len(spring_dates) else pd.NaT
        first_autumn = autumn_dates.min() if ok_full_t and len(autumn_dates) else pd.NaT
        if ok_full_t:
            start = last_spring if pd.notna(last_spring) else full.index[full.index.month.isin(se.spring)].min() - pd.Timedelta(days=1)
            end = first_autumn if pd.notna(first_autumn) else full.index[full.index.month.isin(se.autumn)].max() + pd.Timedelta(days=1)
            frost_free = (end - start).days - 1
        else:
            frost_free = np.nan

        # Brotación estimada por GDD y heladas posteriores (independiente de la latitud).
        spring = full[full.index.month.isin(se.spring)]
        ok_spring = _cov(spring["T2M"], len(spring)) >= s.min_coverage and \
            _cov(spring["T2M_MIN"], len(spring)) >= s.min_coverage
        bud = estimate_budbreak(spring["T2M"], s.budbreak_gdd) if ok_spring else pd.NaT
        if pd.notna(bud):
            after = spring.loc[bud:, "T2M_MIN"]
            frost_after_bud = int((after <= s.frost_temp).sum())
            tmin_after_bud = after.min()
        else:
            frost_after_bud = tmin_after_bud = np.nan

        # Reposo invernal.
        ok_dz = all(_cov(dz[c], len(dz_dates)) >= s.min_coverage for c in ("T2M_MAX", "T2M_MIN"))
        ok_dz_p = _cov(dz["PRECTOTCORR"], len(dz_dates)) >= s.min_coverage
        dzv = dz.dropna(subset=["T2M_MAX", "T2M_MIN"])

        rows.append({
            "Campaña": int(year),
            "Cobertura temporada (%)": round(100 * cov_g, 1),
            "GDD Winkler (°C·día)": gdd,
            "Región Winkler": classify(gdd, WINKLER_CLASSES),
            "Índice de Huglin": hi,
            "Clase Huglin": classify(hi, HUGLIN_CLASSES),
            "GST (°C)": gst,
            "Clase GST": classify(gst, GST_CLASSES),
            "BEDD (°C·día)": bedd,
            "Índice de frescor nocturno (°C)": ci,
            "Clase frescor nocturno": classify(ci, COOL_NIGHT_CLASSES),
            "Índice de sequía (mm)": di,
            "Clase sequía": classify(di, DRYNESS_CLASSES),
            "Precipitación campaña (mm)": full["PRECTOTCORR"].sum() if ok_full_p else np.nan,
            "Precipitación temporada (mm)": p_g,
            "ET0 temporada (mm)": et0_g,
            "Balance P − ET0 temporada (mm)": p_g - et0_g,
            "Última helada primaveral": last_spring,
            "Primera helada otoñal": first_autumn,
            "Periodo libre de heladas (días)": frost_free,
            "Heladas en brotación (días)": int((bb["T2M_MIN"] <= s.frost_temp).sum()) if ok_bb else np.nan,
            "Días de calor en temporada": int((g["T2M_MAX"] >= s.heat_temp).sum()) if ok_g else np.nan,
            "Lluvia en vendimia (mm)": hv["PRECTOTCORR"].sum() if ok_hv else np.nan,
            "Días de lluvia en vendimia (≥1 mm)": int((hv["PRECTOTCORR"] >= 1).sum()) if ok_hv else np.nan,
            "Amplitud térmica en vendimia (°C)": (hv["T2M_MAX"] - hv["T2M_MIN"]).mean() if ok_hv else np.nan,
            "Días favorables a mildiu (proxy)": int(((g["T2M_MIN"] >= 10) & (g["PRECTOTCORR"] >= 10)).sum()) if ok_g and ok_pg else np.nan,
            "Tmin absoluta campaña (°C)": full["T2M_MIN"].min() if ok_full_t else np.nan,
            "Tmax absoluta campaña (°C)": full["T2M_MAX"].max() if ok_full_t else np.nan,
            # --- heladas ligadas a la fenología estimada
            "Brotación estimada": bud,
            "Brotación estimada (día del año)": bud.day_of_year if pd.notna(bud) else np.nan,
            "Heladas tras brotación (días)": frost_after_bud,
            "Tmín mínima tras brotación (°C)": tmin_after_bud,
            "Heladas en vendimia (días)": int((hv["T2M_MIN"] <= s.frost_temp).sum()) if ok_hv else np.nan,
            # --- reposo invernal (precede a la vendimia de esta campaña)
            "Tmáx media reposo (°C)": dz["T2M_MAX"].mean() if ok_dz else np.nan,
            "Tmín media reposo (°C)": dz["T2M_MIN"].mean() if ok_dz else np.nan,
            "Tmín absoluta reposo (°C)": dz["T2M_MIN"].min() if ok_dz else np.nan,
            "Días de helada en reposo": int((dz["T2M_MIN"] <= s.frost_temp).sum()) if ok_dz else np.nan,
            "Días de frío severo en reposo": int((dz["T2M_MIN"] <= s.winter_temp).sum()) if ok_dz else np.nan,
            "Horas de frío (0–7,2 °C)": chill_hours(dzv["T2M_MIN"], dzv["T2M_MAX"]) if ok_dz else np.nan,
            "Unidades de frío Utah": utah_units(dzv["T2M_MIN"], dzv["T2M_MAX"]) if ok_dz else np.nan,
            "Precipitación reposo (mm)": dz["PRECTOTCORR"].sum() if ok_dz_p else np.nan,
        })
    return pd.DataFrame(rows)


DORMANCY_INDICES = [
    "Tmáx media reposo (°C)", "Tmín media reposo (°C)", "Tmín absoluta reposo (°C)", "Días de helada en reposo",
    "Días de frío severo en reposo", "Horas de frío (0–7,2 °C)", "Unidades de frío Utah", "Precipitación reposo (mm)",
]

NUMERIC_INDICES = [
    "GDD Winkler (°C·día)", "Índice de Huglin", "GST (°C)", "BEDD (°C·día)",
    "Índice de frescor nocturno (°C)", "Índice de sequía (mm)", "Precipitación campaña (mm)",
    "Precipitación temporada (mm)", "ET0 temporada (mm)", "Balance P − ET0 temporada (mm)",
    "Periodo libre de heladas (días)", "Heladas en brotación (días)", "Días de calor en temporada",
    "Lluvia en vendimia (mm)", "Días de lluvia en vendimia (≥1 mm)", "Amplitud térmica en vendimia (°C)",
    "Días favorables a mildiu (proxy)", "Tmin absoluta campaña (°C)", "Tmax absoluta campaña (°C)",
    "Brotación estimada (día del año)", "Heladas tras brotación (días)", "Tmín mínima tras brotación (°C)",
    "Heladas en vendimia (días)", *DORMANCY_INDICES,
]


# ------------------------------------------------------------ tendencias
def trends(annual: pd.DataFrame, min_years: int = 8) -> pd.DataFrame:
    """Tendencia lineal (MCO), pendiente de Sen y test de Mann-Kendall por índice."""
    rows = []
    for col in NUMERIC_INDICES:
        sub = annual[["Campaña", col]].dropna()
        if len(sub) < min_years or sub[col].nunique() < 2:
            continue
        x, y = sub["Campaña"].to_numpy(float), sub[col].to_numpy(float)
        ols = stats.linregress(x, y)
        sen = stats.theilslopes(y, x)
        tau, p_mk = stats.kendalltau(x, y)
        rows.append({
            "Indicador": col,
            "Años": len(sub),
            "Media": y.mean(),
            "Desv. típica": y.std(ddof=1),
            "CV (%)": 100 * y.std(ddof=1) / abs(y.mean()) if y.mean() else np.nan,
            "Pendiente MCO / década": ols.slope * 10,
            "Pendiente de Sen / década": sen.slope * 10,
            "R²": ols.rvalue ** 2,
            "τ de Kendall": tau,
            "p (Mann-Kendall)": p_mk,
            "Significativa (p<0,05)": "Sí" if p_mk < 0.05 else "No",
        })
    return pd.DataFrame(rows)


# ---------------------------------------------------------- mensual / normales
def monthly_table(daily: pd.DataFrame, min_coverage: float) -> pd.DataFrame:
    g = daily.resample("MS")
    counts = g["T2M"].count()
    days = pd.Series(daily.index.days_in_month, index=daily.index).resample("MS").first()
    monthly = pd.DataFrame({
        "T media (°C)": g["T2M"].mean(),
        "T máx media (°C)": g["T2M_MAX"].mean(),
        "T mín media (°C)": g["T2M_MIN"].mean(),
        "Precipitación (mm)": g["PRECTOTCORR"].sum(min_count=1),
        "ET0 (mm)": g["ET0"].sum(min_count=1),
        "GDD (°C·día)": g["GDD"].sum(min_count=1),
        "HR media (%)": g["RH2M"].mean() if "RH2M" in daily else np.nan,
        "Viento medio (m/s)": g["WS2M"].mean() if "WS2M" in daily else np.nan,
        "Radiación media (MJ/m²/día)": g["ALLSKY_SFC_SW_DWN"].mean() if "ALLSKY_SFC_SW_DWN" in daily else np.nan,
        "Días con Tmin ≤ 0 °C": g["T2M_MIN"].apply(lambda x: (x <= 0).sum()),
        "Cobertura (%)": 100 * counts / days,
    })
    monthly.loc[monthly["Cobertura (%)"] < 100 * min_coverage, monthly.columns.drop("Cobertura (%)")] = np.nan
    monthly.index.name = "Mes"
    return monthly


def normals(monthly: pd.DataFrame) -> pd.DataFrame:
    norm = monthly.drop(columns="Cobertura (%)").groupby(monthly.index.month).mean()
    norm.index.name = "Mes"
    return norm


def anomaly_matrix(monthly: pd.DataFrame, column: str, relative: bool = False) -> pd.DataFrame:
    m = monthly[[column]].reset_index(drop=True)
    m["Año"], m["Mes"] = monthly.index.year, monthly.index.month
    pivot = m.pivot_table(index="Año", columns="Mes", values=column)
    clim = pivot.mean()
    return (pivot / clim - 1) * 100 if relative else pivot - clim


def cumulative_gdd(daily: pd.DataFrame, lat: float) -> pd.DataFrame:
    """GDD acumulados día a día dentro de la temporada Winkler, por campaña."""
    hemisphere = "N" if lat >= 0 else "S"
    se = SEASONS[hemisphere]
    out = []
    for year in sorted(daily["Campaña"].unique()):
        dates = window_dates(int(year), se.winkler, hemisphere)
        part = daily.reindex(dates)
        if part["GDD"].notna().sum() == 0:
            continue
        ref_start = pd.Timestamp(2001 if hemisphere == "N" else 2000, se.winkler[0], 1)
        out.append(pd.DataFrame({
            "Campaña": int(year),
            "Día": np.arange(len(dates)),
            "Fecha ref": ref_start + pd.to_timedelta(np.arange(len(dates)), unit="D"),
            "Fecha": dates,
            "GDD acumulado": part["GDD"].cumsum().where(part["GDD"].notna()).to_numpy(),
            "Completa": part["GDD"].notna().mean() >= 0.95,
        }))
    return pd.concat(out, ignore_index=True) if out else pd.DataFrame()


def monthly_by_campaign(monthly: pd.DataFrame, lat: float, column: str, years=None) -> pd.DataFrame:
    """Tabla campaña × mes (en el orden de la campaña) de una variable mensual, con media anual."""
    hemisphere = "N" if lat >= 0 else "S"
    se = SEASONS[hemisphere]
    m = pd.DataFrame({"v": monthly[column].to_numpy(), "Campaña": season_year(monthly.index, hemisphere),
                      "Mes": monthly.index.month})
    pivot = m.pivot_table(index="Campaña", columns="Mes", values="v", dropna=False).reindex(columns=list(se.month_order))
    if years is not None:
        pivot = pivot.loc[years[0]:years[1]]
    pivot["Media anual"] = pivot.mean(axis=1).where(pivot.notna().all(axis=1))
    pivot.columns = [MONTHS_ES[c - 1] if isinstance(c, (int, np.integer)) else c for c in pivot.columns]
    return pivot


def daily_climatology(daily: pd.DataFrame, columns, years=None, window: int = 31) -> pd.DataFrame:
    """Media por día del año (suavizada con ventana circular centrada) de las columnas pedidas."""
    d = daily if years is None else daily[daily["Campaña"].between(*years)]
    clim = d.groupby(d.index.day_of_year)[list(columns)].mean().reindex(range(1, 367))
    clim = clim.interpolate(limit_direction="both")
    pad = window // 2
    ext = pd.concat([clim.iloc[-pad:], clim, clim.iloc[:pad]])
    return ext.rolling(window, center=True, min_periods=1).mean().iloc[pad:-pad]


RISK_LEVELS = [(0.5, "50 % · 1 de cada 2 años"), (0.2, "20 % · 1 de cada 5 años"), (0.1, "10 % · 1 de cada 10 años")]


def frost_risk_curve(annual: pd.DataFrame, lat: float) -> pd.DataFrame:
    """Probabilidad empírica, para cada fecha, de que aún quede una helada primaveral (o ya haya llegado la
    otoñal) y de que la brotación estimada ya se haya producido. Solo campañas con datos de temperatura completos."""
    se = SEASONS["N" if lat >= 0 else "S"]
    valid = annual[annual["Tmin absoluta campaña (°C)"].notna()]
    ref = pd.date_range("2001-01-01", "2001-12-31", freq="D")
    if valid.empty:
        return pd.DataFrame(index=ref)
    doy = ref.day_of_year.to_numpy()
    ls = pd.to_datetime(valid["Última helada primaveral"]).dt.day_of_year.to_numpy(float)
    fa = pd.to_datetime(valid["Primera helada otoñal"]).dt.day_of_year.to_numpy(float)
    bb = valid["Brotación estimada (día del año)"].dropna().to_numpy(float)
    spring = ref.month.isin(se.spring)
    autumn = ref.month.isin(se.autumn)
    with np.errstate(invalid="ignore"):
        p_spring = np.array([np.mean(np.nan_to_num(ls, nan=-1) >= d) for d in doy])
        p_autumn = np.array([np.mean(np.nan_to_num(fa, nan=999) <= d) for d in doy])
        p_bud = np.array([np.mean(bb <= d) if len(bb) else np.nan for d in doy])
    return pd.DataFrame({
        "Helada posterior (%)": np.where(spring, 100 * p_spring, np.nan),
        "Helada otoñal ya ocurrida (%)": np.where(autumn, 100 * p_autumn, np.nan),
        "Brotación ya ocurrida (%)": np.where(spring, 100 * p_bud, np.nan),
        "Campañas": len(valid),
    }, index=ref)


def frost_risk_dates(curve: pd.DataFrame) -> pd.DataFrame:
    """Fechas de riesgo: desde cuándo la probabilidad de una helada primaveral posterior baja de p, y hasta cuándo
    la de una helada otoñal se mantiene por debajo de p."""
    rows = []
    for p, label in RISK_LEVELS:
        sp = curve["Helada posterior (%)"].dropna() if "Helada posterior (%)" in curve else pd.Series(dtype=float)
        au = curve["Helada otoñal ya ocurrida (%)"].dropna() if "Helada otoñal ya ocurrida (%)" in curve else pd.Series(dtype=float)
        safe = sp[sp <= 100 * p].index.min() if len(sp) else pd.NaT
        limit = au[au <= 100 * p].index.max() if len(au) else pd.NaT
        rows.append({"Riesgo": label,
                     "Sin heladas primaverales a partir del": _doy_label(safe.day_of_year) if pd.notna(safe) else "—",
                     "Sin heladas otoñales hasta el": _doy_label(limit.day_of_year) if pd.notna(limit) else "—"})
    return pd.DataFrame(rows)


def frost_doy_summary(annual: pd.DataFrame) -> dict:
    ls = pd.to_datetime(annual["Última helada primaveral"]).dropna()
    fa = pd.to_datetime(annual["Primera helada otoñal"]).dropna()
    bb = annual["Brotación estimada (día del año)"].dropna()
    return {
        "Brotación estimada (mediana)": _doy_label(bb.median()) if len(bb) else "—",
        "Última helada primaveral (mediana)": _doy_label(ls.dt.day_of_year.median()) if len(ls) else "—",
        "Última helada primaveral (más tardía)": _doy_label(ls.dt.day_of_year.max()) if len(ls) else "—",
        "Primera helada otoñal (mediana)": _doy_label(fa.dt.day_of_year.median()) if len(fa) else "—",
        "Primera helada otoñal (más temprana)": _doy_label(fa.dt.day_of_year.min()) if len(fa) else "—",
    }
