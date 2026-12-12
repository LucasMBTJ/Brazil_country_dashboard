#!/usr/bin/env python3
"""
Checks one observation of every dashboard series against its ORIGINAL source.

Called by update_data.py after each refresh (results go into the dashboard and into
verification_report.md). Can also be run on its own against the data already in the HTML:

    python verify_sources.py

Approach: each check reaches the original publisher through a different route from the one
the refresh uses (e.g. IBGE's own SIDRA tables instead of the BCB copy, B3 instead of Yahoo,
the BCB SOAP web service instead of the REST API, BLS instead of the IMF's copy of US CPI).
Where the dashboard transforms the data (12-month compounding, 4-quarter growth, real exchange
rate, US$ conversion), the check recomputes the transformation from the original figures.

Status: match       = same figure within rounding tolerance
        consistent  = independent cross-check within the expected range (different compiler/benchmark)
        mismatch    = outside tolerance (investigate)
        error       = the source could not be reached in this run
"""
from __future__ import annotations

import base64
import datetime as dt
import html as htmlmod
import io
import json
import re
import statistics
import sys
import urllib.parse
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path

import update_data as U

SOAP_URL = "https://www3.bcb.gov.br/wssgs/services/FachadaWSSGS"


# ----------------------------------------------------------------------------- helpers
def _d(s: str) -> dt.date:
    return dt.date.fromisoformat(s)


def series_map(S, key):
    return {_d(d): v for d, v in S[key]}


def last(S, key):
    d, v = S[key][-1]
    return _d(d), v


def fmt_month(d: dt.date) -> str:
    return d.strftime("%b %Y")


def bcb_soap(code: int, start: dt.date, end: dt.date) -> dict[dt.date, float]:
    """BCB SGS through its SOAP web service (independent of the REST API used by the refresh)."""
    env = ('<?xml version="1.0" encoding="UTF-8"?><soapenv:Envelope xmlns:soapenv="http://schemas.xmlsoap.org/soap/envelope/" '
           'xmlns:pub="http://publico.ws.casosdeuso.sgs.pec.bcb.gov.br"><soapenv:Header/><soapenv:Body><pub:getValoresSeriesXML>'
           f'<in0><item>{code}</item></in0><in1>{start:%d/%m/%Y}</in1><in2>{end:%d/%m/%Y}</in2>'
           '</pub:getValoresSeriesXML></soapenv:Body></soapenv:Envelope>')
    t = U.http(SOAP_URL, accept="text/xml", data=env.encode(), ctype="text/xml; charset=utf-8",
               extra={"SOAPAction": ""}, tries=2).decode("latin-1")
    t = htmlmod.unescape(htmlmod.unescape(t))
    out = {}
    for dat, val in re.findall(r"<DATA>([^<]*)</DATA>\s*<VALOR>([^<]*)</VALOR>", t):
        parts = [int(x) for x in dat.split("/")]
        d = dt.date(parts[1], parts[0], 1) if len(parts) == 2 else dt.date(parts[2], parts[1], parts[0])
        try:
            out[d] = float(val.replace(",", "."))
        except ValueError:
            pass
    if not out:
        raise RuntimeError(f"SOAP SGS {code}: no values")
    return out


def result(cid, series, what, dash, src, tol, source, url, method, kind="abs", status=None, note=""):
    if src is None or dash is None:
        diff = None
        st = status or "error"
    else:
        diff = (dash - src) if kind == "abs" else 100 * (dash / src - 1)
        st = status or ("match" if abs(diff) <= tol + 1e-9 else "mismatch")
    unit = " pp" if kind == "abs" else "%"
    return {"id": cid, "series": series, "what": what, "dashboard": dash, "source_value": src,
            "diff": None if diff is None else round(diff, 4),
            "tolerance": f"±{tol}{unit}" if kind != "spread" else note, "status": st,
            "source": source, "url": url, "method": method, "note": note}


# ----------------------------------------------------------------------------- checks
def check_gdp(S):
    d, v = last(S, "gdp")
    idx = dict(U.sidra(1620, "583", "c11255/90707", "Q", periods="last%2012")["583"])
    q = [U.add_months(d, -3 * k) for k in range(8)]
    now, before = sum(idx[x] for x in q[:4]), sum(idx[x] for x in q[4:])
    src = round(100 * (now / before - 1), 2)
    return [result("gdp", ["gdp"], f"Q{(d.month - 1) // 3 + 1} {d.year}: growth of last 4 quarters", v, src, 0.1,
                   "IBGE SIDRA table 1620 (chained quarterly volume index, GDP)", "https://sidra.ibge.gov.br/tabela/1620",
                   "Recomputed: sum of the volume index over the last 4 quarters ÷ the 4 quarters a year earlier − 1")]


def check_ipca(S):
    d, v = last(S, "ipca")
    src = dict(U.sidra(1737, "2265", "", "M", periods="last%206")["2265"]).get(d)
    return [result("ipca", ["ipca"], f"{fmt_month(d)}: IPCA, 12 months", v, src, 0.005,
                   "IBGE SIDRA table 1737, var. 2265 (IPCA, 12-month change)", "https://sidra.ibge.gov.br/tabela/1737",
                   "Published IBGE value compared with the BCB copy (SGS 13522) used by the dashboard")]


def check_core(S):
    d, v = last(S, "core")
    m = bcb_soap(27839, U.add_months(d, -11), d)
    vals = [m[U.add_months(d, -k)] for k in range(12)]
    p = 1.0
    for x in vals:
        p *= 1 + x / 100
    return [result("core", ["core"], f"{fmt_month(d)}: IPCA-EX3, 12 months", v, round(100 * (p - 1), 3), 0.006,
                   "BCB (producer of IPCA-EX3), SGS web service, series 27839", U.SGS,
                   "12 monthly changes downloaded again from the BCB web service and compounded: Π(1+m/100) − 1")]


def check_selic(S):
    d, v = last(S, "selic")
    hist = json.loads(U.http("https://www.bcb.gov.br/api/servico/sitebcb/historicotaxasjuros"))["conteudo"]
    hist = sorted(hist, key=lambda h: h["NumeroReuniaoCopom"])
    cur = next(h for h in reversed(hist) if not h.get("DataFimVigencia"))
    # date the current level started (latest meeting that changed the target)
    start = cur
    for h in reversed(hist):
        if h["MetaSelic"] != cur["MetaSelic"]:
            break
        start = h
    start_day = (dt.datetime.fromisoformat(start["DataInicioVigencia"].replace("Z", "+00:00")) - dt.timedelta(hours=3)).date()
    sel = U_selic_change(S)
    note = f"In force since {start_day:%d %b %Y} (Copom meeting {int(start['NumeroReuniaoCopom'])}); dashboard change date {sel:%d %b %Y}"
    st = None if start_day == sel else "mismatch"
    return [result("selic", ["selic"], f"{d:%d %b %Y}: Selic target in force", v, cur["MetaSelic"], 0.0,
                   "BCB – Copom decision history (Histórico das taxas de juros)",
                   "https://www.bcb.gov.br/controleinflacao/historicotaxasjuros",
                   "Current target and the date it took effect, from the official Copom meeting record", status=st, note=note)]


def U_selic_change(S):
    s = S["selic"]
    for i in range(len(s) - 1, 0, -1):
        if s[i][1] != s[i - 1][1]:
            return _d(s[i][0])
    return _d(s[0][0])


BCB_DIRECT = [("debt_gdp", 13762, 0.005), ("interest_gdp", 5760, 0.005),
              ("icbr_brl", 27574, 0.005), ("icbr_brl_agro", 27575, 0.005), ("icbr_brl_metal", 27576, 0.005),
              ("icbr_brl_energy", 27577, 0.005), ("icbr_usd", 29042, 0.005), ("icbr_usd_agro", 29041, 0.005),
              ("icbr_usd_metal", 29040, 0.005), ("icbr_usd_energy", 29039, 0.005),
              ("hh_debt", 29037, 0.005), ("hh_service", 29034, 0.005), ("hh_delinq", 21084, 0.005)]


def check_bcb_direct(S):
    out = []
    for key, code, tol in BCB_DIRECT:
        d, v = last(S, key)
        try:
            src = bcb_soap(code, U.add_months(d, -2), d).get(d)
            out.append(result(key, [key], f"{fmt_month(d)}: {U.INFO[key]['label']}", v, src, tol,
                              f"BCB (producer), SGS web service, series {code}", U.SGS,
                              "Value downloaded again through the BCB SOAP web service (independent of the REST API)"))
        except Exception as e:  # noqa: BLE001
            out.append(result(key, [key], f"{fmt_month(d)}: {U.INFO[key]['label']}", v, None, tol,
                              f"BCB SGS web service, series {code}", U.SGS, "", status="error", note=str(e)[:160]))
    return out


def check_unemp(S):
    d, v = last(S, "unemp")
    js = json.loads(U.http(f"https://servicodados.ibge.gov.br/api/v3/agregados/6381/periodos/{d:%Y%m}/variaveis/4099?localidades=N1[all]"))
    src = float(js[0]["resultados"][0]["series"][0]["serie"][f"{d:%Y%m}"])
    return [result("unemp", ["unemp"], f"Quarter to {fmt_month(d)}: unemployment rate", v, src, 0.05,
                   "IBGE PNAD Contínua, table 6381 (IBGE aggregates API)", "https://sidra.ibge.gov.br/tabela/6381",
                   "Published IBGE value compared with the BCB copy (SGS 24369) used by the dashboard")]


def check_rer(S):
    out = []
    d, s_dash = last(S, "fx_nominal")
    s3698 = bcb_soap(3698, U.add_months(d, -12), d)
    out.append(result("rer_fx", ["rer", "fx_nominal"], f"{fmt_month(d)}: S(t), R$ per US$ (monthly average)", s_dash,
                      s3698.get(d), 0.1, "BCB (original source of BRL/USD), SGS 3698: US$ selling rate, monthly average",
                      U.SGS, "IMF exchange rate used by the dashboard compared with the BCB's own monthly average", kind="rel"))
    # 12-month change in RER, recomputed from the three original publishers
    rer = series_map(S, "rer")
    d0 = U.add_months(d, -12)
    dash = 100 * (rer[d] / rer[d0] - 1)
    ipca_idx = dict(U.sidra(1737, "2266", "", "M", periods="last%2015")["2266"])
    bls = json.loads(U.http("https://api.bls.gov/publicAPI/v2/timeseries/data/CUUR0000SA0"))
    us = {}
    for r in bls["Results"]["series"][0]["data"]:
        if r["period"].startswith("M") and r["period"] != "M13":
            try:   # BLS shows "-" for months it never published (e.g. Oct 2025, US government shutdown)
                us[dt.date(int(r["year"]), int(r["period"][1:]), 1)] = float(r["value"])
            except ValueError:
                pass
    if d not in us or d0 not in us:
        raise RuntimeError(f"BLS CPI-U not published for {fmt_month(d)} or {fmt_month(d0)}")
    src = 100 * ((s3698[d] / s3698[d0]) * (us[d] / us[d0]) / (ipca_idx[d] / ipca_idx[d0]) - 1)
    out.append(result("rer_dyn", ["rer"], f"{fmt_month(d)}: 12-month % change in RER(t)", round(dash, 3), round(src, 3), 0.15,
                      "Recomputed from BCB SGS 3698 (R$/US$), BLS CPI-U CUUR0000SA0 and IBGE IPCA index (table 1737)",
                      "https://www.bls.gov/cpi/",
                      "RER(t) = S × CPI_US / CPI_BR built from the original national sources instead of the IMF copies; "
                      "compares the 12-month change (index bases differ, so levels are not comparable)"))
    return out


def _b3_closes(year: int) -> dict[dt.date, float]:
    q = base64.b64encode(json.dumps({"index": "IBOV", "language": "pt-br", "year": str(year)}).encode()).decode()
    js = json.loads(U.http("https://sistemaswebb3-listados.b3.com.br/indexStatisticsProxy/IndexCall/GetPortfolioDay/" + q))
    out = {}
    for row in js.get("results", []):
        for m in range(1, 13):
            v = row.get(f"rateValue{m}")
            if v:
                try:
                    out[dt.date(year, m, int(row["day"]))] = float(v.replace(".", "").replace(",", "."))
                except ValueError:
                    pass
    return out


def check_ibov(S):
    out = []
    ib = S["ibov"]
    year = _d(ib[-1][0]).year
    b3 = _b3_closes(year)
    note = ""
    for d_s, v in reversed(ib):
        d = _d(d_s)
        if d in b3:
            break
        note = "Latest point is intraday (B3 publishes the close after the session); compared the latest official close."
    else:
        return [result("ibov", ["ibov"], "IBOVESPA close", None, None, 0.01, "B3", "", "", status="error", note="no common date")]
    out.append(result("ibov", ["ibov"], f"{d:%d %b %Y}: IBOVESPA close", v, b3[d], 0.01,
                      "B3 (index owner) – index statistics, daily closes",
                      "https://www.b3.com.br/pt_br/market-data-e-indices/indices/indices-amplos/indice-ibovespa-ibovespa-estatisticas-historicas.htm",
                      "Yahoo Finance close used by the dashboard compared with B3's official close", kind="rel", note=note))
    # US$ version: B3 close ÷ BCB PTAX selling rate (latest on or before that day)
    usd = series_map(S, "ibov_usd")
    a = (d - dt.timedelta(days=7)).strftime("%m-%d-%Y")
    url = ("https://olinda.bcb.gov.br/olinda/servico/PTAX/versao/v1/odata/CotacaoDolarPeriodo(dataInicial=@dataInicial,"
           f"dataFinalCotacao=@dataFinalCotacao)?@dataInicial='{a}'&@dataFinalCotacao='{d:%m-%d-%Y}'&$format=json")
    px = json.loads(U.http(url))["value"]
    px = [p for p in px if p["dataHoraCotacao"][:10] <= d.isoformat()]
    ptax = px[-1]["cotacaoVenda"]
    out.append(result("ibov_usd", ["ibov_usd"], f"{d:%d %b %Y}: IBOVESPA in US$", usd.get(d), round(b3[d] / ptax, 2), 0.05,
                      "B3 close ÷ BCB PTAX selling rate (BCB Olinda PTAX service)", "https://www.bcb.gov.br/estabilidadefinanceira/historicocotacoes",
                      f"Recomputed from the original sources: {b3[d]:,.2f} ÷ {ptax:.4f} R$/US$ (PTAX of {px[-1]['dataHoraCotacao'][:10]})",
                      kind="rel"))
    return out


def _world_bank_monthly() -> dict[str, dict[dt.date, float]]:
    page = U.http("https://www.worldbank.org/en/research/commodity-markets", accept="text/html").decode("utf-8", "replace")
    link = re.search(r"https?://[^\"' ]*CMO-Historical-Data-Monthly\.xlsx", page)
    if not link:
        raise RuntimeError("World Bank Pink Sheet link not found")
    z = zipfile.ZipFile(io.BytesIO(U.http(link.group(0), accept="*/*", timeout=120)))
    M = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
    R = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"
    ss = [''.join(t.text or '' for t in si.iter(M + 't')) for si in ET.fromstring(z.read('xl/sharedStrings.xml'))]
    wb = ET.fromstring(z.read('xl/workbook.xml'))
    rid = next(s.get(R + 'id') for s in wb.find(M + 'sheets') if s.get('name') == 'Monthly Prices')
    rels = ET.fromstring(z.read('xl/_rels/workbook.xml.rels'))
    target = next(r.get('Target') for r in rels if r.get('Id') == rid).lstrip('/')
    target = target if target.startswith('xl/') else 'xl/' + target
    rows = []
    for r in ET.fromstring(z.read(target)).iter(M + 'row'):
        cells = {}
        for c in r.findall(M + 'c'):
            v = c.find(M + 'v')
            if v is not None:
                cells[re.match(r'[A-Z]+', c.get('r')).group()] = ss[int(v.text)] if c.get('t') == 's' else v.text
        rows.append(cells)
    hdr = next(r for r in rows if 'Crude oil, Brent' in r.values())
    out: dict[str, dict] = {name: {} for name in hdr.values()}
    for r in rows:
        m = re.match(r"^(\d{4})M(\d{2})$", r.get('A', ''))
        if not m:
            continue
        d = dt.date(int(m[1]), int(m[2]), 1)
        for col, name in hdr.items():
            try:
                out[name][d] = float(r[col])
            except (KeyError, ValueError):
                pass
    return out


def check_commodities(S, meta):
    out = []
    wb = _world_bank_monthly()
    for it in meta["exports"]["items"]:
        key, (col, fac) = it["key"], it["wb"]
        mine = series_map(S, key)
        ref = {d: v * fac for d, v in wb.get(col, {}).items()}
        common = sorted(set(mine) & set(ref))
        if not common:
            out.append(result(key, [key], it["name"], None, None, 0, "World Bank Pink Sheet", "", "", status="error",
                              note="no common months"))
            continue
        d = common[-1]
        gap = 100 * (mine[d] / ref[d] - 1)
        src_label = "World Bank Commodity Price Data (Pink Sheet), " + col.replace(" **", "")
        url = "https://www.worldbank.org/en/research/commodity-markets"
        if it["src"] == "EIA":   # same benchmark (Brent spot), different compiler
            out.append(result(key, [key], f"{fmt_month(d)}: {it['name']} ({it['unit']})", mine[d], round(ref[d], 2), 2.0,
                              src_label, url, "Values come straight from the original publisher (U.S. EIA); "
                              "cross-checked against the World Bank's Brent series", kind="rel",
                              status="consistent" if abs(gap) <= 2.0 else "mismatch"))
            continue
        hist = [100 * (mine[x] / ref[x] - 1) for x in common[-37:-1]]
        lo, hi = (min(hist), max(hist)) if hist else (-5.0, 5.0)
        ok = (lo - 2) <= gap <= (hi + 2)
        out.append(result(key, [key], f"{fmt_month(d)}: {it['name']} ({it['unit']})", mine[d], round(ref[d], 2), 0,
                          src_label, url,
                          "IMF PCPS is the publisher of this benchmark price; cross-checked against the World Bank, whose "
                          "series can use a different benchmark. Pass = gap within its usual range over the past 3 years (±2 pp)",
                          kind="rel", status="consistent" if ok else "mismatch",
                          note=f"usual gap {lo:+.1f}% to {hi:+.1f}%"))
    return out


def check_industry(S):
    d, v = last(S, "ind_yoy")
    idx = dict(U.sidra(8888, "12606", "c544/129314", "M", periods="last%2030")["12606"])
    yoy = 100 * (idx[d] / idx[U.add_months(d, -12)] - 1)
    s_now = sum(idx[U.add_months(d, -k)] for k in range(12))
    s_prev = sum(idx[U.add_months(d, -k)] for k in range(12, 24))
    d2, v2 = last(S, "ind_12m")
    src_url = "https://sidra.ibge.gov.br/tabela/8888"
    return [
        result("ind_yoy", ["ind_yoy"], f"{fmt_month(d)}: output vs same month a year earlier", v, round(yoy, 2), 0.1,
               "IBGE PIM-PF, SIDRA table 8888, var. 12606 (volume index, 2022 = 100)", src_url,
               "Recomputed from IBGE's index: I(t) / I(t−12) − 1"),
        result("ind_12m", ["ind_12m"], f"{fmt_month(d2)}: output, last 12 months vs previous 12", v2,
               round(100 * (s_now / s_prev - 1), 2), 0.1,
               "IBGE PIM-PF, SIDRA table 8888, var. 12606 (volume index, 2022 = 100)", src_url,
               "Recomputed from IBGE's index: Σ I(last 12 months) / Σ I(previous 12) − 1"),
    ]


CHECKS = [check_gdp, check_ipca, check_core, check_selic, check_bcb_direct, check_unemp, check_rer,
          check_ibov, lambda S: check_commodities(S, _META), check_industry]
_META: dict = {}


def run(S, meta, log=None) -> dict:
    global _META
    _META = meta
    results = []
    for chk in CHECKS:
        name = getattr(chk, "__name__", "check")
        try:
            results.extend(chk(S))
        except Exception as e:  # noqa: BLE001 - one unreachable source must not stop the others
            if log:
                log.warning("check %s could not run: %s", name, e)
            results.append({"id": name, "series": [], "what": name, "dashboard": None, "source_value": None,
                            "diff": None, "tolerance": "", "status": "error", "source": "", "url": "",
                            "method": "", "note": f"{type(e).__name__}: {str(e)[:200]}"})
    for r in results:
        if log:
            lvl = log.info if r["status"] in ("match", "consistent") else log.warning
            lvl("check %-10s %-11s %s | dashboard %s | source %s", r["id"], r["status"].upper(), r["what"],
                r["dashboard"], r["source_value"])
    covered = sorted({k for r in results for k in r["series"] if r["status"] in ("match", "consistent")})
    return {"checked_at": dt.datetime.now().astimezone().isoformat(timespec="seconds"),
            "passed": sum(r["status"] in ("match", "consistent") for r in results),
            "failed": sum(r["status"] == "mismatch" for r in results),
            "errors": sum(r["status"] == "error" for r in results),
            "covered": covered, "results": results}


def _num(x):
    if x is None:
        return "–"
    return f"{x:,.4f}".rstrip("0").rstrip(".") if abs(x) < 1000 else f"{x:,.2f}"


def write_report(v: dict, path: Path, meta: dict):
    icon = {"match": "✅ match", "consistent": "✅ consistent", "mismatch": "⚠️ mismatch", "error": "⛔ not checked"}
    lines = [
        "# Brazil Economic Monitor – verification against original sources", "",
        f"*Checked:* {v['checked_at']}  ",
        f"*Refresh:* last attempt {meta.get('last_attempt')}, last fully successful refresh {meta.get('last_success')}  ",
        f"*Result:* **{v['passed']} passed**, {v['failed']} differ, {v['errors']} could not be run.", "",
        "Each row takes one observation shown on the dashboard and compares it with the original publisher, reached through a "
        "different route from the one the refresh uses. Where the dashboard transforms the data, the transformation is "
        "recomputed from the original figures. *match* = same figure within rounding; *consistent* = an independent cross-check "
        "within its expected range.", "",
        "| Series | Observation | Dashboard | Original source | Source value | Difference | Result | How it was checked |",
        "|---|---|---:|---|---:|---:|---|---|",
    ]
    for r in v["results"]:
        diff = "–" if r["diff"] is None else (f"{r['diff']:+.3f}" + (" pp" if "pp" in (r["tolerance"] or "") else "%"))
        method = r["method"] + (f" ({r['note']})" if r.get("note") else "")
        lines.append(f"| {', '.join(r['series']) or r['id']} | {r['what']} | {_num(r['dashboard'])} | "
                     f"[{r['source']}]({r['url']}) | {_num(r['source_value'])} | {diff} | {icon[r['status']]} | {method} |")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


if __name__ == "__main__":
    import logging
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    prev = U.read_previous()
    res = run(prev["series"], prev["meta"], logging.getLogger("verify"))
    write_report(res, U.REPORT_PATH, prev["meta"])
    print(f"{res['passed']} passed, {res['failed']} differ, {res['errors']} not run -> {U.REPORT_PATH.name}")
