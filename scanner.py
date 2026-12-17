import io
import json
import os
import re
import signal
import time
from datetime import date
from urllib.parse import urljoin
import pandas as pd
from curl_cffi import requests as curl_requests
import yfinance as yf
from google import genai

FI_LANDING_PAGE = "https://www.fi.se/sv/vara-register/fis-marknadsregister/blankning/"
FI_REGISTER_PAGE = "https://www.fi.se/sv/vara-register/fis-marknadsregister/blankning/register/"
FALLBACK_URLS = [
    "https://www.fi.se/sv/vara-register/fis-marknadsregister/blankning/register/GetAktuellPositionAggregerad/",
    "https://www.fi.se/sv/vara-register/fis-marknadsregister/blankning/register/GetAktuellPositionAggregerad",
    "https://www.fi.se/sv/vara-register/fis-marknadsregister/blankning/GetAktuellPositionAggregerad/",
    "https://www.fi.se/sv/vara-register/fis-marknadsregister/blankning/GetAktuellPositionAggregerad",
]

HISTORY_FILE = "history.csv"
RANKING_FILE = "ranking.csv"
REPORT_FILE = "report.md"


def _timeout_handler(signum, frame):
    raise TimeoutError("Tidsgräns uppnådd")


def normalize_fi_columns(raw_df: pd.DataFrame) -> pd.DataFrame | None:
    """Hittar kolumnerna för bolagsnamn, blankning % och datum oavsett tabellformat."""
    if raw_df is None or raw_df.empty:
        return None

    df = raw_df.copy()
    headers = [str(c).strip().lower() for c in df.columns]
    joined_headers = " ".join(headers)

    if not any(k in joined_headers for k in ("emittent", "blankning", "procent", "%", "position")):
        header_idx = None
        for i in range(min(20, len(df))):
            row_vals = [str(x).strip().lower() for x in df.iloc[i].tolist()]
            joined = " ".join(row_vals)
            if any(k in joined for k in ("emittent", "utgivare", "issuer", "namn")) and any(
                k in joined for k in ("%", "procent", "position", "blankning")
            ):
                header_idx = i
                break
        if header_idx is not None:
            headers = [str(x).strip().lower() for x in df.iloc[header_idx].tolist()]
            df = df.iloc[header_idx + 1 :].copy()
        elif df.shape[1] >= 4:
            out = df.iloc[6:, [0, 2, 3]].copy()
            out.columns = ["issuer", "short_pct", "fi_date"]
            return clean_fi_values(out)
        else:
            return None

    issuer_col = next(
        (idx for idx, h in enumerate(headers) if any(k in h for k in ("emittent", "utgivare", "bolag", "issuer", "namn")) and "lei" not in h),
        None,
    )
    pct_col = next(
        (idx for idx, h in enumerate(headers) if any(k in h for k in ("%", "procent", "andel", "summa blankning"))),
        None,
    )
    date_col = next(
        (idx for idx, h in enumerate(headers) if "datum" in h or "date" in h),
        None,
    )

    if issuer_col is None or pct_col is None:
        return None

    if date_col is None:
        out = df.iloc[:, [issuer_col, pct_col]].copy()
        out["fi_date"] = date.today().isoformat()
    else:
        out = df.iloc[:, [issuer_col, pct_col, date_col]].copy()

    out.columns = ["issuer", "short_pct", "fi_date"]
    return clean_fi_values(out)


def clean_fi_values(df: pd.DataFrame) -> pd.DataFrame:
    df = df.copy()
    df["issuer"] = df["issuer"].astype(str).str.strip()
    df["short_pct"] = (
        df["short_pct"]
        .astype(str)
        .str.replace(",", ".", regex=False)
        .str.replace("%", "", regex=False)
        .str.replace("\xa0", "", regex=False)
        .str.strip()
    )
    df["short_pct"] = pd.to_numeric(df["short_pct"], errors="coerce")
    df["run_date"] = date.today().isoformat()
    df = df.dropna(subset=["short_pct"])
    return df[df["issuer"] != ""]


def parse_fi_excel(raw_bytes: bytes) -> pd.DataFrame:
    for engine in ("odf", "openpyxl", None):
        try:
            buf = io.BytesIO(raw_bytes)
            raw_df = pd.read_excel(buf, engine=engine, header=None) if engine else pd.read_excel(buf, header=None)
            parsed = normalize_fi_columns(raw_df)
            if parsed is not None and not parsed.empty:
                return parsed
        except Exception:
            continue
    raise RuntimeError("Kunde inte tolka kalkylbladet från FI.")


def parse_fi_html_tables(html: str) -> pd.DataFrame | None:
    """Läser tabellen 'Aggregerade positioner' direkt ur HTML-sidan på FI:s nya register."""
    try:
        tables = pd.read_html(io.StringIO(html))
    except Exception:
        return None

    for tbl in tables:
        parsed = normalize_fi_columns(tbl)
        if parsed is not None and len(parsed) >= 5:
            return parsed
    return None


def get_with_browser_session(url: str, session, retries: int = 3):
    last_err = None
    for attempt in range(retries):
        try:
            resp = session.get(url, timeout=30, allow_redirects=True)
            if resp.status_code < 500:
                return resp
            last_err = f"HTTP {resp.status_code} från {url}"
        except Exception as exc:
            last_err = str(exc)
        time.sleep(2 * (attempt + 1))
    raise RuntimeError(f"FI:s server svarade med fel efter {retries} försök: {last_err}")


def fetch_fi_data() -> pd.DataFrame:
    session = curl_requests.Session(impersonate="chrome")
    session.headers.update({
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "sv-SE,sv;q=0.9,en-US;q=0.8,en;q=0.7",
    })

    try:
        session.get(FI_LANDING_PAGE, timeout=20)
        session.headers.update({"Referer": FI_LANDING_PAGE})
    except Exception:
        pass

    html = ""
    page_err = None
    try:
        page = get_with_browser_session(FI_REGISTER_PAGE, session, retries=3)
        if page.ok:
            html = page.text
            direct_df = parse_fi_html_tables(html)
            if direct_df is not None and not direct_df.empty:
                print(
                    f"Läste {len(direct_df)} aggregerade blankningspositioner direkt från FI:s registersida.",
                    flush=True,
                )
                return direct_df
        else:
            page_err = f"HTTP {page.status_code}"
    except Exception as exc:
        page_err = str(exc)

    candidate_urls = []
    if html:
        anchor_pattern = re.compile(r'<a[^>]+href=["\']([^"\']+)["\'][^>]*>(.*?)</a>', re.IGNORECASE | re.DOTALL)
        for href, anchor_html in anchor_pattern.findall(html):
            if href.startswith("#") or href.lower().startswith("javascript:"):
                continue
            clean_text = re.sub(r"<[^>]+>", " ", anchor_html).strip().lower()
            href_lower = href.lower()
            full_url = urljoin(FI_REGISTER_PAGE, href)
            if (
                "aggregerad" in href_lower
                or "aggregerad" in clean_text
                or "aktuella positioner" in clean_text
                or any(ext in href_lower for ext in (".ods", ".xlsx", ".xls", "getaktuell"))
            ):
                if full_url not in candidate_urls and full_url.rstrip("/") != FI_REGISTER_PAGE.rstrip("/"):
                    candidate_urls.append(full_url)

    for u in FALLBACK_URLS:
        if u not in candidate_urls:
            candidate_urls.append(u)

    errors = []
    if page_err:
        errors.append(f"Registersidan: {page_err}")

    for url in candidate_urls:
        try:
            r = session.get(url, timeout=30, allow_redirects=True)
            ctype = r.headers.get("Content-Type", "").lower()
            if not r.ok or "/404" in str(r.url) or "text/html" in ctype:
                errors.append(f"{url} -> HTTP {r.status_code} ({ctype})")
                continue
            return parse_fi_excel(r.content)
        except Exception as exc:
            errors.append(f"{url} -> {exc}")

    raise RuntimeError(
        "Kunde inte hämta blankningsdata från FI (varken HTML-tabell eller kalkylblad). "
        f"Detaljer: {errors[:5]}"
    )


def update_history_and_trends(current_df: pd.DataFrame) -> pd.DataFrame:
    if os.path.exists(HISTORY_FILE):
        hist_df = pd.read_csv(HISTORY_FILE)
        today = date.today().isoformat()
        hist_df = hist_df[hist_df["run_date"] != today]
        full_hist = pd.concat([hist_df, current_df[["run_date", "issuer", "short_pct"]]], ignore_index=True)
    else:
        full_hist = current_df[["run_date", "issuer", "short_pct"]].copy()

    full_hist.to_csv(HISTORY_FILE, index=False)

    full_hist = full_hist.sort_values(["issuer", "run_date"])
    trend_rows = []
    for issuer, grp in full_hist.groupby("issuer"):
        vals = grp["short_pct"].tolist()
        curr = vals[-1]
        delta_1w = round(curr - vals[-2], 2) if len(vals) >= 2 else 0.0
        delta_4w = round(curr - vals[-5], 2) if len(vals) >= 5 else round(curr - vals[0], 2)

        streak_up = 0
        for i in range(len(vals) - 1, 0, -1):
            if vals[i] > vals[i - 1]:
                streak_up += 1
            else:
                break

        trend_rows.append({
            "issuer": issuer,
            "delta_1w": delta_1w,
            "delta_4w": delta_4w,
            "weeks_increasing": streak_up,
            "history_recent": vals[-4:],
