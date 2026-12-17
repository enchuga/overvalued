import io
import json
import os
from datetime import date
import pandas as pd
import requests
import yfinance as yf
from google import genai

FI_URL = "https://www.fi.se/sv/vara-register/blankningsregistret/GetAktuellPositionAggregerad/"
HISTORY_FILE = "history.csv"
RANKING_FILE = "ranking.csv"
REPORT_FILE = "report.md"


def fetch_fi_data() -> pd.DataFrame:
    resp = requests.get(FI_URL, timeout=30)
    resp.raise_for_status()
    df = pd.read_excel(io.BytesIO(resp.content), engine="odf", skiprows=5)
    df = df.iloc[:, [0, 2, 3]].copy()
    df.columns = ["issuer", "short_pct", "fi_date"]
    df["issuer"] = df["issuer"].astype(str).str.strip()
    df["short_pct"] = pd.to_numeric(df["short_pct"], errors="coerce")
    df["run_date"] = date.today().isoformat()
    return df.dropna(subset=["short_pct"])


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
