#!/usr/bin/env python3
"""
Brazil Economic Monitor - data refresher
========================================
Downloads every series shown in Brazil_Economy_Dashboard.html, checks one observation
of each against its original source (verify_sources.py), and writes the data into the
HTML file between the BR_DATA markers. Standard library only: no pip installs needed.

    python update_data.py              refresh, verify and update the dashboard
    python update_data.py --check      refresh and verify, but do not write the HTML
    python update_data.py --no-verify  skip the source checks

Runs unattended twice a day through Windows Task Scheduler (see setup_schedule.ps1).
Every run is logged to logs/refresh_log.txt; the source checks are written to
verification_report.md. Exit code 0 = every source refreshed, 1 = at least one failed
(that series keeps its previous values and is flagged on the page).

Sources
    BCB SGS          https://api.bcb.gov.br/dados/serie/bcdata.sgs.{code}/dados
    IBGE SIDRA       https://apisidra.ibge.gov.br/values/...
    IMF SDMX 3.0     https://api.imf.org/external/sdmx/3.0   (CPI + ER -> real exchange rate,
                                                              PCPS commodity prices)
    U.S. EIA         Europe Brent spot price FOB, monthly (series RBRTE)
    MDIC ComexStat   https://api-comexstat.mdic.gov.br       (ranking of commodity exports)
    Yahoo Finance    https://query1.finance.yahoo.com        (IBOVESPA daily close; checked vs B3)
"""
from __future__ import annotations

import argparse
import csv
import datetime as dt
import io
import json
import logging
import logging.handlers
import re
import ssl
import subprocess
import sys
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

HERE = Path(__file__).resolve().parent
HTML_PATH = HERE / "Brazil_Economy_Dashboard.html"
LOG_DIR = HERE / "logs"
REPORT_PATH = HERE / "verification_report.md"
MARK_A, MARK_B = "/* BR_DATA:BEGIN */", "/* BR_DATA:END */"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/124.0 Safari/537.36")
TODAY = dt.date.today()

DISPLAY_YEARS = 10                                   # the dashboard shows the last 10 years
KEEP_FROM = dt.date(TODAY.year - DISPLAY_YEARS - 1, 1, 1)   # + 1 year for year-ago comparisons
RER_START = dt.date(1994, 1, 1)                      # RER* = average from Jan 1994 onwards
SCHEDULE = ["08:30", "18:30"]                        # local times used by setup_schedule.ps1

log = logging.getLogger("brmon")

# =============================================================================
# HTTP
# =============================================================================
def _curl(url: str, accept: str, timeout: int, data: bytes | None, ctype: str) -> bytes:
    """Fallback for hosts whose certificate chain Python cannot verify on Windows
    (curl uses the operating-system certificate store)."""
    cmd = ["curl", "-sS", "-L", "--fail", "--max-time", str(timeout), "-A", UA, "-H", f"Accept: {accept}"]
    if data is not None:
        cmd += ["-X", "POST", "-H", f"Content-Type: {ctype}", "--data-binary", "@-"]
    cmd.append(url)
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)   # no console flash when run by the scheduler
    p = subprocess.run(cmd, input=data, capture_output=True, timeout=timeout + 15, creationflags=flags)
    if p.returncode != 0:
        raise RuntimeError(f"curl exit {p.returncode}: {p.stderr.decode(errors='replace')[:200]}")
    return p.stdout


def http(url: str, accept: str = "application/json", timeout: int = 60,
         data: bytes | None = None, ctype: str = "application/json", tries: int = 3,
         extra: dict | None = None) -> bytes:
    last: Exception | None = None
    bust = False
    for attempt in range(tries):
        u = url + (("&" if "?" in url else "?") + f"_cb={int(time.time() * 1000)}" if bust else "")
        headers = {"User-Agent": UA, "Accept": accept, "Cache-Control": "no-cache", **(extra or {})}
        if data is not None:
            headers["Content-Type"] = ctype
        try:
            with urllib.request.urlopen(urllib.request.Request(u, data=data, headers=headers), timeout=timeout) as r:
                return r.read()
        except urllib.error.HTTPError as e:
            last = e
            if e.code == 304:  # the BCB cache occasionally answers 304 to a plain GET
                bust = True
                continue
            if e.code in (429, 500, 502, 503, 504):
                time.sleep(2 * (attempt + 1))
                continue
            body = e.read()[:200].decode("utf-8", "replace")
            raise RuntimeError(f"HTTP {e.code} for {url}: {body}") from None
        except urllib.error.URLError as e:
            last = e
            if isinstance(e.reason, ssl.SSLError):
                return _curl(url, accept, timeout, data, ctype)
            time.sleep(2 * (attempt + 1))
        except (TimeoutError, ConnectionError) as e:
            last = e
            time.sleep(2 * (attempt + 1))
    raise RuntimeError(f"failed after {tries} tries: {url} ({last})")


# =============================================================================
# Date helpers
# =============================================================================
def add_months(d: dt.date, n: int) -> dt.date:
    m = d.year * 12 + (d.month - 1) + n
    return dt.date(m // 12, m % 12 + 1, 1)


def rnd(series, nd=2):
    return [[d.isoformat(), round(v, nd)] for d, v in series]


def since(series, start: dt.date):
    return [(d, v) for d, v in series if d >= start]


# =============================================================================
# Source adapters
# =============================================================================
def bcb(code: int, start: dt.date = dt.date(1980, 1, 1), daily: bool = False):
    """BCB SGS series -> sorted [(date, value)]. Daily series are fetched in
    10-year windows (the API refuses longer ones) and capped at today, because
    the Selic target series is pre-filled until the next Copom meeting."""
    windows = []
    if daily:
        s = start
        while s <= TODAY:
            e = min(dt.date(s.year + 10, 1, 1) - dt.timedelta(days=1), TODAY)
            windows.append((s, e))
            s = e + dt.timedelta(days=1)
    else:
        windows = [(start, TODAY)]
    out: dict[dt.date, float] = {}
    for s, e in windows:
        url = (f"https://api.bcb.gov.br/dados/serie/bcdata.sgs.{code}/dados?formato=json"
               f"&dataInicial={s:%d/%m/%Y}&dataFinal={e:%d/%m/%Y}")
        try:
            rows = json.loads(http(url))
        except RuntimeError as ex:
            if "HTTP 404" in str(ex):  # empty window
                continue
            raise
        for r in rows:
            v = r.get("valor")
            if v in (None, ""):
                continue
            out[dt.datetime.strptime(r["data"], "%d/%m/%Y").date()] = float(v)
    if not out:
        raise RuntimeError(f"SGS {code}: no observations")
    return sorted(out.items())


def sidra(table: int, variables: str, classif: str, kind: str, periods: str = "all"):
    """IBGE SIDRA table -> {variable_code: sorted [(date, value)]}.
    Quarters are dated on the first day of the quarter's last month (Q2 -> June 1)."""
    path = f"t/{table}/n1/all/v/{variables}/p/{periods}" + (f"/{classif}" if classif else "")
    rows = json.loads(http(f"https://apisidra.ibge.gov.br/values/{path}?formato=json", timeout=120))
    head, body = rows[0], rows[1:]
    pkey = next(k for k, v in head.items() if re.match(r"^(Trimestre|Mês)( Móvel)? \(Código\)$", v))
    vkey = next(k for k, v in head.items() if v == "Variável (Código)")
    out: dict[str, list] = {}
    for r in body:
        try:
            val = float(r["V"])
        except (TypeError, ValueError):
            continue  # '-', '...', 'X' = not available
        code = r[pkey]
        y, n = int(code[:4]), int(code[4:])
        d = dt.date(y, n * 3, 1) if kind == "Q" else dt.date(y, n, 1)
        out.setdefault(r[vkey], []).append((d, val))
    if not out:
        raise RuntimeError(f"SIDRA {table}: no observations")
    return {k: sorted(v) for k, v in out.items()}


IMF_DATA = "https://api.imf.org/external/sdmx/3.0/data/dataflow"
IMF_CSV = "application/vnd.sdmx.data+csv;version=2.0.0"


def _parse_imf_csv(text: str):
    out: dict[dt.date, float] = {}
    for r in csv.DictReader(io.StringIO(text)):
        cols = {k.split(":")[0].strip().upper(): (v or "").strip() for k, v in r.items() if k}
        m = re.match(r"^(\d{4})-?M?(\d{2})$", cols.get("TIME_PERIOD", ""))
        if not m:
            continue
        try:
            v = float(cols.get("OBS_VALUE", ""))
        except ValueError:
            continue
        if cols.get("SCALE"):
            try:
                v *= 10 ** float(cols["SCALE"])
            except ValueError:
                pass
        if v > 0:
            out[dt.date(int(m[1]), int(m[2]), 1)] = v
    return sorted(out.items())


def imf_monthly(agency: str, flow: str, key: str):
    """Same request strategy as the RER app: latest version ('~'), then '+'."""
    last = None
    for ver in ("~", "+"):
        try:
            text = http(f"{IMF_DATA}/{agency}/{flow}/{ver}/{key}", accept=IMF_CSV, timeout=120)
            s = _parse_imf_csv(text.decode("utf-8", "replace"))
            if s:
                return s
            last = "parsed OK but no monthly observations"
        except RuntimeError as e:
            last = e
    raise RuntimeError(f"IMF {flow}/{key}: {last}")


def eia_brent_monthly():
    """U.S. EIA, Europe Brent spot price FOB (US$/barrel), monthly average (series RBRTE)."""
    t = http("https://www.eia.gov/dnav/pet/hist/LeafHandler.ashx?n=PET&s=RBRTE&f=M", accept="text/html").decode("utf-8", "replace")
    out = []
    for y, rest in re.findall(r"<td class='B4'>(?:&nbsp;)*\s*(\d{4})</td>(.*?)</tr>", t, re.S):
        for m, v in enumerate(re.findall(r"<td class='B3'>([^<]*)</td>", rest)[:12], 1):
            try:
                out.append((dt.date(int(y), m, 1), float(v.replace(",", ""))))
            except ValueError:
                pass
    if len(out) < 24:
        raise RuntimeError("EIA Brent table not found")
    return sorted(out)


def yahoo_daily(symbol: str, start: dt.date):
    p1 = int(dt.datetime(start.year, start.month, start.day, tzinfo=dt.timezone.utc).timestamp())
    p2 = int(time.time()) + 86400
    last = None
    for host in ("query1", "query2"):
        url = (f"https://{host}.finance.yahoo.com/v8/finance/chart/{urllib.request.quote(symbol)}"
               f"?period1={p1}&period2={p2}&interval=1d&events=history")
        try:
            res = json.loads(http(url))["chart"]["result"][0]
            break
        except (RuntimeError, KeyError, IndexError, TypeError) as e:
            last = e
    else:
        raise RuntimeError(f"Yahoo {symbol}: {last}")
    off = res["meta"].get("gmtoffset", -10800)
    raw: dict[dt.date, float] = {}
    for t, c in zip(res.get("timestamp", []), res["indicators"]["quote"][0]["close"]):
        if c is None or c <= 0:
            continue
        raw[dt.datetime.fromtimestamp(t + off, dt.timezone.utc).date()] = float(c)
    s = sorted(raw.items())
    # drop isolated bad ticks (> 15% away from both neighbours, same direction)
    clean = s[:1]
    for i in range(1, len(s) - 1):
        p, c, n = s[i - 1][1], s[i][1], s[i + 1][1]
        if (c / p - 1) * (c / n - 1) > 0 and abs(c / p - 1) > 0.15 and abs(c / n - 1) > 0.15:
            continue
        clean.append(s[i])
    clean += s[-1:]
    mt = res["meta"].get("regularMarketTime")
    asof = dt.datetime.fromtimestamp(mt + off, dt.timezone.utc).strftime("%Y-%m-%d %H:%M") if mt else None
    return clean, asof


# =============================================================================
# Transformations
# =============================================================================
def accumulate_12m(monthly):
    """Monthly % changes -> 12-month accumulated % change (needs 12 consecutive months)."""
    vals = dict(monthly)
    out = []
    for d, _ in monthly:
        win = [vals.get(add_months(d, -k)) for k in range(12)]
        if any(x is None for x in win):
            continue
        p = 1.0
        for x in win:
            p *= 1 + x / 100
        out.append((d, (p - 1) * 100))
    return out


def selic_steps(daily):
    """Daily target -> change points plus a point on the 1st of every month
    (so hover look-ups always find the rate in force), ending today."""
    changes = []
    for d, v in daily:
        if not changes or v != changes[-1][1]:
            changes.append((d, v))

    def in_force(day):
        val = None
        for d, v in changes:
            if d > day:
                break
            val = v
        return val

    pts = dict(changes)
    m = add_months(dt.date(changes[0][0].year, changes[0][0].month, 1), 1)
    while m <= TODAY:
        pts.setdefault(m, in_force(m))
        m = add_months(m, 1)
    pts[TODAY] = in_force(TODAY)
    return sorted(pts.items())


def asof_join(dates_values, ref):
    """For each (date, x) divide by the latest ref value on or before that date."""
    ref = sorted(ref)
    out, j, cur = [], 0, None
    for d, x in dates_values:
        while j < len(ref) and ref[j][0] <= d:
            cur = ref[j][1]
            j += 1
        if cur:
            out.append((d, x / cur))
    return out


# =============================================================================
# Commodity exports
# =============================================================================
# Candidate commodity exports: HS4 headings (ComexStat) -> benchmark price.
# 'wb' = matching World Bank Pink Sheet column and factor to the dashboard unit (used by the checks).
COMMODITIES = [
    {"name": "Crude oil", "hs4": ["2709"], "src": "EIA", "pcps": "POILBRE", "unit": "US$/barrel",
     "bench": "Europe Brent spot price FOB (U.S. EIA)", "wb": ("Crude oil, Brent", 1.0)},
    {"name": "Soybeans", "hs4": ["1201"], "src": "IMF", "pcps": "PSOYB", "unit": "US$/metric ton",
     "bench": "CBOT soybean futures, No. 2 yellow (IMF PSOYB)", "wb": ("Soybeans", 1.0)},
    {"name": "Iron ore", "hs4": ["2601"], "src": "IMF", "pcps": "PIORECR", "unit": "US$/dry metric ton",
     "bench": "62% Fe fines, CFR Tianjin (IMF PIORECR)", "wb": ("Iron ore, cfr spot", 1.0)},
    {"name": "Beef", "hs4": ["0201", "0202"], "src": "IMF", "pcps": "PBEEF", "unit": "US¢/pound",
     "bench": "AU/NZ frozen boneless beef, CIF US port (IMF PBEEF)", "wb": ("Beef **", 100 / 2.20462)},
    {"name": "Coffee", "hs4": ["0901"], "src": "IMF", "pcps": "PCOFFOTM", "unit": "US¢/pound",
     "bench": "Other mild arabica (IMF PCOFFOTM)", "wb": ("Coffee, Arabica", 100 / 2.20462)},
    {"name": "Sugar", "hs4": ["1701"], "src": "IMF", "pcps": "PSUGAISA", "unit": "US¢/pound",
     "bench": "ISA free-market raw sugar (IMF PSUGAISA)", "wb": ("Sugar, world", 100 / 2.20462)},
    {"name": "Poultry", "hs4": ["0207"], "src": "IMF", "pcps": "PPOULT", "unit": "US¢/pound",
     "bench": "US whole broilers (IMF PPOULT)", "wb": ("Chicken **", 100 / 2.20462)},
    {"name": "Corn", "hs4": ["1005"], "src": "IMF", "pcps": "PMAIZMT", "unit": "US$/metric ton",
     "bench": "US No. 2 yellow, Gulf (IMF PMAIZMT)", "wb": ("Maize", 1.0)},
    {"name": "Soybean meal", "hs4": ["2304"], "src": "IMF", "pcps": "PSMEA", "unit": "US$/metric ton",
     "bench": "Chicago soybean meal futures (IMF PSMEA)", "wb": ("Soybean meal", 1.0)},
    {"name": "Cotton", "hs4": ["5201"], "src": "IMF", "pcps": "PCOTTIND", "unit": "US¢/pound",
     "bench": "Cotlook A index (IMF PCOTTIND)", "wb": ("Cotton, A Index", 100 / 2.20462)},
]
DEFAULT_TOP = ["Crude oil", "Soybeans", "Iron ore", "Beef"]  # 2025 ranking, used if ComexStat is down


def export_ranking():
    upd = json.loads(http("https://api-comexstat.mdic.gov.br/general/dates/updated"))["data"]
    year = int(upd["year"]) if int(upd["monthNumber"]) == 12 else int(upd["year"]) - 1
    body = json.dumps({"flow": "export", "monthDetail": False,
                       "period": {"from": f"{year}-01", "to": f"{year}-12"},
                       "filters": [], "details": ["heading"], "metrics": ["metricFOB"]}).encode()
    rows = json.loads(http("https://api-comexstat.mdic.gov.br/general?language=en",
                           data=body, timeout=120))["data"]["list"]
    fob = {r["headingCode"]: float(r["metricFOB"]) for r in rows}
    total = sum(fob.values())
    ranked = sorted(({**c, "fob": sum(fob.get(h, 0.0) for h in c["hs4"])} for c in COMMODITIES),
                    key=lambda c: -c["fob"])
    return year, total, ranked


def commodity_prices(c):
    if c["src"] == "EIA":
        return eia_brent_monthly(), "U.S. EIA, Europe Brent spot price FOB (RBRTE), monthly average"
    return (imf_monthly("IMF.RES", "PCPS", f"G001.{c['pcps']}.USD.M"),
            f"IMF Primary Commodity Prices (PCPS) {c['pcps']}, monthly average")


# =============================================================================
# Series metadata shown on the page (units, frequency, source, transformation)
# =============================================================================
SGS = "https://www3.bcb.gov.br/sgspub/consultarvalores/telaCvsSelecionarSeries.paint"
INFO = {
    "gdp": dict(label="GDP growth, last 4 quarters", unit="% change, real (4 quarters vs previous 4)", freq="Quarterly",
                source="IBGE, Quarterly National Accounts – SIDRA table 5932, var. 6562 (GDP at market prices)",
                url="https://sidra.ibge.gov.br/tabela/5932"),
    "ipca": dict(label="IPCA inflation, 12 months", unit="% change over 12 months", freq="Monthly",
                 source="IBGE (IPCA), via BCB SGS 13522", url=SGS),
    "core": dict(label="Core inflation IPCA-EX3, 12 months", unit="% change over 12 months", freq="Monthly",
                 source="BCB SGS 27839 – IPCA-EX3 core (excludes food and energy), monthly % change", url=SGS),
    "selic": dict(label="Selic target", unit="% per year", freq="Daily (changes at Copom meetings)",
                  source="BCB SGS 432 – Selic target set by the Copom", url=SGS),
    "debt_gdp": dict(label="Gross general government debt", unit="% of GDP", freq="Monthly",
                     source="BCB SGS 13762 – gross general government debt (2008 methodology)", url=SGS),
    "interest_gdp": dict(label="Nominal interest, consolidated public sector", unit="% of GDP, sum of last 12 months",
                         freq="Monthly", source="BCB SGS 5760 – public sector borrowing requirement, nominal interest, "
                         "12-month flow, excluding FX valuation", url=SGS),
    "rer": dict(label="Real exchange rate RER(t), R$ vs US$", unit="index, average Jan 1994–latest = 100", freq="Monthly",
                source="IMF SDMX 3.0 – CPI (IMF.STA/CPI: BRA, USA, all items) and exchange rate (IMF.STA/ER: BRA.XDC_USD.PA_RT.M)",
                url="https://data.imf.org"),
    "fx_nominal": dict(label="Nominal exchange rate S(t)", unit="R$ per US$, monthly average", freq="Monthly",
                       source="IMF.STA/ER – BRA.XDC_USD.PA_RT.M (BRL per USD, period average)", url="https://data.imf.org"),
    "unemp": dict(label="Unemployment rate", unit="% of the labour force (age 14+)", freq="Monthly (rolling quarter)",
                  source="IBGE PNAD Contínua, via BCB SGS 24369", url=SGS),
    "ibov": dict(label="IBOVESPA", unit="index points", freq="Daily (trading days)",
                 source="B3 (index owner); retrieved from Yahoo Finance ^BVSP", url="https://www.b3.com.br"),
    "ibov_usd": dict(label="IBOVESPA in US dollars", unit="index points ÷ R$ per US$", freq="Daily (trading days)",
                     source="IBOVESPA ÷ BCB SGS 1 (US dollar selling rate, R$ per US$) of the same day", url=SGS),
    "icbr_brl": dict(label="IC-Br total, in R$", unit="index, Dec 2005 = 100", freq="Monthly (average prices)", source="BCB SGS 27574", url=SGS),
    "icbr_brl_agro": dict(label="IC-Br agriculture, in R$", unit="index, Dec 2005 = 100", freq="Monthly (average prices)", source="BCB SGS 27575", url=SGS),
    "icbr_brl_metal": dict(label="IC-Br metals, in R$", unit="index, Dec 2005 = 100", freq="Monthly (average prices)", source="BCB SGS 27576", url=SGS),
    "icbr_brl_energy": dict(label="IC-Br energy, in R$", unit="index, Dec 2005 = 100", freq="Monthly (average prices)", source="BCB SGS 27577", url=SGS),
    "icbr_usd": dict(label="IC-Br total, in US$", unit="index, Dec 2005 = 100", freq="Monthly (average prices)", source="BCB SGS 29042", url=SGS),
    "icbr_usd_agro": dict(label="IC-Br agriculture, in US$", unit="index, Dec 2005 = 100", freq="Monthly (average prices)", source="BCB SGS 29041", url=SGS),
    "icbr_usd_metal": dict(label="IC-Br metals, in US$", unit="index, Dec 2005 = 100", freq="Monthly (average prices)", source="BCB SGS 29040", url=SGS),
    "icbr_usd_energy": dict(label="IC-Br energy, in US$", unit="index, Dec 2005 = 100", freq="Monthly (average prices)", source="BCB SGS 29039", url=SGS),
    "hh_debt": dict(label="Household debt / income", unit="% of income over the last 12 months", freq="Monthly",
                    source="BCB SGS 29037 – household debt with the financial system / income (RNDBF)", url=SGS),
    "hh_service": dict(label="Debt service / income", unit="% of monthly income, seasonally adjusted", freq="Monthly",
                       source="BCB SGS 29034 – household debt service / income (RNDBF), s.a.", url=SGS),
    "hh_delinq": dict(label="Delinquency rate, households", unit="% of household loans 90+ days past due", freq="Monthly",
                      source="BCB SGS 21084 – delinquency, individuals, total", url=SGS),
    "ind_yoy": dict(label="Industrial output, month vs same month a year earlier", unit="% change in volume", freq="Monthly",
                    source="IBGE PIM-PF – SIDRA table 8888, var. 11602 (general industry)", url="https://sidra.ibge.gov.br/tabela/8888"),
    "ind_12m": dict(label="Industrial output, last 12 months vs previous 12", unit="% change in volume", freq="Monthly",
                    source="IBGE PIM-PF – SIDRA table 8888, var. 11604 (general industry)", url="https://sidra.ibge.gov.br/tabela/8888"),
}


# =============================================================================
# Build every series
# =============================================================================
def build():
    S: dict[str, list] = {}
    meta: dict = {}
    errors: dict[str, str] = {}

    tasks = {
        "gdp": lambda: sidra(5932, "6562", "c11255/90707", "Q")["6562"],
        "ipca_12m": lambda: bcb(13522, KEEP_FROM),
        "ex3_m": lambda: bcb(27839, add_months(KEEP_FROM, -12)),
        "selic_d": lambda: bcb(432, KEEP_FROM, daily=True),
        "debt_gdp": lambda: bcb(13762, KEEP_FROM),
        "interest_gdp": lambda: bcb(5760, KEEP_FROM),
        # real exchange rate (IMF, as in the RER app: country 1 = USA, country 2 = Brazil)
        "cpi_bra": lambda: imf_monthly("IMF.STA", "CPI", "BRA.CPI._T.IX.M"),
        "cpi_usa": lambda: imf_monthly("IMF.STA", "CPI", "USA.CPI._T.IX.M"),
        "er_bra": lambda: imf_monthly("IMF.STA", "ER", "BRA.XDC_USD.PA_RT.M"),
        "unemp": lambda: bcb(24369, KEEP_FROM),
        "ibov": lambda: yahoo_daily("^BVSP", KEEP_FROM),
        "usdbrl_d": lambda: bcb(1, KEEP_FROM, daily=True),
        "icbr_brl": lambda: bcb(27574, KEEP_FROM), "icbr_brl_agro": lambda: bcb(27575, KEEP_FROM),
        "icbr_brl_metal": lambda: bcb(27576, KEEP_FROM), "icbr_brl_energy": lambda: bcb(27577, KEEP_FROM),
        "icbr_usd": lambda: bcb(29042, KEEP_FROM), "icbr_usd_agro": lambda: bcb(29041, KEEP_FROM),
        "icbr_usd_metal": lambda: bcb(29040, KEEP_FROM), "icbr_usd_energy": lambda: bcb(29039, KEEP_FROM),
        "ranking": export_ranking,
        "hh_debt": lambda: bcb(29037, KEEP_FROM), "hh_service": lambda: bcb(29034, KEEP_FROM),
        "hh_delinq": lambda: bcb(21084, KEEP_FROM),
        "pim": lambda: sidra(8888, "11602,11604", "c544/129314", "M"),
    }
    raw: dict = {}
    with ThreadPoolExecutor(max_workers=6) as pool:
        futs = {k: pool.submit(f) for k, f in tasks.items()}
        for k, f in futs.items():
            try:
                raw[k] = f.result()
            except Exception as e:  # noqa: BLE001 - report every failure, keep going
                errors[k] = f"{type(e).__name__}: {e}"

    def put(key, fn):
        try:
            S[key] = fn()
        except Exception as e:  # noqa: BLE001
            errors.setdefault(key, f"{type(e).__name__}: {e}")

    put("gdp", lambda: rnd(since(raw["gdp"], KEEP_FROM), 1))
    put("ipca", lambda: rnd(raw["ipca_12m"]))
    put("core", lambda: rnd(since(accumulate_12m(raw["ex3_m"]), KEEP_FROM)))
    put("selic", lambda: rnd(since(selic_steps(raw["selic_d"]), KEEP_FROM)))
    put("debt_gdp", lambda: rnd(raw["debt_gdp"]))
    put("interest_gdp", lambda: rnd(raw["interest_gdp"]))

    def rer():
        cb, cu, e = dict(raw["cpi_bra"]), dict(raw["cpi_usa"]), dict(raw["er_bra"])
        dates = sorted(d for d in set(cb) & set(cu) & set(e) if d >= RER_START)
        if not dates:
            raise RuntimeError("no overlapping CPI/FX months")
        # S = BRL per USD (USD per USD = 1); RER = S * P_USA / P_BRA. Full history kept for RER*.
        S["fx_nominal"] = [[d.isoformat(), round(e[d], 4)] for d in dates]
        return [[d.isoformat(), float(f"{e[d] * cu[d] / cb[d]:.6g}")] for d in dates]
    put("rer", rer)

    put("unemp", lambda: rnd(raw["unemp"], 1))

    def ibov():
        s, asof = raw["ibov"]
        meta["ibov_asof"] = asof
        return rnd(s, 2)
    put("ibov", ibov)
    put("ibov_usd", lambda: rnd(asof_join(raw["ibov"][0], raw["usdbrl_d"]), 2))

    for k in ("icbr_brl", "icbr_brl_agro", "icbr_brl_metal", "icbr_brl_energy",
              "icbr_usd", "icbr_usd_agro", "icbr_usd_metal", "icbr_usd_energy"):
        put(k, lambda k=k: rnd(raw[k]))

    # top-4 commodity exports and their benchmark prices
    if "ranking" in raw:
        year, total, ranked = raw["ranking"]
        top = ranked[:4]
    else:
        year, total = None, None
        top = [next(c for c in COMMODITIES if c["name"] == n) | {"fob": None} for n in DEFAULT_TOP]
    items = []
    for i, c in enumerate(top, 1):
        key = f"cmd_{i}"
        src_note = {}

        def fetch(c=c, src_note=src_note):
            try:
                s, src = commodity_prices(c)
            except Exception as e:  # noqa: BLE001 - EIA page down: fall back to the IMF series
                if c["src"] != "EIA":
                    raise
                log.warning("EIA Brent unavailable (%s); using IMF POILBRE instead", e)
                s, src = imf_monthly("IMF.RES", "PCPS", f"G001.{c['pcps']}.USD.M"), "IMF PCPS POILBRE (fallback: EIA unavailable)"
            src_note["src"] = src
            return rnd(since(s, KEEP_FROM), 2)
        put(key, fetch)
        INFO[key] = dict(label=f"{c['name']} price", unit=c["unit"] + ", monthly average", freq="Monthly",
                         source=src_note.get("src", c["bench"]), url="https://www.eia.gov/dnav/pet/hist/RBRTEm.htm"
                         if c["src"] == "EIA" else "https://data.imf.org/en/datasets/IMF.RES:PCPS")
        items.append({"key": key, "name": c["name"], "unit": c["unit"], "bench": c["bench"], "src": c["src"],
                      "pcps": c["pcps"], "wb": c["wb"],
                      "fob_bn": round(c["fob"] / 1e9, 1) if c.get("fob") else None,
                      "share": round(100 * c["fob"] / total, 1) if c.get("fob") and total else None})
    meta["exports"] = {"year": year, "items": items,
                       "source": "MDIC ComexStat" if year else "fallback list (ComexStat unavailable)"}

    put("hh_debt", lambda: rnd(raw["hh_debt"]))
    put("hh_service", lambda: rnd(raw["hh_service"]))
    put("hh_delinq", lambda: rnd(raw["hh_delinq"]))
    put("ind_yoy", lambda: rnd(since(raw["pim"]["11602"], KEEP_FROM), 1))
    put("ind_12m", lambda: rnd(since(raw["pim"]["11604"], KEEP_FROM), 1))
    return S, meta, errors


# =============================================================================
# HTML read / write, logging
# =============================================================================
def read_previous():
    if not HTML_PATH.exists():
        return {}
    m = re.search(re.escape(MARK_A) + r"\s*window\.BR_DATA\s*=\s*(\{.*\});\s*" + re.escape(MARK_B),
                  HTML_PATH.read_text(encoding="utf-8"), re.S)
    if not m:
        return {}
    try:
        return json.loads(m.group(1))
    except json.JSONDecodeError:
        return {}


def write_html(data: dict):
    html = HTML_PATH.read_text(encoding="utf-8")
    payload = json.dumps(data, separators=(",", ":"), ensure_ascii=False).replace("</", "<\\/")
    block = f"{MARK_A}\nwindow.BR_DATA = {payload};\n{MARK_B}"
    new, n = re.subn(re.escape(MARK_A) + r".*?" + re.escape(MARK_B), lambda _m: block, html, flags=re.S)
    if n != 1:
        raise SystemExit(f"Could not find the BR_DATA markers in {HTML_PATH.name}")
    tmp = HTML_PATH.with_suffix(".tmp")
    tmp.write_text(new, encoding="utf-8")
    tmp.replace(HTML_PATH)   # atomic swap: an open browser never sees a half-written file


def setup_logging():
    LOG_DIR.mkdir(exist_ok=True)
    log.setLevel(logging.INFO)
    fmt = logging.Formatter("%(asctime)s  %(levelname)-7s %(message)s", "%Y-%m-%d %H:%M:%S")
    fh = logging.handlers.RotatingFileHandler(LOG_DIR / "refresh_log.txt", maxBytes=1_000_000,
                                              backupCount=3, encoding="utf-8")
    fh.setFormatter(fmt)
    log.addHandler(fh)
    if sys.stdout is not None:  # pythonw (scheduled runs) has no console
        if hasattr(sys.stdout, "reconfigure"):
            sys.stdout.reconfigure(encoding="utf-8")
        sh = logging.StreamHandler(sys.stdout)
        sh.setFormatter(logging.Formatter("%(message)s"))
        log.addHandler(sh)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--check", action="store_true", help="refresh and verify; do not write the HTML")
    ap.add_argument("--no-verify", action="store_true", help="skip the checks against original sources")
    args = ap.parse_args()
    setup_logging()

    t0 = time.time()
    started = dt.datetime.now().astimezone()
    stamp = started.isoformat(timespec="seconds")
    log.info("=" * 72)
    log.info("Refresh started (%s)", "check only" if args.check else "scheduled/manual run")
    series, meta, errors = build()

    prev = read_previous()
    prev_meta = prev.get("meta") or {}
    prev_retrieved = prev_meta.get("retrieved") or {}
    retrieved, kept = {}, []
    for k in list(series):
        retrieved[k] = stamp
    for k, v in (prev.get("series") or {}).items():
        if k not in series and v and k in INFO:
            series[k] = v
            kept.append(k)
            retrieved[k] = prev_retrieved.get(k) or prev.get("generated")
    meta["retrieved"] = retrieved
    meta["info"] = {k: v for k, v in INFO.items() if k in series}

    log.info("%-16s%6s  %-11s%-11s%14s", "series", "obs", "first", "last", "last value")
    for k in sorted(series):
        v = series[k]
        log.info("%-16s%6d  %-11s%-11s%14s%s", k, len(v), v[0][0], v[-1][0], f"{v[-1][1]:,.2f}",
                 "  (kept previous)" if k in kept else "")
    ex = meta.get("exports", {})
    log.info("Top commodity exports (%s): %s", ex.get("year") or "fallback",
             ", ".join(f"{i['name']} (US${i['fob_bn']}B)" if i["fob_bn"] else i["name"] for i in ex.get("items", [])))
    for k, e in errors.items():
        log.error("source failed: %s: %s", k, e[:220])

    ok = not errors
    meta["schedule"] = SCHEDULE
    meta["display_years"] = DISPLAY_YEARS
    meta["rer_start"] = RER_START.isoformat()
    meta["last_attempt"] = stamp
    meta["last_success"] = stamp if ok else prev_meta.get("last_success")
    meta["sources_failed"] = sorted(errors)

    if not args.no_verify:
        import verify_sources  # local module, same folder
        try:
            meta["verification"] = verify_sources.run(series, meta, log)
            verify_sources.write_report(meta["verification"], REPORT_PATH, meta)
            v = meta["verification"]
            log.info("Source checks: %d passed, %d differ, %d could not be run -> %s",
                     v["passed"], v["failed"], v["errors"], REPORT_PATH.name)
        except Exception as e:  # noqa: BLE001 - a broken check must not block the refresh
            log.exception("verification step failed: %s", e)
            meta["verification"] = prev_meta.get("verification")
    else:
        meta["verification"] = prev_meta.get("verification")

    data = {"generated": started.strftime("%Y-%m-%d %H:%M"), "series": series, "meta": meta,
            "stale": sorted(kept), "errors": {k: e[:300] for k, e in errors.items()}}
    if args.check:
        log.info("--check: HTML not written (%.0fs)", time.time() - t0)
    else:
        write_html(data)
        log.info("Wrote %s", HTML_PATH.name)
    log.info("Refresh %s in %.0fs: %d series, %d source(s) failed",
             "SUCCEEDED" if ok else "FINISHED WITH ERRORS", time.time() - t0, len(series), len(errors))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
