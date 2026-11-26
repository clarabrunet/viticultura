import pytest
import numpy as np
import pandas as pd

from agroclima import indices as ix


def synthetic(lat, years=(2000, 2003), tmean=20.0):
    idx = pd.date_range(f"{years[0]-1}-07-01", f"{years[1]}-12-31", freq="D")
    df = pd.DataFrame({"T2M": tmean, "T2M_MAX": tmean + 6, "T2M_MIN": tmean - 6, "PRECTOTCORR": 1.0,
                       "RH2M": 60.0, "WS2M": 2.0, "ALLSKY_SFC_SW_DWN": 20.0, "T2MDEW": 10.0}, index=idx)
    return df


def test_winkler_constant_temperature_north():
    s = ix.Settings()
    d = ix.enrich_daily(synthetic(42.0), 42.0, 500, s)
    a = ix.campaign_indices(d, 42.0, s).set_index("Campaña")
    assert a.loc[2001, "GDD Winkler (°C·día)"] == 214 * 10  # 1 abr–31 oct
    assert a.loc[2001, "GST (°C)"] == 20
    assert a.loc[2001, "Índice de Huglin"] == pytest.approx(183 * 13 * 1.02)


def test_south_season_crosses_year():
    s = ix.Settings()
    d = ix.enrich_daily(synthetic(-33.0), -33.0, 900, s)
    a = ix.campaign_indices(d, -33.0, s).set_index("Campaña")
    # 1 oct 2000 – 30 abr 2001 = 212 días
    assert a.loc[2001, "GDD Winkler (°C·día)"] == 212 * 10


def test_incomplete_season_is_nan():
    s = ix.Settings()
    raw = synthetic(42.0)
    raw.loc["2001-05-01":"2001-06-30", "T2M"] = np.nan
    d = ix.enrich_daily(raw, 42.0, 500, s)
    a = ix.campaign_indices(d, 42.0, s).set_index("Campaña")
    assert np.isnan(a.loc[2001, "GDD Winkler (°C·día)"])


def test_et0_reasonable():
    s = ix.Settings()
    d = ix.enrich_daily(synthetic(42.0), 42.0, 500, s)
    assert d.loc["2001-07-15", "ET0"] > 3 and d.loc["2001-07-15", "ET0"] < 8


def test_dormancy_belongs_to_next_vintage_north():
    s = ix.Settings(frost_temp=0.0)
    raw = synthetic(42.0)
    raw.loc["2001-11-01":"2002-03-31", "T2M_MIN"] = -2.0  # 151 días de helada en el reposo de la campaña 2002
    raw.loc["2002-01-15", "T2M_MIN"] = -18.0
    d = ix.enrich_daily(raw, 42.0, 500, s)
    a = ix.campaign_indices(d, 42.0, s).set_index("Campaña")
    assert a.loc[2002, "Días de helada en reposo"] == 151
    assert a.loc[2002, "Tmín absoluta reposo (°C)"] == -18.0
    assert a.loc[2002, "Días de frío severo en reposo"] == 1
    assert a.loc[2001, "Días de helada en reposo"] == 0


def test_dormancy_south_window():
    dates = ix.dormancy_dates(2002, "S")
    assert dates.min() == pd.Timestamp("2001-05-01") and dates.max() == pd.Timestamp("2001-09-30")


def test_chill_constant_temperature():
    # 5 °C todo el día → 24 horas de frío y 24 unidades Utah por día
    assert ix.chill_hours([5.0, 5.0], [5.0, 5.0]) == 48
    assert ix.utah_units([5.0], [5.0]) == 24
    # 20 °C → fuera del rango y −1 Utah por hora
    assert ix.chill_hours([20.0], [20.0]) == 0
    assert ix.utah_units([20.0], [20.0]) == -24


def test_budbreak_and_frost_after():
    s = ix.Settings(budbreak_gdd=60.0)
    raw = synthetic(42.0, tmean=8.0)  # sin GDD hasta que se calienta
    raw.loc["2001-03-01":"2001-06-30", "T2M"] = 16.0  # 6 GDD/día → 60 GDD el 10 mar
    raw.loc["2001-03-20", "T2M_MIN"] = -1.0
    d = ix.enrich_daily(raw, 42.0, 500, s)
    a = ix.campaign_indices(d, 42.0, s).set_index("Campaña")
    assert a.loc[2001, "Brotación estimada"] == pd.Timestamp("2001-03-10")
    assert a.loc[2001, "Heladas tras brotación (días)"] == 1
    assert a.loc[2001, "Tmín mínima tras brotación (°C)"] == -1.0


def test_monthly_by_campaign_has_12_months():
    s = ix.Settings()
    d = ix.enrich_daily(synthetic(-33.0), -33.0, 900, s)
    m = ix.monthly_table(d, 0.95)
    t = ix.monthly_by_campaign(m, -33.0, "T máx media (°C)", (2001, 2003))
    assert list(t.columns[:2]) == ["jul", "ago"] and len(t.columns) == 13
    assert t.loc[2001, "Media anual"] == pytest.approx(26.0)


def test_frost_risk_curve_monotonic():
    annual = pd.DataFrame({
        "Campaña": [2001, 2002, 2003, 2004],
        "Tmin absoluta campaña (°C)": [-5.0, -3.0, -4.0, -2.0],
        "Última helada primaveral": pd.to_datetime(["2001-03-10", "2002-04-20", pd.NaT, "2004-03-30"]),
        "Primera helada otoñal": pd.to_datetime(["2001-11-01", pd.NaT, "2003-10-20", "2004-11-15"]),
        "Brotación estimada (día del año)": [90.0, 95.0, 100.0, 105.0],
    })
    c = ix.frost_risk_curve(annual, 42.0)
    assert c.loc["2001-01-01", "Helada posterior (%)"] == 75  # 3 de 4 campañas helaron en primavera
    assert c.loc["2001-04-21", "Helada posterior (%)"] == 0
    d = ix.frost_risk_dates(c)
    assert d.iloc[-1]["Sin heladas primaverales a partir del"] == "21 abr"


def test_classify():
    from agroclima.config import WINKLER_CLASSES
    assert ix.classify(1500, WINKLER_CLASSES) == "Región II"
    assert ix.classify(np.nan, WINKLER_CLASSES) == "Sin datos"
