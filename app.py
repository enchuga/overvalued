import os
from urllib.parse import quote

import altair as alt
import pandas as pd
import streamlit as st
import yfinance as yf

RANKING_FILE = "ranking.csv"
HISTORY_FILE = "history.csv"
REPORT_FILE = "report.md"
CHANGES_FILE = "changes.csv"

st.set_page_config(
    page_title="Overvalued",
    page_icon="📉",
    layout="wide",
)

st.markdown(
    """
    <style>
        .stTabs [data-baseweb="tab-list"] {
            gap: 1.75rem;
        }
        .stTabs [data-baseweb="tab"],
        .stTabs [data-baseweb="tab"] p,
        button[data-baseweb="tab"],
        button[data-baseweb="tab"] p {
            font-size: 1.35rem !important;
            font-weight: 600 !important;
            line-height: 1.3 !important;
        }
        .stTabs [data-baseweb="tab"] {
            padding-top: 0.75rem !important;
            padding-bottom: 0.75rem !important;
        }
        h3 {
            font-size: 1.85rem !important;
            font-weight: 700 !important;
            letter-spacing: -0.01em;
        }
    </style>
    """,
    unsafe_allow_html=True,
)

st.title("📉 Overvalued")
st.caption("Övervakning av aggregerade blankningspositioner från Finansinspektionen")


@st.cache_data(ttl=60)
def load_csv(path: str) -> pd.DataFrame:
    if not os.path.exists(path) or os.path.getsize(path) == 0:
        return pd.DataFrame()
    try:
        return pd.read_csv(path)
    except Exception:
        return pd.DataFrame()


def load_report(path: str) -> str:
    if not os.path.exists(path):
        return "Ingen rapport hittades ännu."
    with open(path, "r", encoding="utf-8") as f:
        return f.read()


def build_yahoo_url(ticker) -> str | None:
    if pd.isna(ticker):
        return None
    sym = str(ticker).strip()
    if not sym:
        return None
    return f"https://finance.yahoo.com/quote/{quote(sym)}"


def status_to_dot(status) -> str:
    if pd.isna(status):
        return "⚪"
    s = str(status)
    for dot in ("🟢", "🟡", "🟠", "🔴", "⚪"):
        if dot in s:
            return dot
    low = s.lower()
    if "stark" in low:
        return "🟢"
    if "bevaka" in low:
        return "🟡"
    if "sen fas" in low:
        return "🟠"
    return "⚪"


def compute_new_issuers(ranking_df: pd.DataFrame, history_df: pd.DataFrame) -> set[str]:
    """Identifierar nya bolag via fi_change=='NY' eller via fallback mot history.csv."""
    new_set: set[str] = set()
    if not ranking_df.empty and "issuer" in ranking_df.columns and "fi_change" in ranking_df.columns:
        mask = ranking_df["fi_change"].astype(str).str.strip().str.upper() == "NY"
        new_set.update(ranking_df.loc[mask, "issuer"].dropna().astype(str).str.strip())

    if not new_set and not history_df.empty and {"run_date", "issuer"}.issubset(history_df.columns):
        h = history_df.copy()
        h["_date"] = pd.to_datetime(h["run_date"], errors="coerce")
        dates = sorted(h["_date"].dropna().unique())
        if len(dates) >= 2:
            latest_d, prev_d = dates[-1], dates[-2]
            latest_issuers = set(h.loc[h["_date"] == latest_d, "issuer"].dropna().astype(str).str.strip())
            prev_issuers = set(h.loc[h["_date"] == prev_d, "issuer"].dropna().astype(str).str.strip())
            new_set.update(latest_issuers - prev_issuers)

    return {x for x in new_set if x}


def _fmt_num(val, fmt: str) -> str | None:
    num = pd.to_numeric(val, errors="coerce")
    if pd.isna(num):
        return None
    return format(float(num), fmt)


def build_company_narrative(chosen: pd.Series) -> str:
    """Bygger en kort löptext som sammanfattar alla mätpunkter för valt bolag."""
    issuer = str(chosen.get("issuer", "Bolaget")).strip()
    status = str(chosen.get("status", "")).strip()
    score_txt = _fmt_num(chosen.get("score"), ".0f")
    short_txt = _fmt_num(chosen.get("short_pct"), ".2f")
    prev_short_txt = _fmt_num(chosen.get("prev_short_pct"), ".2f")
    prev_date = chosen.get("prev_date")
    fi_change = str(chosen.get("fi_change", "")).strip()
    d1w_txt = _fmt_num(chosen.get("delta_1w"), "+.2f")
    d4w_txt = _fmt_num(chosen.get("delta_4w"), "+.2f")
    streak_num = pd.to_numeric(chosen.get("weeks_increasing"), errors="coerce")

    parts: list[str] = []

    lead = f"**{issuer}**"
    if bool(chosen.get("is_new", False)):
        lead += " *(🆕 nytt på listan)*"
    if status:
        lead += f" är klassificerat som **{status}**"
    if score_txt:
        lead += f" med **{score_txt} poäng**"
    lead += "."
    if short_txt:
        short_sent = f"Den aggregerade blankningen ligger på **{short_txt} %**"
        if prev_short_txt:
            date_part = f" ({str(prev_date)[:10]})" if pd.notna(prev_date) and str(prev_date).strip() else ""
            short_sent += f", jämfört med **{prev_short_txt} %** vid föregående mätning{date_part}"
        if fi_change:
            short_sent += f" (**{fi_change}**)"
        short_sent += "."
        lead += f" {short_sent}"
    parts.append(lead)

    mom_bits: list[str] = []
    if d1w_txt:
        mom_bits.append(f"**{d1w_txt} pp** senaste veckan")
    if d4w_txt:
        mom_bits.append(f"**{d4w_txt} pp** på fyra veckor")
    if pd.notna(streak_num) and int(streak_num) > 0:
        streak_int = int(streak_num)
        mom_bits.append(f"**{streak_int}** ökningar i rad" if streak_int > 1 else "**1** ökning i rad")
    if mom_bits:
        parts.append("Momentum: " + ", ".join(mom_bits) + ".")

    pe_txt = _fmt_num(chosen.get("pe_ratio"), ".1f")
    pe_src = str(chosen.get("pe_source", "")).strip()
    ev_txt = _fmt_num(chosen.get("ev_ebitda"), ".1f")
    mc_txt = _fmt_num(chosen.get("market_cap_msek"), ".0f")
    fcf_txt = _fmt_num(chosen.get("free_cashflow_msek"), ".0f")
    nd_txt = _fmt_num(chosen.get("net_debt_to_ebitda"), ".2f")

    fund_bits: list[str] = []
    if mc_txt:
        fund_bits.append(f"börsvärde på ca **{mc_txt} MSEK**")
    if pe_txt:
        src_part = f" {pe_src}" if pe_src else ""
        fund_bits.append(f"P/E **{pe_txt}{src_part}**")
    if ev_txt:
        fund_bits.append(f"EV/EBITDA **{ev_txt}**")
    if fcf_txt:
        fund_bits.append(f"fritt kassaflöde **{fcf_txt} MSEK**")
    if nd_txt:
        fund_bits.append(f"nettoskuld/EBITDA **{nd_txt}x**")
    if fund_bits:
        parts.append("Fundamenta och värdering visar " + ", ".join(fund_bits) + ".")

    pct_high_txt = _fmt_num(chosen.get("pct_from_52w_high"), ".1f")
    below_ma50 = bool(chosen.get("below_ma50", False)) if pd.notna(chosen.get("below_ma50")) else False
    late_stage = bool(chosen.get("late_stage", False)) if pd.notna(chosen.get("late_stage")) else False

    tech_bits: list[str] = []
    if pct_high_txt:
        tech_bits.append(f"ligger **{pct_high_txt} %** från 52-veckorshögsta")
    tech_bits.append("handlas **under MA50**" if below_ma50 else "handlas **över eller vid MA50**")
    if late_stage:
        tech_bits.append("och är markerat som **sen fas**")
    parts.append("Tekniskt " + ", ".join(tech_bits) + ".")

    reasons_txt = chosen.get("reasons", "")
    if pd.notna(reasons_txt) and str(reasons_txt).strip():
        parts.append(f"*Signalnotering:* {str(reasons_txt).strip()}")

    return " ".join(parts)


@st.cache_data(ttl=3600)
def load_1y_price_history(ticker: str) -> pd.DataFrame:
    sym = str(ticker).strip()
    if not sym:
        return pd.DataFrame()
    try:
        hist = yf.Ticker(sym).history(period="1y", timeout=15)
        if hist is None or hist.empty or "Close" not in hist.columns:
            return pd.DataFrame()
        closes = hist["Close"].dropna()
        if closes.empty:
            return pd.DataFrame()
        out = pd.DataFrame({"Kurs": closes})
        if len(out) >= 50:
            out["MA50"] = out["Kurs"].rolling(50).mean()
        out.index = pd.to_datetime(out.index).tz_localize(None)
        return out
    except Exception:
        return pd.DataFrame()


def build_1y_chart(price_hist: pd.DataFrame, height: int = 520) -> alt.Chart:
    plot_df = price_hist.reset_index().rename(columns={price_hist.index.name or "index": "Datum"})
    value_cols = [c for c in ["Kurs", "MA50"] if c in plot_df.columns]
    melted = plot_df.melt(
        id_vars="Datum",
        value_vars=value_cols,
        var_name="Serie",
        value_name="Värde",
    ).dropna(subset=["Värde"])

    vals = melted["Värde"]
    min_v = float(vals.min())
    max_v = float(vals.max())
    pad = max((max_v - min_v) * 0.06, 0.5)

    return (
        alt.Chart(melted)
        .mark_line()
        .encode(
            x=alt.X("Datum:T", title="Datum"),
            y=alt.Y(
                "Värde:Q",
                title="Kurs",
                scale=alt.Scale(domain=[min_v - pad, max_v + pad], zero=False),
            ),
            color=alt.Color("Serie:N", title="Serie"),
            tooltip=[
                alt.Tooltip("Datum:T", title="Datum"),
                alt.Tooltip("Serie:N", title="Serie"),
                alt.Tooltip("Värde:Q", title="Kurs", format=".2f"),
            ],
        )
        .properties(height=height)
        .interactive()
    )


ranking_df = load_csv(RANKING_FILE)
history_df = load_csv(HISTORY_FILE)
changes_df = load_csv(CHANGES_FILE)

tab1, tab2, tab3, tab4, tab5 = st.tabs(
    [
        "Rankade kandidater",
        "Veckans AI-rapport",
        "Största förändringar",
        "Bolagsgraf över tid",
        "Rådata",
    ]
)

with tab1:
    st.subheader("Rankade kandidater denna vecka")

    if ranking_df.empty:
        st.info("Inga kandidater i ranking.csv ännu.")
    else:
        df = ranking_df.copy()
        if "late_stage" not in df.columns and "pct_from_52w_high" in df.columns:
            df["late_stage"] = pd.to_numeric(df["pct_from_52w_high"], errors="coerce") <= -22.0

        new_issuers = compute_new_issuers(df, history_df)
        df["is_new"] = (
            df["issuer"].astype(str).str.strip().isin(new_issuers)
            if "issuer" in df.columns
            else False
        )
        df["new_flag"] = df["is_new"].map(lambda b: "🆕" if b else "")

        col1, col2, col3, col4, col5 = st.columns(5)
        col1.metric("Antal kandidater", len(df))
        max_short = pd.to_numeric(df.get("short_pct"), errors="coerce").max()
        col2.metric("Högsta blankning", f"{max_short:.2f} %" if pd.notna(max_short) else "–")
        max_score = pd.to_numeric(df.get("score"), errors="coerce").max()
        col3.metric("Högsta poäng", int(max_score) if pd.notna(max_score) else "–")
        late_count = int(df["late_stage"].fillna(False).sum()) if "late_stage" in df.columns else 0
        col4.metric("Sen fas (≤ -22%)", late_count)
        new_count = int(df["is_new"].sum())
        col5.metric("Nya bolag", new_count)

        if new_count > 0:
            new_names = sorted(df.loc[df["is_new"], "issuer"].dropna().unique().tolist())
            preview = ", ".join(new_names[:8]) + (" …" if len(new_names) > 8 else "")
            st.info(f"**{new_count} nytt bolag vid senaste körningen:** {preview}")

        status_order = {
            "🟢 Stark kandidat": 0,
            "🟡 Bevaka – invänta trendbrott": 1,
            "🟠 Sen fas – nedsida delvis prisad": 2,
        }

        filter_col1, filter_col2, filter_col3 = st.columns([3, 1, 1])
        available_statuses = (
            sorted(
                df["status"].dropna().unique().tolist(),
                key=lambda s: (status_order.get(s, 9), s),
            )
            if "status" in df.columns
            else []
        )
        default_statuses = [
            s
            for s in ["🟢 Stark kandidat", "🟡 Bevaka – invänta trendbrott"]
            if s in available_statuses
        ]
        selected_statuses = filter_col1.multiselect(
            "Filtrera på status (lämna tomt för alla)",
            options=available_statuses,
            default=default_statuses,
        )
        only_new = filter_col2.checkbox("Endast nya bolag", value=False)
        hide_late = filter_col3.checkbox("Dölj sen-fas-kandidater", value=False)

        with st.expander("ℹ️ Förklaring av statusar, poäng och kolumner", expanded=False):
            st.markdown(
                """
### Statusar & filterregler
* **🟢 Stark kandidat:** Poäng **≥ 4**, kursen ligger **under MA50** och bolaget är **inte** i sen fas.
* **🟡 Bevaka – invänta trendbrott:** Klarar tröskeln (**≥ 3 poäng**), men saknar kombinationen av ≥ 4 poäng och kurs under MA50.
* **🟠 Sen fas – nedsida delvis prisad:** Ligger **≤ -22 %** från 52-veckorshögsta (överstyr grön status och ger **-1 poäng**).
* **🆕 Nytt bolag:** Markerad om bolaget har `fi_change == NY` eller saknades vid föregående datum i `history.csv`.
* **Utsållade i skannern:** Börsvärde `< 500 MSEK`, `< -35 %` från 52-veckorshögsta eller `< 3 poäng`.

### Poäng i korthet
* **Blankning:** ≥ 5 % (+2), 1,5–4,99 % (+1)
* **Momentum:** +0,25 pp/1v (+1), +0,50 pp/4v (+1), ≥ 2 ökningar i rad (+1)
* **Värdering & balans:** P/E 22–100 (+1), EV/EBITDA 15–100 (+1), negativt FCF (+1), nettoskuld/EBITDA > 3,0x (+1)
* **Teknik & sen fas:** Under MA50 (+1), sen fas ≤ -22 % (-1)
                """
            )

            col_desc = pd.DataFrame(
                [
                    ("Bolag", "Emittent/bolagsnamn från Finansinspektionens blankningsregister."),
                    ("Ny", "🆕 om bolaget är nytt på listan vid senaste körningen."),
                    ("Yahoo", "Direktlänk till bolagets ticker på Yahoo Finance."),
                    ("Status", "🟢 Stark kandidat · 🟡 Bevaka · 🟠 Sen fas · 🔴/⚪ Övrigt."),
                    ("Poäng", "Samlad signalpoäng efter eventuellt avdrag för sen fas."),
                    ("FI-ändring", "NY, UPP, NER eller KVAR jämfört med föregående körning i historiken."),
                    ("Blankning %", "Aggregerad kort nettoposition i procent av aktiekapitalet."),
                    ("Föreg. %", "Senast kända blankningsgrad i historiken före aktuell körning."),
                    ("Förändring 1v (pp)", "Förändring i procentenheter mot närmaste mätning ~5–10 dagar bakåt (annars föregående)."),
                    ("Förändring 4v (pp)", "Förändring i procentenheter över cirka fyra veckor."),
                    ("Ökningar i rad", "Antal på varandra följande körningar där blankningen stigit."),
                    ("P/E", "Primärt rullande 12 månader (TTM), annars framåtblickande (FWD)."),
                    ("EV/EBITDA", "Enterprise Value dividerat med EBITDA från Yahoo Finance."),
                    ("Börsvärde (MSEK)", "Marknadsvärde i miljoner kronor (krav ≥ 500 MSEK)."),
                    ("FCF (MSEK)", "Fritt kassaflöde i miljoner kronor; negativt FCF ger +1 poäng."),
                    ("Nettoskuld/EBITDA", "Skuldsättningsmått; > 3,0x ger +1 poäng."),
                    ("Från 52v-högsta %", "Avstånd i procent från högsta stängningskurs senaste året."),
                    ("Under MA50", "Markerad om senaste kurs ligger under 50-dagars glidande medelvärde."),
                    ("Sen fas", "Markerad vid ≤ -22 % från 52-veckorshögsta."),
                ],
                columns=["Kolumn", "Betydelse"],
            )
            st.dataframe(col_desc, use_container_width=True, hide_index=True)

        view = df.copy()
        if selected_statuses and "status" in view.columns:
            view = view[view["status"].isin(selected_statuses)]
        if only_new:
            view = view[view["is_new"]]
        if hide_late and "late_stage" in view.columns:
            view = view[~view["late_stage"].fillna(False)]

        if "status" in view.columns:
            view["_status_rank"] = view["status"].map(lambda s: status_order.get(s, 9))
            sort_cols = ["_status_rank"]
            sort_asc = [True]
            if "score" in view.columns:
                view["score"] = pd.to_numeric(view["score"], errors="coerce")
                sort_cols.append("score")
                sort_asc.append(False)
            if "short_pct" in view.columns:
                view["short_pct"] = pd.to_numeric(view["short_pct"], errors="coerce")
                sort_cols.append("short_pct")
                sort_asc.append(False)
            view = view.sort_values(sort_cols, ascending=sort_asc, kind="mergesort").drop(
                columns=["_status_rank"]
            )
            view["status_dot"] = view["status"].map(status_to_dot)

        if "ticker" in view.columns:
            view["yahoo_url"] = view["ticker"].apply(build_yahoo_url)
        else:
            view["yahoo_url"] = None

        if "pe_ratio" in view.columns and "pe_source" in view.columns:
            view["pe_display"] = view.apply(
                lambda r: f"{r['pe_ratio']:.1f} ({r['pe_source']})"
                if pd.notna(r["pe_ratio"]) and pd.notna(r["pe_source"])
                else (f"{r['pe_ratio']:.1f}" if pd.notna(r["pe_ratio"]) else "–"),
                axis=1,
            )
        elif "pe_ratio" in view.columns:
            view["pe_display"] = view["pe_ratio"]
        elif "forward_pe" in view.columns:
            view["pe_display"] = view["forward_pe"]

        ordered_cols = [
            c
            for c in [
                "issuer",
                "new_flag",
                "yahoo_url",
                "status_dot",
                "score",
                "fi_change",
                "short_pct",
                "prev_short_pct",
                "delta_1w",
                "delta_4w",
                "weeks_increasing",
                "pe_display",
                "ev_ebitda",
                "market_cap_msek",
                "free_cashflow_msek",
                "net_debt_to_ebitda",
                "pct_from_52w_high",
                "below_ma50",
                "late_stage",
            ]
            if c in view.columns
        ]

        column_config = {
            "issuer": st.column_config.TextColumn("Bolag", width=250),
            "new_flag": st.column_config.TextColumn("Ny", help="Nytt bolag vid senaste körning", width=55),
            "yahoo_url": st.column_config.LinkColumn(
                "Yahoo",
                help="Öppna tickern på Yahoo Finance",
                display_text="YF ↗",
                width=70,
            ),
            "status_dot": st.column_config.TextColumn(
                "Status",
                help="🟢 Stark kandidat · 🟡 Bevaka · 🟠 Sen fas · 🔴/⚪ Övrigt",
                width=70,
            ),
            "score": st.column_config.NumberColumn("Poäng", format="%d", width=75),
            "fi_change": st.column_config.TextColumn(
                "FI-ändring",
                help="NY, UPP, NER eller KVAR sedan förra körning",
                width=105,
            ),
            "short_pct": st.column_config.NumberColumn("Blankning %", format="%.2f"),
            "prev_short_pct": st.column_config.NumberColumn("Föreg. %", format="%.2f", width=95),
            "delta_1w": st.column_config.NumberColumn("Förändring 1v (pp)", format="%+.2f"),
            "delta_4w": st.column_config.NumberColumn("Förändring 4v (pp)", format="%+.2f"),
            "weeks_increasing": st.column_config.NumberColumn("Ökningar i rad", format="%d"),
            "pe_display": st.column_config.TextColumn("P/E", help="Primärt TTM, annars FWD"),
            "ev_ebitda": st.column_config.NumberColumn("EV/EBITDA", format="%.1f"),
            "market_cap_msek": st.column_config.NumberColumn("Börsvärde (MSEK)", format="%.0f"),
            "free_cashflow_msek": st.column_config.NumberColumn("FCF (MSEK)", format="%.0f"),
            "net_debt_to_ebitda": st.column_config.NumberColumn("Nettoskuld/EBITDA", format="%.2f"),
            "pct_from_52w_high": st.column_config.NumberColumn("Från 52v-högsta %", format="%.1f"),
            "below_ma50": st.column_config.CheckboxColumn("Under MA50"),
            "late_stage": st.column_config.CheckboxColumn("Sen fas", help="≤ -22% från 52v-högsta"),
        }

        st.dataframe(
            view[ordered_cols],
            use_container_width=True,
            hide_index=True,
            height=680,
            column_config=column_config,
        )

        if not view.empty and "issuer" in view.columns:
            detail_col, _ = st.columns([1, 1])
            with detail_col:
                selected_row_issuer = st.selectbox(
                    "Läs fullständigt skäl för valt bolag",
                    view["issuer"].dropna().tolist(),
                )
                chosen = view[view["issuer"] == selected_row_issuer].iloc[0]
                ticker_txt = chosen.get("ticker", "")
                ticker_part = f" ({ticker_txt})" if pd.notna(ticker_txt) and str(ticker_txt).strip() else ""
                new_badge = " · 🆕 Nytt på listan" if bool(chosen.get("is_new", False)) else ""
                yahoo_url = build_yahoo_url(ticker_txt)

                st.caption(f"**{chosen['issuer']}{ticker_part}** – {chosen.get('status', '')}{new_badge}")
                st.markdown(build_company_narrative(chosen))

                if pd.notna(ticker_txt) and str(ticker_txt).strip():
                    sym_txt = str(ticker_txt).strip()
                    price_hist = load_1y_price_history(sym_txt)
                    st.markdown(f"**1-års kursutveckling ({sym_txt})**")
                    if price_hist.empty:
                        st.caption("Kunde inte hämta 1-årshistorik från Yahoo Finance.")
                    else:
                        first_close = float(price_hist["Kurs"].iloc[0])
                        last_close = float(price_hist["Kurs"].iloc[-1])
                        ret_1y = ((last_close - first_close) / first_close) * 100.0 if first_close else 0.0
                        st.caption(f"Avkastning 1 år: **{ret_1y:+.1f} %** · Senaste: **{last_close:.2f}**")
                        st.altair_chart(build_1y_chart(price_hist, height=520), use_container_width=True)
                if yahoo_url:
                    st.link_button(f"Öppna {chosen['issuer']} på Yahoo Finance", yahoo_url)

with tab2:
    st.subheader("Veckans AI-rapport")
    st.markdown(load_report(REPORT_FILE))

with tab3:
    st.subheader("Största förändringar (vecka till vecka)")
    src = changes_df if not changes_df.empty else ranking_df
    if src.empty or "issuer" not in src.columns:
        st.info("Ingen förändringsdata tillgänglig ännu.")
    else:
        chg = src.copy()
        if "fi_change" in chg.columns:
            opts = ["NY", "UPP", "NER", "UT", "KVAR"]
            avail = [o for o in opts if o in chg["fi_change"].dropna().unique().tolist()]
            selected_chg = st.multiselect(
                "Filtrera FI-förändring",
                options=avail,
                default=[o for o in ["NY", "UPP", "NER", "UT"] if o in avail],
            )
            if selected_chg:
                chg = chg[chg["fi_change"].isin(selected_chg)]

        if "delta_1w" in chg.columns:
            chg["delta_1w"] = pd.to_numeric(chg["delta_1w"], errors="coerce")
            chg["_abs_d"] = chg["delta_1w"].abs()
            sort_by = ["_abs_d"]
            sort_asc = [False]
            if "short_pct" in chg.columns:
                sort_by.append("short_pct")
                sort_asc.append(False)
            chg = chg.sort_values(sort_by, ascending=sort_asc).drop(columns=["_abs_d"])

        cols = [
            c
            for c in [
                "issuer",
                "fi_change",
                "short_pct",
                "prev_short_pct",
                "delta_1w",
                "delta_4w",
                "prev_date",
                "status",
            ]
            if c in chg.columns
        ]

        changes_column_config = {
            "issuer": st.column_config.TextColumn("Bolag", width=260),
            "fi_change": st.column_config.TextColumn(
                "FI-ändring",
                help="NY, UPP, NER, UT eller KVAR sedan föregående körning",
                width=95,
            ),
            "short_pct": st.column_config.NumberColumn("Blankning %", format="%.2f", width=110),
            "prev_short_pct": st.column_config.NumberColumn("Föreg. %", format="%.2f", width=95),
            "delta_1w": st.column_config.NumberColumn(
                "Förändring 1v (pp)",
                help="Förändring i procentenheter mot närmaste mätning ~1 vecka bakåt",
                format="%+.2f",
                width=145,
            ),
            "delta_4w": st.column_config.NumberColumn(
                "Förändring 4v (pp)",
                help="Förändring i procentenheter över cirka 4 veckor",
                format="%+.2f",
                width=145,
            ),
            "prev_date": st.column_config.TextColumn("Föreg. datum", width=110),
            "status": st.column_config.TextColumn("Status", width=215),
        }

        table_col, _ = st.columns([3, 1])
        with table_col:
            st.dataframe(
                chg.head(40)[cols],
                use_container_width=True,
                hide_index=True,
                height=580,
                column_config=changes_column_config,
            )

with tab4:
    st.subheader("Bolagsgraf över tid")
    if history_df.empty or not {"run_date", "issuer", "short_pct"}.issubset(history_df.columns):
        st.info("Ingen historik tillgänglig i history.csv.")
    else:
        issuers = sorted(history_df["issuer"].dropna().unique().tolist())
        selected_issuer = st.selectbox("Välj bolag", issuers)
        sub = history_df[history_df["issuer"] == selected_issuer].sort_values("run_date")
        chart_df = sub.set_index("run_date")[["short_pct"]]
        st.line_chart(chart_df, height=420)

with tab5:
    st.subheader("Rådata (ranking.csv)")
    if ranking_df.empty:
        st.info("Ingen rådata tillgänglig.")
    else:
        st.dataframe(ranking_df, use_container_width=True, hide_index=True, height=620)
