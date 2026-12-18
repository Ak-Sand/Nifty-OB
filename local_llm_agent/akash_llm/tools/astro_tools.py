"""Deterministic Vedic astrology & astronomical transit calculator (Swiss Ephemeris with pure-Python orbital fallback)."""

from __future__ import annotations

import math
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional
from zoneinfo import ZoneInfo

IST = ZoneInfo("Asia/Kolkata")

AKASH_NATAL_DEFAULTS: Dict[str, Any] = {
    "name": "Akash",
    "birth_date": "1996-09-19",
    "birth_time_ist": "12:00",  # Solar noon baseline when exact birth time is omitted
    "birth_place": "Coimbatore, Tamil Nadu, India",
    "latitude": 11.0168,
    "longitude": 76.9558,
    "timezone": "Asia/Kolkata",
}

RASIS = (
    "Mesha (Aries)",
    "Vrishabha (Taurus)",
    "Mithuna (Gemini)",
    "Karka (Cancer)",
    "Simha (Leo)",
    "Kanya (Virgo)",
    "Tula (Libra)",
    "Vrishchika (Scorpio)",
    "Dhanu (Sagittarius)",
    "Makara (Capricorn)",
    "Kumbha (Aquarius)",
    "Meena (Pisces)",
)

NAKSHATRAS = (
    ("Ashwini", "Ketu"),
    ("Bharani", "Venus"),
    ("Krittika", "Sun"),
    ("Rohini", "Moon"),
    ("Mrigashira", "Mars"),
    ("Ardra", "Rahu"),
    ("Punarvasu", "Jupiter"),
    ("Pushya", "Saturn"),
    ("Ashlesha", "Mercury"),
    ("Magha", "Ketu"),
    ("Purva Phalguni", "Venus"),
    ("Uttara Phalguni", "Sun"),
    ("Hasta", "Moon"),
    ("Chitra", "Mars"),
    ("Swati", "Rahu"),
    ("Vishakha", "Jupiter"),
    ("Anuradha", "Saturn"),
    ("Jyeshtha", "Mercury"),
    ("Mula", "Ketu"),
    ("Purva Ashadha", "Venus"),
    ("Uttara Ashadha", "Sun"),
    ("Shravana", "Moon"),
    ("Dhanishta", "Mars"),
    ("Shatabhisha", "Rahu"),
    ("Purva Bhadrapada", "Jupiter"),
    ("Uttara Bhadrapada", "Saturn"),
    ("Revati", "Mercury"),
)

DASHA_YEARS = (
    ("Ketu", 7.0),
    ("Venus", 20.0),
    ("Sun", 6.0),
    ("Moon", 10.0),
    ("Mars", 7.0),
    ("Rahu", 18.0),
    ("Jupiter", 16.0),
    ("Saturn", 19.0),
    ("Mercury", 17.0),
)


def _norm360(deg: float) -> float:
    return deg % 360.0


def _julian_day(dt_utc: datetime) -> float:
    """Compute Julian Day Number in UTC (Meeus astronomical formula)."""
    dt = dt_utc.astimezone(timezone.utc)
    y = dt.year
    m = dt.month
    d = dt.day + (dt.hour + (dt.minute + dt.second / 60.0) / 60.0) / 24.0
    if m <= 2:
        y -= 1
        m += 12
    a = y // 100
    b = 2 - a + (a // 4)
    return math.floor(365.25 * (y + 4716)) + math.floor(30.6001 * (m + 1)) + d + b - 1524.5


def _lahiri_ayanamsa(jd: float) -> float:
    """Approximate Chitrapaksha (Lahiri) ayanamsa in degrees for JD."""
    years_since_2000 = (jd - 2451545.0) / 365.25
    return 23.8548 + (50.29 / 3600.0) * years_since_2000


def _solve_eccentric_anomaly(M_rad: float, e: float) -> float:
    E = M_rad
    for _ in range(8):
        E = E - (E - e * math.sin(E) - M_rad) / (1.0 - e * math.cos(E))
    return E


def _heliocentric_xy(d: float, N: float, i: float, w: float, a: float, e: float, M: float) -> tuple[float, float, float]:
    N_r, i_r, w_r, M_r = map(math.radians, (_norm360(N), i, _norm360(w), _norm360(M)))
    E = _solve_eccentric_anomaly(M_r, e)
    xv = a * (math.cos(E) - e)
    yv = a * (math.sqrt(max(0.0, 1.0 - e * e)) * math.sin(E))
    v = math.atan2(yv, xv)
    r = math.hypot(xv, yv)
    xh = r * (math.cos(N_r) * math.cos(v + w_r) - math.sin(N_r) * math.sin(v + w_r) * math.cos(i_r))
    yh = r * (math.sin(N_r) * math.cos(v + w_r) + math.cos(N_r) * math.sin(v + w_r) * math.cos(i_r))
    zh = r * (math.sin(v + w_r) * math.sin(i_r))
    return xh, yh, zh


def _tropical_longitudes_kepler(jd: float) -> Dict[str, float]:
    """Compute geocentric tropical ecliptic longitudes using Paul Schlyter's orbital elements."""
    d = jd - 2451543.5  # days since 1999 Dec 31 00:00 UT

    # Earth / Sun elements
    w_s = 282.9404 + 4.70935e-5 * d
    e_s = 0.016709 - 1.151e-9 * d
    M_s = _norm360(356.0470 + 0.9856002585 * d)
    E_s = _solve_eccentric_anomaly(math.radians(M_s), e_s)
    xv_s = math.cos(E_s) - e_s
    yv_s = math.sqrt(1.0 - e_s * e_s) * math.sin(E_s)
    v_s = math.atan2(yv_s, xv_s)
    r_s = math.hypot(xv_s, yv_s)
    sun_lon = _norm360(math.degrees(v_s) + w_s)
    xs = r_s * math.cos(math.radians(sun_lon))
    ys = r_s * math.sin(math.radians(sun_lon))

    # Moon (geocentric with primary evection/variation terms)
    N_m = _norm360(125.1228 - 0.0529538083 * d)
    w_m = _norm360(318.0634 + 0.1643573223 * d)
    M_m = _norm360(115.3654 + 13.0649929509 * d)
    Lm = _norm360(N_m + w_m + M_m)
    Ls = _norm360(w_s + M_s)
    D = Lm - Ls
    F = Lm - N_m
    xm, ym, _ = _heliocentric_xy(d, N_m, 5.1454, w_m, 60.2666, 0.054900, M_m)
    moon_raw = math.degrees(math.atan2(ym, xm))
    moon_lon = _norm360(
        moon_raw
        - 1.274 * math.sin(math.radians(M_m - 2 * D))
        + 0.658 * math.sin(math.radians(2 * D))
        - 0.186 * math.sin(math.radians(M_s))
        - 0.059 * math.sin(math.radians(2 * M_m - 2 * D))
        - 0.057 * math.sin(math.radians(M_m - 2 * D + M_s))
        + 0.053 * math.sin(math.radians(M_m + 2 * D))
        + 0.046 * math.sin(math.radians(2 * D - M_s))
        - 0.035 * math.sin(math.radians(M_m))
        - 0.011 * math.sin(math.radians(2 * F))
    )

    elements = {
        "Mercury": (48.3313 + 3.24587e-5 * d, 7.0047 + 5.00e-8 * d, 29.1241 + 1.01444e-5 * d, 0.387098, 0.205635 + 5.59e-10 * d, 168.6562 + 4.0923344368 * d),
        "Venus": (76.6799 + 2.46590e-5 * d, 3.3946 + 2.75e-8 * d, 54.8910 + 1.38374e-5 * d, 0.723330, 0.006773 - 1.302e-9 * d, 48.0052 + 1.6021302244 * d),
        "Mars": (49.5574 + 2.11081e-5 * d, 1.8497 - 1.78e-8 * d, 286.5016 + 2.92961e-5 * d, 1.523688, 0.093405 + 2.516e-9 * d, 18.6021 + 0.5240207766 * d),
        "Jupiter": (100.4542 + 2.76854e-5 * d, 1.3030 - 1.557e-7 * d, 273.8777 + 1.64505e-5 * d, 5.20256, 0.048498 + 4.469e-9 * d, 19.8950 + 0.0830853001 * d),
        "Saturn": (113.6634 + 2.38980e-5 * d, 2.4886 - 1.081e-7 * d, 339.3939 + 2.97661e-5 * d, 9.55475, 0.055546 - 9.499e-9 * d, 316.9670 + 0.0334442282 * d),
    }

    out = {"Sun": sun_lon, "Moon": moon_lon}
    for name, (N, i, w, a, e, M) in elements.items():
        xh, yh, _ = _heliocentric_xy(d, N, i, w, a, e, M)
        out[name] = _norm360(math.degrees(math.atan2(yh + ys, xh + xs)))

    out["Rahu"] = N_m
    out["Ketu"] = _norm360(N_m + 180.0)
    return out


def _describe_longitude(sidereal_deg: float) -> Dict[str, Any]:
    deg = _norm360(sidereal_deg)
    rasi_idx = int(deg // 30.0) % 12
    deg_in_sign = deg % 30.0
    nak_span = 360.0 / 27.0
    nak_idx = int(deg // nak_span) % 27
    nak_name, nak_lord = NAKSHATRAS[nak_idx]
    pada = int(((deg % nak_span) / nak_span) * 4.0) + 1
    return {
        "longitude_deg": round(deg, 2),
        "sign": RASIS[rasi_idx],
        "sign_degree": round(deg_in_sign, 2),
        "nakshatra": nak_name,
        "nakshatra_lord": nak_lord,
        "pada": pada,
    }


def _compute_vimshottari_dasha(birth_moon_sidereal: float, birth_dt_utc: datetime, target_dt_utc: datetime) -> Dict[str, Any]:
    nak_span = 360.0 / 27.0
    nak_idx = int(_norm360(birth_moon_sidereal) // nak_span) % 27
    _, start_lord = NAKSHATRAS[nak_idx]
    rem_fraction = 1.0 - ((_norm360(birth_moon_sidereal) % nak_span) / nak_span)

    lord_idx = next(i for i, (name, _) in enumerate(DASHA_YEARS) if name == start_lord)
    age_years = max(0.0, (target_dt_utc - birth_dt_utc).total_seconds() / (365.2425 * 86400.0))

    elapsed = 0.0
    first = True
    mahadasha = start_lord
    maha_progress = 0.0
    maha_span = DASHA_YEARS[lord_idx][1]

    for step in range(18):
        idx = (lord_idx + step) % len(DASHA_YEARS)
        lord_name, full_years = DASHA_YEARS[idx]
        span = full_years * rem_fraction if first else full_years
        first = False
        if elapsed + span > age_years:
            mahadasha = lord_name
            maha_span = full_years
            maha_progress = (age_years - elapsed) / max(span, 1e-9)
            break
        elapsed += span

    # Sub-period (Antardasha) proportional breakdown inside the active Mahadasha
    maha_idx = next(i for i, (name, _) in enumerate(DASHA_YEARS) if name == mahadasha)
    antar_elapsed = 0.0
    antardasha = mahadasha
    for offset in range(len(DASHA_YEARS)):
        sub_name, sub_years = DASHA_YEARS[(maha_idx + offset) % len(DASHA_YEARS)]
        frac = sub_years / 120.0
        if antar_elapsed + frac >= maha_progress:
            antardasha = sub_name
            break
        antar_elapsed += frac

    return {
        "birth_nakshatra": NAKSHATRAS[nak_idx][0],
        "mahadasha": mahadasha,
        "antardasha": antardasha,
        "age_years": round(age_years, 2),
        "mahadasha_total_years": maha_span,
    }


def _compute_sidereal_positions(dt_utc: datetime) -> tuple[str, float, Dict[str, float]]:
    jd = _julian_day(dt_utc)
    try:
        import swisseph as swe  # type: ignore

        swe.set_sid_mode(swe.SIDM_LAHIRI)
        ay = float(swe.get_ayanamsa_ut(jd))
        flags = swe.FLG_SWIEPH | swe.FLG_SIDEREAL
        mapping = {
            "Sun": swe.SUN,
            "Moon": swe.MOON,
            "Mercury": swe.MERCURY,
            "Venus": swe.VENUS,
            "Mars": swe.MARS,
            "Jupiter": swe.JUPITER,
            "Saturn": swe.SATURN,
            "Rahu": swe.MEAN_NODE,
        }
        pos: Dict[str, float] = {}
        for name, pid in mapping.items():
            res, _ = swe.calc_ut(jd, pid, flags)
            pos[name] = _norm360(float(res[0]))
        pos["Ketu"] = _norm360(pos["Rahu"] + 180.0)
        return "pyswisseph_lahiri", round(ay, 4), pos
    except Exception:
        ay = _lahiri_ayanamsa(jd)
        trop = _tropical_longitudes_kepler(jd)
        sid = {k: _norm360(v - ay) for k, v in trop.items()}
        return "python_kepler_lahiri", round(ay, 4), sid


def compute_vedic_chart(target_dt: Optional[datetime] = None) -> Dict[str, Any]:
    """Compute deterministic Sidereal (Lahiri) planetary positions, Nakshatras, and Tithi."""
    dt = target_dt or datetime.now(timezone.utc)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    dt_utc = dt.astimezone(timezone.utc)
    dt_ist = dt_utc.astimezone(IST)

    engine, ayanamsa, sidereal = _compute_sidereal_positions(dt_utc)
    planets = {name: _describe_longitude(deg) for name, deg in sidereal.items()}

    elong = _norm360(sidereal["Moon"] - sidereal["Sun"])
    tithi_num = int(elong // 12.0) + 1
    paksha = "Shukla" if tithi_num <= 15 else "Krishna"

    return {
        "engine": engine,
        "timestamp_utc": dt_utc.isoformat(),
        "timestamp_ist": dt_ist.isoformat(),
        "ayanamsa_lahiri_deg": ayanamsa,
        "paksha": paksha,
        "tithi_number": tithi_num,
        "moon_sign": planets["Moon"]["sign"],
        "moon_nakshatra": planets["Moon"]["nakshatra"],
        "sun_sign": planets["Sun"]["sign"],
        "planets": planets,
    }


def compute_birth_and_current_transits(
    *,
    birth_date: str = AKASH_NATAL_DEFAULTS["birth_date"],
    birth_time_ist: str = AKASH_NATAL_DEFAULTS["birth_time_ist"],
    birth_place: str = AKASH_NATAL_DEFAULTS["birth_place"],
    target_dt: Optional[datetime] = None,
    target_date_ist: Optional[str] = None,
) -> Dict[str, Any]:
    """Compute Akash's deterministic natal Moon/Sun baseline, Vimshottari Dasha, and current/target IST transits."""
    dt_now = target_dt
    if dt_now is None and target_date_ist:
        s = target_date_ist.strip()
        for fmt in ("%Y-%m-%d %H:%M", "%Y-%m-%d"):
            try:
                dt_now = datetime.strptime(s, fmt).replace(tzinfo=IST).astimezone(timezone.utc)
                break
            except ValueError:
                continue
    if dt_now is None:
        dt_now = datetime.now(timezone.utc)
    if dt_now.tzinfo is None:
        dt_now = dt_now.replace(tzinfo=timezone.utc)

    birth_local = datetime.strptime(f"{birth_date} {birth_time_ist}", "%Y-%m-%d %H:%M").replace(tzinfo=IST)
    birth_utc = birth_local.astimezone(timezone.utc)

    natal_chart = compute_vedic_chart(birth_utc)
    transit_chart = compute_vedic_chart(dt_now)
    dasha = _compute_vimshottari_dasha(
        natal_chart["planets"]["Moon"]["longitude_deg"],
        birth_utc,
        dt_now.astimezone(timezone.utc),
    )

    return {
        "natal": {
            "birth_date": birth_date,
            "birth_time_ist": birth_time_ist,
            "birth_place": birth_place,
            "moon_sign": natal_chart["moon_sign"],
            "moon_nakshatra": natal_chart["moon_nakshatra"],
            "sun_sign": natal_chart["sun_sign"],
            "planets": natal_chart["planets"],
        },
        "vimshottari_dasha": dasha,
        "current_transit": transit_chart,
    }
