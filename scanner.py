import io
import json
import os
import re
from datetime import date
from urllib.parse import urljoin
import pandas as pd
import requests
import yfinance as yf
from google import genai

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


def parse_fi_excel(raw_bytes: bytes) -> pd.DataFrame:
    """Läser FI:s fil (ODS eller XLSX) och hittar rätt kolumner dynamiskt."""
    raw_df = None
    for engine in ("odf", "openpyxl", None):
        try:
            buf = io.BytesIO(raw_bytes)
            if engine:
                raw_df = pd.read_excel(buf, engine=engine, header=None)
            else:
                raw_df = pd.read_excel(buf, header=None)
            break
        except Exception:
            continue

    if raw_df is None or raw_df.empty:
        raise RuntimeError("Kunde inte tolka kalkylbladet från FI (varken som ODS eller XLSX).")

    # Leta upp rubrikraden (brukar innehålla 'Emittent' / 'Innehavare' / 'Position' / 'LEI')
    header_idx = None
    for i in range(min(20, len(raw_df))):
        row_vals = [str(x).strip().lower() for x in raw_df.iloc[i].tolist()]
        joined = " ".join(row_vals)
        if ("emittent" in joined or "utgivare" in joined or "namn" in joined or "issuer" in joined) and (
            "%" in joined or "procent" in joined or "position" in joined or "blankning" in joined
        ):
            header_idx = i
            break

    if header_idx is not None:
        headers = [str(x).strip().lower() for x in raw_df.iloc[header_idx].tolist()]
        data = raw_df.iloc[header_idx + 1 :].copy()

        issuer_col = next(
            (idx for idx, h in enumerate(headers) if any(k in h for k in ("emittent", "utgivare", "bolag", "issuer", "namn"))),
            0,
        )
        pct_col = next(
            (idx for idx, h in enumerate(headers) if any(k in h for k in ("%", "procent", "andel", "position"))),
            2,
        )
        date_col = next(
            (idx for idx, h in enumerate(headers) if "datum" in h or "date" in h),
            min(3, raw_df.shape[1] - 1),
        )
        df = data.iloc[:, [issuer_col, pct_col, date_col]].copy()
    else:
        # Fallback till FI:s klassiska kolumnlayout (skiprows=5, kolumn 0, 2, 3)
        df = raw_df.iloc[6:, [0, 2, 3]].copy()

    df.columns = ["issuer", "short_pct", "fi_date"]
    df["issuer"] = df["issuer"].astype(str).str.strip()
    # Hantera ev. svenskt decimalkomma (t.ex. "1,45")
    df["short_pct"] = (
        df["short_pct"]
        .astype(str)
        .str.replace(",", ".", regex=False)
        .str.replace("%", "", regex=False)
        .str.strip()
    )
    df["short_pct"] = pd.to_numeric(df["short_pct"], errors="coerce")
    df["run_date"] = date.today().isoformat()
    return df.dropna(subset=["short_pct"])


def fetch_fi_data() -> pd.DataFrame:
    session = requests.Session()
    session.headers.update({
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/131.0.0.0 Safari/537.36"
        ),
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "sv-SE,sv;q=0.9,en;q=0.8",
        "Referer": FI_REGISTER_PAGE,
    })

    candidate_urls = []

    # Steg 1: Hämta nya registersidan och plocka ut nedladdningslänken för Aggregerade / Aktuella positioner
    page = session.get(FI_REGISTER_PAGE, timeout=30)
    page.raise_for_status()
    html = page.text

    # Hitta alla länkar (<a ... href="...">text</a>) på sidan
    anchor_pattern = re.compile(r'<a[^>]+href=["\']([^"\']+)["\'][^>]*>(.*?)</a>', re.IGNORECASE | re.DOTALL)
    prioritized = []
    secondary = []

    for href, anchor_html in anchor_pattern.findall(html):
        if href.startswith("#") or href.lower().startswith("javascript:"):
            continue
        clean_text = re.sub(r"<[^>]+>", " ", anchor_html).strip().lower()
        href_lower = href.lower()
        full_url = urljoin(FI_REGISTER_PAGE, href)

        # Högsta prioritet: länkar som nämner aggregerad eller aktuella positioner (eller pekar på filändelse/GetAktuell)
        if "aggregerad" in href_lower or "aggregerad" in clean_text:
            prioritized.append(full_url)
        elif ("aktuella positioner" in clean_text or "aktuell" in href_lower) and "historik" not in clean_text:
            prioritized.append(full_url)
        elif any(ext in href_lower for ext in (".ods", ".xlsx", ".xls", ".csv", "download", "export")):
            secondary.append(full_url)

    # Om "Aggregerade positioner" ligger som rubrik ovanför en länk som bara heter "Aktuella positioner..."
    agg_section = re.search(r"Aggregerade\s*positioner(.{0,1500})", html, re.IGNORECASE | re.DOTALL)
    if agg_section:
        for href, _ in anchor_pattern.findall(agg_section.group(1)):
            full_url = urljoin(FI_REGISTER_PAGE, href)
            if full_url not in candidate_urls:
                candidate_urls.append(full_url)

    for u in prioritized + secondary + FALLBACK_URLS:
        if u not in candidate_urls and u.rstrip("/") != FI_REGISTER_PAGE.rstrip("/"):
            candidate_urls.append(u)

    # Steg 2: Prova kandidatlänkarna tills vi får en giltig kalkylbladsfil
    errors = []
    for url in candidate_urls:
        try:
            r = session.get(url, timeout=30, allow_redirects=True)
            ctype = r.headers.get("Content-Type", "").lower()
            if not r.ok or "/404" in r.url or "text/html" in ctype:
                errors.append(f"{url} -> status {r.status_code} ({ctype})")
                continue
            return parse_fi_excel(r.content)
        except Exception as exc:
            errors.append(f"{url} -> {exc}")

    raise RuntimeError(
        "Kunde inte ladda ner FI:s fil för aggregerade blankningspositioner. "
        f"Provade {len(candidate_urls)} länkar: {errors[:5]}"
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
    response = client.models.generate_content(
        model="gemini-4-hydrogen",
        contents=prompt,
    )

    with open(REPORT_FILE, "w", encoding="utf-8") as f:
        f.write(response.text)


if __name__ == "__main__":
    main()
