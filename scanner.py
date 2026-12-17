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
