import streamlit as st
import pandas as pd
import numpy as np
import plotly.express as px
from io import BytesIO
from datetime import datetime
import re
import html
import json
import hashlib
import types
# ---- small-business engine, embedded so this app needs only app.py (+ demand_engine.py) ----
_SME_ENGINE_SOURCE = r'''"""
sme_engine.py  -  StockFlow engine for small businesses.

Pure pandas (no Streamlit). Handles:
  * business profiles (chemist, wine & spirits, mini-mart, electronics, multi-branch)
  * reading messy Excel / CSV files and auto-detecting the header row
  * guessing which column is Product / Stock / Sold / Cost ... (user can override)
  * building ONE standard dataset from stock + sales in almost any layout
  * stock-health classification, reorder plan and expiry report
"""
import re
import math
import difflib
from io import BytesIO
from datetime import datetime

import numpy as np
import pandas as pd

DAYS_PER_MONTH = 30.44
CURRENCY_DEFAULT = "KES"

# -------------------------------------------------------------------
# Business profiles  (defaults only - the user can change every number)
# -------------------------------------------------------------------
BUSINESS_PROFILES = {
    "chemist": {
        "label": "Chemist / Pharmacy",
        "icon": "💊",
        "blurb": "Expiry-aware reordering. Fast movers are protected, near-expiry stock is flagged early.",
        "expiry": True,
        "settings": dict(lead_days=3, safety_days=4, review_days=14,
                         slow_months=2.0, overstock_months=4.0, expiry_alert_days=90),
        "tips": ["Map the Expiry column to get the Expiry Watch report.",
                 "Short lead time and safety days: medicines should rarely be out of stock."],
    },
    "wine": {
        "label": "Wine & Spirits",
        "icon": "🍷",
        "blurb": "Fast weekly reorders for quick sellers, and a clear view of bottles that are not moving.",
        "expiry": False,
        "settings": dict(lead_days=2, safety_days=3, review_days=7,
                         slow_months=1.5, overstock_months=3.0, expiry_alert_days=180),
        "tips": ["Weekly order cycle: most stock turns over quickly.",
                 "Check reorder quantities before festive seasons - sales spike."],
    },
    "minimart": {
        "label": "Mini-mart / Supermarket",
        "icon": "🛒",
        "blurb": "Thousands of small items. Daily-use goods are reordered often, slow lines are exposed.",
        "expiry": True,
        "settings": dict(lead_days=2, safety_days=2, review_days=7,
                         slow_months=1.0, overstock_months=2.0, expiry_alert_days=30),
        "tips": ["Map Expiry if you stock perishables.",
                 "Use the Category column to see which departments tie up your cash."],
    },
    "electronics": {
        "label": "Electronics Shop",
        "icon": "📱",
        "blurb": "Higher-value, slower items. Longer cover is normal; dead stock is the big cash risk.",
        "expiry": False,
        "settings": dict(lead_days=7, safety_days=7, review_days=30,
                         slow_months=4.0, overstock_months=8.0, expiry_alert_days=0),
        "tips": ["Map Cost to see how much money is stuck in slow items.",
                 "Longer cover thresholds because each item sells more slowly."],
    },
    "multibranch": {
        "label": "Multi-branch Retail (Advanced)",
        "icon": "🏬",
        "blurb": "The full multi-branch toolkit: transfers, smart LPO, aged stock and brand analysis.",
        "expiry": False,
        "settings": dict(lead_days=14, safety_days=7, review_days=30,
                         slow_months=2.5, overstock_months=4.0, expiry_alert_days=0),
        "tips": ["Uses the original Sales + Stocks workbook format."],
    },
}

SME_TYPES = [k for k in BUSINESS_PROFILES if k != "multibranch"]

# -------------------------------------------------------------------
# Reading files
# -------------------------------------------------------------------
def list_sheets(file_bytes, filename):
    if str(filename).lower().endswith(".csv"):
        return ["(CSV file)"]
    try:
        return pd.ExcelFile(BytesIO(file_bytes)).sheet_names
    except Exception:
        return []


def _read_csv_rows(file_bytes):
    import csv
    text = None
    for enc in ("utf-8-sig", "latin-1"):
        try:
            text = file_bytes.decode(enc)
            break
        except Exception:
            continue
    if text is None:
        raise ValueError("Could not read the CSV file (unknown text encoding).")
    lines = [ln for ln in text.splitlines() if ln.strip()]
    if not lines:
        raise ValueError("The CSV file is empty.")
    best_delim, best_score = ",", -1
    for delim in [",", ";", "\t", "|"]:
        counts = [ln.count(delim) for ln in lines[:60] if ln.count(delim) > 0]
        if not counts:
            continue
        mode = max(set(counts), key=counts.count)
        score = mode * counts.count(mode)
        if score > best_score:
            best_delim, best_score = delim, score
    rows = list(csv.reader(lines, delimiter=best_delim))
    width = max(len(r) for r in rows)
    rows = [r + [None] * (width - len(r)) for r in rows]
    df = pd.DataFrame(rows, dtype=object)
    return df.replace({"": np.nan})


def _read_raw(file_bytes, filename, sheet):
    if str(filename).lower().endswith(".csv"):
        return _read_csv_rows(file_bytes)
    return pd.read_excel(BytesIO(file_bytes), sheet_name=sheet, header=None, dtype=object)


def _number_like(text):
    return bool(re.fullmatch(r"[\d\s,.\-()%/:]+", str(text)))


def _is_date(v):
    return isinstance(v, (pd.Timestamp, datetime))


def detect_header_row(raw, max_scan=25):
    """Index (0-based) of the row that looks most like a header."""
    scores = []
    n = min(max_scan, len(raw))
    for i in range(n):
        vals = [v for v in raw.iloc[i].tolist() if pd.notna(v) and str(v).strip() != ""]
        text_cells = sum(1 for v in vals if (isinstance(v, str) and not _number_like(v)) or _is_date(v))
        score = float(text_cells)
        if i + 1 < len(raw) and raw.iloc[i + 1].notna().sum() >= max(2, len(vals) // 2):
            score += 0.5
        scores.append(score)
    if not scores:
        return 0
    best = max(scores)
    for i, sc in enumerate(scores):
        if sc >= max(best * 0.8, 2):
            return i
    return int(np.argmax(scores))


def _header_name(v, j):
    if pd.isna(v) or str(v).strip() == "":
        return f"Column {j + 1}"
    if _is_date(v):
        return pd.Timestamp(v).strftime("%b %Y")
    return re.sub(r"\s+", " ", str(v)).strip()


def load_table(file_bytes, filename, sheet=None, header_row=0):
    """Read a sheet/CSV into a DataFrame. header_row: 0 = auto, n = nth non-empty row (1-based)."""
    raw = _read_raw(file_bytes, filename, sheet)
    raw = raw.dropna(how="all").dropna(axis=1, how="all").reset_index(drop=True)
    if raw.empty:
        raise ValueError("The selected sheet is empty.")
    hr = detect_header_row(raw) if not header_row else max(0, min(int(header_row) - 1, len(raw) - 1))
    names, seen = [], {}
    for j, v in enumerate(raw.iloc[hr].tolist()):
        nm = _header_name(v, j)
        if nm in seen:
            seen[nm] += 1
            nm = f"{nm}.{seen[nm]}"
        else:
            seen[nm] = 0
        names.append(nm)
    body = raw.iloc[hr + 1:].reset_index(drop=True)
    body.columns = names
    body = body.dropna(how="all")
    return body.reset_index(drop=True)


# -------------------------------------------------------------------
# Guessing the columns
# -------------------------------------------------------------------
FIELD_KEYWORDS = {
    "product":  ["product", "item description", "description", "item name", "item", "name", "particulars",
                 "goods", "article", "drug", "medicine", "model"],
    "sku":      ["sku", "barcode", "item code", "product code", "code", "part no", "serial"],
    "category": ["category", "department", "item group", "group", "class", "type"],
    "branch":   ["branch", "outlet", "store", "shop", "location", "showroom", "warehouse"],
    "stock":    ["qty on hand", "on hand", "stock", "closing", "balance", "available", "inventory",
                 "soh", "remaining", "quantity", "qty"],
    "sold":     ["qty sold", "units sold", "quantity sold", "sales qty", "sold", "sales", "total sales"],
    "sold_any": ["qty sold", "units sold", "quantity sold", "sales qty", "sold", "quantity", "qty", "units", "sales"],
    "date":     ["sale date", "invoice date", "date", "day"],
    "cost":     ["unit cost", "buying price", "buy price", "purchase price", "cost price", "cost"],
    "price":    ["selling price", "sell price", "retail", "unit price", "price", "rate"],
    "expiry":   ["expiry", "expire", "exp date", "best before", "exp"],
    "supplier": ["supplier", "vendor", "distributor"],
}
FIELD_EXCLUDE = {
    "product": ["code", "price", "cost", "qty", "quantity", "date", "category", "group"],
    "stock":   ["sold", "sale", "price", "cost", "value", "avg", "average", "min", "max", "reorder"],
    "sold":    ["stock", "price", "cost", "value", "avg", "average", "date"],
    "sold_any": ["stock", "price", "cost", "value", "avg", "average", "date", "hand", "balance"],
    "price":   ["cost", "buy", "purchase", "total", "value"],
    "cost":    ["sell", "retail", "total", "value"],
    "sku":     ["price", "cost"],
    "category": ["price", "cost"],
}


def _norm_header(h):
    return re.sub(r"[^a-z0-9 ]+", " ", str(h).lower()).strip()


def _score(header, field):
    h = _norm_header(header)
    for bad in FIELD_EXCLUDE.get(field, []):
        if bad in h:
            return 0
    best = 0
    for rank, kw in enumerate(FIELD_KEYWORDS[field]):
        weight = len(FIELD_KEYWORDS[field]) - rank
        if h == kw:
            best = max(best, 100 + weight)
        elif h.startswith(kw) or h.endswith(kw):
            best = max(best, 60 + weight)
        elif kw in h:
            best = max(best, 30 + weight)
    return best


def guess_columns(columns, fields):
    """Greedy best-match: returns {field: column or None}."""
    pairs = []
    for f in fields:
        for c in columns:
            sc = _score(c, f)
            if sc > 0:
                pairs.append((sc, f, c))
    pairs.sort(key=lambda t: -t[0])
    out, used_f, used_c = {f: None for f in fields}, set(), set()
    for sc, f, c in pairs:
        if f in used_f or c in used_c:
            continue
        out[f] = c
        used_f.add(f)
        used_c.add(c)
    return out


_MONTH_RE = re.compile(
    r"^(jan|feb|mar|apr|may|jun|jul|aug|sep|sept|oct|nov|dec)[a-z]*[\s\-_/']*\d{0,4}(\.\d+)?$", re.I)
_ISO_MONTH_RE = re.compile(r"^\d{4}[-/]\d{1,2}")
_WEEK_RE = re.compile(r"^(wk|week|w|m|month)\s?\d{1,2}$", re.I)


def guess_month_columns(columns, exclude=()):
    out = []
    for c in columns:
        if c in exclude:
            continue
        s = str(c).strip()
        if _MONTH_RE.match(s) or _ISO_MONTH_RE.match(s) or _WEEK_RE.match(s):
            out.append(c)
    return out


# -------------------------------------------------------------------
# Cleaning helpers
# -------------------------------------------------------------------
def to_num(s):
    if pd.api.types.is_numeric_dtype(s):
        return pd.to_numeric(s, errors="coerce").fillna(0.0)
    t = s.astype(str).str.strip()
    neg = t.str.match(r"^\(.*\)$")
    t = t.str.replace(r"[^0-9.\-]", "", regex=True).replace({"": np.nan, "-": np.nan, ".": np.nan})
    out = pd.to_numeric(t, errors="coerce").fillna(0.0)
    out[neg] = -out[neg].abs()
    return out


def _clean_text(s):
    return s.fillna("").astype(str).str.replace(r"\s+", " ", regex=True).str.strip().replace({"nan": "", "None": ""})


_JUNK = re.compile(r"^((grand|sub)\s*)?totals?$", re.I)


def _first_nonblank(s):
    for v in s:
        if isinstance(v, str) and v.strip():
            return v
    return ""


def _mean_nonzero(s):
    s = pd.to_numeric(s, errors="coerce")
    pos = s[s > 0]
    return float(pos.mean()) if len(pos) else 0.0


# -------------------------------------------------------------------
# Building the standard dataset
# -------------------------------------------------------------------
def validate_mapping(mapping):
    errs = []
    ms, msa = mapping.get("stock", {}), mapping.get("sales", {})
    shape = mapping.get("sales_shape", "total")
    if not ms.get("product"):
        errs.append("Choose the Product column in the stock table.")
    if not ms.get("stock"):
        errs.append("Choose the Stock on hand column.")
    if mapping.get("layout") == "two_sheets" and not msa.get("product"):
        errs.append("Choose the Product column in the sales table.")
    if shape == "total" and not msa.get("sold"):
        errs.append("Choose the Quantity sold column.")
    if shape == "monthly" and not msa.get("month_cols"):
        errs.append("Choose at least one month column.")
    if shape == "transactions":
        if not msa.get("sold"):
            errs.append("Choose the Quantity column for the sales rows.")
        if not msa.get("date"):
            errs.append("Choose the Date column for the sales rows.")
    return errs


def _prep_rows(df, m):
    prod = _clean_text(df[m["product"]])
    keep = (prod != "") & ~prod.str.match(_JUNK)
    d = pd.DataFrame({"Product": prod[keep]})
    d["Key"] = d["Product"].str.upper()
    d["_idx"] = d.index
    d["Branch"] = _clean_text(df.loc[keep, m["branch"]]) if m.get("branch") else "All"
    d.loc[d["Branch"] == "", "Branch"] = "All"
    return d, keep


def build_dataset(stock_df, sales_df, mapping, fuzzy=True):
    """Returns (standard_df, report_dict). Raises ValueError with a friendly message."""
    errs = validate_mapping(mapping)
    if errs:
        raise ValueError(" ".join(errs))
    ms = mapping["stock"]
    msa = dict(mapping.get("sales", {}))
    shape = mapping.get("sales_shape", "total")
    one_sheet = mapping.get("layout") == "one_sheet"
    if one_sheet:
        sales_df = stock_df
        msa["product"] = ms["product"]
        msa["branch"] = ms.get("branch")

    # ---------- stock side ----------
    st, keep = _prep_rows(stock_df, ms)
    st["Stock"] = to_num(stock_df.loc[keep, ms["stock"]]).clip(lower=0).values
    st["Category"] = _clean_text(stock_df.loc[keep, ms["category"]]).values if ms.get("category") else ""
    st["SKU"] = _clean_text(stock_df.loc[keep, ms["sku"]]).values if ms.get("sku") else ""
    st["Supplier"] = _clean_text(stock_df.loc[keep, ms["supplier"]]).values if ms.get("supplier") else ""
    st["Cost"] = to_num(stock_df.loc[keep, ms["cost"]]).values if ms.get("cost") else 0.0
    st["Price"] = to_num(stock_df.loc[keep, ms["price"]]).values if ms.get("price") else 0.0
    st["Expiry"] = (pd.to_datetime(stock_df.loc[keep, ms["expiry"]], errors="coerce", dayfirst=True).values
                    if ms.get("expiry") else pd.NaT)

    # ---------- sales side ----------
    sa, keep_s = _prep_rows(sales_df, msa)
    if shape == "total":
        sa["Sold"] = to_num(sales_df.loc[keep_s, msa["sold"]]).values
        months = max(float(mapping.get("months") or 1), 0.1)
    elif shape == "monthly":
        cols = [c for c in msa["month_cols"] if c in sales_df.columns]
        if not cols:
            raise ValueError("None of the selected month columns exist in the sales table.")
        total = sum(to_num(sales_df.loc[keep_s, c]) for c in cols)
        sa["Sold"] = total.values
        months = float(len(cols))
    else:  # transactions
        sa["Sold"] = to_num(sales_df.loc[keep_s, msa["sold"]]).values
        dates = pd.to_datetime(sales_df.loc[keep_s, msa["date"]], errors="coerce", dayfirst=True)
        if dates.notna().sum() == 0:
            raise ValueError("The Date column could not be read as dates. Pick the correct Date column.")
        span_days = (dates.max() - dates.min()).days + 1
        months = max(span_days / DAYS_PER_MONTH, 0.25)

    # ---------- branch handling ----------
    both_branch = bool(ms.get("branch")) and bool(msa.get("branch"))
    branch_note = ""
    if not both_branch:
        if bool(ms.get("branch")) != bool(msa.get("branch")):
            branch_note = "Only one table has a Branch column, so branches were combined into one total."
        st["Branch"] = "All"
        sa["Branch"] = "All"

    stock_g = st.groupby(["Key", "Branch"], as_index=False).agg(
        Product=("Product", "first"), Category=("Category", _first_nonblank), SKU=("SKU", _first_nonblank),
        Supplier=("Supplier", _first_nonblank), Stock=("Stock", "sum"),
        Cost=("Cost", _mean_nonzero), Price=("Price", _mean_nonzero), Expiry=("Expiry", "min"))
    sales_g = sa.groupby(["Key", "Branch"], as_index=False).agg(Product=("Product", "first"), Sold=("Sold", "sum"))
    sales_g["Sold"] = sales_g["Sold"].clip(lower=0)

    # ---------- name matching ----------
    stock_keys = set(stock_g["Key"])
    unmatched = sorted(set(sales_g["Key"]) - stock_keys)
    fuzzy_done = 0
    if fuzzy and not one_sheet and 0 < len(unmatched) <= 300 and stock_keys:
        pool = list(stock_keys)
        remap = {}
        for k in unmatched:
            hit = difflib.get_close_matches(k, pool, n=1, cutoff=0.9)
            if hit:
                remap[k] = hit[0]
        if remap:
            fuzzy_done = len(remap)
            sales_g["Key"] = sales_g["Key"].replace(remap)
            sales_g = sales_g.groupby(["Key", "Branch"], as_index=False).agg(
                Product=("Product", "first"), Sold=("Sold", "sum"))
    still_unmatched = sorted(set(sales_g["Key"]) - stock_keys)

    full = stock_g.merge(sales_g, on=["Key", "Branch"], how="outer", suffixes=("", "_s"))
    full["Product"] = full["Product"].fillna(full["Product_s"])
    for c in ["Stock", "Sold", "Cost", "Price"]:
        full[c] = pd.to_numeric(full[c], errors="coerce").fillna(0.0)
    for c in ["Category", "SKU", "Supplier"]:
        full[c] = full[c].fillna("")
    full["Months"] = round(months, 2)
    full["Monthly_Avg"] = (full["Sold"] / months).round(3)
    full["Stock_Value"] = (full["Stock"] * full["Cost"]).round(2)
    full["Retail_Value"] = (full["Stock"] * full["Price"]).round(2)

    out = full[["Product", "Category", "Branch", "SKU", "Supplier", "Stock", "Sold", "Months",
                "Monthly_Avg", "Cost", "Price", "Stock_Value", "Retail_Value", "Expiry"]].copy()
    out = out.sort_values("Product").reset_index(drop=True)

    report = {
        "rows": int(len(out)),
        "stock_products": int(stock_g["Key"].nunique()),
        "sales_products": int(sales_g["Key"].nunique()),
        "months": round(months, 2),
        "fuzzy_matched": fuzzy_done,
        "sales_not_in_stock": still_unmatched[:10],
        "sales_not_in_stock_count": len(still_unmatched),
        "branch_note": branch_note,
        "has_cost": bool(ms.get("cost")),
        "has_expiry": bool(ms.get("expiry")),
        "has_category": bool(ms.get("category")),
        "has_supplier": bool(ms.get("supplier")),
        "branches": int(out["Branch"].nunique()),
    }
    return out, report


# -------------------------------------------------------------------
# Stock rules
# -------------------------------------------------------------------
def classify(df, s):
    d = df.copy()
    d["Daily_Avg"] = d["Monthly_Avg"] / DAYS_PER_MONTH
    with np.errstate(divide="ignore", invalid="ignore"):
        cover = np.where(d["Daily_Avg"] > 0, d["Stock"] / d["Daily_Avg"], np.inf)
    reorder_point = s["lead_days"] + s["safety_days"]
    conds = [
        (d["Stock"] <= 0) & (d["Sold"] <= 0),
        (d["Stock"] <= 0) & (d["Sold"] > 0),
        (d["Stock"] > 0) & (d["Sold"] <= 0),
        cover <= reorder_point,
        cover / DAYS_PER_MONTH > s["overstock_months"],
        cover / DAYS_PER_MONTH > s["slow_months"],
    ]
    d["Status"] = np.select(conds, ["Inactive", "Stockout", "Dead stock", "Low stock", "Overstock", "Slow-moving"],
                            default="Healthy")
    d["Cover_Days"] = np.where(np.isinf(cover), 9999.0, np.round(cover, 1))
    keep_units = np.ceil(d["Daily_Avg"] * s["overstock_months"] * DAYS_PER_MONTH)
    d["Excess_Units"] = np.where(d["Status"] == "Overstock", (d["Stock"] - keep_units).clip(lower=0), 0)
    d["Excess_Value"] = (d["Excess_Units"] * d["Cost"]).round(2)
    return d


def reorder_plan(d, s):
    r = d[(d["Daily_Avg"] > 0) & d["Status"].isin(["Stockout", "Low stock"])].copy()
    target_days = s["lead_days"] + s["safety_days"] + s["review_days"]
    r["Target_Stock"] = np.ceil(r["Daily_Avg"] * target_days)
    r["Order_Qty"] = (r["Target_Stock"] - r["Stock"]).clip(lower=0).astype(int)
    r = r[r["Order_Qty"] > 0].copy()
    r["Priority"] = np.select([r["Stock"] <= 0, r["Cover_Days"] <= s["lead_days"]],
                              ["1 - Critical", "2 - High"], default="3 - Medium")
    r["Order_Value"] = (r["Order_Qty"] * r["Cost"]).round(2)
    return r.sort_values(["Priority", "Monthly_Avg"], ascending=[True, False]).reset_index(drop=True)


def expiry_report(d, alert_days=90, today=None):
    today = pd.Timestamp(today) if today is not None else pd.Timestamp.today().normalize()
    e = d[d["Expiry"].notna() & (d["Stock"] > 0)].copy()
    if e.empty:
        return e
    e["Days_To_Expiry"] = (e["Expiry"] - today).dt.days
    e["Bucket"] = pd.cut(e["Days_To_Expiry"], [-10 ** 7, -1, 30, 60, 90, 180, 10 ** 7],
                         labels=["Expired", "0-30 days", "31-60 days", "61-90 days", "91-180 days", "180+ days"])
    e["Bucket"] = e["Bucket"].astype(str)
    expired = e["Days_To_Expiry"] < 0
    within = (e["Days_To_Expiry"] <= max(alert_days, 1)) & (e["Cover_Days"] > e["Days_To_Expiry"])
    e["At_Risk"] = expired | within
    e["Value_At_Risk"] = np.where(e["At_Risk"], e["Stock_Value"], 0.0)
    return e.sort_values("Days_To_Expiry").reset_index(drop=True)


def reorder_message(plan, currency=CURRENCY_DEFAULT):
    """Plain-text list that can be pasted into WhatsApp / SMS."""
    if plan is None or len(plan) == 0:
        return "Nothing to reorder right now."
    lines = []
    groups = plan.groupby(plan["Supplier"].replace("", "General"), sort=True)
    for sup, g in groups:
        lines.append(f"*{sup}*")
        for _, r in g.iterrows():
            lines.append(f"- {r['Product']}: {int(r['Order_Qty'])}")
        lines.append("")
    return "\n".join(lines).strip()
'''
se = types.ModuleType("sme_engine")
exec(compile(_SME_ENGINE_SOURCE, "sme_engine", "exec"), se.__dict__)
import math
import warnings
warnings.filterwarnings("ignore")

st.set_page_config(
    page_title="StockFlow Retail",
    page_icon="📦",
    layout="wide",
    initial_sidebar_state="expanded"
)

# -------------------------------------------------
# CSS  (re-themed: deep teal / navy with amber accents)
# -------------------------------------------------
st.markdown("""
<style>
    :root {
        --primary: #14b8a6;
        --primary-dark: #0d9488;
        --accent: #f59e0b;
        --bg1: #06161d;
        --bg2: #0b2a35;
        --surface: rgba(255, 255, 255, 0.06);
        --surface-hover: rgba(20, 184, 166, 0.12);
        --border: rgba(255, 255, 255, 0.12);
        --muted: #9ca3af;
        --text: #f3f4f6;
    }

    /* ---------- Page ---------- */
    .stApp {
        background:
            radial-gradient(1100px 600px at 8% -10%, rgba(20, 184, 166, 0.20), transparent 60%),
            radial-gradient(900px 500px at 100% 0%, rgba(245, 158, 11, 0.08), transparent 55%),
            linear-gradient(160deg, var(--bg1), var(--bg2));
        background-attachment: fixed;
    }
    #MainMenu, footer, [data-testid="stToolbar"], [data-testid="stDecoration"] { visibility: hidden; }
    header[data-testid="stHeader"] { background: transparent; }
    .block-container { padding-top: 2rem; padding-bottom: 3rem; }

    /* ---------- Text ---------- */
    h1, h2, h3, h4, h5, h6, p, span, div, label, li { color: var(--text) !important; }
    [data-testid="stCaptionContainer"], [data-testid="stCaptionContainer"] * { color: var(--muted) !important; }

    /* Elements with light backgrounds keep dark text */
    .login-card, .login-card * { color: #1f2937 !important; }
    div[data-testid="stAlert"], div[data-testid="stAlert"] * { color: #1f2937 !important; }
    div[data-baseweb="popover"], div[data-baseweb="popover"] *,
    ul[role="listbox"], ul[role="listbox"] * { color: #111827 !important; }
    div[data-baseweb="select"] *, div[data-baseweb="input"] *, input, textarea { color: #111827 !important; }
    .stTextInput > div > div > input {
        background-color: #ffffff !important;
        border: 1.5px solid #d1d5db !important;
        border-radius: 8px !important;
    }

    /* ---------- Login ---------- */
    .login-card {
        background: rgba(255, 255, 255, 0.97);
        border-radius: 20px;
        padding: 2.2rem 2.5rem;
        box-shadow: 0 25px 50px -12px rgba(0, 0, 0, 0.45);
        border-top: 6px solid var(--primary);
        max-width: 440px;
        margin: 0 auto;
    }

    /* ---------- Sidebar ---------- */
    section[data-testid="stSidebar"] {
        background: linear-gradient(180deg, #05141b 0%, #0a2530 100%);
        border-right: 1px solid var(--border);
    }
    .sb-brand { font-size: 1.55rem; font-weight: 800; letter-spacing: 0.3px; margin-bottom: 0; }
    .sb-sub { font-size: 0.8rem; color: var(--muted) !important; margin-bottom: 0.9rem; }
    .sb-user {
        background: var(--surface); border: 1px solid var(--border); border-radius: 12px;
        padding: 0.55rem 0.8rem; font-size: 0.88rem; margin-bottom: 0.4rem;
    }
    .sb-label {
        font-size: 0.7rem; font-weight: 700; letter-spacing: 1.4px; color: var(--muted) !important;
        margin: 1rem 0 0.35rem 0.2rem;
    }
    .sb-chip {
        background: rgba(22, 163, 74, 0.15); border: 1px solid rgba(74, 222, 128, 0.45);
        border-radius: 10px; padding: 0.5rem 0.7rem; font-size: 0.82rem; margin-top: 0.4rem;
        word-break: break-word;
    }
    .sb-chip small { color: var(--muted) !important; }

    /* Navigation radio rendered as a menu */
    section[data-testid="stSidebar"] div[role="radiogroup"] { gap: 0.2rem; }
    section[data-testid="stSidebar"] div[role="radiogroup"] label {
        padding: 0.55rem 0.8rem; border-radius: 10px; width: 100%;
        border: 1px solid transparent; transition: all 0.18s ease; cursor: pointer;
    }
    section[data-testid="stSidebar"] div[role="radiogroup"] label:hover {
        background: var(--surface-hover); border-color: var(--border);
    }
    section[data-testid="stSidebar"] div[role="radiogroup"] label:has(input:checked) {
        background: linear-gradient(90deg, rgba(20,184,166,0.30), rgba(20,184,166,0.10));
        border-color: rgba(94, 234, 212, 0.55); font-weight: 700;
    }
    section[data-testid="stSidebar"] div[role="radiogroup"] label > div:first-child { display: none; }

    /* ---------- Banner (module header) ---------- */
    .sf-banner {
        display: flex; justify-content: space-between; align-items: center; gap: 1rem; flex-wrap: wrap;
        background: linear-gradient(90deg, rgba(20,184,166,0.22), rgba(255,255,255,0.05));
        border: 1px solid var(--border); border-radius: 16px;
        padding: 1.1rem 1.4rem; margin-bottom: 1.2rem;
    }
    .sf-banner-title { font-size: 1.6rem; font-weight: 800; }
    .sf-banner-cap { font-size: 0.92rem; color: var(--muted) !important; margin-top: 0.15rem; }
    .sf-pill {
        background: rgba(0, 0, 0, 0.30); border: 1px solid var(--border); border-radius: 999px;
        padding: 0.3rem 0.85rem; font-size: 0.82rem; white-space: nowrap;
    }

    /* ---------- Home ---------- */
    .sf-hero { margin-bottom: 1.2rem; }
    .sf-hero-title { font-size: 2.1rem; font-weight: 800; }
    .sf-hero-title span { color: #5eead4 !important; }
    .sf-hero-sub { color: var(--muted) !important; font-size: 1.02rem; margin-top: 0.2rem; }
    .sf-step {
        background: var(--surface); border: 1px solid var(--border); border-radius: 14px;
        padding: 0.85rem 1rem; font-size: 0.92rem; height: 100%;
    }
    .sf-step b { color: #5eead4 !important; }
    .sf-card {
        background: var(--surface); border: 1px solid var(--border); border-radius: 18px;
        padding: 1.5rem 1.3rem; text-align: center; height: 100%;
        transition: all 0.25s ease; backdrop-filter: blur(6px);
    }
    .sf-card:hover {
        transform: translateY(-6px); border-color: #5eead4; background: var(--surface-hover);
        box-shadow: 0 18px 30px -10px rgba(20, 184, 166, 0.35);
    }
    .sf-card h3 { margin: 0.4rem 0 0.25rem 0; font-size: 1.15rem; }
    .sf-card p { color: var(--muted) !important; font-size: 0.9rem; margin: 0; }
    .logo-circle {
        width: 72px; height: 72px; border-radius: 50%;
        display: flex; align-items: center; justify-content: center;
        font-size: 1.7rem; margin: 0 auto 0.8rem auto;
    }
    .transfer { background: rgba(20, 184, 166, 0.20); }
    .health   { background: rgba(34, 197, 94, 0.20); }
    .lpo      { background: rgba(249, 115, 22, 0.20); }
    .analysis { background: rgba(124, 58, 237, 0.25); }
    .aged     { background: rgba(245, 158, 11, 0.22); }

    .sf-empty {
        background: var(--surface); border: 1px dashed rgba(94, 234, 212, 0.55); border-radius: 16px;
        padding: 1.6rem 1.8rem; text-align: center; margin-top: 0.5rem;
    }
    .sf-empty .big { font-size: 2.2rem; }
    .sf-empty .hint { color: var(--muted) !important; font-size: 0.9rem; margin-top: 0.5rem; }

    /* ---------- Buttons ---------- */
    .stButton > button, .stDownloadButton > button, [data-testid="stFileUploaderDropzone"] button {
        background: var(--primary-dark) !important; color: #ffffff !important;
        border: none !important; border-radius: 10px !important; font-weight: 600 !important;
        transition: all 0.18s ease;
    }
    .stButton > button:hover, .stDownloadButton > button:hover,
    [data-testid="stFileUploaderDropzone"] button:hover {
        background: var(--primary) !important; transform: translateY(-1px);
    }

    /* ---------- Tabs as pills ---------- */
    div[data-baseweb="tab-list"] { gap: 0.35rem; flex-wrap: wrap; }
    button[data-baseweb="tab"] {
        color: #e5e7eb !important; border-radius: 10px 10px 0 0; padding: 0.5rem 0.9rem;
    }
    button[data-baseweb="tab"]:hover { background: var(--surface-hover); }
    button[data-baseweb="tab"][aria-selected="true"] { background: rgba(20, 184, 166, 0.20); }
    button[data-baseweb="tab"][aria-selected="true"] * { color: #5eead4 !important; font-weight: 700; }
    div[data-baseweb="tab-highlight"] { background-color: #5eead4 !important; }

    /* ---------- Metrics, expanders, uploader ---------- */
    div[data-testid="stMetric"] {
        background: var(--surface); border: 1px solid var(--border);
        border-radius: 14px; padding: 0.8rem 1rem;
    }
    div[data-testid="stMetricValue"], div[data-testid="stMetricValue"] * { color: #5eead4 !important; }
    div[data-testid="stExpander"] {
        background: var(--surface); border: 1px solid var(--border); border-radius: 12px;
    }
    [data-testid="stFileUploaderDropzone"] {
        background: var(--surface); border: 1px dashed rgba(94, 234, 212, 0.55); border-radius: 12px;
    }

    .user-badge {
        background: #ccfbf1; color: #0d9488 !important; padding: 2px 9px;
        border-radius: 20px; font-size: 0.72rem; font-weight: 700;
    }
    .insight-banner {
        background: rgba(20, 184, 166, 0.16); border-left: 4px solid var(--primary);
        border-radius: 10px; padding: 0.8rem 1.1rem; margin-bottom: 1rem;
    }
    .footer-text {
        text-align: center; color: #d1d5db !important; font-size: 0.95rem; margin-top: 2.5rem;
    }
</style>
""", unsafe_allow_html=True)

# -------------------------------------------------
# Auth State
# -------------------------------------------------
if "users" not in st.session_state:
    st.session_state.users = {}

st.session_state.users["Administrator"] = "Jose2024"

if "demo" not in st.session_state.users:
    st.session_state.users["demo"] = "demo123"
if "manager" not in st.session_state.users:
    st.session_state.users["manager"] = "branch123"

if "pending_resets" not in st.session_state:
    st.session_state.pending_resets = []

if "authenticated" not in st.session_state:
    st.session_state.authenticated = False
if "username" not in st.session_state:
    st.session_state.username = None
if "nav" not in st.session_state:
    st.session_state.nav = "home"

def is_strong_password(pw: str) -> bool:
    if len(pw) < 6:
        return False
    has_letter = bool(re.search(r"[a-zA-Z]", pw))
    has_number = bool(re.search(r"[0-9]", pw))
    return has_letter and has_number

# -------------------------------------------------
# Login Page
# -------------------------------------------------
def login_page():
    st.markdown(
        "<style>section[data-testid='stSidebar'], [data-testid='stSidebarCollapsedControl'] {display:none !important;}</style>",
        unsafe_allow_html=True,
    )
    st.markdown("<br><br>", unsafe_allow_html=True)
    col1, col2, col3 = st.columns([1, 1.4, 1])

    with col2:
        st.markdown("""
        <div style="text-align:center; margin-bottom: 1.5rem;">
            <div style="font-size: 3.5rem;">🏠📺🍳📦</div>
            <h1 style="margin:0; font-size: 2.5rem; font-weight: 800; color: #ffffff !important;">StockFlow</h1>
            <p style="color: #99f6e4 !important; font-size: 1.1rem;">Retail Inventory Intelligence Platform</p>
        </div>
        """, unsafe_allow_html=True)

        tab_login, tab_create, tab_forgot = st.tabs(["Sign In", "Create Account", "Forgot Password"])

        with tab_login:
            st.markdown('<div class="login-card">', unsafe_allow_html=True)
            with st.form("login_form"):
                username = st.text_input("Username")
                password = st.text_input("Password", type="password")
                if st.form_submit_button("Sign In", use_container_width=True):
                    if username in st.session_state.users and st.session_state.users[username] == password:
                        st.session_state.authenticated = True
                        st.session_state.username = username
                        st.rerun()
                    else:
                        st.error("Invalid username or password")
            st.markdown('</div>', unsafe_allow_html=True)

        with tab_create:
            st.markdown('<div class="login-card">', unsafe_allow_html=True)
            st.markdown("##### Create a new account")
            with st.form("create_form"):
                new_user = st.text_input("Choose Username")
                new_pw = st.text_input("Password", type="password", help="Must contain letters and numbers (min 6 characters)")
                confirm_pw = st.text_input("Confirm Password", type="password")

                if st.form_submit_button("Create Account", use_container_width=True):
                    if not new_user or not new_pw:
                        st.error("Please fill all fields")
                    elif new_user in st.session_state.users:
                        st.error("Username already exists")
                    elif new_pw != confirm_pw:
                        st.error("Passwords do not match")
                    elif not is_strong_password(new_pw):
                        st.error("Password must contain both letters and numbers (min 6 characters)")
                    else:
                        st.session_state.users[new_user] = new_pw
                        st.success("Account created successfully! You can now sign in.")
            st.markdown('</div>', unsafe_allow_html=True)

        with tab_forgot:
            st.markdown('<div class="login-card">', unsafe_allow_html=True)
            st.markdown("##### Forgot Password")
            st.caption("A request will be sent to the Admin.")

            with st.form("forgot_form"):
                forgot_user = st.text_input("Enter your Username")
                if st.form_submit_button("Request Password Reset", use_container_width=True):
                    if forgot_user not in st.session_state.users:
                        st.error("Username not found")
                    elif forgot_user in st.session_state.pending_resets:
                        st.warning("A reset request is already pending.")
                    else:
                        st.session_state.pending_resets.append(forgot_user)
                        st.success("Request sent to Admin.")
            st.markdown('</div>', unsafe_allow_html=True)

        st.markdown('<div class="footer-text">Created by Joseph in 2026</div>', unsafe_allow_html=True)

# -------------------------------------------------
# Navigation + shared workbook
# -------------------------------------------------
NAV_ITEMS = [
    ("home", "🏠  Home"),
    ("transfer", "🚚  Transfer Hub"),
    ("health", "❤️  Stock Health"),
    ("lpo", "📄  Smart LPO"),
    ("analysis", "📊  Data Analysis & Insights"),
    ("aged", "🕰️  Aged Stock Transfer"),
    ("branch_transfer", "🔄  Per Branch Transfer"),
    ("account", "👤  Account & Users"),
]
NAV_LABELS = dict(NAV_ITEMS)


def goto(page):
    """Callback used by the Home cards to switch module."""
    st.session_state.nav = page


def get_workbook():
    """The workbook uploaded once in the sidebar, as a fresh BytesIO (or None)."""
    up = st.session_state.get("global_upload")
    if up is None:
        return None
    buf = BytesIO(up.getvalue())
    buf.name = up.name
    return buf


# -------------------------------------------------
# Home Page
# -------------------------------------------------
MODULE_CARDS = [
    ("transfer", "transfer", "🚚📦", "Transfer Hub", "Inter-branch stock transfers"),
    ("health", "health", "❤️", "Stock Health", "Overstock • Dead stock • Stockouts"),
    ("lpo", "lpo", "📄📋", "Smart LPO", "Automated Local Purchase Orders"),
    ("analysis", "analysis", "📊🔍", "Data Analysis & Insights", "Visual inventory intelligence & reports"),
    ("aged", "aged", "🕰️📦", "Aged Stock Transfer", "Redeploy aged stock to top-selling branches"),
    ("branch_transfer", "transfer", "🔄🏬", "Per Branch Transfer", "Move non-sellers to branches with proven demand"),
]


def home_page_multibranch():
    if st.session_state.pop("mb_notice", False):
        st.info("✅ We recognised your multi-branch Sales + Stocks workbook and switched to Multi-branch mode, "
                "so all your original modules work as before.")
    user = html.escape(str(st.session_state.username))
    st.markdown(
        f'<div class="sf-hero"><div class="sf-hero-title">Welcome back, <span>{user}</span></div>'
        '<div class="sf-hero-sub">Upload your workbook once, then move between modules from the menu - '
        'no re-uploading.</div></div>',
        unsafe_allow_html=True,
    )

    s1, s2, s3 = st.columns(3, gap="medium")
    s1.markdown('<div class="sf-step"><b>1 · Upload</b><br>Add your Sales + Stocks workbook in the sidebar.</div>', unsafe_allow_html=True)
    s2.markdown('<div class="sf-step"><b>2 · Choose</b><br>Pick a module from the menu or the cards below.</div>', unsafe_allow_html=True)
    s3.markdown('<div class="sf-step"><b>3 · Download</b><br>Review the results and export the Excel report.</div>', unsafe_allow_html=True)

    wb = get_workbook()
    st.write("")
    if wb is None:
        st.info("📁 No workbook loaded yet. Use the **Workbook** box in the sidebar (open it with the » arrow at the top-left on small screens).")
    else:
        st.success(f"📁 Workbook ready: **{wb.name}**. Open any module below.")

    st.markdown("### Modules")
    for start in range(0, len(MODULE_CARDS), 3):
        cols = st.columns(3, gap="large")
        for col, (key, css, emoji, title, desc) in zip(cols, MODULE_CARDS[start:start + 3]):
            with col:
                st.markdown(
                    f'<div class="sf-card"><div class="logo-circle {css}">{emoji}</div>'
                    f'<h3>{title}</h3><p>{desc}</p></div>',
                    unsafe_allow_html=True,
                )
                st.write("")
                st.button(f"Open {title} →", key=f"home_{key}", use_container_width=True, on_click=goto, args=(key,))
        st.markdown("<br>", unsafe_allow_html=True)


# -------------------------------------------------
# Small-business suite: business type, settings, navigation
# -------------------------------------------------
SME_NAV_ITEMS = [
    ("home", "🏠  Home"),
    ("upload_map", "📥  Upload & Map (optional)"),
    ("dashboard", "📊  Dashboard"),
    ("reorder", "🛒  Reorder List"),
    ("dead", "🧊  Dead & Slow Stock"),
    ("expiry", "⏰  Expiry Watch"),
    ("account", "👤  Account & Users"),
]
NAV_LABELS.update(dict(SME_NAV_ITEMS))

SME_STATE_KEYS = [
    "business_type", "choose_business", "sme_data", "sme_report", "sme_mapping",
    "sme_saved_mapping", "map_ver", "sme_built_sig", "sme_auto_error", "sme_file", "mb_checked_sig", "mb_notice", "set_lead_days", "set_safety_days", "set_review_days",
    "set_slow_months", "set_overstock_months", "set_expiry_alert_days", "set_currency",
]

STATUS_COLORS_SME = {
    "Healthy": "#16a34a", "Low stock": "#f59e0b", "Stockout": "#dc2626", "Dead stock": "#6b7280",
    "Overstock": "#7c3aed", "Slow-moving": "#eab308", "Inactive": "#374151",
}


def current_nav_keys():
    bt = st.session_state.get("business_type")
    if bt is None:
        return []
    if bt == "multibranch":
        return [k for k, _ in NAV_ITEMS]
    show_expiry = se.BUSINESS_PROFILES[bt]["expiry"]
    data = st.session_state.get("sme_data")
    if data is not None and data["Expiry"].notna().any():
        show_expiry = True
    return [k for k, _ in SME_NAV_ITEMS if k != "expiry" or show_expiry]


def init_sme_settings(force=False):
    bt = st.session_state.get("business_type")
    if bt is None:
        return
    for k, v in se.BUSINESS_PROFILES[bt]["settings"].items():
        if force or f"set_{k}" not in st.session_state:
            st.session_state[f"set_{k}"] = v
    if "set_currency" not in st.session_state:
        st.session_state["set_currency"] = se.CURRENCY_DEFAULT


def get_sme_settings():
    bt = st.session_state.get("business_type") or "minimart"
    base = se.BUSINESS_PROFILES[bt]["settings"]
    s = {k: st.session_state.get(f"set_{k}", v) for k, v in base.items()}
    s["overstock_months"] = max(float(s["overstock_months"]), float(s["slow_months"]) + 0.5)
    s["currency"] = (st.session_state.get("set_currency") or se.CURRENCY_DEFAULT).strip()
    return s


def set_business(bt):
    try:
        st.query_params["biz"] = bt
    except Exception:
        pass
    st.session_state.business_type = bt
    st.session_state.choose_business = False
    st.session_state.nav = "home"
    init_sme_settings(force=True)


def start_change_business():
    st.session_state.choose_business = True


def do_logout():
    keys = ["authenticated", "username", "nav", "global_upload"] + SME_STATE_KEYS
    for key in keys:
        st.session_state.pop(key, None)


def sidebar_settings():
    with st.expander("⚙️ Business settings"):
        st.caption("Pre-filled for your business type. Change anything to suit your shop.")
        st.number_input("Supplier lead time (days)", 0, 120, step=1, key="set_lead_days")
        st.number_input("Safety buffer (days)", 0, 60, step=1, key="set_safety_days")
        st.number_input("Days between orders", 1, 90, step=1, key="set_review_days")
        st.number_input("Slow-moving above (months of cover)", 0.5, 24.0, step=0.5, key="set_slow_months")
        st.number_input("Overstock above (months of cover)", 1.0, 36.0, step=0.5, key="set_overstock_months")
        st.number_input("Expiry alert window (days)", 0, 730, step=5, key="set_expiry_alert_days")
        st.text_input("Currency", key="set_currency")


def render_sidebar():
    user = html.escape(str(st.session_state.username))
    bt = st.session_state.get("business_type")
    with st.sidebar:
        st.markdown(
            '<div class="sb-brand">📦 StockFlow</div>'
            '<div class="sb-sub">Retail Inventory Intelligence</div>'
            f'<div class="sb-user"><span class="user-badge">SIGNED IN</span>&nbsp; <b>{user}</b></div>',
            unsafe_allow_html=True,
        )
        if bt is None:
            st.caption("Choose your business type on the right to continue.")
            st.button("Logout", use_container_width=True, on_click=do_logout, key="sb_logout")
            return

        prof = se.BUSINESS_PROFILES[bt]
        st.markdown(
            f'<div class="sb-chip">{prof["icon"]} <b>{html.escape(prof["label"])}</b></div>',
            unsafe_allow_html=True,
        )
        st.button("Change business type", use_container_width=True, on_click=start_change_business, key="sb_change_bt")

        keys = current_nav_keys()
        if st.session_state.get("nav") not in keys:
            st.session_state.nav = "home"
        st.markdown('<div class="sb-label">MODULES</div>', unsafe_allow_html=True)
        st.radio("Navigation", keys, format_func=lambda k: NAV_LABELS[k], key="nav", label_visibility="collapsed")

        st.markdown('<div class="sb-label">WORKBOOK (UPLOAD ONCE)</div>', unsafe_allow_html=True)
        st.file_uploader(
            "Stock and sales file",
            type=["xlsx", "xls", "csv"],
            key="global_upload",
            label_visibility="collapsed",
            help="Upload your Excel or CSV file once. Every module reads from it.",
        )
        wb = get_workbook()
        if wb is not None:
            if wb.name.lower().endswith(".csv"):
                detail = "CSV file"
            else:
                sheets = _sheet_names(wb.getvalue())
                detail = f"{len(sheets)} sheet(s): " + (", ".join(html.escape(str(x)) for x in sheets[:6]) or "none found")
            st.markdown(
                f'<div class="sb-chip">✅ <b>{html.escape(wb.name)}</b><br><small>{detail}</small></div>',
                unsafe_allow_html=True,
            )
        else:
            st.caption("No file loaded yet.")

        if bt != "multibranch":
            sidebar_settings()

        st.markdown("---")
        st.button("Logout", use_container_width=True, on_click=do_logout, key="sb_logout")


# -------------------------------------------------
# Business type chooser
# -------------------------------------------------
def business_setup_page():
    st.markdown(
        '<div class="sf-hero"><div class="sf-hero-title">What type of <span>business</span> do you run?</div>'
        '<div class="sf-hero-sub">Pick one. StockFlow pre-sets reorder times, stock limits and reports to fit it. '
        'You can change it any time and fine-tune every setting.</div></div>',
        unsafe_allow_html=True,
    )
    types = list(se.BUSINESS_PROFILES.keys())
    for start in range(0, len(types), 3):
        cols = st.columns(3, gap="large")
        for col, bt in zip(cols, types[start:start + 3]):
            prof = se.BUSINESS_PROFILES[bt]
            with col:
                tips = "".join(f"<br>• {html.escape(t)}" for t in prof["tips"])
                st.markdown(
                    f'<div class="sf-card"><div class="logo-circle transfer">{prof["icon"]}</div>'
                    f'<h3>{html.escape(prof["label"])}</h3><p>{html.escape(prof["blurb"])}</p>'
                    f'<p style="margin-top:0.6rem; font-size:0.8rem;">{tips}</p></div>',
                    unsafe_allow_html=True,
                )
                st.write("")
                st.button(f"Choose {prof['label'].split(' /')[0].split(' (')[0]}", key=f"pick_{bt}",
                          use_container_width=True, on_click=set_business, args=(bt,))
        st.markdown("<br>", unsafe_allow_html=True)
    if st.session_state.get("business_type"):
        st.button("← Keep my current choice", on_click=lambda: st.session_state.update(choose_business=False))


# -------------------------------------------------
# Small-business Home
# -------------------------------------------------
def home_page():
    if st.session_state.get("business_type") == "multibranch":
        home_page_multibranch()
        return
    prof = se.BUSINESS_PROFILES[st.session_state.business_type]
    user = html.escape(str(st.session_state.username))
    st.markdown(
        f'<div class="sf-hero"><div class="sf-hero-title">Welcome back, <span>{user}</span></div>'
        f'<div class="sf-hero-sub">{prof["icon"]} {html.escape(prof["label"])} · upload your file once, '
        'match the columns, and your reports appear.</div></div>',
        unsafe_allow_html=True,
    )
    s1, s2, s3 = st.columns(3, gap="medium")
    s1.markdown('<div class="sf-step"><b>1 · Upload</b><br>Add your stock and sales file (Excel or CSV) in the sidebar.</div>', unsafe_allow_html=True)
    s2.markdown('<div class="sf-step"><b>2 · Check (optional)</b><br>Columns are matched automatically. Edit them only if needed.</div>', unsafe_allow_html=True)
    s3.markdown('<div class="sf-step"><b>3 · Act</b><br>Reorder list, dead stock, expiry alerts, all ready to download.</div>', unsafe_allow_html=True)

    st.write("")
    report = st.session_state.get("sme_report")
    if report:
        how = " Columns were matched automatically." if report.get("auto") else ""
        st.success(f"✅ Data ready: {report['rows']:,} product lines · {report['months']} months of sales.{how} Open any report below.")
    elif get_workbook() is None:
        st.info("📁 No file yet. Use the **file box in the sidebar** (open it with the » arrow at the top-left on small screens).")
    else:
        st.warning("We could not match your columns automatically: "
                   + str(st.session_state.get("sme_auto_error") or "unknown problem")
                   + " Open **Upload & Map (optional)** to match them yourself. "
                   "If this is a multi-branch workbook (Stocks sheet with one column per branch), choose "
                   "**Multi-branch Retail** with the Change business type button.")

    cards = [
        ("upload_map", "transfer", "📥", "Upload & Map (optional)", "Check or change how your columns are matched"),
        ("dashboard", "analysis", "📊", "Dashboard", "Stock health, best sellers and money tied up"),
        ("reorder", "lpo", "🛒", "Reorder List", "What to order, how many, ready to send to suppliers"),
        ("dead", "aged", "🧊", "Dead & Slow Stock", "Find the cash stuck on your shelves"),
    ]
    if "expiry" in current_nav_keys():
        cards.append(("expiry", "health", "⏰", "Expiry Watch", "Catch stock that will expire before it sells"))
    for start in range(0, len(cards), 3):
        cols = st.columns(3, gap="large")
        for col, (key, css, emoji, title, desc) in zip(cols, cards[start:start + 3]):
            with col:
                st.markdown(
                    f'<div class="sf-card"><div class="logo-circle {css}">{emoji}</div>'
                    f'<h3>{title}</h3><p>{desc}</p></div>',
                    unsafe_allow_html=True,
                )
                st.write("")
                st.button(f"Open {title} →", key=f"home_{key}", use_container_width=True, on_click=goto, args=(key,))
        st.markdown("<br>", unsafe_allow_html=True)


# -------------------------------------------------
# Upload & Map Data
# -------------------------------------------------
NONE_OPT = "— none —"


@st.cache_data(show_spinner="Reading sheet…")
def sme_table(file_bytes, filename, sheet, header_row):
    return se.load_table(file_bytes, filename, sheet, header_row)


def _mk(sig, name):
    return "m_" + hashlib.md5(f"{sig}|{name}".encode()).hexdigest()[:14]


def _col_select(container, label, field, cols, guess, saved, sig, tag):
    opts = [NONE_OPT] + list(cols)
    default = saved.get(field) if saved.get(field) in cols else guess.get(field)
    idx = opts.index(default) if default in opts else 0
    v = container.selectbox(label, opts, index=idx, key=_mk(sig, tag + field))
    return None if v == NONE_OPT else v


def _load_mapping_cb():
    f = st.session_state.get("map_json")
    if f is None:
        return
    try:
        data = json.loads(f.getvalue().decode("utf-8"))
        if isinstance(data, dict) and "stock" in data:
            st.session_state.sme_saved_mapping = data
            st.session_state.map_ver = st.session_state.get("map_ver", 0) + 1
    except Exception:
        st.session_state["map_json_error"] = True


def sme_upload_page():
    module_header("📥 Upload & Map Data (optional)", "Your file is read automatically. Use this page only to check or change how columns are matched.", "")
    wb = require_workbook(
        "Works with Excel or CSV: POS exports, stock sheets, monthly sales tables, or one-row-per-sale lists.",
        allow_csv=True,
    )
    if wb is None:
        return
    fbytes, fname = wb.getvalue(), wb.name
    is_csv = fname.lower().endswith(".csv")
    sheets = se.list_sheets(fbytes, fname)
    if not sheets:
        st.error("This file could not be read. Please upload an Excel (.xlsx) or CSV file.")
        return
    fkey = hashlib.md5(fname.encode()).hexdigest()[:8]

    # ---- Step 1: layout ----
    st.markdown("#### 1 · How is your data laid out?")
    low = [x.lower() for x in sheets]
    has_two = (not is_csv) and len(sheets) >= 2
    guess_two = has_two and any("sale" in x for x in low) and any(("stock" in x or "invent" in x) for x in low)
    layout_opts = ["one_sheet", "two_sheets"] if has_two else ["one_sheet"]
    layout_names = {
        "one_sheet": "Stock and sales are together in one table",
        "two_sheets": "Stock and sales are on two separate sheets",
    }
    layout = st.radio("Layout", layout_opts, index=layout_opts.index("two_sheets") if guess_two else 0,
                      format_func=lambda k: layout_names[k], key=f"lay_{fkey}",
                      label_visibility="collapsed", horizontal=True)

    c1, c2 = st.columns(2)
    default_stock = next((x for x in sheets if any(w in x.lower() for w in ["stock", "invent"])), sheets[0])
    stock_sheet = c1.selectbox("Stock sheet" if layout == "two_sheets" else "Sheet", sheets,
                               index=sheets.index(default_stock), key=f"ss_{fkey}")
    sales_sheet = None
    if layout == "two_sheets":
        default_sales = next((x for x in sheets if "sale" in x.lower() and x != stock_sheet),
                             next((x for x in sheets if x != stock_sheet), sheets[0]))
        sales_sheet = c2.selectbox("Sales sheet", sheets, index=sheets.index(default_sales), key=f"sl_{fkey}")
    with st.expander("Headers not detected correctly? (advanced)"):
        h1 = st.number_input("Stock table: header row number (0 = detect automatically)", 0, 200, 0, key=f"h1_{fkey}")
        h2 = 0
        if layout == "two_sheets":
            h2 = st.number_input("Sales table: header row number (0 = detect automatically)", 0, 200, 0, key=f"h2_{fkey}")

    try:
        stock_df = sme_table(fbytes, fname, stock_sheet, int(h1))
        sales_df = sme_table(fbytes, fname, sales_sheet, int(h2)) if layout == "two_sheets" else stock_df
    except Exception as exc:
        st.error(f"Could not read the sheet: {exc}")
        return
    with st.expander("👀 Preview of your data"):
        st.caption("Stock table" if layout == "two_sheets" else "Your table")
        st.dataframe(stock_df.head(8), use_container_width=True)
        if layout == "two_sheets":
            st.caption("Sales table")
            st.dataframe(sales_df.head(8), use_container_width=True)

    # ---- Step 2: how sales are recorded ----
    st.markdown("#### 2 · How are your sales recorded?")
    sales_cols = list(sales_df.columns)
    stock_cols = list(stock_df.columns)
    months_guess = se.guess_month_columns(sales_cols)
    g_sales_tbl = se.guess_columns(sales_cols, ["product", "branch", "sold", "sold_any", "date"])
    shape_opts = ["total", "monthly"] + (["transactions"] if layout == "two_sheets" else [])
    shape_names = {
        "total": "One column with the total quantity sold",
        "monthly": "One column per month (Jan, Feb, Mar …)",
        "transactions": "One row per sale, with a date (e.g. a POS export)",
    }
    if len(months_guess) >= 2:
        default_shape = "monthly"
    elif layout == "two_sheets" and g_sales_tbl.get("date"):
        default_shape = "transactions"
    else:
        default_shape = "total"
    shape = st.radio("Sales shape", shape_opts, index=shape_opts.index(default_shape),
                     format_func=lambda k: shape_names[k], key=f"shape_{fkey}_{layout}",
                     label_visibility="collapsed")

    # ---- Step 3: mapping ----
    saved = st.session_state.get("sme_saved_mapping") or {}
    saved_stock, saved_sales = saved.get("stock", {}), saved.get("sales", {})
    sig = f"{fname}|{stock_sheet}|{sales_sheet}|{layout}|{shape}|{h1}|{st.session_state.get('map_ver', 0)}"

    st.markdown("#### 3 · Match your columns")
    st.caption("We guessed these. Check each one and fix any that are wrong. A star (*) means required.")
    fields = ["product", "stock", "category", "branch", "cost", "price", "expiry", "supplier", "sku"]
    if layout == "one_sheet":
        fields += ["sold", "sold_any"]
    g_stock = se.guess_columns(stock_cols, fields)

    st.markdown("**Stock information**")
    a, b, c = st.columns(3)
    m_product = _col_select(a, "Product name *", "product", stock_cols, g_stock, saved_stock, sig, "s_")
    m_stock = _col_select(b, "Stock on hand *", "stock", stock_cols, g_stock, saved_stock, sig, "s_")
    m_category = _col_select(c, "Category (optional)", "category", stock_cols, g_stock, saved_stock, sig, "s_")
    a, b, c = st.columns(3)
    m_cost = _col_select(a, "Buying / cost price (optional)", "cost", stock_cols, g_stock, saved_stock, sig, "s_")
    m_price = _col_select(b, "Selling price (optional)", "price", stock_cols, g_stock, saved_stock, sig, "s_")
    m_expiry = _col_select(c, "Expiry date (optional)", "expiry", stock_cols, g_stock, saved_stock, sig, "s_")
    a, b, c = st.columns(3)
    m_supplier = _col_select(a, "Supplier (optional)", "supplier", stock_cols, g_stock, saved_stock, sig, "s_")
    m_branch = _col_select(b, "Branch / shop (optional)", "branch", stock_cols, g_stock, saved_stock, sig, "s_")
    m_sku = _col_select(c, "Code / barcode (optional)", "sku", stock_cols, g_stock, saved_stock, sig, "s_")

    st.markdown("**Sales information**")
    sales_map = {}
    months_value = 3.0
    mapped_stock_cols = {m_product, m_stock, m_category, m_cost, m_price, m_expiry, m_supplier, m_branch, m_sku}
    if layout == "two_sheets":
        a, b = st.columns(2)
        sales_map["product"] = _col_select(a, "Product name (sales table) *", "product", sales_cols,
                                           g_sales_tbl, saved_sales, sig, "x_")
        sales_map["branch"] = _col_select(b, "Branch / shop (optional)", "branch", sales_cols,
                                          g_sales_tbl, saved_sales, sig, "x_")
        gs = dict(g_sales_tbl)
        gs["sold"] = gs.get("sold") or gs.get("sold_any")
        sales_cols_for = sales_cols
    else:
        gs = {"sold": g_stock.get("sold") or g_stock.get("sold_any")}
        sales_cols_for = stock_cols

    if shape in ("total", "transactions"):
        a, b = st.columns(2)
        sales_map["sold"] = _col_select(a, "Quantity sold *", "sold", sales_cols_for, gs, saved_sales, sig, "x_")
        if shape == "transactions":
            sales_map["date"] = _col_select(b, "Date of sale *", "date", sales_cols_for, g_sales_tbl, saved_sales, sig, "x_")
        else:
            months_value = b.number_input("How many months does this cover? *", 0.5, 120.0,
                                          float(saved.get("months") or 3.0), 0.5, key=_mk(sig, "months"))
    else:
        default_months = [m for m in (saved_sales.get("month_cols") or months_guess) if m in sales_cols_for]
        default_months = [m for m in default_months if m not in mapped_stock_cols]
        sales_map["month_cols"] = st.multiselect(
            "Month columns * (every month you want counted)", sales_cols_for, default=default_months,
            key=_mk(sig, "monthcols"))

    fuzzy = True
    if layout == "two_sheets":
        fuzzy = st.checkbox("Match similar product names between stock and sales (recommended)", value=True,
                            key=_mk(sig, "fuzzy"))

    st.markdown("#### 4 · Build your reports")
    mapping = {
        "layout": layout, "sales_shape": shape, "months": months_value,
        "stock": {"product": m_product, "stock": m_stock, "category": m_category, "branch": m_branch,
                  "cost": m_cost, "price": m_price, "expiry": m_expiry, "supplier": m_supplier, "sku": m_sku},
        "sales": sales_map,
    }
    if st.button("✅ Build my reports", key="sme_build", type="primary"):
        errs = se.validate_mapping(mapping)
        if errs:
            for e in errs:
                st.error(e)
        else:
            try:
                with st.spinner("Building your data…"):
                    data, report = se.build_dataset(stock_df, sales_df, mapping, fuzzy=fuzzy)
                st.session_state.sme_data = data
                st.session_state.sme_report = report
                st.session_state.sme_mapping = mapping
                st.session_state.sme_file = fname
                st.session_state.sme_built_sig = _file_sig(fbytes, fname)
                st.session_state.pop("sme_auto_error", None)
            except ValueError as exc:
                st.error(str(exc))
            except Exception as exc:
                st.error(f"Something went wrong while reading your data: {exc}")

    with st.expander("💾 Save or load your column matching"):
        st.caption("Save this once, then load it next time you upload a file with the same columns.")
        if st.session_state.get("sme_mapping"):
            st.download_button("⬇️ Save this column matching", data=json.dumps(st.session_state.sme_mapping, indent=2),
                               file_name="stockflow_column_matching.json", mime="application/json")
        st.file_uploader("Load a saved column matching (.json)", type=["json"], key="map_json",
                         on_change=_load_mapping_cb)
        if st.session_state.pop("map_json_error", False):
            st.error("That file is not a valid StockFlow column matching.")

    report = st.session_state.get("sme_report")
    if report:
        _show_build_result(report)


def _show_build_result(report):
    st.markdown("---")
    st.success("✅ Your data is ready. All reports now use it.")
    k1, k2, k3, k4 = st.columns(4)
    k1.metric("Product lines", f"{report['rows']:,}")
    k2.metric("Months of sales", f"{report['months']}")
    k3.metric("Branches / shops", f"{report['branches']}")
    k4.metric("Cost prices", "Yes" if report["has_cost"] else "No")
    if report["sales_not_in_stock_count"]:
        sample = ", ".join(report["sales_not_in_stock"][:5])
        st.warning(
            f"{report['sales_not_in_stock_count']} sold product(s) were not found in your stock list "
            f"(e.g. {sample}). They are treated as out of stock. If the names are spelt differently on the two "
            "sheets, fix the names and build again."
        )
    if report["fuzzy_matched"]:
        st.info(f"{report['fuzzy_matched']} product name(s) were matched by similarity (small spelling differences).")
    if report["branch_note"]:
        st.info(report["branch_note"])
    if not report["has_cost"]:
        st.caption("Tip: map a buying price column to see how much money is tied up in slow and dead stock.")
    st.dataframe(st.session_state.sme_data.head(15), use_container_width=True)
    st.button("Go to Dashboard →", on_click=goto, args=("dashboard",), key="go_dash")


# -------------------------------------------------
# Automatic column detection (runs as soon as a file is uploaded)
# -------------------------------------------------
def _file_sig(fbytes, fname):
    return f"{fname}|{len(fbytes)}|" + hashlib.md5(fbytes[:8192] + fbytes[-8192:]).hexdigest()[:10]


def auto_detect_mapping(fbytes, fname):
    """Best guess at layout, sales shape and columns. Returns (stock_df, sales_df, mapping, notes)."""
    is_csv = fname.lower().endswith(".csv")
    sheets = se.list_sheets(fbytes, fname)
    if not sheets:
        raise ValueError("This file could not be read. Please upload an Excel (.xlsx) or CSV file.")
    stock_sheet = next((x for x in sheets if any(w in x.lower() for w in ["stock", "invent"])), sheets[0])
    sales_sheet = next((x for x in sheets if "sale" in x.lower() and x != stock_sheet), None)
    two = (not is_csv) and sales_sheet is not None
    stock_df = sme_table(fbytes, fname, stock_sheet, 0)
    sales_df = sme_table(fbytes, fname, sales_sheet, 0) if two else stock_df

    stock_cols, sales_cols = list(stock_df.columns), list(sales_df.columns)
    months_guess = se.guess_month_columns(sales_cols)
    g_sales_tbl = se.guess_columns(sales_cols, ["product", "branch", "sold", "sold_any", "date"])
    if len(months_guess) >= 2:
        shape = "monthly"
    elif two and g_sales_tbl.get("date"):
        shape = "transactions"
    else:
        shape = "total"

    fields = ["product", "stock", "category", "branch", "cost", "price", "expiry", "supplier", "sku"]
    if not two:
        fields += ["sold", "sold_any"]
    g_stock = se.guess_columns(stock_cols, fields)
    stock_map = {f: g_stock.get(f) for f in ["product", "stock", "category", "branch", "cost", "price",
                                              "expiry", "supplier", "sku"]}
    notes, sales_map, months = [], {}, 3.0
    if two:
        sales_map["product"] = g_sales_tbl.get("product")
        sales_map["branch"] = g_sales_tbl.get("branch")
        sold = g_sales_tbl.get("sold") or g_sales_tbl.get("sold_any")
    else:
        sold = g_stock.get("sold") or g_stock.get("sold_any")
    if shape == "monthly":
        used = {v for v in stock_map.values() if v}
        sales_map["month_cols"] = [m for m in months_guess if m not in used]
    else:
        sales_map["sold"] = sold
        if shape == "transactions":
            sales_map["date"] = g_sales_tbl.get("date")
        else:
            notes.append("Assumed your sales figures cover 3 months. If that is wrong, set the right number in Upload & Map.")
    mapping = {"layout": "two_sheets" if two else "one_sheet", "sales_shape": shape, "months": months,
               "stock": stock_map, "sales": sales_map}
    return stock_df, sales_df, mapping, notes


def sme_auto_build():
    """Build the reports automatically for a newly uploaded file (user can still edit in Upload & Map)."""
    wb = get_workbook()
    if wb is None:
        return
    fbytes, fname = wb.getvalue(), wb.name
    sig = _file_sig(fbytes, fname)
    if st.session_state.get("sme_built_sig") == sig:
        return
    st.session_state.sme_built_sig = sig
    st.session_state.pop("sme_auto_error", None)
    try:
        stock_df, sales_df, mapping, notes = auto_detect_mapping(fbytes, fname)
        data = report = None
        saved = st.session_state.get("sme_saved_mapping")
        if saved and saved.get("layout") == mapping["layout"]:
            try:
                data, report = se.build_dataset(stock_df, sales_df, saved, fuzzy=(saved["layout"] == "two_sheets"))
                mapping, notes = saved, ["Used your saved column matching."]
            except Exception:
                data = report = None
        if data is None:
            errs = se.validate_mapping(mapping)
            if errs:
                raise ValueError(" ".join(errs))
            data, report = se.build_dataset(stock_df, sales_df, mapping, fuzzy=(mapping["layout"] == "two_sheets"))
    except Exception as exc:
        st.session_state.sme_data = None
        st.session_state.sme_report = None
        st.session_state.sme_mapping = None
        st.session_state.sme_auto_error = str(exc) or "The columns could not be detected."
        return
    report["auto"] = True
    report["auto_notes"] = notes
    st.session_state.sme_data = data
    st.session_state.sme_report = report
    st.session_state.sme_mapping = mapping
    st.session_state.sme_file = fname


# -------------------------------------------------
# Shared helpers for the report pages
# -------------------------------------------------
def sme_require_data():
    df = st.session_state.get("sme_data")
    if df is not None:
        report = st.session_state.get("sme_report") or {}
        if report.get("auto"):
            extra = " ".join(report.get("auto_notes", []))
            st.caption("✨ Columns were matched automatically. Not right? Fix them in **Upload & Map (optional)**. " + extra)
        return df
    err = st.session_state.get("sme_auto_error")
    if err and get_workbook() is not None:
        st.markdown(
            '<div class="sf-empty"><div class="big">🧩</div><h3>We need your help matching the columns</h3>'
            f"<p>We could not match your columns automatically: {html.escape(err)}</p></div>",
            unsafe_allow_html=True,
        )
    else:
        st.markdown(
            '<div class="sf-empty"><div class="big">📁</div><h3>No data yet</h3>'
            "<p>Upload your stock and sales file in the sidebar. Your reports appear automatically.</p></div>",
            unsafe_allow_html=True,
        )
    st.write("")
    st.button("Open Upload & Map →", on_click=goto, args=("upload_map",), key="empty_go_upload")
    return None


def sme_filters(d, key):
    out = d
    branches = sorted(d["Branch"].unique())
    cats = sorted([c for c in d["Category"].unique() if c])
    if len(branches) <= 1 and not cats:
        return out
    c1, c2 = st.columns(2)
    if len(branches) > 1:
        sel = c1.multiselect("Branch / shop", branches, default=branches, key=f"{key}_br")
        out = out[out["Branch"].isin(sel)]
    if cats:
        sel2 = c2.multiselect("Category", cats, default=cats, key=f"{key}_cat")
        out = out[out["Category"].isin(sel2) | (out["Category"] == "")]
    return out


def _drop_empty_cols(frame, always=()):
    keep = []
    for c in frame.columns:
        col = frame[c]
        if c in always:
            keep.append(c)
        elif col.dtype == object and (col.astype(str).str.strip() == "").all():
            continue
        elif pd.api.types.is_numeric_dtype(col) and c in ("Cost", "Price", "Stock_Value", "Order_Value", "Excess_Value") and (col == 0).all():
            continue
        else:
            keep.append(c)
    return frame[keep]


def money(x, cur):
    return f"{cur} {x:,.0f}"


# -------------------------------------------------
# Dashboard
# -------------------------------------------------
def sme_dashboard_page():
    module_header("📊 Dashboard", "Your stock at a glance: what is healthy, what is out, and where cash is stuck", "")
    df = sme_require_data()
    if df is None:
        return
    s = get_sme_settings()
    cur = s["currency"]
    report = st.session_state.get("sme_report", {})
    d = sme_filters(se.classify(df, s), "dash")
    active = d[d["Status"] != "Inactive"]
    if active.empty:
        st.warning("No active products to show with these filters.")
        return

    n = lambda status: int((active["Status"] == status).sum())
    k1, k2, k3, k4, k5, k6 = st.columns(6)
    k1.metric("Products", f"{len(active):,}")
    k2.metric("Units in stock", f"{int(active['Stock'].sum()):,}")
    k3.metric("Sold / month", f"{active['Monthly_Avg'].sum():,.0f}")
    k4.metric("Out of stock", f"{n('Stockout'):,}")
    k5.metric("Running low", f"{n('Low stock'):,}")
    k6.metric("Dead stock", f"{n('Dead stock'):,}")

    if report.get("has_cost"):
        dead_val = float(active.loc[active["Status"] == "Dead stock", "Stock_Value"].sum())
        excess_val = float(active["Excess_Value"].sum())
        total_val = float(active["Stock_Value"].sum())
        st.markdown(
            f'<div class="insight-banner">💰 Your stock is worth <b>{money(total_val, cur)}</b> at cost. '
            f'<b>{money(dead_val, cur)}</b> is stuck in dead stock (no sales) and about '
            f'<b>{money(excess_val, cur)}</b> is excess above what you need.</div>',
            unsafe_allow_html=True,
        )
    else:
        st.markdown(
            '<div class="insight-banner">💡 Add a buying-price column in <b>Upload & Map Data</b> to see how much '
            "money is tied up in slow and dead stock.</div>",
            unsafe_allow_html=True,
        )

    c1, c2 = st.columns([1, 1.3])
    with c1:
        counts = active["Status"].value_counts().reset_index()
        counts.columns = ["Status", "Count"]
        fig = px.pie(counts, names="Status", values="Count", hole=0.5, title="Stock health",
                     color="Status", color_discrete_map=STATUS_COLORS_SME)
        fig.update_layout(margin=dict(t=60, b=10, l=10, r=10))
        st.plotly_chart(fig, use_container_width=True)
    with c2:
        top = active.sort_values("Monthly_Avg", ascending=False).head(10).sort_values("Monthly_Avg")
        fig2 = px.bar(top, x="Monthly_Avg", y="Product", orientation="h", color="Status",
                      color_discrete_map=STATUS_COLORS_SME, title="Top 10 best sellers (units / month)")
        fig2.update_layout(margin=dict(t=60, b=10, l=10, r=10), yaxis_title=None, xaxis_title="Units per month")
        st.plotly_chart(fig2, use_container_width=True)

    if active["Category"].replace("", np.nan).notna().any():
        metric = "Stock_Value" if report.get("has_cost") else "Stock"
        label = f"Stock value ({cur})" if metric == "Stock_Value" else "Units in stock"
        cat = (active.assign(Category=active["Category"].replace("", "Uncategorised"))
               .groupby("Category", as_index=False)[metric].sum().sort_values(metric, ascending=False).head(15))
        fig3 = px.bar(cat, x="Category", y=metric, title=f"{label} by category",
                      color_discrete_sequence=["#14b8a6"])
        fig3.update_layout(margin=dict(t=60, b=10, l=10, r=10), xaxis_tickangle=-30, yaxis_title=label)
        st.plotly_chart(fig3, use_container_width=True)

    st.markdown("### What to do next")
    plan = se.reorder_plan(d, s)
    a, b, c = st.columns(3)
    a.markdown(f'<div class="sf-step"><b>🛒 {len(plan)} items to reorder</b><br>'
               f'{int((plan["Priority"] == "1 - Critical").sum()) if len(plan) else 0} are completely out of stock.</div>',
               unsafe_allow_html=True)
    b.markdown(f'<div class="sf-step"><b>🧊 {n("Dead stock") + n("Overstock")} items tying up cash</b><br>'
               "Dead stock and overstock to clear or stop ordering.</div>", unsafe_allow_html=True)
    if "expiry" in current_nav_keys():
        e = se.expiry_report(d, s["expiry_alert_days"])
        risk = int(e["At_Risk"].sum()) if len(e) else 0
        c.markdown(f'<div class="sf-step"><b>⏰ {risk} items at expiry risk</b><br>Will expire before they sell.</div>',
                   unsafe_allow_html=True)
    else:
        c.markdown('<div class="sf-step"><b>⚙️ Fine-tune</b><br>Adjust lead time and limits in the sidebar settings.</div>',
                   unsafe_allow_html=True)
    x1, x2, x3 = st.columns(3)
    x1.button("Open Reorder List →", on_click=goto, args=("reorder",), key="dash_go_reorder", use_container_width=True)
    x2.button("Open Dead & Slow Stock →", on_click=goto, args=("dead",), key="dash_go_dead", use_container_width=True)
    if "expiry" in current_nav_keys():
        x3.button("Open Expiry Watch →", on_click=goto, args=("expiry",), key="dash_go_exp", use_container_width=True)


# -------------------------------------------------
# Reorder List
# -------------------------------------------------
def sme_reorder_page():
    module_header("🛒 Reorder List", "What to order, how many, and how urgent", "")
    df = sme_require_data()
    if df is None:
        return
    s = get_sme_settings()
    cur = s["currency"]
    d = sme_filters(se.classify(df, s), "reorder")
    plan = se.reorder_plan(d, s)
    st.caption(
        f"Rule: order when stock covers fewer than {s['lead_days'] + s['safety_days']} days "
        f"(lead time {s['lead_days']} + safety {s['safety_days']}). Each order tops up to "
        f"{s['lead_days'] + s['safety_days'] + s['review_days']} days of sales. Change these in the sidebar settings."
    )
    if plan.empty:
        st.success("Nothing needs reordering right now. 🎉")
        return

    prios = sorted(plan["Priority"].unique())
    pick = st.multiselect("Show priorities", prios, default=prios, key="reorder_prio")
    plan = plan[plan["Priority"].isin(pick)]
    m1, m2, m3, m4 = st.columns(4)
    m1.metric("Items to order", f"{len(plan):,}")
    m2.metric("Units to order", f"{int(plan['Order_Qty'].sum()):,}")
    m3.metric("Out of stock now", f"{int((plan['Priority'] == '1 - Critical').sum()):,}")
    est = float(plan["Order_Value"].sum())
    m4.metric("Estimated cost", money(est, cur) if est > 0 else "Add cost prices")

    show = plan[["Priority", "Product", "Category", "Branch", "Supplier", "Stock", "Monthly_Avg",
                 "Cover_Days", "Order_Qty", "Cost", "Order_Value"]].copy()
    show["Cover_Days"] = show["Cover_Days"].clip(upper=999)
    show = _drop_empty_cols(show, always=("Priority", "Product", "Stock", "Order_Qty"))
    if show["Branch"].nunique() <= 1 and "Branch" in show.columns:
        show = show.drop(columns=["Branch"])
    st.dataframe(show, use_container_width=True, height=420)

    by_sup = (plan.assign(Supplier=plan["Supplier"].replace("", "General"))
              .groupby("Supplier", as_index=False).agg(Items=("Product", "count"), Units=("Order_Qty", "sum"),
                                                       Estimated_Cost=("Order_Value", "sum")))
    st.download_button(
        "⬇️ Download Reorder List (Excel)",
        data=to_excel_bytes({"Reorder_List": show, "By_Supplier": by_sup}),
        file_name=f"Reorder_List_{datetime.now().strftime('%Y%m%d_%H%M')}.xlsx",
        mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        use_container_width=True,
    )
    st.text_area("Copy and paste into WhatsApp / SMS", value=se.reorder_message(plan, cur), height=220)


# -------------------------------------------------
# Dead & Slow stock
# -------------------------------------------------
def sme_dead_page():
    module_header("🧊 Dead & Slow Stock", "Find the cash stuck on your shelves", "")
    df = sme_require_data()
    if df is None:
        return
    s = get_sme_settings()
    cur = s["currency"]
    has_cost = bool(st.session_state.get("sme_report", {}).get("has_cost"))
    d = sme_filters(se.classify(df, s), "dead")

    cfg = [
        ("Dead stock", "🧊 Dead stock", "No sales in the period. Try a discount, bundle it, return it to the supplier, "
                                       "and stop reordering."),
        ("Overstock", "📦 Overstock", f"More than {s['overstock_months']} months of cover. Pause reordering until it falls."),
        ("Slow-moving", "🐢 Slow-moving", f"More than {s['slow_months']} months of cover. Order smaller quantities."),
    ]
    tabs = st.tabs([c[1] for c in cfg])
    sheets = {}
    for tab, (status, title, tip) in zip(tabs, cfg):
        with tab:
            sub = d[d["Status"] == status].copy()
            st.caption(tip)
            if sub.empty:
                st.success(f"No {status.lower()} items. 🎉")
                continue
            m1, m2, m3 = st.columns(3)
            m1.metric("Items", f"{len(sub):,}")
            m2.metric("Units", f"{int(sub['Stock'].sum()):,}")
            if has_cost:
                val = float(sub["Stock_Value"].sum()) if status != "Overstock" else float(sub["Excess_Value"].sum())
                m3.metric("Cash tied up" if status != "Overstock" else "Excess cash tied up", money(val, cur))
            cols = ["Product", "Category", "Branch", "Supplier", "Stock", "Sold", "Monthly_Avg", "Cover_Days",
                    "Cost", "Stock_Value"] + (["Excess_Units", "Excess_Value"] if status == "Overstock" else [])
            sub = sub[cols].copy()
            sub["Cover_Days"] = sub["Cover_Days"].clip(upper=9999)
            sub = _drop_empty_cols(sub, always=("Product", "Stock"))
            if "Branch" in sub.columns and sub["Branch"].nunique() <= 1:
                sub = sub.drop(columns=["Branch"])
            sort_col = "Stock_Value" if "Stock_Value" in sub.columns else "Stock"
            sub = sub.sort_values(sort_col, ascending=False)
            st.dataframe(sub, use_container_width=True, height=380)
            sheets[status.replace(" ", "_").replace("-", "_")] = sub
    if sheets:
        st.download_button(
            "⬇️ Download Dead & Slow Stock Report (Excel)",
            data=to_excel_bytes(sheets),
            file_name=f"Dead_Slow_Stock_{datetime.now().strftime('%Y%m%d_%H%M')}.xlsx",
            mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            use_container_width=True,
        )


# -------------------------------------------------
# Expiry watch
# -------------------------------------------------
def sme_expiry_page():
    module_header("⏰ Expiry Watch", "Stock that will expire before it sells", "")
    df = sme_require_data()
    if df is None:
        return
    s = get_sme_settings()
    cur = s["currency"]
    has_cost = bool(st.session_state.get("sme_report", {}).get("has_cost"))
    if not df["Expiry"].notna().any():
        st.info("No expiry dates in your data. Open **Upload & Map Data**, choose your expiry column, and build again.")
        st.button("Go to Upload & Map Data →", on_click=goto, args=("upload_map",), key="exp_go_upload")
        return
    d = sme_filters(se.classify(df, s), "expiry")
    alert = max(int(s["expiry_alert_days"]), 30)
    e = se.expiry_report(d, alert)
    if e.empty:
        st.success("No stock with expiry dates under these filters.")
        return

    expired = e[e["Days_To_Expiry"] < 0]
    soon = e[(e["Days_To_Expiry"] >= 0) & (e["Days_To_Expiry"] <= 30)]
    risk = e[e["At_Risk"]]
    m1, m2, m3, m4 = st.columns(4)
    m1.metric("Already expired", f"{len(expired):,}")
    m2.metric("Expire in 30 days", f"{len(soon):,}")
    m3.metric(f"At risk (next {alert} days)", f"{len(risk):,}")
    m4.metric("Value at risk", money(float(risk["Value_At_Risk"].sum()), cur) if has_cost else "Add cost prices")
    st.caption("At risk = already expired, or will expire within the alert window before your normal sales can clear it.")

    order = ["Expired", "0-30 days", "31-60 days", "61-90 days", "91-180 days", "180+ days"]
    bucket = e.groupby("Bucket", as_index=False).agg(Items=("Product", "count"))
    fig = px.bar(bucket, x="Bucket", y="Items", category_orders={"Bucket": order}, title="Items by time to expiry",
                 color="Bucket", color_discrete_map={"Expired": "#dc2626", "0-30 days": "#f97316",
                                                     "31-60 days": "#f59e0b", "61-90 days": "#eab308",
                                                     "91-180 days": "#84cc16", "180+ days": "#16a34a"})
    fig.update_layout(margin=dict(t=60, b=10, l=10, r=10), showlegend=False)
    st.plotly_chart(fig, use_container_width=True)

    only_risk = st.checkbox("Show only items at risk", value=True, key="exp_only_risk")
    view = risk if only_risk else e
    cols = ["Product", "Category", "Branch", "Supplier", "Stock", "Expiry", "Days_To_Expiry", "Bucket",
            "Cover_Days", "At_Risk", "Stock_Value", "Value_At_Risk"]
    view = view[cols].copy()
    view["Cover_Days"] = view["Cover_Days"].clip(upper=9999)
    view["Expiry"] = view["Expiry"].dt.strftime("%Y-%m-%d")
    view = _drop_empty_cols(view, always=("Product", "Stock", "Expiry", "Days_To_Expiry"))
    if "Branch" in view.columns and view["Branch"].nunique() <= 1:
        view = view.drop(columns=["Branch"])
    st.dataframe(view, use_container_width=True, height=380)
    st.download_button(
        "⬇️ Download Expiry Report (Excel)",
        data=to_excel_bytes({"Expiry_Watch": view}),
        file_name=f"Expiry_Watch_{datetime.now().strftime('%Y%m%d_%H%M')}.xlsx",
        mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        use_container_width=True,
    )


# -------------------------------------------------
# Account Page
# -------------------------------------------------
def account_page():
    module_header("👤 Account & Users", "Update your login, see registered users, and (admin) manage passwords", "account_back")

    tab1, tab2, tab3 = st.tabs(["👤 My Account", "👥 Users", "🔑 Admin Panel"])

    with tab1:
        st.markdown("#### Update Username or Password")
        with st.form("update_account"):
            st.write(f"Current username: **{st.session_state.username}**")
            new_username = st.text_input("New Username (leave blank to keep current)")
            current_pw = st.text_input("Current Password", type="password")
            new_pw = st.text_input("New Password (leave blank to keep current)", type="password")
            confirm_pw = st.text_input("Confirm New Password", type="password")

            if st.form_submit_button("Save Changes", use_container_width=True):
                user = st.session_state.username
                if st.session_state.users.get(user) != current_pw:
                    st.error("Current password is incorrect")
                else:
                    if new_pw:
                        if new_pw != confirm_pw:
                            st.error("New passwords do not match")
                        elif not is_strong_password(new_pw):
                            st.error("Password must contain letters and numbers (min 6 characters)")
                        else:
                            st.session_state.users[user] = new_pw
                            st.success("Password updated successfully!")
                    if new_username and new_username != user:
                        if new_username in st.session_state.users:
                            st.error("That username is already taken")
                        else:
                            st.session_state.users[new_username] = st.session_state.users.pop(user)
                            st.session_state.username = new_username
                            st.success(f"Username changed to **{new_username}**")
                            st.rerun()

    with tab2:
        st.markdown("#### Registered Users")
        for user in list(st.session_state.users.keys()):
            safe = html.escape(str(user))
            if user == st.session_state.username:
                st.markdown(
                    f'<div style="padding:10px 15px; background:rgba(20,184,166,0.18); border:1px solid rgba(94,234,212,0.5); '
                    f'border-radius:10px; margin-bottom:8px;"><span class="user-badge">YOU</span> &nbsp; <b>{safe}</b></div>',
                    unsafe_allow_html=True,
                )
            else:
                st.markdown(
                    f'<div style="padding:10px 15px; background:rgba(255,255,255,0.06); border:1px solid rgba(255,255,255,0.12); '
                    f'border-radius:10px; margin-bottom:8px;"><b>{safe}</b></div>',
                    unsafe_allow_html=True,
                )

    with tab3:
        if st.session_state.username != "Administrator":
            st.warning("Only the Administrator can access this panel.")
        else:
            st.markdown("#### Admin Panel")

            st.markdown("##### Pending Password Reset Requests")
            if not st.session_state.pending_resets:
                st.info("No pending reset requests.")
            else:
                for user in st.session_state.pending_resets[:]:
                    col_a, col_b = st.columns([3, 1])
                    with col_a:
                        st.write(f"**{user}** requested a password reset")
                    with col_b:
                        if st.button("Clear", key=f"clear_{user}"):
                            st.session_state.pending_resets.remove(user)
                            st.rerun()

            st.markdown("---")
            st.markdown("##### Reset Any User Password")
            with st.form("admin_reset_form"):
                target_user = st.selectbox("Select user", options=list(st.session_state.users.keys()))
                new_password = st.text_input("New Password", type="password")
                confirm_new = st.text_input("Confirm New Password", type="password")
                if st.form_submit_button("Reset Password", use_container_width=True):
                    if not new_password:
                        st.error("Please enter a new password")
                    elif new_password != confirm_new:
                        st.error("Passwords do not match")
                    elif not is_strong_password(new_password):
                        st.error("Password must contain letters and numbers (min 6 characters)")
                    else:
                        st.session_state.users[target_user] = new_password
                        if target_user in st.session_state.pending_resets:
                            st.session_state.pending_resets.remove(target_user)
                        st.success(f"Password for **{target_user}** has been reset!")

            st.markdown("---")
            st.markdown("##### Remove User")
            with st.form("delete_user_form"):
                users_to_delete = [u for u in st.session_state.users.keys() if u != "Administrator"]
                if not users_to_delete:
                    st.info("No other users to delete.")
                else:
                    user_to_delete = st.selectbox("Select user to remove", options=users_to_delete)
                    if st.form_submit_button("Delete User", use_container_width=True):
                        del st.session_state.users[user_to_delete]
                        if user_to_delete in st.session_state.pending_resets:
                            st.session_state.pending_resets.remove(user_to_delete)
                        st.success(f"User **{user_to_delete}** has been removed.")
                        st.rerun()


# -------------------------------------------------
# Data Loader (excludes "Total" properly)
# -------------------------------------------------
def load_and_prepare(uploaded):
    xlsx = pd.ExcelFile(uploaded)

    sales_sheet = next((s for s in xlsx.sheet_names if "sales" in s.lower()), None)
    stock_sheet = next((s for s in xlsx.sheet_names if "stock" in s.lower()), None)

    if not sales_sheet or not stock_sheet:
        return None, "Could not find both Sales and Stocks sheets."

    df_sales = pd.read_excel(xlsx, sheet_name=sales_sheet)
    df_stock = pd.read_excel(xlsx, sheet_name=stock_sheet)

    # ---------- SALES (Long format) ----------
    sales_cols = {str(c).lower().strip(): c for c in df_sales.columns}

    # Tolerate common typos/variants for the branch column (e.g. "Banch" missing the "r").
    branch_aliases = ["branch", "banch", "brnach", "brnch", "showroom", "outlet", "store"]
    brand_col  = next((sales_cols[k] for k in sales_cols if "brand" in k), None)
    group_col  = next((sales_cols[k] for k in sales_cols if "group" in k), None)
    model_col  = next((sales_cols[k] for k in sales_cols if "model" in k), None)
    sales_col  = next((sales_cols[k] for k in sales_cols if "sale" in k or "total" in k), None)
    branch_col = next((sales_cols[k] for k in sales_cols if any(a in k for a in branch_aliases)), None)

    # Fallback: if no alias matched, use the one column that isn't Brand/Group/Model/Sales —
    # this handles unexpected spellings without giving up entirely.
    if not branch_col:
        used = {brand_col, group_col, model_col, sales_col}
        leftover = [sales_cols[k] for k in sales_cols if sales_cols[k] not in used]
        if len(leftover) == 1:
            branch_col = leftover[0]

    if not all([branch_col, brand_col, model_col, sales_col]):
        return None, f"Sales sheet missing columns. Found: {list(df_sales.columns)}"

    sales_agg = df_sales[[branch_col, brand_col, group_col, model_col, sales_col]].copy()
    sales_agg.columns = ["Branch", "Brand", "ItemGroup1", "Model No", "Total_Sold"]

    sales_agg["Total_Sold"] = pd.to_numeric(sales_agg["Total_Sold"], errors="coerce").fillna(0)
    sales_agg["Branch"] = sales_agg["Branch"].astype(str).str.strip()
    sales_agg["Brand"] = sales_agg["Brand"].astype(str).str.strip()
    sales_agg["ItemGroup1"] = sales_agg["ItemGroup1"].astype(str).str.strip()
    sales_agg["Model No"] = sales_agg["Model No"].astype(str).str.strip()
    sales_agg["Monthly_Avg"] = (sales_agg["Total_Sold"] / 8).round(2)

    sales_agg["Product_Key"] = (
        sales_agg["Brand"] + " | " +
        sales_agg["ItemGroup1"] + " | " +
        sales_agg["Model No"]
    )

    # ---------- STOCKS (Wide format) ----------
    stock_cols = {str(c).lower().strip(): c for c in df_stock.columns}

    s_brand = next((stock_cols[k] for k in stock_cols if "brand" in k), None)
    s_group = next((stock_cols[k] for k in stock_cols if "group" in k), None)
    s_model = next((stock_cols[k] for k in stock_cols if "model" in k), None)
    # "Supplier Product Status" (or similar) — e.g. Available / REG / New / Repl / Discontinued
    s_status = next((stock_cols[k] for k in stock_cols if "status" in k), None)
    # "WarehouseType" (or similar) — e.g. Sellable Display / Non-Sellable Display. This is a
    # product/row attribute, NOT a branch, so it must be excluded from the branch columns below.
    s_wtype = next((stock_cols[k] for k in stock_cols if "warehouse" in k or "display" in k), None)

    if not all([s_brand, s_model]):
        return None, f"Stocks sheet missing columns. Found: {list(df_stock.columns)}"

    id_vars = [s_brand]
    if s_group: id_vars.append(s_group)
    if s_model: id_vars.append(s_model)
    if s_status: id_vars.append(s_status)
    if s_wtype: id_vars.append(s_wtype)

    # CRITICAL FIX: Exclude any column that contains "total"
    branch_cols = [
        c for c in df_stock.columns
        if c not in id_vars
        and "total" not in str(c).lower()
        and not str(c).lower().startswith("unnamed")
    ]

    stock_long = df_stock.melt(
        id_vars=id_vars,
        value_vars=branch_cols,
        var_name="Branch",
        value_name="Current_Stock"
    )

    stock_long["Current_Stock"] = pd.to_numeric(stock_long["Current_Stock"], errors="coerce").fillna(0)
    stock_long["Branch"] = stock_long["Branch"].astype(str).str.strip()

    # Extra safety: remove any remaining "Total" rows
    stock_long = stock_long[~stock_long["Branch"].str.lower().str.contains("total", na=False)]

    rename_map = {s_brand: "Brand", s_model: "Model No"}
    if s_group:
        rename_map[s_group] = "ItemGroup1"
    if s_status:
        rename_map[s_status] = "Supplier_Status"
    stock_long = stock_long.rename(columns=rename_map)

    if "ItemGroup1" not in stock_long.columns:
        stock_long["ItemGroup1"] = ""
    if "Supplier_Status" not in stock_long.columns:
        stock_long["Supplier_Status"] = ""

    stock_long["Brand"] = stock_long["Brand"].astype(str).str.strip()
    stock_long["Model No"] = stock_long["Model No"].astype(str).str.strip()
    stock_long["ItemGroup1"] = stock_long["ItemGroup1"].astype(str).str.strip()
    stock_long["Supplier_Status"] = stock_long["Supplier_Status"].astype(str).str.strip()
    stock_long.loc[stock_long["Supplier_Status"].str.lower().isin(["nan", "none"]), "Supplier_Status"] = ""

    stock_long["Product_Key"] = (
        stock_long["Brand"] + " | " +
        stock_long["ItemGroup1"] + " | " +
        stock_long["Model No"]
    )

    # Supplier_Status is a product-level attribute (not branch-level), so it should be
    # constant per Product_Key — take the first non-blank value seen.
    stock_agg = stock_long.groupby(
        ["Product_Key", "Branch", "Brand", "ItemGroup1", "Model No"],
        as_index=False
    ).agg(
        Current_Stock=("Current_Stock", "sum"),
        Supplier_Status=("Supplier_Status", lambda s: next((v for v in s if v), ""))
    )

    # ---------- Merge ----------
    df = pd.merge(
        stock_agg,
        sales_agg[["Product_Key", "Branch", "Total_Sold", "Monthly_Avg"]],
        on=["Product_Key", "Branch"],
        how="outer"
    )

    df["Current_Stock"] = df["Current_Stock"].fillna(0)
    df["Total_Sold"] = df["Total_Sold"].fillna(0)
    df["Monthly_Avg"] = df["Monthly_Avg"].fillna(0)
    df["Supplier_Status"] = df["Supplier_Status"].fillna("").astype(str).str.strip()

    # Recover product info if missing
    mask = (df["Brand"].isna()) | (df["Brand"] == "")
    if mask.any():
        recovered = df.loc[mask, "Product_Key"].str.split(" \\| ", expand=True)
        if recovered.shape[1] >= 3:
            df.loc[mask, "Brand"] = recovered[0]
            df.loc[mask, "ItemGroup1"] = recovered[1]
            df.loc[mask, "Model No"] = recovered[2]

    df["Brand"] = df["Brand"].fillna("").astype(str)
    df["ItemGroup1"] = df["ItemGroup1"].fillna("").astype(str)
    df["Model No"] = df["Model No"].fillna("").astype(str)

    # Final safety: remove any "Total" branch
    df = df[~df["Branch"].str.lower().str.contains("total", na=False)]

    return df, None

# -------------------------------------------------
# Shared helper: stock health status + months of cover
# -------------------------------------------------
def compute_status(df):
    df = df.copy()
    df["Status"] = "Healthy"
    df.loc[df["Current_Stock"] <= 0, "Status"] = "Stockout"
    df.loc[(df["Current_Stock"] > 0) & (df["Total_Sold"] == 0), "Status"] = "Dead Stock"

    df["Months_Cover"] = np.where(df["Monthly_Avg"] > 0, df["Current_Stock"] / df["Monthly_Avg"], 999)
    df.loc[(df["Status"] == "Healthy") & (df["Months_Cover"] > 4) & (df["Current_Stock"] > 5), "Status"] = "Overstock"
    df.loc[(df["Status"] == "Healthy") & (df["Months_Cover"] > 2.5) & (df["Current_Stock"] > 3), "Status"] = "Slow-moving"
    return df

def to_excel_bytes(sheet_dict):
    """sheet_dict: {sheet_name: dataframe}"""
    output = BytesIO()
    with pd.ExcelWriter(output, engine="openpyxl") as writer:
        for name, frame in sheet_dict.items():
            if frame is None or len(frame) == 0:
                pd.DataFrame({"Message": ["No records"]}).to_excel(writer, sheet_name=name[:31], index=False)
            else:
                frame.to_excel(writer, sheet_name=name[:31], index=False)
    return output.getvalue()

@st.cache_data(show_spinner=False)
def _sheet_names(file_bytes):
    try:
        return pd.ExcelFile(BytesIO(file_bytes)).sheet_names
    except Exception:
        return []


@st.cache_data(show_spinner="Reading workbook…")
def cached_load(file_bytes):
    """Parse the Sales + Stocks workbook once and reuse it across reruns / modules."""
    return load_and_prepare(BytesIO(file_bytes))


def require_workbook(hint=None, allow_csv=False):
    """Return the shared workbook, or show a friendly empty state and return None."""
    wb = get_workbook()
    if wb is not None:
        if wb.name.lower().endswith(".csv") and not allow_csv:
            st.warning("This module needs an Excel workbook (.xlsx) with Sales and Stocks sheets. "
                       "A CSV file is not supported here.")
            return None
        return wb
    extra = f'<div class="hint">{hint}</div>' if hint else ""
    st.markdown(
        '<div class="sf-empty"><div class="big">📁</div>'
        "<h3>Upload your workbook to get started</h3>"
        "<p>Use the <b>Workbook</b> box in the sidebar (open it with the » arrow at the top-left on small screens). "
        "It is loaded once and used by every module.</p>"
        f"{extra}</div>",
        unsafe_allow_html=True,
    )
    return None


def shared_workbook_with_sheet(keyword):
    """Shared workbook, but only if it has a sheet whose name contains `keyword`."""
    wb = get_workbook()
    if wb is None:
        return None
    if any(keyword in str(s).lower() for s in _sheet_names(wb.getvalue())):
        return wb
    return None


def module_header(title, caption, back_key=None):
    wb = get_workbook()
    pill = f"📁 {html.escape(wb.name)}" if wb is not None else "📁 No workbook loaded"
    cap = f'<div class="sf-banner-cap">{caption}</div>' if caption else ""
    st.markdown(
        f'<div class="sf-banner"><div><div class="sf-banner-title">{title}</div>{cap}</div>'
        f'<div class="sf-pill">{pill}</div></div>',
        unsafe_allow_html=True,
    )


# -------------------------------------------------
# MODULE 1: Transfer Hub
# -------------------------------------------------
def transfer_hub():
    module_header("🚚📦 Transfer Hub", "Inter-branch transfer recommendations", "transfer_back")

    uploaded = require_workbook()
    if uploaded is None:
        return
    df, error = cached_load(uploaded.getvalue())
    if error:
        st.error(error)
        return

    st.success(f"Data loaded • {df['Product_Key'].nunique()} products • {df['Branch'].nunique()} branches")

    MIN_KEEP = 1
    transfers = []

    for product, group in df.groupby("Product_Key"):
        receivers = group[
            (group["Monthly_Avg"] >= 0.5) &
            (group["Current_Stock"] <= 3)
        ].sort_values("Total_Sold", ascending=False)

        if len(receivers) == 0:
            continue

        receiver_branches = set(receivers["Branch"])

        donors = group[
            (group["Current_Stock"] >= 2) &
            (~group["Branch"].isin(receiver_branches))
        ].sort_values(["Monthly_Avg", "Current_Stock"], ascending=[True, False])

        if len(donors) == 0:
            continue

        donors = donors.copy()
        donors["Available"] = (donors["Current_Stock"] - MIN_KEEP).clip(lower=0)

        for _, rec in receivers.iterrows():
            target = max(2, int(round(rec["Monthly_Avg"] * 2)))
            needed = max(0, target - int(rec["Current_Stock"]))
            if needed <= 0:
                continue

            remaining = needed

            for idx, don in donors.iterrows():
                if remaining <= 0:
                    break
                if don["Monthly_Avg"] >= rec["Monthly_Avg"] * 0.75:
                    continue

                can_give = donors.at[idx, "Available"]
                if can_give <= 0:
                    continue

                give = min(remaining, can_give)
                if give > 0:
                    transfers.append({
                        "Receiver Showroom": rec["Branch"],
                        "Brand": rec.get("Brand", ""),
                        "ItemGroup1": rec.get("ItemGroup1", ""),
                        "Model No": rec.get("Model No", ""),
                        "Receiver current stocks": int(rec["Current_Stock"]) if rec["Current_Stock"] > 0 else "-",
                        "Receiver qty sold period": int(rec["Total_Sold"]),
                        "Donor showroom": don["Branch"],
                        "Donor transfer Qty": int(give)
                    })
                    donors.at[idx, "Available"] -= give
                    remaining -= give

    report = pd.DataFrame(transfers)

    if len(report) == 0:
        st.warning("No transfer available with current rules.")
    else:
        report = report.sort_values(
            by=["Receiver qty sold period", "Donor transfer Qty"],
            ascending=[False, False]
        ).reset_index(drop=True)

        st.success(f"**{len(report)}** recommendations • Total units: **{report['Donor transfer Qty'].sum()}**")
        st.dataframe(report, use_container_width=True, height=480)

        st.download_button(
            "⬇️ Download Transfer Report",
            data=to_excel_bytes({"transfers": report}),
            file_name=f"Inter_Branch_Transfers_{datetime.now().strftime('%Y%m%d_%H%M')}.xlsx",
            mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            use_container_width=True
        )

# -------------------------------------------------
# MODULE 2: Stock Health
# -------------------------------------------------
def stock_health():
    module_header("❤️ Stock Health Analyzer", None, "health_back")

    uploaded = require_workbook()
    if uploaded is None:
        return
    df, error = cached_load(uploaded.getvalue())
    if error:
        st.error(error)
        return

    df = compute_status(df)

    k1, k2, k3, k4, k5 = st.columns(5)
    k1.metric("Total SKU-Branch", f"{len(df):,}")
    k2.metric("Stockouts", f"{(df['Status']=='Stockout').sum():,}")
    k3.metric("Dead Stock", f"{(df['Status']=='Dead Stock').sum():,}")
    k4.metric("Overstock", f"{(df['Status']=='Overstock').sum():,}")
    k5.metric("Slow-moving", f"{(df['Status']=='Slow-moving').sum():,}")

    display_cols = [
        "Branch", "Brand", "ItemGroup1", "Model No",
        "Current_Stock", "Total_Sold", "Monthly_Avg", "Months_Cover", "Status"
    ]

    tab1, tab2, tab3, tab4 = st.tabs(["🔴 Stockouts", "⚫ Dead Stock", "🟠 Overstock", "🟡 Slow-moving"])

    with tab1:
        st.dataframe(df[df["Status"]=="Stockout"][display_cols].sort_values("Total_Sold", ascending=False), use_container_width=True, height=400)
    with tab2:
        st.dataframe(df[df["Status"]=="Dead Stock"][display_cols].sort_values("Current_Stock", ascending=False), use_container_width=True, height=400)
    with tab3:
        st.dataframe(df[df["Status"]=="Overstock"][display_cols].sort_values("Months_Cover", ascending=False), use_container_width=True, height=400)
    with tab4:
        st.dataframe(df[df["Status"]=="Slow-moving"][display_cols].sort_values("Months_Cover", ascending=False), use_container_width=True, height=400)

    st.download_button(
        "⬇️ Download Full Stock Health Report",
        data=to_excel_bytes({
            "Full_Health": df[display_cols],
            "Stockouts": df[df["Status"]=="Stockout"][display_cols],
            "Dead_Stock": df[df["Status"]=="Dead Stock"][display_cols],
            "Overstock": df[df["Status"]=="Overstock"][display_cols],
            "Slow_moving": df[df["Status"]=="Slow-moving"][display_cols],
        }),
        file_name=f"Stock_Health_Report_{datetime.now().strftime('%Y%m%d_%H%M')}.xlsx",
        mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        use_container_width=True
    )

# -------------------------------------------------
# MODULE 3: Smart LPO  (now with Safety Stock + Reorder Level)
# -------------------------------------------------
def smart_lpo():
    module_header("📄📋 Smart LPO Generator", "3 Sheets: LPO | Goods issue | Space Consuming", "lpo_back")

    uploaded = require_workbook()
    if uploaded is None:
        return
    df, error = cached_load(uploaded.getvalue())
    if error:
        st.error(error)
        return

    st.write("### Quick Check")
    st.write(f"Total records: **{len(df)}** | Branches: **{df['Branch'].nunique()}**")

    st.markdown("### Ordering Settings")
    col_a, col_b, col_c = st.columns(3)
    with col_a:
        target_months = st.slider("Target Months of Cover (normal)", 0.5, 2.0, 1.0, 0.1)
    with col_b:
        min_sales_normal = st.number_input("Min Monthly Sales (normal)", 0.0, 20.0, 0.5, 0.1)
    with col_c:
        safety_days = st.number_input("Min Days of Cover (normal)", 10, 60, 30)

    col_d, col_e = st.columns(2)
    with col_d:
        lead_time_days = st.number_input(
            "Supplier Lead Time (days)", min_value=1, max_value=120, value=21,
            help="Average time between placing an order and receiving stock. Used to compute the Reorder Level."
        )
    with col_e:
        service_buffer_days = st.number_input(
            "Extra Safety Buffer (days)", min_value=0, max_value=60, value=7,
            help="Extra cushion on top of lead time to protect against demand spikes or supplier delays."
        )

    df["Days_of_Cover"] = np.where(df["Monthly_Avg"] > 0, (df["Current_Stock"] / df["Monthly_Avg"] * 30).round(1), 999)

    item_group = df["ItemGroup1"].astype(str).str.upper()
    df["Is_MDA_SDA"] = item_group.str.contains("MDA|SDA", na=False)
    df["Is_Space_Consuming"] = item_group.str.contains("LDA|ELECTRONICS|BUILT-IN|BUILT IN|COMMERCIAL", na=False)

    brand_upper = df["Brand"].astype(str).str.upper().str.strip()
    lpo_brands = ["MIKA", "SAMSUNG", "ORYX", "BOSCH"]
    df["Is_LPO_Brand"] = brand_upper.isin(lpo_brands)

    df["Target_Stock"] = (df["Monthly_Avg"] * target_months).round(0)

    # ---- NEW: Safety Stock & Reorder Level ----
    # Safety Stock covers the "extra safety buffer" days of demand.
    daily_avg = df["Monthly_Avg"] / 30.0
    df["Safety_Stock"] = daily_avg.apply(lambda x: math.ceil(x * service_buffer_days) if x > 0 else 0)
    # Reorder Level = expected demand during lead time + safety stock.
    df["Reorder_Level"] = (daily_avg * lead_time_days).apply(lambda x: math.ceil(x)) + df["Safety_Stock"]
    # Also respect the existing "Min Days of Cover" floor used elsewhere in the sheet.
    min_cover_units = daily_avg.apply(lambda x: math.ceil(x * safety_days) if x > 0 else 0)
    df["Safety_Stock"] = np.maximum(df["Safety_Stock"], 0)
    df["Reorder_Level"] = np.maximum(df["Reorder_Level"], min_cover_units)

    suggested = []
    for idx, row in df.iterrows():
        order_qty = 0

        if row["Is_Space_Consuming"]:
            if row["Total_Sold"] >= 3 and row["Current_Stock"] <= 1:
                order_qty = 1
        elif row["Is_MDA_SDA"]:
            if row["Monthly_Avg"] >= 0.6 and row["Current_Stock"] <= 2:
                order_qty = max(1, int(round(row["Monthly_Avg"] * 1.4 - row["Current_Stock"])))
        else:
            if (row["Monthly_Avg"] >= min_sales_normal and
                row["Days_of_Cover"] < safety_days and
                row["Current_Stock"] < row["Target_Stock"]):
                order_qty = max(0, int(row["Target_Stock"] - row["Current_Stock"]))

        # If stock has fallen at/below the computed reorder level, make sure we order
        # at least enough to bring it back up to the reorder level.
        if row["Current_Stock"] <= row["Reorder_Level"] and row["Monthly_Avg"] > 0:
            top_up = max(0, int(row["Reorder_Level"] - row["Current_Stock"]))
            order_qty = max(order_qty, top_up)

        suggested.append(max(0, order_qty))

    df["Suggested_Order"] = suggested

    lpo = df[df["Suggested_Order"] > 0].copy()
    lpo = lpo.sort_values(["Brand", "Branch", "Suggested_Order"], ascending=[True, True, False])

    space_consuming = lpo[lpo["Is_Space_Consuming"]].copy()
    lpo_sheet = lpo[(lpo["Is_LPO_Brand"]) & (~lpo["Is_Space_Consuming"])].copy()
    goods_issue = lpo[(~lpo["Is_LPO_Brand"]) & (~lpo["Is_Space_Consuming"])].copy()

    st.success(f"Total: **{len(lpo)}** | LPO: {len(lpo_sheet)} | Goods issue: {len(goods_issue)} | Space Consuming: {len(space_consuming)}")

    display_cols = [
        "Branch", "Brand", "ItemGroup1", "Model No", "Current_Stock", "Monthly_Avg",
        "Days_of_Cover", "Safety_Stock", "Reorder_Level", "Suggested_Order"
    ]

    tab1, tab2, tab3 = st.tabs([
        "LPO (MIKA / SAMSUNG / ORYX / Bosch)",
        "Goods issue (Other brands)",
        "Space Consuming (LDA / Electronics / Built-in / Commercial)"
    ])

    with tab1:
        if len(lpo_sheet) == 0:
            st.info("No items for LPO sheet.")
        else:
            st.dataframe(lpo_sheet[display_cols], use_container_width=True, height=400)

    with tab2:
        if len(goods_issue) == 0:
            st.info("No items for Goods issue sheet.")
        else:
            st.dataframe(goods_issue[display_cols], use_container_width=True, height=400)

    with tab3:
        if len(space_consuming) == 0:
            st.info("No Space Consuming items need ordering.")
        else:
            st.dataframe(space_consuming[display_cols], use_container_width=True, height=400)

    st.download_button(
        "⬇️ Download Smart LPO Report (3 Sheets)",
        data=to_excel_bytes({
            "LPO": lpo_sheet[display_cols],
            "Goods issue": goods_issue[display_cols],
            "Space Consuming": space_consuming[display_cols],
        }),
        file_name=f"Smart_LPO_{datetime.now().strftime('%Y%m%d_%H%M')}.xlsx",
        mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        use_container_width=True
    )


# ============================================================
# Brand Stock vs Sales helpers
# ============================================================
def _is_lda_category(item_group):
    """Map ItemGroup1 to standardised LDA category (TV / FRIDGE / WASHING MACHINE)."""
    if not isinstance(item_group, str):
        return None
    g = item_group.upper().strip()
    if any(k in g for k in ["TV", "TELEVISION", "LED", "OLED", "QLED", "SMART TV"]):
        return "TV"
    if any(k in g for k in ["FRIDGE", "REFRIGERATOR", "REF", "COOLER", "FREEZER"]):
        return "FRIDGE"
    if any(k in g for k in ["WASH", "WASHER", "LAUNDRY", "WASHING MACHINE"]):
        return "WASHING MACHINE"
    return None


def _category_of(item_group):
    """Product-type keywords (TV / FRIDGE / WASHING MACHINE) if present,
    otherwise the ItemGroup1 value itself (e.g. LDA, MDA, SDA)."""
    txt = str(item_group).strip().upper()
    if "ELECTRONIC" in txt:
        return "LDA"          # Electronics is treated as LDA
    mapped = _is_lda_category(item_group)
    if mapped:
        return mapped
    return txt if txt and txt != "NAN" else "UNSPECIFIED"


def build_brand_stock_vs_sales_report(df, categories=None):
    """Brand stock-share vs sales-share analysis per Branch x Category x Brand.
    Category = TV / FRIDGE / WASHING MACHINE when ItemGroup1 says so,
    otherwise the ItemGroup1 value itself (LDA, MDA, SDA ...)."""
    work = df.copy()
    for col, default in [("Product_Key", ""), ("Status", "Healthy")]:
        if col not in work.columns:
            work[col] = default
    for col in ["Current_Stock", "Total_Sold", "Monthly_Avg"]:
        work[col] = pd.to_numeric(work[col], errors="coerce").fillna(0)
    if "Months_Cover" not in work.columns:
        work["Months_Cover"] = 999
    work["Months_Cover"] = pd.to_numeric(work["Months_Cover"], errors="coerce").fillna(999)
    work["Brand"] = work["Brand"].fillna("").astype(str).str.strip().str.upper().replace("", "UNKNOWN")
    work["Model No"] = work["Model No"].fillna("").astype(str).str.strip()
    work["Branch"] = work["Branch"].fillna("").astype(str).str.strip()
    work["LDA_Category"] = work["ItemGroup1"].apply(_category_of)
    if categories:
        work = work[work["LDA_Category"].isin(categories)].copy()

    if work.empty:
        return {
            "Message": pd.DataFrame({
                "Note": ["No rows found for the selected categories."]
            })
        }

    # Branch × Category × Brand aggregates
    brand_agg = (
        work.groupby(["Branch", "LDA_Category", "Brand"], as_index=False)
        .agg(
            Total_Stock=("Current_Stock", "sum"),
            Total_Sold=("Total_Sold", "sum"),
            Clean_Monthly_Avg=("Monthly_Avg", "sum"),
            Stockout_SKUs=("Status", lambda s: (s == "Stockout").sum()),
            Dead_SKUs=("Status", lambda s: (s == "Dead Stock").sum()),
            Avg_Months_Cover=("Months_Cover", lambda s: s[s < 999].mean() if (s < 999).any() else np.nan),
        )
    )
    # SKU counts: only models the branch really holds / sells (the file lists every model for every branch)
    sku_keys = ["Branch", "LDA_Category", "Brand"]
    in_stock = (work[work["Current_Stock"] > 0].groupby(sku_keys)["Product_Key"].nunique()
                .rename("SKUs_In_Stock").reset_index())
    sold = (work[work["Total_Sold"] > 0].groupby(sku_keys)["Product_Key"].nunique()
            .rename("SKUs_Sold").reset_index())
    brand_agg = brand_agg.merge(in_stock, on=sku_keys, how="left").merge(sold, on=sku_keys, how="left")
    brand_agg[["SKUs_In_Stock", "SKUs_Sold"]] = brand_agg[["SKUs_In_Stock", "SKUs_Sold"]].fillna(0).astype(int)
    brand_agg["Clean_Monthly_Avg"] = brand_agg["Clean_Monthly_Avg"].round(1)
    brand_agg["Avg_Months_Cover"] = brand_agg["Avg_Months_Cover"].round(1)

    # Shares within Branch + Category
    totals = (
        brand_agg.groupby(["Branch", "LDA_Category"])
        .agg(
            Cat_Stock=("Total_Stock", "sum"),
            Cat_Sold=("Total_Sold", "sum"),
            Cat_Monthly=("Clean_Monthly_Avg", "sum"),
        )
        .reset_index()
    )
    brand_agg = brand_agg.merge(totals, on=["Branch", "LDA_Category"], how="left")

    brand_agg["Stock_Share_%"] = (
        (brand_agg["Total_Stock"] / brand_agg["Cat_Stock"].replace(0, np.nan) * 100)
        .fillna(0).round(1)
    )
    brand_agg["Sales_Share_%"] = (
        (brand_agg["Total_Sold"] / brand_agg["Cat_Sold"].replace(0, np.nan) * 100)
        .fillna(0).round(1)
    )
    brand_agg["Monthly_Share_%"] = (
        (brand_agg["Clean_Monthly_Avg"] / brand_agg["Cat_Monthly"].replace(0, np.nan) * 100)
        .fillna(0).round(1)
    )
    brand_agg["Stock_vs_Sales_Gap"] = (
        brand_agg["Stock_Share_%"] - brand_agg["Sales_Share_%"]
    ).round(1)
    brand_agg["Sell_Through_%"] = (
        (brand_agg["Total_Sold"] / (brand_agg["Total_Sold"] + brand_agg["Total_Stock"]).replace(0, np.nan) * 100)
        .fillna(0).round(1)
    )

    # Flags
    brand_agg["Flag"] = "OK"
    brand_agg.loc[
        (brand_agg["Stock_vs_Sales_Gap"] >= 12)
        & (brand_agg["Total_Stock"] >= 5)
        & (brand_agg["Sales_Share_%"] < 25),
        "Flag",
    ] = "OVERSTOCKED vs DEMAND"
    brand_agg.loc[
        (brand_agg["Stock_vs_Sales_Gap"] <= -12)
        & (brand_agg["Clean_Monthly_Avg"] >= 2)
        & (brand_agg["Total_Stock"] <= 8),
        "Flag",
    ] = "UNDERSTOCKED – OPPORTUNITY"
    brand_agg.loc[
        (brand_agg["Sell_Through_%"] < 15)
        & (brand_agg["Total_Stock"] >= 8)
        & (brand_agg["Clean_Monthly_Avg"] < 1.5),
        "Flag",
    ] = "DEAD / VERY SLOW"

    brand_agg["Rank_by_Velocity"] = (
        brand_agg.groupby(["Branch", "LDA_Category"])["Clean_Monthly_Avg"]
        .rank(ascending=False, method="min")
        .fillna(999)
        .astype(int)
    )

    # Recommendations (top brands' best models)
    top_brands = brand_agg[brand_agg["Rank_by_Velocity"] <= 2].copy()

    model_level = (
        work.groupby(
            ["Branch", "LDA_Category", "Brand", "Model No", "Product_Key"],
            as_index=False,
        )
        .agg(
            Current_Stock=("Current_Stock", "sum"),
            Total_Sold=("Total_Sold", "sum"),
            Monthly_Avg=("Monthly_Avg", "sum"),
            Status=("Status", "first"),
            Months_Cover=("Months_Cover", "mean"),
        )
    )

    recommendations = model_level.merge(
        top_brands[["Branch", "LDA_Category", "Brand", "Rank_by_Velocity", "Clean_Monthly_Avg"]],
        on=["Branch", "LDA_Category", "Brand"],
        how="inner",
    )
    recommendations = recommendations[
        (recommendations["Monthly_Avg"] >= 0.8) | (recommendations["Status"] == "Stockout")
    ].copy()

    recommendations["Action"] = "Monitor"
    recommendations.loc[
        (recommendations["Status"] == "Stockout") & (recommendations["Monthly_Avg"] >= 1.0),
        "Action",
    ] = "URGENT – Restock (High velocity + OOS)"
    recommendations.loc[
        (recommendations["Current_Stock"] <= 2)
        & (recommendations["Monthly_Avg"] >= 1.5)
        & (recommendations["Status"] != "Stockout"),
        "Action",
    ] = "Increase stock (fast mover, low cover)"
    recommendations.loc[
        (recommendations["Rank_by_Velocity"] == 1)
        & (recommendations["Monthly_Avg"] >= 2.0)
        & (recommendations["Current_Stock"] < 6),
        "Action",
    ] = "Prioritise – Category leader model"

    recommendations = recommendations.sort_values(
        ["Branch", "LDA_Category", "Rank_by_Velocity", "Monthly_Avg"],
        ascending=[True, True, True, False],
    )

    # Summary
    summary = (
        brand_agg.groupby(["Branch", "LDA_Category"])
        .agg(
            Brands=("Brand", "nunique"),
            Total_Stock=("Total_Stock", "sum"),
            Total_Sold=("Total_Sold", "sum"),
            Clean_Monthly=("Clean_Monthly_Avg", "sum"),
            Overstock_Flags=("Flag", lambda s: (s == "OVERSTOCKED vs DEMAND").sum()),
            Opportunity_Flags=("Flag", lambda s: (s == "UNDERSTOCKED – OPPORTUNITY").sum()),
            Dead_Flags=("Flag", lambda s: (s == "DEAD / VERY SLOW").sum()),
        )
        .reset_index()
    )

    best = (
        brand_agg.sort_values("Clean_Monthly_Avg", ascending=False)
        .groupby(["Branch", "LDA_Category"])
        .first()
        .reset_index()[["Branch", "LDA_Category", "Brand", "Clean_Monthly_Avg", "Sales_Share_%"]]
        .rename(columns={
            "Brand": "Best_Brand",
            "Clean_Monthly_Avg": "Best_Brand_Monthly",
            "Sales_Share_%": "Best_Brand_Sales_Share_%",
        })
    )
    summary = summary.merge(best, on=["Branch", "LDA_Category"], how="left")

    overstock = brand_agg[brand_agg["Flag"].isin(["OVERSTOCKED vs DEMAND", "DEAD / VERY SLOW"])].copy()
    overstock = overstock.sort_values(
        ["Branch", "LDA_Category", "Stock_vs_Sales_Gap"], ascending=[True, True, False]
    )

    return {
        "1_Summary_Branch_Category": summary,
        "2_Brand_Performance": brand_agg.sort_values(
            ["Branch", "LDA_Category", "Clean_Monthly_Avg"], ascending=[True, True, False]
        ),
        "3_Overstock_Flags": overstock,
        "4_Recommendations_What_to_Stock": recommendations,
        "5_All_LDA_Detail": work,
    }

# -------------------------------------------------
# MODULE 4: Data Analysis & Insights  (uses demand_engine.py)
# -------------------------------------------------
from demand_engine import (
    load_and_prepare_v2,
    compute_status_v2,
    build_enriched_sales_excel,
    month_flag_summary,
    plan_replenishment,
    build_branch_order_book,
    STATUS_COLORS,
)


def _render_brand_tab_inner(df):
    # quick data check so the tab is never an unexplained blank
    n_rows = len(df)
    st.caption(
        f"Data check: {n_rows:,} branch-SKU rows · {df['Branch'].nunique()} branches · "
        f"{df['Brand'].nunique()} brands · ItemGroup1 values: "
        + ", ".join(sorted(df['ItemGroup1'].astype(str).str.strip().unique().tolist())[:12])
    )
    st.subheader("Brand Stock vs Sales Analysis")
    st.caption(
        "Compares stock share vs sales share by Branch × Category × Brand. "
        "Flags brands that are over-stocked relative to actual sell-out and "
        "recommends higher-velocity brands / models to prioritise."
    )

    available_cats = sorted(df["ItemGroup1"].apply(_category_of).unique().tolist())
    default_cats = ["LDA"] if "LDA" in available_cats else available_cats
    selected_cats = st.multiselect(
        "Categories to analyse (ItemGroup1 values; TV / Fridge / Washing Machine are split out if named in ItemGroup1)",
        available_cats,
        default=default_cats,
        key="brand_cats",
    )
    if not selected_cats:
        st.info("Select at least one category to see the brand analysis.")
        brand_report = {"Message": pd.DataFrame({"Note": ["No category selected."]})}
    else:
        brand_report = build_brand_stock_vs_sales_report(df, selected_cats)

    if "Message" in brand_report:
        st.warning(brand_report["Message"].iloc[0, 0])
    else:
        summary_df = brand_report["1_Summary_Branch_Category"]
        b1, b2, b3, b4 = st.columns(4)
        b1.metric("Branches analysed", summary_df["Branch"].nunique())
        b2.metric("Overstock flags", int(summary_df["Overstock_Flags"].sum()))
        b3.metric("Opportunity flags", int(summary_df["Opportunity_Flags"].sum()))
        b4.metric("Dead / very slow flags", int(summary_df["Dead_Flags"].sum()))

        st.markdown("#### Branch × Category Summary")
        st.dataframe(summary_df, use_container_width=True, height=280)

        st.markdown("#### Brand Performance (Stock Share vs Sales Share)")
        st.dataframe(
            brand_report["2_Brand_Performance"][
                [
                    "Branch", "LDA_Category", "Brand", "SKUs_In_Stock", "SKUs_Sold",
                    "Total_Stock", "Total_Sold", "Clean_Monthly_Avg",
                    "Stock_Share_%", "Sales_Share_%", "Stock_vs_Sales_Gap",
                    "Sell_Through_%", "Flag", "Rank_by_Velocity",
                ]
            ],
            use_container_width=True,
            height=380,
        )

        st.markdown("#### Over-stocked / Slow Brands (Action needed)")
        if len(brand_report["3_Overstock_Flags"]) == 0:
            st.success("No major overstock flags detected for the selected categories.")
        else:
            st.dataframe(
                brand_report["3_Overstock_Flags"][
                    [
                        "Branch", "LDA_Category", "Brand",
                        "Total_Stock", "Clean_Monthly_Avg",
                        "Stock_Share_%", "Sales_Share_%", "Stock_vs_Sales_Gap",
                        "Flag",
                    ]
                ],
                use_container_width=True,
                height=300,
            )

        st.markdown("#### Recommendations – What to Stock More")
        st.dataframe(
            brand_report["4_Recommendations_What_to_Stock"][
                [
                    "Branch", "LDA_Category", "Brand", "Model No",
                    "Current_Stock", "Monthly_Avg", "Status",
                    "Rank_by_Velocity", "Action",
                ]
            ],
            use_container_width=True,
            height=350,
        )

        st.download_button(
            label="⬇️ Download Brand Stock vs Sales Analysis (Excel)",
            data=to_excel_bytes(brand_report),
            file_name=f"Brand_Stock_vs_Sales_LDA_{datetime.now().strftime('%Y%m%d_%H%M')}.xlsx",
            mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            key="download_brand_analysis",
        )


def _render_brand_tab(df):
    """Runs the brand tab; any problem is shown in plain text instead of a blank tab."""
    try:
        _render_brand_tab_inner(df)
    except Exception as exc:
        import traceback
        st.error(f"Brand Stock vs Sales could not be built: {type(exc).__name__}: {exc}")
        with st.expander("Technical details"):
            st.code(traceback.format_exc())


def data_analysis():
    module_header("📊🔍 Data Analysis & Insights", "Visual inventory intelligence across all branches", "analysis_back")

    uploaded = require_workbook(
        "Sales can cover any number of months (3, 6, 12...): one column per month, oldest on the left. "
        "No monthly-average column is needed - it is calculated for you."
    )
    if uploaded is None:
        return

    with st.expander("⚙️ Month columns detected / columns to ignore", expanded=False):
        ignore_txt = st.text_input("Columns to ignore (comma-separated, e.g. Price, Cost)", key="analysis_ignore")
        status_txt = st.text_input(
            "Supplier Product Status column name (only if it is not found automatically)",
            key="analysis_status_col",
        )
        force_txt = st.text_input(
            "Force these columns to be treated as months (comma-separated, only if a month is missed)",
            key="analysis_force_months",
        )
    force_months = [c.strip() for c in force_txt.split(",") if c.strip()] if force_txt else []
    exclude_cols = [c.strip() for c in ignore_txt.split(",") if c.strip()] if ignore_txt else []

    df, error = load_and_prepare_v2(
        uploaded,
        exclude_cols=exclude_cols,
        status_col=(status_txt.strip() or None),
        force_months=force_months,
    )
    if error:
        st.error(error)
        return

    meta = dict(df.attrs)
    months = meta["months"]
    df = compute_status_v2(df)
    df.attrs = {}

    with st.expander(f"🗓️ {len(months)} month column(s) detected - click to check", expanded=len(months) <= 2):
        st.write("Months used (oldest → newest): " + ", ".join(str(m) for m in months))
        st.dataframe(meta["month_diagnostics"], use_container_width=True, height=250)
    if len(months) <= 2:
        st.warning(
            f"Only {len(months)} month column(s) were detected. Open the box above to see why each column was "
            "skipped, then type the missed month headers into 'Force these columns to be treated as months'."
        )

    st.caption(
        f"Sales sheet **{meta['sales_sheet']}** · Stock sheet **{meta['stock_sheet']}** · "
        f"**{len(months)} months** detected ({months[0]} → {months[-1]}). "
        "Monthly average is availability-adjusted: stockout months excluded, promo / bulk spikes normalised, "
        "EOL / discontinued items never counted as stockouts."
    )
    if meta.get("status_source"):
        st.caption(
            f"Supplier product status taken from: {meta['status_source']} "
            f"({meta.get('status_rows_filled_by_lookup', 0):,} rows filled by item-code lookup)."
        )

    # ---------------- KPI Row ----------------
    in_play = df[~df["Status"].isin(["EOL / Run-down", "No Stock / No Demand"])]
    total_units_stock = int(df["Current_Stock"].sum())
    total_units_sold = int(df["Total_Sold"].sum())
    clean_per_month = float(df["Monthly_Avg"].sum())
    stockout_pct = (in_play["Status"] == "Stockout").mean() * 100 if len(in_play) else 0
    dead_pct = (in_play["Status"] == "Dead Stock").mean() * 100 if len(in_play) else 0

    k1, k2, k3, k4, k5, k6, k7 = st.columns(7)
    k1.metric("Products", f"{df['Product_Key'].nunique():,}")
    k2.metric("Branches", f"{df['Branch'].nunique():,}")
    k3.metric("Units in Stock", f"{total_units_stock:,}")
    k4.metric(f"Units Sold ({len(months)} mths)", f"{total_units_sold:,}")
    k5.metric("Clean Units / Month", f"{clean_per_month:,.0f}")
    k6.metric("Stockout Rate", f"{stockout_pct:.1f}%")
    k7.metric("Dead Stock Rate", f"{dead_pct:.1f}%")

    st.markdown(
        '<div class="insight-banner">💡 Use the tabs below to explore stock health, '
        "branch performance, and the SKUs that matter most — the fast movers you can't "
        "afford to let go out of stock.</div>",
        unsafe_allow_html=True,
    )

    total_branches_all = df["Branch"].nunique()

    (
        tab_overview,
        tab_bestsellers,
        tab_dead,
        tab_branch,
        tab_aging,
        tab_status_gaps,
        tab_replenish,
        tab_coverage,
        tab_quality,
        tab_plan,
        tab_brand_analysis,
    ) = st.tabs(
        [
            "📦 Stock Health Overview",
            "⭐ Best Sellers & Stockout Risk",
            "⚫ Dead & Slow Stock",
            "🏬 Branch Performance",
            "⏳ Stock Aging",
            "🏷️ Availability Gaps",
            "🔁 Replenishment Monitor",
            "📶 Branch Coverage",
            "🧪 Demand Quality",
            "🛒 Order & Replenish",
            "🏷️ Brand Stock vs Sales",
        ]
    )

    # ---- Brand Stock vs Sales (rendered first so an error in another tab cannot blank it) ----
    with tab_brand_analysis:
        _render_brand_tab(df)

    # ---- Overview ----
    with tab_overview:
        status_counts = df["Status"].value_counts().reset_index()
        status_counts.columns = ["Status", "Count"]

        col1, col2 = st.columns([1, 1.4])
        with col1:
            fig_pie = px.pie(
                status_counts,
                names="Status",
                values="Count",
                hole=0.45,
                title="Stock Status Distribution (SKU-Branch level)",
                color="Status",
                color_discrete_map=STATUS_COLORS,
            )
            fig_pie.update_layout(margin=dict(t=60, b=10, l=10, r=10))
            st.plotly_chart(fig_pie, use_container_width=True)
        with col2:
            by_branch_status = df.groupby(["Branch", "Status"]).size().reset_index(name="Count")
            fig_stack = px.bar(
                by_branch_status,
                x="Branch",
                y="Count",
                color="Status",
                barmode="stack",
                title="Stock Status by Branch",
                color_discrete_map=STATUS_COLORS,
            )
            fig_stack.update_layout(margin=dict(t=60, b=10, l=10, r=10), xaxis_tickangle=-35)
            st.plotly_chart(fig_stack, use_container_width=True)

    # ---- Best Sellers & Stockout Risk ----
    with tab_bestsellers:
        product_summary = df.groupby(
            ["Product_Key", "Brand", "ItemGroup1", "Model No"], as_index=False
        ).agg(
            Total_Sold=("Total_Sold", "sum"),
            Clean_Monthly_Avg=("Monthly_Avg", "sum"),
            Total_Stock=("Current_Stock", "sum"),
            Branches_Stocked=("Current_Stock", lambda s: int((s > 0).sum())),
        )
        product_summary["Clean_Monthly_Avg"] = product_summary["Clean_Monthly_Avg"].round(0).astype(int)
        product_summary["Branches_at_Stockout"] = (
            df[df["Status"] == "Stockout"]
            .groupby("Product_Key")["Branch"]
            .nunique()
            .reindex(product_summary["Product_Key"])
            .fillna(0)
            .values
        )

        top_n = st.slider("Show top N best sellers", 5, 30, 15, key="topn_bestsellers")
        top_sellers = product_summary.sort_values("Clean_Monthly_Avg", ascending=False).head(top_n)

        fig_top = px.bar(
            top_sellers.sort_values("Clean_Monthly_Avg"),
            x="Clean_Monthly_Avg",
            y="Model No",
            orientation="h",
            color="Branches_at_Stockout",
            color_continuous_scale="Reds",
            title=f"Top {top_n} Best-Selling SKUs by clean monthly sales (colour = branches currently stocked out)",
            hover_data=["Brand", "ItemGroup1", "Total_Sold", "Total_Stock"],
        )
        fig_top.update_layout(margin=dict(t=60, b=10, l=10, r=10))
        st.plotly_chart(fig_top, use_container_width=True)

        st.markdown("#### 🚨 Best Sellers That Can't Afford a Stockout")
        st.caption(
            "High-selling SKUs that are currently out of stock in one or more branches. "
            "EOL / discontinued items are never listed here."
        )
        risk = top_sellers[top_sellers["Branches_at_Stockout"] > 0].sort_values(
            ["Branches_at_Stockout", "Clean_Monthly_Avg"], ascending=[False, False]
        )
        if len(risk) == 0:
            st.success("None of your top sellers are currently at risk of stockout. 🎉")
        else:
            st.dataframe(
                risk[
                    [
                        "Brand",
                        "ItemGroup1",
                        "Model No",
                        "Clean_Monthly_Avg",
                        "Total_Sold",
                        "Total_Stock",
                        "Branches_Stocked",
                        "Branches_at_Stockout",
                    ]
                ],
                use_container_width=True,
                height=350,
            )
            st.download_button(
                "⬇️ Download Stockout-Risk Best Sellers",
                data=to_excel_bytes({"Risk_Best_Sellers": risk}),
                file_name=f"Best_Sellers_At_Risk_{datetime.now().strftime('%Y%m%d_%H%M')}.xlsx",
                mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            )

    # ---- Dead & Slow Stock ----
    with tab_dead:
        dead_df = df[df["Status"].isin(["Dead Stock", "Slow-moving"])]
        by_brand = dead_df.groupby(["Brand", "Status"], as_index=False)["Current_Stock"].sum()

        col1, col2 = st.columns(2)
        with col1:
            fig_dead_brand = px.bar(
                by_brand.sort_values("Current_Stock", ascending=False),
                x="Brand",
                y="Current_Stock",
                color="Status",
                title="Dead / Slow-moving Units by Brand",
                color_discrete_map={"Dead Stock": "#374151", "Slow-moving": "#f59e0b"},
            )
            fig_dead_brand.update_layout(margin=dict(t=60, b=10, l=10, r=10), xaxis_tickangle=-35)
            st.plotly_chart(fig_dead_brand, use_container_width=True)
        with col2:
            by_branch_dead = (
                dead_df.groupby("Branch", as_index=False)["Current_Stock"]
                .sum()
                .sort_values("Current_Stock", ascending=False)
            )
            fig_dead_branch = px.bar(
                by_branch_dead,
                x="Branch",
                y="Current_Stock",
                title="Dead / Slow-moving Units by Branch",
                color_discrete_sequence=["#7c3aed"],
            )
            fig_dead_branch.update_layout(margin=dict(t=60, b=10, l=10, r=10), xaxis_tickangle=-35)
            st.plotly_chart(fig_dead_branch, use_container_width=True)

        st.dataframe(
            dead_df[
                [
                    "Branch",
                    "Brand",
                    "ItemGroup1",
                    "Model No",
                    "Current_Stock",
                    "Total_Sold",
                    "Monthly_Avg",
                    "Months_Cover",
                    "Status",
                ]
            ].sort_values("Current_Stock", ascending=False),
            use_container_width=True,
            height=350,
        )

    # ---- Branch Performance ----
    with tab_branch:
        branch_summary = (
            df.groupby("Branch", as_index=False)
            .agg(
                Total_Sold=("Total_Sold", "sum"),
                Clean_Monthly_Avg=("Monthly_Avg", "sum"),
                Current_Stock=("Current_Stock", "sum"),
                Stockouts=("Status", lambda s: (s == "Stockout").sum()),
                Dead_Stock=("Status", lambda s: (s == "Dead Stock").sum()),
            )
            .sort_values("Total_Sold", ascending=False)
        )
        branch_summary["Clean_Monthly_Avg"] = branch_summary["Clean_Monthly_Avg"].round(0).astype(int)

        fig_branch_sales = px.bar(
            branch_summary,
            x="Branch",
            y="Total_Sold",
            title="Total Units Sold by Branch",
            color="Total_Sold",
            color_continuous_scale="Teal",
        )
        fig_branch_sales.update_layout(margin=dict(t=60, b=10, l=10, r=10), xaxis_tickangle=-35)
        st.plotly_chart(fig_branch_sales, use_container_width=True)

        st.dataframe(branch_summary, use_container_width=True, height=350)
        st.download_button(
            "⬇️ Download Branch Performance Summary",
            data=to_excel_bytes({"Branch_Performance": branch_summary}),
            file_name=f"Branch_Performance_{datetime.now().strftime('%Y%m%d_%H%M')}.xlsx",
            mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        )

    # ---- Stock Aging ----
    with tab_aging:
        aging_df = df[(df["Monthly_Avg"] > 0) & (~df["Is_EOL"])].copy()
        aging_df["Months_Cover_Capped"] = aging_df["Months_Cover"].clip(upper=24)

        fig_hist = px.histogram(
            aging_df,
            x="Months_Cover_Capped",
            nbins=30,
            title="Distribution of Months of Cover (capped at 24 for readability)",
            color_discrete_sequence=["#0d9488"],
        )
        fig_hist.update_layout(margin=dict(t=60, b=10, l=10, r=10))
        st.plotly_chart(fig_hist, use_container_width=True)

        st.caption(
            "SKU-branches sitting far to the right are aging heavily relative to their own clean sales — "
            "good candidates for the Aged Stock Transfer module. EOL items are shown in the "
            "'EOL / Run-down' status instead."
        )

    # ---- Availability Gaps ----
    with tab_status_gaps:
        st.markdown("#### Active items with registered sales that aren't stocked in every branch")
        st.caption(
            "Filters by the 'Supplier Product Status' column on your Stocks sheet (e.g. Available / REG / New / "
            "Repl), then flags any of those items that have sold before but currently sit at zero stock in one "
            "or more branches. EOL / discontinued items are always left out."
        )

        known_statuses = sorted([s for s in df["Supplier_Status"].unique() if s])

        if not known_statuses:
            st.info(
                "No supplier product status could be found on any sheet (looked at the Stocks sheet, the Sales "
                "sheet and every other sheet, by header and by values). Columns seen on your Stocks sheet: "
                + ", ".join(str(c) for c in meta.get("stock_columns", []))
                + ". Type the exact status column name in the '⚙️ Month columns detected' box at the top and it will be used."
            )
        else:
            default_selected = [
                s for s in known_statuses if not df.loc[df["Supplier_Status"] == s, "Is_EOL"].any()
            ]
            selected_status = st.multiselect(
                "Include supplier statuses",
                known_statuses,
                default=default_selected if default_selected else known_statuses,
            )
            filtered = df[df["Supplier_Status"].isin(selected_status) & (~df["Is_EOL"])]

            if len(filtered) == 0:
                st.warning("No rows match the selected supplier status.")
            else:
                prod = filtered.groupby(
                    ["Product_Key", "Brand", "ItemGroup1", "Model No", "Supplier_Status"],
                    as_index=False,
                ).agg(
                    Total_Sold=("Total_Sold", "sum"),
                    Clean_Monthly_Avg=("Monthly_Avg", "sum"),
                    Branches_With_Stock=("Current_Stock", lambda s: int((s > 0).sum())),
                    Branches_Total=("Branch", "nunique"),
                )
                prod["Clean_Monthly_Avg"] = prod["Clean_Monthly_Avg"].round(0).astype(int)
                prod["Branches_Without_Stock"] = prod["Branches_Total"] - prod["Branches_With_Stock"]

                missing_map = (
                    filtered[filtered["Current_Stock"] <= 0]
                    .groupby("Product_Key")["Branch"]
                    .apply(lambda s: ", ".join(sorted(set(s))))
                    .rename("Branches_Missing_Stock")
                )
                prod = prod.merge(missing_map, on="Product_Key", how="left")
                prod["Branches_Missing_Stock"] = prod["Branches_Missing_Stock"].fillna("")

                gaps = prod[(prod["Total_Sold"] > 0) & (prod["Branches_Without_Stock"] > 0)].sort_values(
                    ["Branches_Without_Stock", "Clean_Monthly_Avg"], ascending=[False, False]
                )

                m1, m2, m3 = st.columns(3)
                m1.metric("Active SKUs Selected", f"{prod['Product_Key'].nunique():,}")
                m2.metric("SKUs With Coverage Gaps", f"{gaps['Product_Key'].nunique():,}")
                m3.metric("Branch-Slots Missing Stock", f"{int(gaps['Branches_Without_Stock'].sum()):,}")

                if len(gaps) == 0:
                    st.success("All selected active SKUs with sales history are stocked in every branch. 🎉")
                else:
                    fig_gap = px.bar(
                        gaps.head(20).sort_values("Branches_Without_Stock"),
                        x="Branches_Without_Stock",
                        y="Model No",
                        orientation="h",
                        color="Supplier_Status",
                        title="Top 20 Active SKUs Missing From The Most Branches",
                        hover_data=["Brand", "ItemGroup1", "Total_Sold", "Clean_Monthly_Avg"],
                    )
                    fig_gap.update_layout(margin=dict(t=60, b=10, l=10, r=10))
                    st.plotly_chart(fig_gap, use_container_width=True)

                    st.dataframe(
                        gaps[
                            [
                                "Brand",
                                "ItemGroup1",
                                "Model No",
                                "Supplier_Status",
                                "Clean_Monthly_Avg",
                                "Total_Sold",
                                "Branches_With_Stock",
                                "Branches_Without_Stock",
                                "Branches_Total",
                                "Branches_Missing_Stock",
                            ]
                        ],
                        use_container_width=True,
                        height=400,
                    )
                    st.download_button(
                        "⬇️ Download Availability Gaps Report",
                        data=to_excel_bytes({"Availability_Gaps": gaps}),
                        file_name=f"Availability_Gaps_{datetime.now().strftime('%Y%m%d_%H%M')}.xlsx",
                        mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    )

    # ---- Replenishment Monitor ----
    with tab_replenish:
        st.markdown("#### Branches that sold out and haven't been replenished")
        st.caption(
            "Flags branch-SKUs that are currently at zero stock but have a clean monthly demand (they sold "
            "through), while the same item is still available with stock in at least one other branch — "
            "a sign that branch isn't being replenished. EOL / discontinued items are excluded."
        )

        stock_by_product = df[df["Current_Stock"] > 0].groupby("Product_Key")["Branch"].nunique()
        candidates = df[(df["Current_Stock"] <= 0) & (df["Monthly_Avg"] > 0) & (~df["Is_EOL"])].copy()
        candidates = candidates[candidates["Product_Key"].isin(stock_by_product.index)]
        candidates = candidates.merge(
            stock_by_product.rename("Branches_With_Stock_Elsewhere"), on="Product_Key", how="left"
        )
        candidates["Monthly_Avg"] = candidates["Monthly_Avg"].round(0).astype(int)

        if len(candidates) == 0:
            st.success("No un-replenished, sold-out branch-SKUs detected. 🎉")
        else:
            candidates = candidates.sort_values(
                ["Monthly_Avg", "Branches_With_Stock_Elsewhere"], ascending=[False, False]
            )
            m1, m2 = st.columns(2)
            m1.metric("Sold-Out & Un-replenished Rows", f"{len(candidates):,}")
            m2.metric("Distinct SKUs Affected", f"{candidates['Product_Key'].nunique():,}")

            fig_replenish = px.bar(
                candidates.head(20).sort_values("Monthly_Avg"),
                x="Monthly_Avg",
                y="Model No",
                orientation="h",
                color="Branch",
                title="Top 20 Sold-Out, Un-replenished Branch-SKUs (by clean monthly sales)",
                hover_data=["Brand", "ItemGroup1", "Branches_With_Stock_Elsewhere"],
            )
            fig_replenish.update_layout(margin=dict(t=60, b=10, l=10, r=10))
            st.plotly_chart(fig_replenish, use_container_width=True)

            display_cols = [
                "Branch",
                "Brand",
                "ItemGroup1",
                "Model No",
                "Supplier_Status",
                "Monthly_Avg",
                "Total_Sold",
                "Branches_With_Stock_Elsewhere",
            ]
            st.dataframe(candidates[display_cols], use_container_width=True, height=400)
            st.download_button(
                "⬇️ Download Replenishment Monitor Report",
                data=to_excel_bytes({"Replenishment_Monitor": candidates[display_cols]}),
                file_name=f"Replenishment_Monitor_{datetime.now().strftime('%Y%m%d_%H%M')}.xlsx",
                mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            )

    # ---- Branch Coverage ----
    with tab_coverage:
        st.markdown("#### SKUs stocked in only a handful of branches")
        default_threshold = min(24, max(1, total_branches_all - 1))
        threshold = st.slider(
            f"Flag items stocked in fewer than N of your {total_branches_all} branches",
            1,
            total_branches_all,
            default_threshold,
        )

        coverage = df.groupby(
            ["Product_Key", "Brand", "ItemGroup1", "Model No", "Supplier_Status"],
            as_index=False,
        ).agg(
            Branches_With_Stock=("Current_Stock", lambda s: int((s > 0).sum())),
            Total_Units_In_Stock=("Current_Stock", "sum"),
            Total_Sold=("Total_Sold", "sum"),
        )
        holding = (
            df[df["Current_Stock"] > 0]
            .groupby("Product_Key")["Branch"]
            .apply(lambda s: ", ".join(sorted(set(s.astype(str)))))
            .rename("Branches_Holding_Stock")
        )
        coverage = coverage.merge(holding, on="Product_Key", how="left")
        coverage["Branches_Holding_Stock"] = coverage["Branches_Holding_Stock"].fillna("")
        coverage["Total_Units_In_Stock"] = coverage["Total_Units_In_Stock"].astype(int)
        coverage["Total_Branches"] = total_branches_all
        low_coverage = coverage[coverage["Branches_With_Stock"] < threshold].sort_values(
            "Branches_With_Stock", ascending=True
        )

        m1, m2, m3 = st.columns(3)
        m1.metric("Total SKUs", f"{coverage['Product_Key'].nunique():,}")
        m2.metric(f"SKUs Stocked in < {threshold} Branches", f"{len(low_coverage):,}")
        m3.metric("Total Branches in File", f"{total_branches_all}")

        st.caption(
            "**Branches_With_Stock** = how many branches currently hold at least 1 unit. "
            "**Total_Units_In_Stock** = sum of all units across those branches. "
            "If a model looks short, check **Branches_Holding_Stock** against your original sheet."
        )

        if len(low_coverage) == 0:
            st.success(f"Every SKU is stocked in at least {threshold} branches. 🎉")
        else:
            fig_cov = px.histogram(
                coverage,
                x="Branches_With_Stock",
                nbins=total_branches_all,
                title="How Many Branches Each SKU Is Stocked In (all products)",
                color_discrete_sequence=["#0d9488"],
            )
            fig_cov.add_vline(x=threshold, line_dash="dash", line_color="#dc2626")
            fig_cov.update_layout(margin=dict(t=60, b=10, l=10, r=10))
            st.plotly_chart(fig_cov, use_container_width=True)

            st.dataframe(
                low_coverage[
                    [
                        "Brand",
                        "ItemGroup1",
                        "Model No",
                        "Supplier_Status",
                        "Branches_With_Stock",
                        "Total_Units_In_Stock",
                        "Total_Branches",
                        "Total_Sold",
                        "Branches_Holding_Stock",
                    ]
                ],
                use_container_width=True,
                height=400,
            )
            st.download_button(
                "⬇️ Download Low Branch-Coverage Report",
                data=to_excel_bytes({"Low_Branch_Coverage": low_coverage}),
                file_name=f"Low_Branch_Coverage_{datetime.now().strftime('%Y%m%d_%H%M')}.xlsx",
                mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            )

    # ---- Demand Quality ----
    with tab_quality:
        st.markdown("#### How the clean monthly average was built")
        st.caption(
            "Stockout months (others still selling normally) and not-yet-listed months are excluded. Network-wide "
            "promo months are normalised to normal level. One-off bulk sales in a single branch are capped. "
            "EOL / discontinued items only lose their trailing zero months and are never flagged as stockouts."
        )
        q1, q2, q3, q4 = st.columns(4)
        q1.metric("Months of sales uploaded", f"{len(months)}")
        q2.metric("Rows with stockout months excluded", f"{int((df['Stockout_Months_Excluded'] > 0).sum()):,}")
        q3.metric("Rows with promo months normalised", f"{int((df['Promo_Months_Normalised'] > 0).sum()):,}")
        q4.metric("Rows with bulk sales capped", f"{int((df['Bulk_Months_Capped'] > 0).sum()):,}")

        fs = month_flag_summary(meta["flags"], months)
        fs_long = fs.melt(id_vars="Month", var_name="Adjustment", value_name="Branch-SKUs")
        fig_flags = px.bar(
            fs_long,
            x="Month",
            y="Branch-SKUs",
            color="Adjustment",
            barmode="group",
            title="Adjustments applied per month (count of branch-SKU cells)",
            category_orders={"Month": months},
        )
        fig_flags.update_layout(margin=dict(t=60, b=10, l=10, r=10))
        st.plotly_chart(fig_flags, use_container_width=True)

        top_c = (
            df.groupby(["Product_Key", "Model No"], as_index=False)
            .agg(Raw=("Raw_Monthly_Avg", "sum"), Clean=("Monthly_Avg", "sum"))
            .sort_values("Clean", ascending=False)
            .head(20)
        )
        top_long = top_c.melt(
            id_vars=["Product_Key", "Model No"],
            value_vars=["Raw", "Clean"],
            var_name="Average",
            value_name="Units / month",
        )
        fig_rc = px.bar(
            top_long,
            x="Model No",
            y="Units / month",
            color="Average",
            barmode="group",
            title="Top 20 items: raw average vs clean average (units / month)",
        )
        fig_rc.update_layout(margin=dict(t=60, b=10, l=10, r=10), xaxis_tickangle=-35)
        st.plotly_chart(fig_rc, use_container_width=True)

        adj = df[df["Adjustment_Note"] != ""].copy()
        adj["Change_%"] = np.where(
            adj["Raw_Monthly_Avg"] > 0,
            (adj["Monthly_Avg"] / adj["Raw_Monthly_Avg"] - 1) * 100,
            0,
        ).round(0)
        adj = adj.sort_values("Change_%", key=lambda s: s.abs(), ascending=False)
        st.markdown("#### Items where the adjustment changed the average the most")
        st.dataframe(
            adj[
                [
                    "Branch",
                    "Model No",
                    "Supplier_Status",
                    "Raw_Monthly_Avg",
                    "Monthly_Avg",
                    "Change_%",
                    "Months_Used",
                    "Confidence",
                    "Adjustment_Note",
                ]
            ].round(2),
            use_container_width=True,
            height=400,
        )
        st.download_button(
            "⬇️ Download Sales Sheet With Clean Monthly Average (+ month-by-month flags)",
            data=build_enriched_sales_excel(meta),
            file_name=f"Sales_With_Clean_Avg_{datetime.now().strftime('%Y%m%d_%H%M')}.xlsx",
            mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        )

    # ---- Order & Replenish ----
    with tab_plan:
        st.markdown("#### What to order and replenish, per branch")
        st.caption(
            "Built from each item's clean monthly average and current stock. Shortages are filled first by moving "
            "excess stock from other branches; only the remainder is ordered. EOL / discontinued items are never "
            "ordered and NEW listings are never moved out."
        )
        c1, c2, c3, c4, c5 = st.columns(5)
        lead = c1.number_input("Supplier lead time (days)", 0, 180, 14, key="plan_lead")
        safety = c2.number_input("Safety days", 0, 90, 7, key="plan_safety")
        review = c3.number_input("Order cycle (days)", 1, 120, 30, key="plan_review")
        maxcov = c4.number_input("Excess above (months of cover)", 1.0, 24.0, 4.0, step=0.5, key="plan_maxcov")
        mindisp = c5.number_input("Min display qty (selling items)", 0, 5, 1, key="plan_mindisp")

        plan, transfers_df, plan_summary = plan_replenishment(df, lead, safety, review, maxcov, mindisp)

        if len(plan) == 0:
            st.success("Nothing to order or move with these settings. 🎉")
        else:
            sel = st.selectbox(
                "Branch",
                ["All branches"] + sorted(plan["Branch"].unique()),
                key="plan_branch",
            )
            view = plan if sel == "All branches" else plan[plan["Branch"] == sel]
            tview = (
                transfers_df
                if sel == "All branches"
                else transfers_df[
                    (transfers_df["From Branch"] == sel) | (transfers_df["To Branch"] == sel)
                ]
            )

            m1, m2, m3, m4 = st.columns(4)
            m1.metric("Lines needing action", f"{len(view):,}")
            m2.metric("Units to ORDER", f"{int(view['ORDER_QTY'].sum()):,}")
            m3.metric("Units to TRANSFER", f"{int(view['Transfer_In'].sum()):,}")
            m4.metric("Critical (out of stock, selling)", f"{int((view['Priority'] == '1-CRITICAL').sum()):,}")

            chart_df = (
                plan_summary.head(25)
                .melt(
                    id_vars="Branch",
                    value_vars=["Order_Units", "Transfer_In_Units"],
                    var_name="Type",
                    value_name="Units",
                )
            )
            fig_plan = px.bar(
                chart_df,
                x="Branch",
                y="Units",
                color="Type",
                barmode="group",
                title="Units to order vs transfer in, by branch (top 25 by order units)",
            )
            fig_plan.update_layout(margin=dict(t=60, b=10, l=10, r=10), xaxis_tickangle=-35)
            st.plotly_chart(fig_plan, use_container_width=True)

            st.markdown("##### 🛒 Order list")
            st.dataframe(
                view[view["ORDER_QTY"] > 0][
                    [
                        "Branch",
                        "Brand",
                        "ItemGroup1",
                        "Model No",
                        "Supplier_Status",
                        "Clean_Monthly_Avg",
                        "Current_Stock",
                        "Reorder_Point",
                        "Target_Stock",
                        "Transfer_In",
                        "ORDER_QTY",
                        "Priority",
                    ]
                ],
                use_container_width=True,
                height=300,
            )
            st.markdown("##### 🔁 Transfers (move excess stock to branches that need it)")
            st.dataframe(tview, use_container_width=True, height=250)
            st.markdown("##### 📋 Full plan")
            st.dataframe(view, use_container_width=True, height=350)
            st.markdown("##### 🏬 Branch summary")
            st.dataframe(plan_summary, use_container_width=True, height=250)

            d1, d2 = st.columns(2)
            d1.download_button(
                "⬇️ Download Order & Replenish Plan (all branches)",
                data=to_excel_bytes(
                    {
                        "Orders": plan[plan["ORDER_QTY"] > 0],
                        "Transfers": transfers_df,
                        "Full_Plan": plan,
                        "Branch_Summary": plan_summary,
                    }
                ),
                file_name=f"Order_Replenish_Plan_{datetime.now().strftime('%Y%m%d_%H%M')}.xlsx",
                mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            )
            d2.download_button(
                "⬇️ Download One Sheet Per Branch",
                data=build_branch_order_book(plan, transfers_df, plan_summary),
                file_name=f"Branch_Order_Sheets_{datetime.now().strftime('%Y%m%d_%H%M')}.xlsx",
                mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            )


# -------------------------------------------------
# MODULE 5: Aged Stock Transfer
# -------------------------------------------------
def aged_stock_transfer():
    module_header(
        "🕰️📦 Aged Stock Transfer",
        "Redeploys aged stock from slow branches to branches with strong, consistent sell-out — regardless of item group",
        "aged_back"
    )
    uploaded = require_workbook()
    if uploaded is None:
        return
    df, error = cached_load(uploaded.getvalue())
    if error:
        st.error(error)
        return
    df = compute_status(df)

    st.markdown("### Aging & Priority Settings")
    col_a, col_b, col_c = st.columns(3)
    with col_a:
        months_cover_threshold = st.slider(
            "Treat stock as 'aged' when Months of Cover ≥", 1.0, 12.0, 3.0, 0.5,
            help="A branch's stock for a product is considered aged if it would take this many months (or more) to sell through at that branch's own average pace."
        )
    with col_b:
        include_dead_as_aged = st.checkbox("Also treat zero-sales (dead) stock as aged", value=True)
    with col_c:
        min_keep = st.number_input("Minimum units a donor branch must keep", 0, 5, 1)

    st.caption(
        "Receivers are ranked purely by their own average monthly sell-out — a branch with strong sales but "
        "**zero current stock** is prioritized as a receiver ahead of everyone else, no matter whether the "
        "item is LDA, SDA or MDA. Multiple zero-stock receivers for the same model are filled in rank order."
    )

    # ---- Identify aged stock (potential donors) ----
    is_aged = df["Months_Cover"] >= months_cover_threshold
    if include_dead_as_aged:
        is_aged = is_aged | (df["Status"] == "Dead Stock")
    df["Is_Aged"] = is_aged & (df["Current_Stock"] > min_keep)

    transfers = []

    for product, group in df.groupby("Product_Key"):
        # All genuine zero-stock receivers for this product, ranked by sales strength
        receivers = (
            group[
                (group["Current_Stock"] <= 0) &
                (group["Monthly_Avg"] > 0)
            ]
            .sort_values("Monthly_Avg", ascending=False)
            .copy()
        )
        if receivers.empty:
            continue

        receiver_branches = set(receivers["Branch"])

        # Donors = aged stock, not already in the receiver list, weakest sales first
        donors = (
            group[
                (group["Is_Aged"]) &
                (~group["Branch"].isin(receiver_branches))
            ]
            .sort_values("Monthly_Avg", ascending=True)
            .copy()
        )
        if donors.empty:
            continue

        donors["Available"] = (donors["Current_Stock"] - min_keep).clip(lower=0)

        # Walk receivers in priority order; each can pull from any remaining donor stock
        for _, rec in receivers.iterrows():
            needed = max(2, int(math.ceil(rec["Monthly_Avg"] * 2)))
            remaining = needed

            for idx in donors.index:
                if remaining <= 0:
                    break
                can_give = donors.at[idx, "Available"]
                if can_give <= 0:
                    continue

                give = min(remaining, can_give)
                if give > 0:
                    transfers.append({
                        "Receiver Branch": rec["Branch"],
                        "Brand": rec.get("Brand", ""),
                        "ItemGroup1": rec.get("ItemGroup1", ""),
                        "Model No": rec.get("Model No", ""),
                        "Receiver Monthly Avg Sales": round(float(rec["Monthly_Avg"]), 2),
                        "Receiver Current Stock": int(rec["Current_Stock"]),
                        "Donor Branch": donors.at[idx, "Branch"],
                        "Donor Months Cover (aged)": (
                            round(float(donors.at[idx, "Months_Cover"]), 1)
                            if donors.at[idx, "Months_Cover"] != 999
                            else "Never sold"
                        ),
                        "Suggested Transfer Qty": int(give),
                    })
                    donors.at[idx, "Available"] -= give
                    remaining -= give

    report = pd.DataFrame(transfers)
    if report.empty:
        st.warning("No aged-stock transfers available with current settings. Try lowering the Months of Cover threshold.")
        return

    # Global ranking still prioritises strongest receivers first
    report = (
        report
        .sort_values(
            by=["Receiver Monthly Avg Sales", "Suggested Transfer Qty"],
            ascending=[False, False]
        )
        .reset_index(drop=True)
    )
    report.insert(0, "Priority Rank", report.index + 1)

    st.success(
        f"**{len(report)}** aged-stock transfer recommendations • "
        f"Total units to move: **{report['Suggested Transfer Qty'].sum()}**"
    )

    top_receivers = (
        report
        .groupby("Receiver Branch", as_index=False)["Suggested Transfer Qty"]
        .sum()
        .sort_values("Suggested Transfer Qty", ascending=False)
    )
    fig = px.bar(
        top_receivers,
        x="Receiver Branch",
        y="Suggested Transfer Qty",
        title="Aged Stock Units Recommended to Receive, by Branch",
        color_discrete_sequence=["#d97706"],
    )
    fig.update_layout(margin=dict(t=60, b=10, l=10, r=10), xaxis_tickangle=-35)
    st.plotly_chart(fig, use_container_width=True)

    st.dataframe(report, use_container_width=True, height=480)

    st.download_button(
        "⬇️ Download Aged Stock Transfer Report",
        data=to_excel_bytes({"Aged_Stock_Transfers": report}),
        file_name=f"Aged_Stock_Transfers_{datetime.now().strftime('%Y%m%d_%H%M')}.xlsx",
        mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        use_container_width=True,
    )


# -------------------------------------------------
# MODULE 6: Per Branch Transfer
# -------------------------------------------------
def _normalise_transfer_columns(frame, quantity_candidates=None):
    """Normalise product/branch/quantity columns, supporting the supplied workbook layouts."""
    frame = frame.copy()
    frame.columns = [str(c).strip() for c in frame.columns]
    lookup = {str(c).strip().lower(): c for c in frame.columns}

    def find_col(candidates, contains=None):
        for candidate in candidates:
            if candidate in lookup:
                return lookup[candidate]
        if contains:
            for low, original in lookup.items():
                if contains in low:
                    return original
        return None

    brand = find_col(["brand"], "brand")
    group = find_col(["item group", "itemgroup1", "item group1", "item_group"], "group")
    model = find_col(["model", "model no", "model number", "sku"], "model")
    # Sales sheet uses "3months sales Qty"; prefer it over monthly average or month columns.
    qty = None
    if quantity_candidates:
        qty = find_col(quantity_candidates)
    if qty is None:
        qty = find_col(["quantity", "qty", "units", "total sold", "sales quantity"], "quantity")
    branch = find_col(["branch", "branch name", "showroom", "outlet", "store"], "branch")

    if not brand or not model or not qty:
        raise ValueError(
            "Each data sheet must contain Brand, Model (or Model No), and Quantity columns. "
            f"Columns found: {list(frame.columns)}"
        )

    rename = {brand: "Brand", model: "Model No", qty: "Quantity"}
    if group:
        rename[group] = "ItemGroup1"
    if branch:
        rename[branch] = "Branch"
    frame = frame.rename(columns=rename)

    if "ItemGroup1" not in frame.columns:
        frame["ItemGroup1"] = ""

    for col in ["Brand", "ItemGroup1", "Model No"]:
        frame[col] = frame[col].fillna("").astype(str).str.strip()
    frame["Quantity"] = pd.to_numeric(frame["Quantity"].replace(r"^\s*-\s*$", 0, regex=True), errors="coerce").fillna(0).clip(lower=0)
    frame["Product_Key"] = (
        frame["Brand"].str.upper() + " | " +
        frame["ItemGroup1"].str.upper() + " | " +
        frame["Model No"].str.upper()
    )
    if "Branch" in frame.columns:
        frame["Branch"] = frame["Branch"].fillna("").astype(str).str.strip()
    return frame


def _pick_sheet(excel_file, keywords, fallback_index):
    for sheet in excel_file.sheet_names:
        if any(word in sheet.lower() for word in keywords):
            return sheet
    return excel_file.sheet_names[fallback_index] if len(excel_file.sheet_names) > fallback_index else None


def per_branch_transfer():
    module_header(
        "🔄 Per Branch Transfer",
        "Identify non-selling donor stock and allocate it to zero-stock branches with the strongest 3-month sales",
        "branch_transfer_back"
    )

    uploaded = shared_workbook_with_sheet("donor")
    if uploaded is not None:
        st.success("Using the workbook from the sidebar (Donor sheet found).")
    else:
        if get_workbook() is not None:
            st.info("The sidebar workbook has no Donor sheet. Upload the 3-sheet workbook (Donor, Stocks, Sales) here.")
        uploaded = st.file_uploader(
            "Upload one Excel workbook with 3 sheets: Donor, Stocks, and Sales",
            type=["xlsx", "xls"],
            key="branch_transfer_upload"
        )
    if uploaded is None:
        st.info(
            "Expected data: a Donor sheet with donor branch + quantities, a Stocks sheet showing "
            "current stock by branch, and a Sales sheet with branch-level units sold over the last 3 months."
        )
        st.caption(
            "Donor sheet: Brand, ItemGroup1, Model No, Quantity (select the donor branch in the app). "
            "Sales sheet: Branch, ItemGroup1, ModelNo, Brand, and 3months sales Qty. "
            "Stocks sheet: Brand, ItemGroup1, Model No, plus one quantity column per branch. Dashes and blanks count as zero."
        )
        return

    try:
        xlsx = pd.ExcelFile(uploaded)
        if len(xlsx.sheet_names) < 3:
            st.error("The workbook must contain at least 3 sheets: Donor, Stocks, and Sales.")
            return

        donor_sheet = _pick_sheet(xlsx, ["donor"], 0)
        stock_sheet = _pick_sheet(xlsx, ["stock", "inventory"], 1)
        sales_sheet = _pick_sheet(xlsx, ["sales", "sale"], 2)

        donor_raw = pd.read_excel(xlsx, sheet_name=donor_sheet)
        stock_raw = pd.read_excel(xlsx, sheet_name=stock_sheet)
        sales_raw = pd.read_excel(xlsx, sheet_name=sales_sheet)

        donor_df = _normalise_transfer_columns(donor_raw)
        sales_df = _normalise_transfer_columns(
            sales_raw,
            quantity_candidates=[
                "3months sales qty", "3 months sales qty", "3-month sales qty",
                "3 month sales qty", "3months sales quantity", "three months sales qty",
                "quantity", "qty"
            ]
        )

        # Stocks can be either long format (Branch, Quantity) or wide format (branch names as columns).
        stock_cols_low = {str(c).strip().lower(): c for c in stock_raw.columns}
        branch_col = next(
            (stock_cols_low[k] for k in stock_cols_low
             if k in ["branch", "branch name", "showroom", "outlet", "store"]),
            None
        )
        if branch_col:
            stock_df = _normalise_transfer_columns(stock_raw)
            if "Branch" not in stock_df.columns:
                raise ValueError("The Stocks sheet in long format needs a Branch column.")
            stock_long = stock_df[["Brand", "ItemGroup1", "Model No", "Product_Key", "Branch", "Quantity"]].copy()
        else:
            # Wide format: Brand / Item group / Model plus one stock column per branch.
            id_brand = next((stock_cols_low[k] for k in stock_cols_low if "brand" in k), None)
            id_group = next((stock_cols_low[k] for k in stock_cols_low if "group" in k), None)
            id_model = next((stock_cols_low[k] for k in stock_cols_low if "model" in k or k == "sku"), None)
            if not id_brand or not id_model:
                raise ValueError("Stocks sheet needs Brand, Model, and branch stock columns.")
            id_cols = [id_brand, id_model] + ([id_group] if id_group else [])
            branch_columns = [
                c for c in stock_raw.columns
                if c not in id_cols
                and "total" not in str(c).lower()
                and not str(c).lower().startswith("unnamed")
            ]
            if not branch_columns:
                raise ValueError("No branch stock columns were detected in the Stocks sheet.")
            wide = stock_raw.rename(columns={id_brand: "Brand", id_model: "Model No"})
            if id_group:
                wide = wide.rename(columns={id_group: "ItemGroup1"})
            else:
                wide["ItemGroup1"] = ""
            for col in ["Brand", "ItemGroup1", "Model No"]:
                wide[col] = wide[col].fillna("").astype(str).str.strip()
            wide["Product_Key"] = (
                wide["Brand"].str.upper() + " | " +
                wide["ItemGroup1"].str.upper() + " | " +
                wide["Model No"].str.upper()
            )
            stock_long = wide.melt(
                id_vars=["Brand", "ItemGroup1", "Model No", "Product_Key"],
                value_vars=branch_columns, var_name="Branch", value_name="Quantity"
            )
            stock_long["Quantity"] = pd.to_numeric(stock_long["Quantity"].replace(r"^\s*-\s*$", 0, regex=True), errors="coerce").fillna(0).clip(lower=0)
            stock_long["Branch"] = stock_long["Branch"].astype(str).str.strip()

        if "Branch" not in donor_df.columns:
            donor_branches = sorted(stock_long["Branch"].dropna().astype(str).unique().tolist())
            if not donor_branches:
                st.error("Could not identify branches. Add a Branch column to the Donor sheet.")
                return
            selected_donor = st.selectbox("Select the donor branch for the uploaded donor list", donor_branches)
            donor_df["Branch"] = selected_donor

        if "Branch" not in sales_df.columns:
            st.error("The Sales sheet must include a Branch column so sales can be compared branch by branch.")
            return

        # Combine duplicate product/branch rows safely.
        donor_df = donor_df.groupby(
            ["Product_Key", "Brand", "ItemGroup1", "Model No", "Branch"], as_index=False
        )["Quantity"].sum()
        stock_long = stock_long.groupby(
            ["Product_Key", "Brand", "ItemGroup1", "Model No", "Branch"], as_index=False
        )["Quantity"].sum()
        sales_df = sales_df.groupby(
            ["Product_Key", "Brand", "ItemGroup1", "Model No", "Branch"], as_index=False
        )["Quantity"].sum()

        # If there is no explicit donor branch in the donor sheet, the selected branch is applied above.
        donor_branches = sorted(donor_df["Branch"].dropna().astype(str).unique().tolist())
        if len(donor_branches) > 1:
            donor_branch = st.selectbox("Donor branch to analyse", donor_branches, key="donor_branch_select")
            donor_df = donor_df[donor_df["Branch"] == donor_branch].copy()
        else:
            donor_branch = donor_branches[0]

        sales_lookup = sales_df.set_index(["Product_Key", "Branch"])["Quantity"].to_dict()
        stock_lookup = stock_long.set_index(["Product_Key", "Branch"])["Quantity"].to_dict()
        product_info = donor_df.drop_duplicates("Product_Key").set_index("Product_Key")[
            ["Brand", "ItemGroup1", "Model No"]
        ].to_dict("index")

        # Donor candidates: stock exists at donor branch but sales over the last 3 months are zero.
        donor_candidates = []
        for _, row in donor_df.iterrows():
            key = row["Product_Key"]
            branch = str(row["Branch"])
            donor_qty = float(row["Quantity"])
            donor_sales = float(sales_lookup.get((key, branch), 0))
            current_donor_stock = float(stock_lookup.get((key, branch), donor_qty))
            available = min(donor_qty, current_donor_stock)
            if donor_sales <= 0 and available > 0:
                donor_candidates.append({
                    "Product_Key": key, "Brand": row["Brand"], "ItemGroup1": row["ItemGroup1"],
                    "Model No": row["Model No"], "Donor Branch": branch,
                    "Donor Current Stock": int(current_donor_stock),
                    "Donor Qty Listed": int(donor_qty), "Donor Sales (3M)": donor_sales,
                    "Available to Transfer": int(available)
                })

        if not donor_candidates:
            st.warning(
                "No donor candidates found. A donor candidate must have positive quantity in the Donor sheet "
                "and zero sales in the Sales sheet for that donor branch."
            )
            return

        candidates_df = pd.DataFrame(donor_candidates)
        transfers = []
        # Each available donor unit is assigned to a distinct zero-stock receiver, ranked by sales.
        for _, donor in candidates_df.iterrows():
            key = donor["Product_Key"]
            receiver_sales = sales_df[
                (sales_df["Product_Key"] == key) &
                (sales_df["Quantity"] > 1) &
                (sales_df["Branch"] != donor["Donor Branch"])
            ].copy()
            if receiver_sales.empty:
                continue

            receiver_sales["Current Stock"] = receiver_sales["Branch"].map(
                lambda b: stock_lookup.get((key, str(b)), 0)
            )
            receivers = receiver_sales[receiver_sales["Current Stock"] <= 0].sort_values(
                "Quantity", ascending=False
            )
            if receivers.empty:
                continue

            units_available = int(donor["Available to Transfer"])
            # Avoid sending multiple pieces to the same receiver for this SKU from this donor.
            for _, receiver in receivers.head(units_available).iterrows():
                transfers.append({
                    "Priority Rank": 0,
                    "Brand": donor["Brand"],
                    "ItemGroup1": donor["ItemGroup1"],
                    "Model No": donor["Model No"],
                    "Donor Branch": donor["Donor Branch"],
                    "Donor Current Stock": donor["Donor Current Stock"],
                    "Donor Sales (3M)": int(donor["Donor Sales (3M)"]),
                    "Receiver Branch": receiver["Branch"],
                    "Receiver Current Stock": int(receiver["Current Stock"]),
                    "Receiver Sales (3M)": int(receiver["Quantity"]),
                    "Suggested Transfer Qty": 1
                })

        report = pd.DataFrame(transfers)
        if report.empty:
            st.warning(
                "No transfer matches found. The module requires a non-selling donor SKU and at least one other "
                "branch with zero stock and more than 1 unit sold over the last 3 months."
            )
            st.dataframe(candidates_df.drop(columns=["Product_Key"]), use_container_width=True)
            st.download_button(
                "⬇️ Download Donor Non-Sellers",
                data=to_excel_bytes({"Donor_Non_Sellers": candidates_df.drop(columns=["Product_Key"])}),
                file_name=f"Donor_Non_Sellers_{datetime.now().strftime('%Y%m%d_%H%M')}.xlsx",
                mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
            )
            return

        report = report.sort_values(
            ["Receiver Sales (3M)", "Brand", "ItemGroup1", "Model No"],
            ascending=[False, True, True, True]
        ).reset_index(drop=True)
        report["Priority Rank"] = report.index + 1
        cols = [
            "Priority Rank", "Brand", "ItemGroup1", "Model No", "Donor Branch",
            "Donor Current Stock", "Donor Sales (3M)", "Receiver Branch",
            "Receiver Current Stock", "Receiver Sales (3M)", "Suggested Transfer Qty"
        ]
        report = report[cols]

        k1, k2, k3 = st.columns(3)
        k1.metric("Donor Non-Seller SKUs", f"{candidates_df['Product_Key'].nunique():,}")
        k2.metric("Recommended Transfers", f"{len(report):,}")
        k3.metric("Total Units to Transfer", f"{int(report['Suggested Transfer Qty'].sum()):,}")

        st.markdown("#### Transfer Recommendations")
        st.caption(
            "Priority is based on the receiving branch's 3-month sales for that exact SKU. "
            "Only zero-stock receivers with sales greater than one unit qualify. Each receiver gets one unit "
            "per donor SKU; additional donor units are offered to the next-best-selling eligible receiver."
        )
        st.dataframe(report, use_container_width=True, height=480)
        st.markdown("#### Donor Non-Sellers")
        st.dataframe(candidates_df.drop(columns=["Product_Key"]), use_container_width=True, height=300)

        st.download_button(
            "⬇️ Download Per Branch Transfer Report",
            data=to_excel_bytes({
                "Transfer_Recommendations": report,
                "Donor_Non_Sellers": candidates_df.drop(columns=["Product_Key"])
            }),
            file_name=f"Per_Branch_Transfer_{datetime.now().strftime('%Y%m%d_%H%M')}.xlsx",
            mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            use_container_width=True
        )

    except Exception as exc:
        st.error(f"Could not process the workbook: {exc}")


# -------------------------------------------------
# Recognise the original multi-branch Sales + Stocks workbook
# -------------------------------------------------
def looks_like_multibranch(fbytes, fname):
    """True for the original format: Stocks sheet with one column per branch + Sales sheet with a Branch column."""
    if fname.lower().endswith(".csv"):
        return False
    sheets = se.list_sheets(fbytes, fname)
    sales_sheet = next((x for x in sheets if "sales" in x.lower()), None)
    stock_sheet = next((x for x in sheets if "stock" in x.lower()), None)
    if not sales_sheet or not stock_sheet:
        return False
    try:
        st_cols = [str(c).lower().strip() for c in pd.read_excel(BytesIO(fbytes), sheet_name=stock_sheet, nrows=3).columns]
        sa_cols = [str(c).lower().strip() for c in pd.read_excel(BytesIO(fbytes), sheet_name=sales_sheet, nrows=3).columns]
    except Exception:
        return False
    has = lambda cols, w: any(w in c for c in cols)
    id_words = ["brand", "model", "group", "status", "warehouse", "display", "total"]
    branch_cols = [c for c in st_cols if not any(w in c for w in id_words) and not c.startswith("unnamed")]
    branch_aliases = ["branch", "banch", "brnch", "brnach", "showroom", "outlet", "store"]
    stock_ok = has(st_cols, "brand") and has(st_cols, "model") and len(branch_cols) >= 3
    sales_ok = has(sa_cols, "brand") and has(sa_cols, "model") and any(a in c for c in sa_cols for a in branch_aliases)
    return stock_ok and sales_ok


def maybe_switch_to_multibranch():
    """If the uploaded file is in the multi-branch format, use the multi-branch modules (once per file)."""
    wb = get_workbook()
    if wb is None or st.session_state.get("business_type") == "multibranch":
        return
    fbytes, fname = wb.getvalue(), wb.name
    sig = _file_sig(fbytes, fname)
    if st.session_state.get("mb_checked_sig") == sig:
        return
    st.session_state.mb_checked_sig = sig
    if looks_like_multibranch(fbytes, fname):
        set_business("multibranch")
        st.session_state.mb_notice = True


def remember_business_type():
    """Restore the business type from the page link (?biz=...) after logging in again."""
    if st.session_state.get("business_type") is not None:
        return
    try:
        bt = st.query_params.get("biz")
    except Exception:
        bt = None
    if bt in se.BUSINESS_PROFILES:
        set_business(bt)


# -------------------------------------------------
# Router
# -------------------------------------------------
PAGES = {
    "home": home_page,
    "upload_map": sme_upload_page,
    "dashboard": sme_dashboard_page,
    "reorder": sme_reorder_page,
    "dead": sme_dead_page,
    "expiry": sme_expiry_page,
    "transfer": transfer_hub,
    "health": stock_health,
    "lpo": smart_lpo,
    "analysis": data_analysis,
    "aged": aged_stock_transfer,
    "branch_transfer": per_branch_transfer,
    "account": account_page,
}

if not st.session_state.authenticated:
    login_page()
else:
    remember_business_type()
    init_sme_settings()
    maybe_switch_to_multibranch()
    render_sidebar()
    if st.session_state.get("business_type") is None or st.session_state.get("choose_business"):
        business_setup_page()
    else:
        if st.session_state.get("business_type") != "multibranch":
            sme_auto_build()
        PAGES.get(st.session_state.nav, home_page)()
