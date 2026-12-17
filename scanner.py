import io
import json
import os
import re
import time
from datetime import date
from urllib.parse import urljoin
import pandas as pd
import requests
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


def normalize_fi_columns(raw_df: pd.DataFrame) -> pd.DataFrame | None:
    """Hittar kolumnerna för bolagsnamn, blankning % och datum oavsett tabellformat."""
    if raw_df is None or raw_df.empty:
        return None

    df = raw_df.copy()
    headers = [str(c).strip().lower() for c in df.columns]
    joined_headers = " ".join(headers)

    # Om kolumnnamnen bara är siffror (0, 1, 2...), leta efter rubrikraden inuti tabellen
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
            # Klassisk FI-layout om rubriker saknas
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
    # Använd Chrome TLS-profil (curl_cffi) så att FI:s server behandlar anropet som en vanlig webbläsare
    session = curl_requests.Session(impersonate="chrome")
    session.headers.update({
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "sv-SE,sv;q=0.9,en-US;q=0.8,en;q=0.7",
    })

    # Hämta cookies via informationssidan först (minskar risken för HTTP 500 på /register/)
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
            # Alternativ A: Läs tabellen direkt ur HTML-sidan (snabbast & mest stabilt på nya FI-sidan)
            direct_df = parse_fi_html_tables(html)
            if direct_df is not None and not direct_df.empty:
                print(f"Läste {len(direct_df)} aggregerade blankningspositioner direkt från FI:s registersida.")
                return direct_df
        else:
            page_err = f"HTTP {page.status_code}"
    except Exception as exc:
        page_err = str(exc)

    # Alternativ B: Leta efter nedladdningsbar Excel/ODS-länk på sidan + prova fallback-URL:er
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
        })

    trends_df = pd.DataFrame(trend_rows)
    return current_df.merge(trends_df, on="issuer", how="left")


def analyze_stock(ticker: str) -> dict | None:
    try:
        t = yf.Ticker(ticker)
        info = t.info
        hist = t.history(period="1y")
        if hist.empty or len(hist) < 50:
            return None

        price = hist["Close"].iloc[-1]
        high_52w = hist["Close"].max()
        pct_from_high = ((price - high_52w) / high_52w) * 100
        ma50 = hist["Close"].rolling(50).mean().iloc[-1]
        ma200 = hist["Close"].rolling(200).mean().iloc[-1] if len(hist) >= 200 else None

        total_debt = info.get("totalDebt")
        total_cash = info.get("totalCash")
        ebitda = info.get("ebitda")
        net_debt_to_ebitda = None
        if total_debt is not None and total_cash is not None and ebitda and ebitda > 0:
            net_debt_to_ebitda = round((total_debt - total_cash) / ebitda, 2)

        next_earnings = None
        try:
            cal = t.calendar
            if isinstance(cal, dict) and cal.get("Earnings Date"):
                first_date = cal["Earnings Date"][0]
                next_earnings = first_date.isoformat() if hasattr(first_date, "isoformat") else str(first_date)
        except Exception:
            pass

        return {
            "ticker": ticker,
            "price": round(float(price), 2),
            "pct_from_52w_high": round(float(pct_from_high), 1),
            "below_ma50": bool(price < ma50),
            "below_ma200": bool(ma200 is not None and price < ma200),
            "market_cap_msek": round((info.get("marketCap") or 0) / 1e6, 0),
            "ev_ebitda": info.get("enterpriseToEbitda"),
            "forward_pe": info.get("forwardPE"),
            "gross_margin": info.get("grossMargins"),
            "free_cashflow_msek": round((info.get("freeCashflow") or 0) / 1e6, 1),
            "net_debt_to_ebitda": net_debt_to_ebitda,
            "next_earnings_date": next_earnings,
        }
    except Exception:
        return None


def main():
    with open("tickers.json", "r", encoding="utf-8") as f:
        ticker_map = json.load(f)

    fi_df = fetch_fi_data()
    fi_df = update_history_and_trends(fi_df)

    fi_df = fi_df[fi_df["issuer"].isin(ticker_map.keys())].copy()
    fi_df["ticker"] = fi_df["issuer"].map(ticker_map)

    candidates = []
    for _, row in fi_df.iterrows():
        metrics = analyze_stock(row["ticker"])
        if not metrics:
            continue

        if metrics["pct_from_52w_high"] >= -25.0 and metrics["market_cap_msek"] >= 2000:
            score = 0
            if row["delta_1w"] >= 0.3:
                score += 2
            if row["delta_4w"] >= 0.8:
                score += 2
            if row["weeks_increasing"] >= 2:
                score += 1
            if metrics["below_ma50"]:
                score += 1
            if (metrics["forward_pe"] or 0) > 25 or (metrics["ev_ebitda"] or 0) > 18:
                score += 2
            if metrics["free_cashflow_msek"] < 0:
                score += 1
            if (metrics["net_debt_to_ebitda"] or 0) > 3.5:
                score += 1
            if row["short_pct"] > 10.0:
                score -= 2

            if score >= 5 and metrics["below_ma50"]:
                status = "🔴 Högprioriterad granskning"
            elif score >= 4:
                status = "🟡 Bevaka – invänta trendbrott"
            else:
                status = "⚪ Lägre prioritet"

            candidates.append({
                "status": status,
                "issuer": row["issuer"],
                "ticker": row["ticker"],
                "score": score,
                "short_pct": row["short_pct"],
                "delta_1w": row["delta_1w"],
                "delta_4w": row["delta_4w"],
                "weeks_increasing": int(row["weeks_increasing"]),
                "history_recent": row["history_recent"],
                "price": metrics["price"],
                "pct_from_52w_high": metrics["pct_from_52w_high"],
                "below_ma50": metrics["below_ma50"],
                "below_ma200": metrics["below_ma200"],
                "market_cap_msek": metrics["market_cap_msek"],
                "ev_ebitda": metrics["ev_ebitda"],
                "forward_pe": metrics["forward_pe"],
                "gross_margin": metrics["gross_margin"],
                "free_cashflow_msek": metrics["free_cashflow_msek"],
                "net_debt_to_ebitda": metrics["net_debt_to_ebitda"],
                "next_earnings_date": metrics["next_earnings_date"],
            })

    candidates.sort(
        key=lambda x: (x["score"], x["delta_4w"], x["delta_1w"], x["short_pct"]),
        reverse=True,
    )

    if candidates:
        pd.DataFrame(candidates).drop(columns=["history_recent"]).to_csv(RANKING_FILE, index=False)
    else:
        pd.DataFrame().to_csv(RANKING_FILE, index=False)

    top_candidates = candidates[:5]

    if not top_candidates:
        with open(REPORT_FILE, "w", encoding="utf-8") as f:
            f.write("Inga bolag matchade veckans blankningsfilter.\n")
        return

    prompt = f"""
Du är en disciplinerad aktieanalytiker som hjälper mig sålla fram 2–4 välgenomtänkta blankningscase per år.
Här är veckans toppkandidater från mitt automatiska FI- och nyckeltalsfilter med historisk trenddata (JSON):

{json.dumps(top_candidates, indent=2, ensure_ascii=False)}

Skriv en kort, skarp veckorapport på svenska i Markdown:
1. En översiktstabell med status (trafikljus), poäng, bolag, blankning (%), förändring 1v / 4v, avstånd till 52v-högsta, värdering, Nettoskuld/EBITDA, tekniskt läge (under MA50/MA200) och nästa rapportdatum.
2. För varje bolag:
   - **Trend & trigger:** Kommentera blankningstrenden (`history_recent`) och varför bolaget triggade filtret.
   - **Bear-case & rapportkontroll:** Vad jag ska granska i senaste kvartalsrapporten (kassaflöde, marginaler, skuldsättning) samt om nästa rapportdatum ligger nära i tid.
   - **Risker / motkrafter:** T.ex. återköp, squeeze-risk, utdelning.
Avsluta med en kort rekommendation om vilket 1 bolag som är mest värt att granska manuellt denna vecka.
"""


    client = genai.Client()
    free_models = [
        "gemini-4-hydrogen",
        "gemini-3.8-flash",
        "gemini-3.6-flash",
        "gemini-3.5-flash-lite",
    ]

    report_text = None
    last_error = None
    for model_name in free_models:
        try:
            print(f"Genererar rapport med {model_name}...")
            response = client.models.generate_content(
                model=model_name,
                contents=prompt,
            )
            if response and response.text:
                report_text = response.text
                print(f"Rapport klar med {model_name}!")
                break
        except Exception as exc:
            last_error = exc
            print(f"{model_name} var upptagen ({exc}), provar nästa reservmodell...")
            time.sleep(3)

    if not report_text:
        # Reservrapport om alla AI-modeller är tillfälligt överbelastade, så att data ändå sparas
        lines = [
            "# Veckans blankningskandidater (automatisk reservrapport)\n",
            f"*OBS: Gemini API var tillfälligt överbelastat ({last_error}). Här är rådatan för toppkandidaterna:*\n",
        ]
        for c in top_candidates:
            lines.append(
                f"- **{c['status']} | {c['issuer']} ({c['ticker']})** – Poäng: **{c['score']}**, "
                f"Blankning: {c['short_pct']} % (1v: {c['delta_1w']:+.2f}, 4v: {c['delta_4w']:+.2f}), "
                f"Från 52v-högsta: {c['pct_from_52w_high']} %, Nettoskuld/EBITDA: {c['net_debt_to_ebitda']}"
            )
        report_text = "\n".join(lines)

    with open(REPORT_FILE, "w", encoding="utf-8") as f:
        f.write(report_text)


if __name__ == "__main__":
    main()
