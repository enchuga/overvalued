import json
import os
import re
import time
from datetime import datetime, timezone
from io import BytesIO, StringIO
from urllib.parse import urljoin

import pandas as pd
import yfinance as yf
from curl_cffi import requests
from google import genai

FI_CANDIDATE_URLS = [
    "https://www.fi.se/sv/vara-register/fis-marknadsregister/blankning/register/",
    "https://www.fi.se/sv/vara-register/blankningsregistret/",
]
FI_AGGREGATED_ODS_URL = "https://www.fi.se/BlankningsRegister/GetBlankningsregisterAggregat"

TICKERS_FILE = "tickers.json"
HISTORY_FILE = "history.csv"
RANKING_FILE = "ranking.csv"
REPORT_FILE = "report.md"
CHANGES_FILE = "changes.csv"

MODELS_FALLBACK = [
    "gemini-3.5-flash-lite",
    "gemini-3.8-flash",
    "gemini-2.5-flash-lite",
    "gemini-2.5-flash",
]


def _normalize_short_pct_series(s: pd.Series) -> pd.Series:
    """Konverterar blankningstext till numerisk procent och justerar felaktigt skalade värden."""
    raw_str = s.astype(str).str.strip()
    has_explicit_decimal = raw_str.str.contains(r"[.,]\d+", regex=True)

    cleaned = (
        raw_str.str.replace("%", "", regex=False)
        .str.replace(",", ".", regex=False)
        .str.replace(" ", "", regex=False)
    )
    vals = pd.to_numeric(cleaned, errors="coerce")

    def fix_scale(v, explicit_dec: bool):
        if pd.isna(v):
            return v
        x = float(v)
        while abs(x) > 50.0:
            x = x / 100.0
        if not explicit_dec and abs(x) > 10.0:
            x = x / 10.0
        return round(x, 2)

    return pd.Series(
        [fix_scale(v, dec) for v, dec in zip(vals, has_explicit_decimal)],
        index=s.index,
    )


def load_tickers_map(path: str = TICKERS_FILE) -> dict[str, str]:
    """Läser mappning mellan bolagsnamn/utgivare och Yahoo Finance-ticker."""
    if not os.path.exists(path):
        return {}
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict):
            return {str(k).strip().lower(): str(v).strip() for k, v in data.items()}
    except Exception as e:
        print(f"Kunde inte läsa {path}: {e}", flush=True)
    return {}


def _find_ods_urls(html: str, base_url: str) -> list[str]:
    """Letar upp potentiella .ods-länkar i HTML-svaret, prioriterat aggregerade positioner."""
    hrefs = re.findall(r'href=["\']([^"\']*\.ods[^"\']*)["\']', html, flags=re.IGNORECASE)
    if not hrefs:
        return []

    scored: list[tuple[int, str]] = []
    seen: set[str] = set()
    for raw_href in hrefs:
        full_url = urljoin(base_url, raw_href.strip())
        if full_url in seen:
            continue
        seen.add(full_url)

        low = full_url.lower()
        prio = 0
        if "agg" in low or "aggreg" in low:
            prio += 10
        if "blank" in low or "short" in low:
            prio += 5
        if "akt" in low or "aktu" in low:
            prio -= 2
        scored.append((prio, full_url))

    scored.sort(key=lambda item: item[0], reverse=True)
    return [u for _, u in scored]


def _parse_ods_bytes(content: bytes) -> pd.DataFrame:
    """Läser blankningspositioner från en .ods-fil i minnet och hittar rubrikrad automatiskt."""
    try:
        sheets = pd.read_excel(BytesIO(content), sheet_name=None, engine="odf", header=None)
    except Exception as e:
        print(f"Kunde inte läsa .ods-fil med odfpy: {e}", flush=True)
        return pd.DataFrame(columns=["issuer", "short_pct"])

    for sheet_name, raw_df in sheets.items():
        if raw_df is None or raw_df.empty:
            continue

        header_idx = None
        for r_idx in range(min(40, len(raw_df))):
            row_vals = [str(v).strip().lower() for v in raw_df.iloc[r_idx].tolist() if pd.notna(v)]
            has_issuer = any(
                (
                    "emittent" in v
                    or "namn" in v
                    or "bolag" in v
                    or "utgivare" in v
                    or "issuer" in v
                )
                and "lei" not in v
                for v in row_vals
            )
            has_short = any(
                (
                    "blankning" in v
                    or "summa" in v
                    or "short" in v
                    or "position" in v
                    or "%" in v
                )
                for v in row_vals
            )
            if has_issuer and has_short:
                header_idx = r_idx
                break

        if header_idx is None:
            print(
                f"ODS-blad '{sheet_name}': hittade ingen rubrikrad. "
                f"Första raderna: {raw_df.head(8).values.tolist()}",
                flush=True,
            )
            continue

        headers = [str(c).strip() for c in raw_df.iloc[header_idx].tolist()]
        work = raw_df.iloc[header_idx + 1 :].copy()
        work.columns = headers

        col_map = {}
        used_targets = set()
        for col in work.columns:
            low = col.lower()
            target = None
            if (
                (
                    "emittent" in low
                    or "namn" in low
                    or "bolag" in low
                    or "utgivare" in low
                    or "issuer" in low
                )
                and "lei" not in low
            ):
                target = "issuer"
            elif (
                "blankning" in low
                or "summa" in low
                or "short" in low
                or "position" in low
                or "%" in low
            ):
                target = "short_pct"

            if target and target not in used_targets:
                col_map[col] = target
                used_targets.add(target)

        work = work.rename(columns=col_map)
        if not {"issuer", "short_pct"}.issubset(work.columns):
            print(
                f"ODS-blad '{sheet_name}': saknar matchande kolumner efter mappning ({list(work.columns)}).",
                flush=True,
            )
            continue

        if isinstance(work["issuer"], pd.DataFrame):
            work["issuer"] = work["issuer"].iloc[:, 0]
        if isinstance(work["short_pct"], pd.DataFrame):
            work["short_pct"] = work["short_pct"].iloc[:, 0]

        work["issuer"] = work["issuer"].astype(str).str.strip()
        work["short_pct"] = _normalize_short_pct_series(work["short_pct"])
        work = work.dropna(subset=["issuer", "short_pct"])
        work = work[work["issuer"] != ""]
        if not work.empty:
            grouped = work.groupby("issuer", as_index=False)["short_pct"].max()
            print(
                f"Läste {len(grouped)} bolag från .ods-blad '{sheet_name}' (header rad {header_idx}).",
                flush=True,
            )
            return grouped[["issuer", "short_pct"]]

    return pd.DataFrame(columns=["issuer", "short_pct"])


def _parse_fi_table_from_html(html: str) -> pd.DataFrame:
    """Försöker extrahera blankningstabellen från HTML."""
    try:
        tables = pd.read_html(StringIO(html))
    except Exception:
        return pd.DataFrame()

    for idx, tbl in enumerate(tables):
        if tbl is None or tbl.empty or len(tbl.columns) < 2:
            continue
        df = tbl.copy()
        df.columns = [str(c).strip() for c in df.columns]

        col_map = {}
        used_targets = set()
        for col in df.columns:
            low = col.lower()
            target = None
            if (
                (
                    "emittent" in low
                    or "namn" in low
                    or "utgivare" in low
                    or "bolag" in low
                    or "issuer" in low
                )
                and "lei" not in low
            ):
                target = "issuer"
            elif "blankning" in low or "position" in low or "andel" in low or "%" in low or "short" in low:
                target = "short_pct"
            elif "datum" in low or "date" in low:
                target = "position_date"

            if target and target not in used_targets:
                col_map[col] = target
                used_targets.add(target)

        df = df.rename(columns=col_map)
        if "issuer" not in df.columns or "short_pct" not in df.columns:
            df = df.rename(columns={df.columns[0]: "issuer", df.columns[-1]: "short_pct"})

        if isinstance(df["issuer"], pd.DataFrame):
            df["issuer"] = df["issuer"].iloc[:, 0]
        if isinstance(df["short_pct"], pd.DataFrame):
            df["short_pct"] = df["short_pct"].iloc[:, 0]

        df["issuer"] = df["issuer"].astype(str).str.strip()
        df["short_pct"] = _normalize_short_pct_series(df["short_pct"])
        df = df.dropna(subset=["issuer", "short_pct"])
        df = df[df["issuer"] != ""]
        if len(df) > 0:
            print(f"Hittade {len(df)} rader i HTML-tabell #{idx}.", flush=True)
            return df

    return pd.DataFrame()


def _fallback_from_history() -> pd.DataFrame:
    """Hämtar senaste kända positioner per bolag från history.csv om FI inte svarar."""
    if not os.path.exists(HISTORY_FILE) or os.path.getsize(HISTORY_FILE) == 0:
        return pd.DataFrame(columns=["issuer", "short_pct"])
    try:
        hist = pd.read_csv(HISTORY_FILE)
        if hist.empty or not {"issuer", "short_pct"}.issubset(hist.columns):
            return pd.DataFrame(columns=["issuer", "short_pct"])
        df = hist.copy()
        if "run_date" in df.columns:
            df = df.sort_values("run_date")
        df["issuer"] = df["issuer"].astype(str).str.strip()
        df["short_pct"] = _normalize_short_pct_series(df["short_pct"])
        df = df.dropna(subset=["issuer", "short_pct"])
        df = df[df["issuer"] != ""]
        latest = df.groupby("issuer", as_index=False).last()[["issuer", "short_pct"]]
        if not latest.empty:
            print(f"Använder {len(latest)} bolag från history.csv som reservkälla.", flush=True)
        return latest
    except Exception as e:
        print(f"Kunde inte läsa reservdata från {HISTORY_FILE}: {e}", flush=True)
        return pd.DataFrame(columns=["issuer", "short_pct"])


def fetch_fi_positions() -> pd.DataFrame:
    """Hämtar FI:s aggregerade .ods-lista direkt från XHR-endpointen, med HTML- och historik-fallback."""
    session = requests.Session(impersonate="chrome")
    referer_url = FI_CANDIDATE_URLS[0]
    html_candidates: list[tuple[str, str]] = []

    for url in FI_CANDIDATE_URLS:
        try:
            resp = session.get(url, timeout=30)
            print(f"FI URL {url} -> status {resp.status_code} ({len(resp.text)} tecken)", flush=True)
            if resp.status_code == 200:
                referer_url = url
                html_candidates.append((url, resp.text))
        except Exception as e:
            print(f"Fel vid hämtning från {url}: {e}", flush=True)

    # 1. Direkt XHR-endpoint för aggregerade positioner (.ods)
    ts_ms = int(time.time() * 1000)
    ods_endpoints = [
        f"{FI_AGGREGATED_ODS_URL}?_={ts_ms}",
        FI_AGGREGATED_ODS_URL,
    ]
    for ods_url in ods_endpoints:
        try:
            ods_resp = session.get(
                ods_url,
                headers={
                    "Referer": referer_url,
                    "X-Requested-With": "XMLHttpRequest",
                },
                timeout=45,
            )
            print(
                f"FI ODS {ods_url} -> status {ods_resp.status_code} ({len(ods_resp.content)} byte)",
                flush=True,
            )
            if ods_resp.status_code == 200 and len(ods_resp.content) > 500:
                parsed_ods = _parse_ods_bytes(ods_resp.content)
                if not parsed_ods.empty:
                    return parsed_ods
        except Exception as e:
            print(f"Fel vid nedladdning av .ods {ods_url}: {e}", flush=True)

    # 2. Eventuella statiska .ods-länkar i HTML-svaret
    for url, html in html_candidates:
        for ods_url in _find_ods_urls(html, url):
            try:
                ods_resp = session.get(ods_url, headers={"Referer": url}, timeout=45)
                print(
                    f"FI ODS (HTML) {ods_url} -> status {ods_resp.status_code} ({len(ods_resp.content)} byte)",
                    flush=True,
                )
                if ods_resp.status_code == 200 and len(ods_resp.content) > 500:
                    parsed_ods = _parse_ods_bytes(ods_resp.content)
                    if not parsed_ods.empty:
                        return parsed_ods
            except Exception as e:
                print(f"Fel vid nedladdning av HTML .ods {ods_url}: {e}", flush=True)

    # 3. HTML-tabell som reserv
    for _, html in html_candidates:
        parsed_html = _parse_fi_table_from_html(html)
        if not parsed_html.empty:
            return parsed_html

    # 4. Sista reserv: history.csv
    return _fallback_from_history()


def update_history(fi_df: pd.DataFrame, run_date: str) -> pd.DataFrame:
    """Uppdaterar history.csv med normaliserade positioner och returnerar historiken."""
    if os.path.exists(HISTORY_FILE) and os.path.getsize(HISTORY_FILE) > 0:
        try:
            hist_df = pd.read_csv(HISTORY_FILE)
            if not hist_df.empty and "short_pct" in hist_df.columns:
                hist_df["short_pct"] = _normalize_short_pct_series(hist_df["short_pct"])
        except pd.errors.EmptyDataError:
            hist_df = pd.DataFrame(columns=["run_date", "issuer", "short_pct"])
    else:
        hist_df = pd.DataFrame(columns=["run_date", "issuer", "short_pct"])

    if fi_df.empty:
        if not hist_df.empty:
            hist_df.to_csv(HISTORY_FILE, index=False)
        return hist_df

    today_df = fi_df[["issuer", "short_pct"]].copy()
    today_df["run_date"] = run_date
    today_df = today_df[["run_date", "issuer", "short_pct"]]

    combined = pd.concat([hist_df, today_df], ignore_index=True)
    combined = combined.drop_duplicates(subset=["run_date", "issuer"], keep="last")
    combined = combined.sort_values(["issuer", "run_date"]).reset_index(drop=True)
    combined.to_csv(HISTORY_FILE, index=False)
    return combined


def _parse_iso_date(val) -> datetime | None:
    if pd.isna(val):
        return None
    try:
        return datetime.strptime(str(val).strip()[:10], "%Y-%m-%d")
    except Exception:
        return None


def attach_trend_metrics(
    fi_df: pd.DataFrame,
    hist_df: pd.DataFrame,
    run_date: str,
) -> tuple[pd.DataFrame, pd.DataFrame]:
    """
    Beräknar delta_1w (närmaste mätning ~5–10 dagar bakåt, annars föregående),
    delta_4w, weeks_increasing, prev_short_pct, prev_date och fi_change (NY/UPP/NER/KVAR).
    Returnerar även exited_df med bolag som fanns i senaste tidigare körning men saknas nu (UT).
    """
    empty_exited = pd.DataFrame(
        columns=["run_date", "issuer", "short_pct", "prev_short_pct", "prev_date", "delta_1w", "fi_change"]
    )
    if fi_df.empty:
        return (
            pd.DataFrame(
                columns=[
                    "issuer",
                    "short_pct",
                    "prev_short_pct",
                    "prev_date",
                    "fi_change",
                    "delta_1w",
                    "delta_4w",
                    "weeks_increasing",
                ]
            ),
            empty_exited,
        )

    curr_dt = _parse_iso_date(run_date) or datetime.now(timezone.utc).replace(tzinfo=None)
    trends: dict[str, dict] = {}
    prev_run_latest: dict[str, tuple[float, str, str]] = {}

    if not hist_df.empty and {"issuer", "short_pct"}.issubset(hist_df.columns):
        has_date = "run_date" in hist_df.columns
        all_dates = (
            sorted({str(d)[:10] for d in hist_df["run_date"].dropna() if str(d)[:10] < run_date})
            if has_date
            else []
        )
        prev_run_date = all_dates[-1] if all_dates else None

        for issuer, grp in hist_df.groupby("issuer"):
            key = str(issuer).strip().lower()
            work = grp.copy()
            work["short_pct"] = _normalize_short_pct_series(work["short_pct"])
            work = work.dropna(subset=["short_pct"])
            if work.empty:
                continue

            if has_date:
                work["_dt"] = work["run_date"].map(_parse_iso_date)
                work = work.sort_values(["run_date", "short_pct"])
                prior = work[work["run_date"].astype(str).str[:10] < run_date]
            else:
                work["_dt"] = None
                prior = work.iloc[:-1]

            vals = work["short_pct"].tolist()
            curr_val = float(vals[-1])

            delta_4w = 0.0
            if has_date and not prior.empty and prior["_dt"].notna().any():
                target_4w = curr_dt.timestamp() - 28 * 86400
                prior_valid = prior[prior["_dt"].notna()].copy()
                prior_valid["_diff"] = (prior_valid["_dt"].map(lambda d: d.timestamp()) - target_4w).abs()
                nearest_4w = prior_valid.sort_values("_diff").iloc[0]
                delta_4w = round(curr_val - float(nearest_4w["short_pct"]), 2)
            elif len(vals) >= 5:
                delta_4w = round(curr_val - float(vals[-5]), 2)
            elif len(vals) >= 2:
                delta_4w = round(curr_val - float(vals[0]), 2)

            weeks_inc = 0
            for i in range(len(vals) - 1, 0, -1):
                if vals[i] > vals[i - 1]:
                    weeks_inc += 1
                else:
                    break

            if prior.empty:
                trends[key] = {
                    "prev_short_pct": None,
                    "prev_date": None,
                    "fi_change": "NY",
                    "delta_1w": 0.0,
                    "delta_4w": delta_4w,
                    "weeks_increasing": weeks_inc,
                }
                continue

            last_prior = prior.iloc[-1]
            prev_val = float(last_prior["short_pct"])
            prev_date = str(last_prior["run_date"])[:10] if has_date else None

            ref_val = prev_val
            if has_date and prior["_dt"].notna().any():
                prior_valid = prior[prior["_dt"].notna()].copy()
                prior_valid["_days"] = prior_valid["_dt"].map(lambda d: (curr_dt - d).days)
                window_1w = prior_valid[(prior_valid["_days"] >= 5) & (prior_valid["_days"] <= 10)]
                if not window_1w.empty:
                    window_1w["_err"] = (window_1w["_days"] - 7).abs()
                    ref_val = float(window_1w.sort_values("_err").iloc[0]["short_pct"])

            delta_1w = round(curr_val - ref_val, 2)
            diff_prev = round(curr_val - prev_val, 2)
            if diff_prev > 0:
                fi_change = "UPP"
            elif diff_prev < 0:
                fi_change = "NER"
            else:
                fi_change = "KVAR"

            trends[key] = {
                "prev_short_pct": round(prev_val, 2),
                "prev_date": prev_date,
                "fi_change": fi_change,
                "delta_1w": delta_1w,
                "delta_4w": delta_4w,
                "weeks_increasing": weeks_inc,
            }

            if prev_run_date and prev_date == prev_run_date:
                prev_run_latest[key] = (round(prev_val, 2), prev_date, str(issuer).strip())

    current_keys = {str(x).strip().lower() for x in fi_df["issuer"].dropna()}
    exited_rows = []
    for key, (prev_val, prev_date, orig_issuer) in prev_run_latest.items():
        if key not in current_keys:
            exited_rows.append(
                {
                    "run_date": run_date,
                    "issuer": orig_issuer,
                    "short_pct": 0.0,
                    "prev_short_pct": prev_val,
                    "prev_date": prev_date,
                    "delta_1w": round(-prev_val, 2),
                    "fi_change": "UT",
                }
            )
    exited_df = pd.DataFrame(exited_rows)

    out = fi_df.copy()
    out["prev_short_pct"] = out["issuer"].str.lower().map(lambda k: trends.get(k, {}).get("prev_short_pct"))
    out["prev_date"] = out["issuer"].str.lower().map(lambda k: trends.get(k, {}).get("prev_date"))
    out["fi_change"] = out["issuer"].str.lower().map(lambda k: trends.get(k, {}).get("fi_change", "NY"))
    out["delta_1w"] = out["issuer"].str.lower().map(lambda k: trends.get(k, {}).get("delta_1w", 0.0))
    out["delta_4w"] = out["issuer"].str.lower().map(lambda k: trends.get(k, {}).get("delta_4w", 0.0))
    out["weeks_increasing"] = out["issuer"].str.lower().map(
        lambda k: trends.get(k, {}).get("weeks_increasing", 0)
    )
    return out, exited_df


def guess_ticker(issuer: str, tickers_map: dict[str, str]) -> str | None:
    """Matchar bolagsnamn mot tickers.json."""
    key = issuer.strip().lower()
    if key in tickers_map:
        return tickers_map[key]
    for k, v in tickers_map.items():
        if k and (k in key or key in k):
            return v
    return None


def fetch_yahoo_metrics(ticker: str) -> dict:
    """Hämtar grundläggande marknads- och teknisk data från Yahoo Finance."""
    t = yf.Ticker(ticker)
    info = {}
    try:
        info = t.info or {}
    except Exception:
        info = {}

    market_cap_msek = None
    mc = info.get("marketCap")
    if isinstance(mc, (int, float)) and mc > 0:
        market_cap_msek = round(mc / 1e6, 1)

    trailing_pe = info.get("trailingPE")
    forward_pe = info.get("forwardPE")
    pe_val = trailing_pe if isinstance(trailing_pe, (int, float)) and trailing_pe > 0 else forward_pe
    pe_source = (
        "TTM"
        if isinstance(trailing_pe, (int, float)) and trailing_pe > 0
        else ("FWD" if isinstance(forward_pe, (int, float)) and forward_pe > 0 else None)
    )

    ev_ebitda = info.get("enterpriseToEbitda")
    fcf = info.get("freeCashflow")
    fcf_msek = round(fcf / 1e6, 1) if isinstance(fcf, (int, float)) else None

    total_debt = info.get("totalDebt")
    cash = info.get("totalCash")
    ebitda = info.get("ebitda")
    net_debt_to_ebitda = None
    if (
        isinstance(total_debt, (int, float))
        and isinstance(cash, (int, float))
        and isinstance(ebitda, (int, float))
        and ebitda > 0
    ):
        net_debt_to_ebitda = round((total_debt - cash) / ebitda, 2)

    pct_from_52w_high = None
    below_ma50 = False
    try:
        hist = t.history(period="1y", timeout=15)
        if hist is not None and not hist.empty and "Close" in hist.columns:
            closes = hist["Close"].dropna()
            if len(closes) >= 5:
                last_close = float(closes.iloc[-1])
                high_52w = float(closes.max())
                if high_52w > 0:
                    pct_from_52w_high = round(((last_close - high_52w) / high_52w) * 100.0, 1)
                if len(closes) >= 50:
                    ma50 = float(closes.tail(50).mean())
                    below_ma50 = last_close < ma50
    except Exception:
        pass

    return {
        "ticker": ticker,
        "market_cap_msek": market_cap_msek,
        "pe_ratio": round(float(pe_val), 1) if isinstance(pe_val, (int, float)) else None,
        "pe_source": pe_source,
        "forward_pe": round(float(forward_pe), 1) if isinstance(forward_pe, (int, float)) else None,
        "ev_ebitda": round(float(ev_ebitda), 1) if isinstance(ev_ebitda, (int, float)) else None,
        "free_cashflow_msek": fcf_msek,
        "net_debt_to_ebitda": net_debt_to_ebitda,
        "pct_from_52w_high": pct_from_52w_high,
        "below_ma50": below_ma50,
    }


def score_and_filter(row: dict) -> tuple[bool, int, str, str, str, bool]:
    """Fångar mellanstora bolag (>= 500 MSEK) med sen-fas-markering och kompakta skäl."""
    mc = row.get("market_cap_msek")
    pct_high = row.get("pct_from_52w_high")

    if isinstance(mc, (int, float)) and mc < 500:
        return False, 0, "⚪ Under börsvärdesgräns", "", "mcap_under_500", False
    if isinstance(pct_high, (int, float)) and pct_high < -35.0:
        return False, 0, "⚪ För långt från 52v-högsta", "", "below_52w_high_35", False

    late_stage = bool(isinstance(pct_high, (int, float)) and pct_high <= -22.0)

    score = 0
    reasons = []

    short_pct = row.get("short_pct", 0.0) or 0.0
    delta_1w = row.get("delta_1w", 0.0) or 0.0
    delta_4w = row.get("delta_4w", 0.0) or 0.0
    weeks_inc = row.get("weeks_increasing", 0) or 0

    if short_pct >= 5.0:
        score += 2
        reasons.append(f"blank {short_pct:.2f}%")
    elif short_pct >= 1.5:
        score += 1
        reasons.append(f"blank {short_pct:.2f}%")

    if delta_1w >= 0.25:
        score += 1
        reasons.append(f"{delta_1w:+.2f}pp 1v")
    if delta_4w >= 0.50:
        score += 1
        reasons.append(f"{delta_4w:+.2f}pp 4v")
    if weeks_inc >= 2:
        score += 1
        reasons.append(f"upp {weeks_inc}x")

    pe = row.get("pe_ratio")
    pe_src = row.get("pe_source") or "P/E"
    if isinstance(pe, (int, float)) and 22 < pe < 100:
        score += 1
        reasons.append(f"P/E {pe:.1f} {pe_src}")

    ev_eb = row.get("ev_ebitda")
    if isinstance(ev_eb, (int, float)) and 15 < ev_eb < 100:
        score += 1
        reasons.append(f"EV/EBITDA {ev_eb:.1f}")

    fcf = row.get("free_cashflow_msek")
    if isinstance(fcf, (int, float)) and fcf < 0:
        score += 1
        reasons.append(f"FCF {fcf:.0f}M")

    nd_eb = row.get("net_debt_to_ebitda")
    if isinstance(nd_eb, (int, float)) and nd_eb > 3.0:
        score += 1
        reasons.append(f"ND/EBITDA {nd_eb:.1f}x")

    below_ma50 = bool(row.get("below_ma50", False))
    if below_ma50:
        score += 1
        reasons.append("<MA50")

    if late_stage:
        score -= 1
        reasons.append(f"sen fas ({pct_high:.0f}%)")

    if score < 3:
        return False, score, "⚪ Under tröskel", " · ".join(reasons), "score_under_3", late_stage

    if late_stage:
        status = "🟠 Sen fas – nedsida delvis prisad"
    elif score >= 4 and below_ma50:
        status = "🟢 Stark kandidat"
    else:
        status = "🟡 Bevaka – invänta trendbrott"

    return True, score, status, " · ".join(reasons), "passed", late_stage


def generate_ai_report(candidates_df: pd.DataFrame, total_fi: int, matched_count: int, run_date: str) -> str:
    """Genererar veckorapport via Gemini med modell-fallback."""
    api_key = os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY")
    if not api_key:
        return (
            f"# Blankningsrapport – {run_date}\n\n"
            f"- Totalt antal positioner från FI: **{total_fi}**\n"
            f"- Matchade bolag mot tickerlista: **{matched_count}**\n"
            f"- Kandidater efter filter: **{len(candidates_df)}**\n\n"
            "*Ingen Gemini API-nyckel hittades i miljön; grundsammanfattning skapad utan AI-text.*"
        )

    client = genai.Client(api_key=api_key)
    top_preview = candidates_df.head(15).to_dict(orient="records") if not candidates_df.empty else []

    prompt = (
        f"Skriv en kortfattad, saklig svensk veckorapport om blankningsläget i svenska aktier per {run_date}.\n"
        f"Statistik: {total_fi} FI-positioner, {matched_count} matchade bolag, {len(candidates_df)} kandidater.\n"
        f"Kandidater (max 15): {json.dumps(top_preview, ensure_ascii=False)}\n"
        "Sammanfatta läget utan att ge finansiell rådgivning."
    )

    for model_name in MODELS_FALLBACK:
        try:
            resp = client.models.generate_content(model=model_name, contents=prompt)
            if resp and getattr(resp, "text", None):
                return resp.text.strip()
        except Exception as e:
            print(f"Modell {model_name} misslyckades: {e}", flush=True)
            time.sleep(1)

    return (
        f"# Blankningsrapport – {run_date}\n\n"
        f"- Totalt antal positioner från FI: **{total_fi}**\n"
        f"- Matchade bolag mot tickerlista: **{matched_count}**\n"
        f"- Kandidater efter filter: **{len(candidates_df)}**\n"
    )


def main() -> None:
    run_date = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    fi_df = fetch_fi_positions()
    print(f"Läste {len(fi_df)} aggregerade blankningspositioner.", flush=True)

    hist_df = update_history(fi_df, run_date)
    enriched_df, exited_df = attach_trend_metrics(fi_df, hist_df, run_date)

    if not enriched_df.empty:
        changes_active = enriched_df[
            ["issuer", "short_pct", "prev_short_pct", "prev_date", "delta_1w", "delta_4w", "fi_change"]
        ].copy()
        changes_active.insert(0, "run_date", run_date)
        if not exited_df.empty:
            exited_df["delta_4w"] = None
            changes_all = pd.concat([changes_active, exited_df[changes_active.columns]], ignore_index=True)
        else:
            changes_all = changes_active
        changes_all.to_csv(CHANGES_FILE, index=False)

    tickers_map = load_tickers_map()
    rows_to_check = []
    for _, r in enriched_df.iterrows():
        ticker = guess_ticker(str(r["issuer"]), tickers_map)
        if ticker:
            item = r.to_dict()
            item["ticker"] = ticker
            rows_to_check.append(item)

    print(f"Analyserar {len(rows_to_check)} matchade bolag via Yahoo Finance...", flush=True)

    candidates = []
    drop_reasons: dict[str, int] = {}
    for item in rows_to_check:
        try:
            yf_data = fetch_yahoo_metrics(item["ticker"])
            merged = {**item, **yf_data}
            passed, score, status, reasons, bucket, late_stage = score_and_filter(merged)
            drop_reasons[bucket] = drop_reasons.get(bucket, 0) + 1
            if passed:
                merged["score"] = score
                merged["status"] = status
                merged["reasons"] = reasons
                merged["late_stage"] = late_stage
                candidates.append(merged)
        except Exception as e:
            drop_reasons["yf_error"] = drop_reasons.get("yf_error", 0) + 1
            print(f"Fel vid analys av {item.get('issuer')} ({item.get('ticker')}): {e}", flush=True)

    status_priority = {
        "🟢 Stark kandidat": 0,
        "🟡 Bevaka – invänta trendbrott": 1,
        "🟠 Sen fas – nedsida delvis prisad": 2,
    }
    candidates.sort(
        key=lambda x: (
            status_priority.get(x.get("status", ""), 9),
            -(x.get("score", 0) or 0),
            -(x.get("short_pct", 0.0) or 0.0),
        )
    )
    candidates_df = pd.DataFrame(candidates)

    print(
        f"Hittade {len(candidates_df)} kandidater, skickar topp {min(len(candidates_df), 15)} till rapport. "
        f"Fördelning: {drop_reasons}",
        flush=True,
    )

    if candidates_df.empty:
        pd.DataFrame(
            columns=[
                "issuer",
                "status",
                "reasons",
                "ticker",
                "score",
                "short_pct",
                "prev_short_pct",
                "prev_date",
                "fi_change",
                "delta_1w",
                "delta_4w",
                "late_stage",
            ]
        ).to_csv(RANKING_FILE, index=False)
    else:
        candidates_df.to_csv(RANKING_FILE, index=False)

    report_text = generate_ai_report(candidates_df, len(fi_df), len(rows_to_check), run_date)
    with open(REPORT_FILE, "w", encoding="utf-8") as f:
        f.write(report_text + "\n")


if __name__ == "__main__":
    main()
