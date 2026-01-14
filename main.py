# main.py (PATCH v12) — Channel lookup uploader + Internal dataset optional + Required-file guard UI/API
# =======================================================================================================
# You requested:
# 1) Engine reads program by channel using lookup "Data Channel by SUB" + data penjualan.
# 2) Add uploader for:
#    - Data Channel by SUB (required)
#    - Dataset Diskon Internal (optional)
# 3) If user doesn't upload Data Penjualan / Dataset Diskon Pabrik / Data Channel:
#    - block validate
#    - show message box: "Data Penjualan masih kosong tuh, upload dulu dong adiks-adiks/kakaks-kakaks"
#    (We'll use the same message for any missing required file to keep UX simple; details shown in UI text.)
# 4) Dataset Diskon Internal may be empty/missing (allow validate anyway).
#
# Notes:
# - This patch keeps v11 "Program Lock for DISC_PCT (match MDSTRING)" + v9 satpam trigger-unit.
# - Internal dataset is loaded (if provided) but NOT applied to expected yet (as per your earlier request).
#   We keep it ready for next patch to move TanpaTuan -> Internal.
#
# Run:
#   python -m uvicorn main:app --reload --port 8000

from fastapi import FastAPI, UploadFile, File
from fastapi.responses import HTMLResponse, FileResponse, JSONResponse
import pandas as pd
import io, os, re, uuid, json, math
import traceback
from typing import List, Dict, Tuple, Optional, Set

PATCH_VERSION = "v15"
PATCH_TITLE = "Channel lookup required + internal discount engine (expected internal + allocation)"

REQUIRED_MISSING_MSG = "Data Penjualan masih kosong tuh, upload dulu dong adiks-adiks/kakaks-kakaks"

PATCH_NOTES_HTML = r"""
<div class="rounded-2xl bg-white border border-slate-200 shadow-lg overflow-hidden">
  <div class="p-5 border-b border-slate-200">
    <div class="flex items-start justify-between gap-3">
      <div>
        <div class="text-xs uppercase tracking-widest text-slate-500">Patch Notes</div>
        <div class="text-lg font-semibold text-slate-900">PATCH v15</div>
        <div class="mt-1 text-sm text-slate-600">Channel lookup + hitung diskon Internal (Expected_Internal + FixClaim_Internal).</div>
      </div>
      <div class="shrink-0 rounded-xl px-3 py-2 bg-[#0B1B3A] text-white text-xs font-semibold">
        Engine + UI
      </div>
    </div>
  </div>

  <div class="p-5 space-y-4">
    <div class="rounded-xl bg-slate-50 border border-slate-200 p-4">
      <div class="text-sm font-semibold text-slate-900">Yang berubah di v15</div>
      <ul class="mt-2 text-sm text-slate-700 list-disc pl-5 space-y-1">
        <li><b>Internal aktif</b>: jika dataset diskon internal diupload, engine akan hitung <code>Expected_Internal</code>.</li>
        <li><b>Alokasi claim</b>: Actual discount mengikuti urutan diskon di <code>MDSTRING</code> untuk
          menentukan porsi <code>FixClaim_Pabrik</code> / <code>FixClaim_Internal</code>; sisanya <code>TanpaTuan</code>.
        </li>
        <li><b>Rule internal</b>: match by <code>CHANNEL</code> (hasil lookup SUB), optional by <code>SUB</code> dan <code>KODE_BARANG</code>, tier by <code>MIN_GROSS/MAX_GROSS</code>.</li>
        <li>Dataset internal tetap optional (kalau kosong, Expected_Internal=0).</li>
      </ul>
    </div>
  </div>
</div>
"""

app = FastAPI(title="Discount Validator API", version=f"PATCH-{PATCH_VERSION}")

# ---------------------------
# Helpers
# ---------------------------
def s(x) -> str:
    if pd.isna(x):
        return ""
    return str(x).strip()

def norm(x) -> str:
    return s(x).upper()

def ensure_col(df: pd.DataFrame, col: str, default):
    if col not in df.columns:
        df[col] = default
    return df

def to_float_series(df: pd.DataFrame, cols: List[str]):
    for c in cols:
        df[c] = pd.to_numeric(df[c], errors="coerce").fillna(0.0)
    return df

def parse_number_id(x) -> float:
    if x is None or (isinstance(x, float) and pd.isna(x)):
        return 0.0
    if isinstance(x, (int, float)) and not pd.isna(x):
        return float(x)

    t = str(x).strip()
    if t == "":
        return 0.0

    t = re.sub(r"[^0-9\.\,\-]", "", t)

    # Both '.' and ',' => EU style "1.234,56"
    if "." in t and "," in t:
        t2 = t.replace(".", "").replace(",", ".")
        try:
            return float(t2)
        except:
            return 0.0

    # Only comma
    if "," in t and "." not in t:
        parts = t.split(",")
        if len(parts) == 2 and len(parts[1]) in (1, 2):
            t2 = t.replace(",", ".")
        else:
            t2 = t.replace(",", "")
        try:
            return float(t2)
        except:
            return 0.0

    # Only dot
    if "." in t and "," not in t:
        groups = t.split(".")
        if len(groups) >= 2 and all(g.isdigit() for g in groups if g != ""):
            if len(groups[-1]) == 3:
                t2 = "".join(groups)
                try:
                    return float(t2)
                except:
                    return 0.0
        try:
            return float(t)
        except:
            return 0.0

    try:
        return float(t)
    except:
        return 0.0

def packaging_to_int(packaging: str) -> int:
    packaging = s(packaging).upper()
    m = re.search(r"(\d+)", packaging)
    return int(m.group(1)) if m else 1

def qty_in_unit(row: pd.Series, unit: str) -> float:
    unit = norm(unit)
    qty = float(row.get("QTY", 0) or 0.0)
    qtypcs = float(row.get("QTYPCS", 0) or 0.0)
    u = norm(row.get("UNIT", ""))
    pack = packaging_to_int(row.get("PACKAGING", "")) or 1

    if unit == "PCS":
        if qtypcs > 0:
            return qtypcs
        if u in ["CTN", "KRT"]:
            return qty * float(pack)
        return qty

    if unit in ["CTN", "KRT"]:
        if u in ["CTN", "KRT"]:
            return qty
        pcs = qtypcs if qtypcs > 0 else qty
        return float(pcs) / float(pack)

    return qty

def parse_pct_chain(value: str) -> List[float]:
    value = s(value)
    if not value:
        return []
    parts = re.split(r"\s*\+\s*", value.replace("%", ""))
    out: List[float] = []
    for p in parts:
        p = p.strip()
        if not p:
            continue
        try:
            out.append(float(p))
        except:
            pass
    return out

def parse_mdstring_pct(md: str) -> List[float]:
    md = s(md)
    if not md:
        return []
    nums = re.findall(r"(-?\d+(?:\.\d+)?)\s*%", md)
    if not nums:
        return parse_pct_chain(md)
    out = []
    for n in nums:
        try:
            out.append(float(n))
        except:
            pass
    return out

def normalize_pct_list(pcts) -> List[float]:
    if pcts is None:
        return []
    if isinstance(pcts, str):
        raw = parse_pct_chain(pcts)
    elif isinstance(pcts, (list, tuple, set)):
        raw = list(pcts)
    else:
        raw = [pcts]
    out: List[float] = []
    for p in raw:
        try:
            f = float(p)
        except:
            continue
        if abs(f) < 1e-9:
            continue
        out.append(round(f, 4))
    return out

def allocate_claim_by_mdstring(
    gross_amount: float,
    actual_discount: float,
    mdstring: str,
    rp_pabrik: float,
    pct_pabrik,
    pct_internal,
) -> Optional[Tuple[float, float, float]]:
    actual = float(actual_discount or 0.0)
    rp = float(rp_pabrik or 0.0)
    if actual <= 0:
        return (0.0, 0.0, 0.0)
    if actual < rp:
        return (actual, 0.0, 0.0)

    md_parts = normalize_pct_list(parse_mdstring_pct(mdstring))
    if not md_parts:
        return None

    p_parts = normalize_pct_list(pct_pabrik)
    i_parts = normalize_pct_list(pct_internal)

    base = max(float(gross_amount or 0.0) - rp, 0.0)
    rem = base
    p_idx = 0
    i_idx = 0
    p_pct_total = 0.0
    i_pct_total = 0.0
    matched_any = False

    for pct in md_parts:
        disc = rem * (pct / 100.0)
        p_next = p_parts[p_idx] if p_idx < len(p_parts) else None
        i_next = i_parts[i_idx] if i_idx < len(i_parts) else None
        p_match = (p_next is not None and abs(p_next - pct) < 1e-6)
        i_match = (i_next is not None and abs(i_next - pct) < 1e-6)

        if p_match and i_match:
            if (len(p_parts) - p_idx) >= (len(i_parts) - i_idx):
                p_pct_total += disc
                p_idx += 1
                matched_any = True
            else:
                i_pct_total += disc
                i_idx += 1
                matched_any = True
        elif p_match:
            p_pct_total += disc
            p_idx += 1
            matched_any = True
        elif i_match:
            i_pct_total += disc
            i_idx += 1
            matched_any = True
        else:
            return None

        rem -= disc

    if not matched_any:
        return None

    actual_pct_total = max(actual - rp, 0.0)
    pct_alloc = p_pct_total + i_pct_total
    if pct_alloc > 0:
        scale = min(actual_pct_total / pct_alloc, 1.0)
        p_pct_total *= scale
        i_pct_total *= scale

    p_total = rp + p_pct_total
    i_total = i_pct_total
    tanpat = max(actual - (p_total + i_total), 0.0)
    return (p_total, i_total, tanpat)

def sequential_pct_discount(base_amount: float, pct_parts: List[float]) -> float:
    remaining = float(base_amount or 0.0)
    total = 0.0
    for pct in pct_parts:
        disc = remaining * (pct / 100.0)
        total += disc
        remaining -= disc
    return total


def mdstring_is_bonus(md: str) -> bool:
    """Bonus line: MDSTRING represents 100% discount (free goods)."""
    parts = parse_mdstring_pct(md)
    if not parts:
        # sometimes users put plain "100" without %
        md_s = s(md).strip()
        return md_s == "100"
    mx = max(parts)
    if mx < 99.999:
        return False
    # allow 0% parts alongside 100%
    others = [p for p in parts if abs(p - mx) > 1e-6]
    return all(abs(p) < 1e-6 for p in others)

def compute_expected_bonus_from_rules(
    sales_df: pd.DataFrame,
    rules_df: pd.DataFrame,
    channel_col: str,
    expected_col: str,
    debug_reason_prefix: str,
):
    """
    Fill Expected bonus qty (PCS) per line.
    - Expected bonus is only written to rows that are 'bonus lines' (MDSTRING=100%).
    - For NON_GROUP: computed per line.
    - For grouped programs: computed per invoice+program key using invoice-level trigger metric,
      then allocated to bonus lines of the corresponding item(s).
    """
    if rules_df is None or rules_df.empty:
        sales_df.loc[:, expected_col] = 0.0
        return

    # normalize rules columns
    d = rules_df.copy()
    for c in ["KODE_BARANG","PROMO_LABEL","PROMO_GROUP_ID","PROMO_GROUP","TIER_NO","TRIGGER_QTY","TRIGGER_UNIT","BENEFIT_TYPE","BENEFIT_VALUE","BENEFIT_UNIT","PROMO_ACTIVE"]:
        if c not in d.columns:
            d.loc[:, c] = None

    # focus bonus programs only
    d = d[d["BENEFIT_TYPE"].astype(str).str.upper().isin(["BONUS_QTY","BONUSQTY","BONUS"])].copy()
    if d.empty:
        sales_df.loc[:, expected_col] = 0.0
        return

    # prep
    sales_df.loc[:, expected_col] = 0.0
    sales_df.loc[:, "_IS_BONUS_LINE"] = sales_df["MDSTRING"].apply(mdstring_is_bonus)

    # iterate invoices to keep it fast enough
    for inv, inv_df in sales_df.groupby("INVOICENO", sort=False):
        inv_idx = inv_df.index.tolist()

        # candidate rules for items present in this invoice
        items = set(inv_df["BRG"].astype(str))
        r0 = d[d["KODE_BARANG"].astype(str).isin(items)]
        if r0.empty:
            continue

        # group by program key
        for (pgid, plabel), pr in r0.groupby(["PROMO_GROUP_ID","PROMO_LABEL"], sort=False):
            pgid_s = norm(pgid)
            plabel_s = s(plabel)
            program_key = f"{pgid_s}||{plabel_s}"

            # channel filter (STD always allowed, otherwise must match effective channel)
            pr_ok = pr[pr.apply(
                lambda r: channel_ok(
                    r.get("PROMO_GROUP", ""),
                    inv_df.iloc[0].get(channel_col, ""),
                    r.get("PROMO_GROUP_ID", ""),
                    inv_df.iloc[0].get("SUB", "")
                ),
                axis=1
            )]
            if pr_ok.empty:
                continue

            # pick best tier (highest tier that passes trigger)
            # we decide trigger metric based on chosen trigger unit
            trigger_unit, _tu_source = choose_trigger_unit_satpam(pr_ok)
            if not trigger_unit:
                continue

            inv_non_bonus = inv_df[~inv_df["_IS_BONUS_LINE"]].copy()

            # Compute per-tier metrics to select highest satisfied tier
            best = None
            for tier_no in sorted(pr_ok["TIER_NO"].fillna(0).astype(int).unique(), reverse=True):
                tier_rows = pr_ok[pr_ok["TIER_NO"].fillna(0).astype(int) == int(tier_no)]
                if tier_rows.empty:
                    continue

                # trigger qty / benefit value (tier-level)
                tq = float(pd.to_numeric(tier_rows["TRIGGER_QTY"], errors="coerce").fillna(0).max() or 0.0)
                if tq <= 0:
                    continue
                bq = float(pd.to_numeric(tier_rows["BENEFIT_VALUE"], errors="coerce").fillna(0).max() or 0.0)
                if bq <= 0:
                    continue

                if pgid_s == "NON_GROUP":
                    # non-group: per item using non-bonus lines for trigger
                    used_items: Set[str] = set()
                    items_tier = tier_rows["KODE_BARANG"].astype(str).unique().tolist()
                    for item in items_tier:
                        if item in used_items:
                            continue
                        rows_item = tier_rows[tier_rows["KODE_BARANG"].astype(str) == str(item)]
                        if rows_item.empty:
                            continue

                        tq = float(pd.to_numeric(rows_item["TRIGGER_QTY"], errors="coerce").fillna(0).max() or 0.0)
                        if tq <= 0:
                            continue
                        bq = float(pd.to_numeric(rows_item["BENEFIT_VALUE"], errors="coerce").fillna(0).max() or 0.0)
                        if bq <= 0:
                            continue

                        if trigger_unit == "GROSSAMOUNT":
                            metric = float(inv_non_bonus[inv_non_bonus["BRG"].astype(str) == str(item)]["GROSSAMOUNT"].astype(float).fillna(0).sum())
                        else:
                            metric = float(inv_non_bonus[inv_non_bonus["BRG"].astype(str) == str(item)].apply(lambda r: qty_in_unit(r, trigger_unit), axis=1).sum())

                        if metric + 1e-9 < tq:
                            continue

                        total_exp = math.floor(metric / tq) * bq
                        if total_exp <= 0:
                            continue

                        bonus_idxs = [i for i in inv_idx if (str(sales_df.at[i, "BRG"]) == str(item)) and bool(sales_df.at[i, "_IS_BONUS_LINE"])]
                        if not bonus_idxs:
                            best = ("NON_GROUP_NO_BONUS_LINE", tier_no)
                            continue

                        remaining = float(total_exp)
                        for i in bonus_idxs:
                            if remaining <= 0:
                                break
                            act_qty = float(qty_in_unit(sales_df.loc[i], "PCS"))
                            take = min(remaining, act_qty if act_qty > 0 else remaining)
                            sales_df.at[i, expected_col] = float(take)
                            remaining -= take

                        used_items.add(item)
                        best = ("NON_GROUP", tier_no)
                    if used_items:
                        break

                # grouped program: invoice-level metric
                elig_item_set = set(tier_rows["KODE_BARANG"].astype(str))
                if trigger_unit == "GROSSAMOUNT":
                    metric = float(inv_non_bonus[inv_non_bonus["BRG"].astype(str).isin(elig_item_set)]["GROSSAMOUNT"].astype(float).fillna(0).sum())
                else:
                    metric = float(inv_non_bonus[inv_non_bonus["BRG"].astype(str).isin(elig_item_set)].apply(lambda r: qty_in_unit(r, trigger_unit), axis=1).sum())

                if metric + 1e-9 < tq:
                    continue

                total_exp = math.floor(metric / tq) * bq
                if total_exp <= 0:
                    continue

                # allocate to bonus lines for eligible items
                bonus_idxs = [i for i in inv_idx if (str(sales_df.at[i,"BRG"]) in elig_item_set) and bool(sales_df.at[i,"_IS_BONUS_LINE"])]
                if not bonus_idxs:
                    # no bonus line present -> still mark debug but can't allocate
                    best = ("GROUPED_NO_BONUS_LINE", tier_no)
                    break

                remaining = float(total_exp)
                for i in bonus_idxs:
                    if remaining <= 0:
                        break
                    # allocate up to actual bonus qty (pcs) on that line
                    act_qty = float(qty_in_unit(sales_df.loc[i], "PCS"))
                    take = min(remaining, act_qty if act_qty > 0 else remaining)
                    sales_df.at[i, expected_col] = float(take)
                    remaining -= take

                best = ("GROUPED", tier_no)
                break

            # Debug: record if needed
            if best:
                for i in inv_idx:
                    cur = s(sales_df.at[i, "Debug_SkipReason"]) if "Debug_SkipReason" in sales_df.columns else ""
                    # keep it lightweight: only for bonus lines
                    if bool(sales_df.at[i, "_IS_BONUS_LINE"]):
                        msg = f"{debug_reason_prefix}:{program_key}:{best[0]}:tier{best[1]}"
                        sales_df.at[i, "Debug_SkipReason"] = (cur + (" | " if cur else "") + msg)

    # cleanup helper col
    if "_IS_BONUS_LINE" in sales_df.columns:
        sales_df.drop(columns=["_IS_BONUS_LINE"], inplace=True, errors="ignore")
def dedupe_grouped_benefits(tier_rows: pd.DataFrame) -> pd.DataFrame:
    if tier_rows.empty:
        return tier_rows
    cols = ["BENEFIT_TYPE", "BENEFIT_VALUE", "BENEFIT_UNIT", "TIER_NO", "TRIGGER_QTY", "TRIGGER_UNIT"]
    for c in cols:
        if c not in tier_rows.columns:
            tier_rows.loc[:, c] = ""
    return tier_rows.drop_duplicates(subset=cols).copy()


# ---------------------------
# Internal program helpers
# ---------------------------
def internal_channel_match(rule_channel: str, effective_sales_channel: str) -> bool:
    rc = norm(rule_channel)
    sc = norm(effective_sales_channel)
    if rc in ("", "ALL", "STD", "GLOBAL"):
        return True
    if sc == "":
        return False
    return (rc == sc) or (rc in sc) or (sc in rc)

def load_internal_rules(internal_bytes: Optional[bytes]) -> Optional[pd.DataFrame]:
    if not internal_bytes:
        return None
    df = pd.read_excel(io.BytesIO(internal_bytes))
    for c in ["CHANNEL","SUB","KODE_BARANG","RULE_TYPE","MIN_GROSS","MAX_GROSS","DISC_PCT","ACTIVE"]:
        ensure_col(df, c, "")
    df["CHANNEL"] = df["CHANNEL"].apply(s)
    df["SUB"] = df["SUB"].apply(s)
    df["KODE_BARANG"] = df["KODE_BARANG"].apply(s)
    df["RULE_TYPE"] = df["RULE_TYPE"].apply(lambda x: norm(x))
    df["DISC_PCT"] = df["DISC_PCT"].apply(s)
    df["MIN_GROSS"] = df["MIN_GROSS"].apply(parse_number_id)
    df["MAX_GROSS"] = df["MAX_GROSS"].apply(parse_number_id)

    def is_active(v):
        if pd.isna(v):
            return True
        if isinstance(v, bool):
            return v
        return str(v).strip().lower() in ["true","1","yes","y"]
    df = df[df["ACTIVE"].apply(is_active)].copy()
    return df

def pick_internal_rule(rules: pd.DataFrame, invoice_gross: float) -> pd.DataFrame:
    if rules is None or rules.empty:
        return rules.iloc[0:0].copy()
    ig = float(invoice_gross or 0.0)
    d = rules.copy()
    d = d[d["MIN_GROSS"].astype(float) <= ig]
    d = d[(d["MAX_GROSS"].astype(float) <= 0) | (ig <= d["MAX_GROSS"].astype(float))]
    if d.empty:
        return d
    d = d.sort_values(["MIN_GROSS","MAX_GROSS"], ascending=[False, True])
    top_min = float(d["MIN_GROSS"].iloc[0])
    return d[d["MIN_GROSS"].astype(float) == top_min].copy()

# ---------------------------
# Channel selection
# ---------------------------
def channel_ok(promo_group: str, effective_sales_channel: str, promo_group_id: str, sales_sub: str) -> bool:
    """
    promo_group is dataset column PROMO_GROUP
    effective_sales_channel is computed from channel map (SUB->CHANNEL); fallback to sales field
    """
    pg = norm(promo_group)
    sc = norm(effective_sales_channel)

    # STD = global (all channels)
    if pg == "STD":
        return True

    # Outlet special: require SUB match PROMO_GROUP_ID
    if pg == "OUTLET":
        return norm(sales_sub) != "" and norm(promo_group_id) != "" and norm(sales_sub) == norm(promo_group_id)

    # Online vs non-online should not cross-match
    if ("ONLINE" in pg or "ONLINE" in sc) and (("ONLINE" in pg) != ("ONLINE" in sc)):
        return False

    # Otherwise: match channel
    if pg != "" and sc != "" and (pg == sc or pg in sc or sc in pg):
        return True
    return False

# ---------------------------
# Tier picking
# ---------------------------
def pick_best_tier(program_rows: pd.DataFrame, metric_value: float) -> Tuple[int, pd.DataFrame]:
    if program_rows.empty:
        return (0, program_rows)

    d = program_rows.copy()
    d.loc[:, "TIER_NO"] = pd.to_numeric(d["TIER_NO"], errors="coerce").fillna(0).astype(int)
    d = d.sort_values(["TIER_NO", "TRIGGER_QTY"], ascending=[False, False])

    mv = float(metric_value or 0.0)
    picked = None
    for _, r in d.iterrows():
        if mv >= float(r["TRIGGER_QTY"]):
            picked = int(r["TIER_NO"])
            break
    if picked is None:
        return (0, d.iloc[0:0].copy())

    return (picked, d[d["TIER_NO"] == picked].copy())

# ---------------------------
# SATPAM trigger-unit (v9)
# ---------------------------
VALID_UNITS = {"GROSSAMOUNT", "PCS", "CTN", "KRT"}

def choose_trigger_unit_satpam(program_rows: pd.DataFrame) -> Tuple[Optional[str], str]:
    if "TRIGGER_UNIT" in program_rows.columns:
        tu = [norm(x) for x in program_rows["TRIGGER_UNIT"].tolist() if s(x)]
        tu = [x for x in tu if x in VALID_UNITS]
        if tu:
            if "GROSSAMOUNT" in tu:
                return ("GROSSAMOUNT", "TRIGGER_UNIT")
            if any(x in ["CTN", "KRT"] for x in tu):
                return ("CTN", "TRIGGER_UNIT")
            if "PCS" in tu:
                return ("PCS", "TRIGGER_UNIT")
            return (tu[0], "TRIGGER_UNIT")

    if "BENEFIT_UNIT" in program_rows.columns:
        bu = [norm(x) for x in program_rows["BENEFIT_UNIT"].tolist() if s(x)]
        bu = [x for x in bu if x in VALID_UNITS]
        if bu:
            if "GROSSAMOUNT" in bu:
                return ("GROSSAMOUNT", "BENEFIT_UNIT")
            if any(x in ["CTN", "KRT"] for x in bu):
                return ("CTN", "BENEFIT_UNIT")
            if "PCS" in bu:
                return ("PCS", "BENEFIT_UNIT")
            return (bu[0], "BENEFIT_UNIT")

    return (None, "UNKNOWN")

def add_reason(existing: str, reason: str) -> str:
    existing = s(existing)
    if not existing:
        return reason
    if reason in existing:
        return existing
    return existing + "; " + reason


# ---------------------------
# UI (v16 FIXED) — safe raw HTML string (no JS leaked into Python)
# ---------------------------

UI_HTML = r"""<!doctype html>
<html lang="id">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>Discount Validator</title>
  <script src="https://cdn.tailwindcss.com"></script>
  <style>
    .pulse-soft { animation: pulseSoft 1.4s ease-in-out infinite; }
    @keyframes pulseSoft { 0%,100%{opacity:.55} 50%{opacity:1} }
  </style>
</head>

<body class="min-h-screen bg-gradient-to-b from-white via-slate-50 to-slate-100 text-slate-900">
  <div class="max-w-[1400px] mx-auto px-4 py-7">
    <div class="grid xl:grid-cols-12 gap-5">

      <!-- LEFT SIDEBAR -->
      <aside class="xl:col-span-3 rounded-2xl overflow-hidden shadow-lg border border-slate-200 bg-white">
        <div class="p-5 bg-[#0B1B3A] text-white">
          <div class="flex items-start justify-between gap-3">
            <div>
              <div class="text-xs uppercase tracking-widest text-white/70">Validator</div>
              <div class="text-xl font-semibold leading-tight">Discount & Claim</div>
              <div class="mt-1 text-xs text-white/70">Patch: __PATCH_VERSION__</div>
            </div>
            <a href="/docs" target="_blank"
               class="shrink-0 text-xs px-3 py-1.5 rounded-full bg-white/10 hover:bg-white/20 border border-white/10 transition">
              API Docs
            </a>
          </div>

          <div class="mt-4 grid grid-cols-3 gap-2">
            <div class="rounded-xl p-3 bg-white/10 border border-white/10">
              <div class="text-[11px] text-white/70">C</div>
              <div id="cntC" class="text-2xl font-semibold">0</div>
            </div>
            <div class="rounded-xl p-3 bg-white/10 border border-white/10">
              <div class="text-[11px] text-white/70">B</div>
              <div id="cntB" class="text-2xl font-semibold">0</div>
            </div>
            <div class="rounded-xl p-3 bg-white/10 border border-white/10">
              <div class="text-[11px] text-white/70">A</div>
              <div id="cntA" class="text-2xl font-semibold">0</div>
            </div>
          </div>

          <div class="mt-4 rounded-xl bg-white/10 border border-white/10 p-3">
            <div class="text-xs text-white/70">API Status</div>
            <div id="apiStatus" class="mt-1 text-sm font-medium pulse-soft">checking...</div>
          </div>
        </div>

        <div class="p-5">
          <div class="flex items-center justify-between">
            <div class="text-sm font-semibold">Checklist Upload</div>
            <div id="readyPill"
                 class="text-[11px] px-2 py-1 rounded-full border border-slate-200 bg-slate-50 text-slate-600">
              belum siap
            </div>
          </div>

          <div class="mt-4 space-y-3">
            <div class="flex items-center gap-3">
              <div id="dotSales" class="h-2.5 w-2.5 rounded-full bg-slate-300"></div>
              <div class="min-w-0">
                <div class="text-sm font-medium">Data Penjualan</div>
                <div id="nameSales" class="text-xs text-slate-500 truncate">belum diupload</div>
              </div>
            </div>

            <div class="flex items-center gap-3">
              <div id="dotPromo" class="h-2.5 w-2.5 rounded-full bg-slate-300"></div>
              <div class="min-w-0">
                <div class="text-sm font-medium">Dataset Diskon Pabrik</div>
                <div id="namePromo" class="text-xs text-slate-500 truncate">belum diupload</div>
              </div>
            </div>

            <div class="flex items-center gap-3">
              <div id="dotChannel" class="h-2.5 w-2.5 rounded-full bg-slate-300"></div>
              <div class="min-w-0">
                <div class="text-sm font-medium">Data Channel by SUB</div>
                <div id="nameChannel" class="text-xs text-slate-500 truncate">belum diupload</div>
              </div>
            </div>

            <div class="flex items-center gap-3">
              <div id="dotInternal" class="h-2.5 w-2.5 rounded-full bg-slate-200"></div>
              <div class="min-w-0">
                <div class="text-sm font-medium">Dataset Diskon Internal <span class="text-xs text-slate-400">(opsional)</span></div>
                <div id="nameInternal" class="text-xs text-slate-500 truncate">boleh kosong</div>
              </div>
            </div>
          </div>

          <div class="mt-5">
            <button id="downloadBtn" disabled
                    class="w-full rounded-xl px-4 py-3 text-sm font-semibold
                           bg-gradient-to-r from-[#D4AF37] to-[#F5D67B] text-[#0B1B3A]
                           hover:brightness-95 disabled:opacity-50 disabled:cursor-not-allowed transition">
              Download Result
            </button>
            <div class="mt-2 text-xs text-slate-500">Setelah validate sukses, tombol ini aktif.</div>
          </div>

          <div class="mt-5 rounded-xl border border-slate-200 bg-slate-50 p-4">
            <div class="text-xs uppercase tracking-widest text-slate-500">Tips</div>
            <div class="mt-2 text-sm text-slate-700">
              Klik <b>Validate</b> kalau 3 file wajib sudah hijau.
              Kalau belum, nanti aku tegur manja dulu 😄
            </div>
          </div>
        </div>
      </aside>

      <!-- CENTER -->
      <main class="xl:col-span-6 rounded-2xl bg-white shadow-lg border border-slate-200 overflow-hidden">
        <div class="p-6 border-b border-slate-200">
          <div class="flex items-start justify-between gap-4">
            <div>
              <h1 class="text-2xl md:text-3xl font-semibold tracking-tight">
                Validate Discount vs Program Dataset
              </h1>
              <p class="mt-2 text-slate-600">__PATCH_TITLE__</p>
              <p class="mt-1 text-xs text-slate-500">
                Required: Data Penjualan + Dataset Diskon Pabrik + Data Channel by SUB. Internal optional.
              </p>
            </div>
            <div class="hidden md:block rounded-2xl border border-slate-200 bg-slate-50 px-4 py-3">
              <div class="text-xs text-slate-500">Mode</div>
              <div class="text-sm font-semibold text-slate-900">Serius tapi ramah 😄</div>
            </div>
          </div>
        </div>

        <div class="p-6">
          <div id="toast" class="hidden mb-4 rounded-xl border border-slate-200 bg-slate-50 p-4">
            <div id="toastTitle" class="text-sm font-semibold text-slate-900">Info</div>
            <div id="toastBody" class="mt-1 text-sm text-slate-700"></div>
          </div>

          <form id="form" class="grid md:grid-cols-2 gap-4">
            <div class="rounded-2xl bg-slate-50 border border-slate-200 p-5">
              <div class="flex items-center justify-between">
                <div class="text-sm font-semibold">Data Penjualan <span class="text-xs text-slate-500">(required)</span></div>
                <span id="badgeSales" class="hidden text-[11px] px-2 py-1 rounded-full bg-emerald-100 text-emerald-700 border border-emerald-200">OK</span>
              </div>
              <input id="sales" type="file" accept=".xlsx,.xls"
                     class="mt-4 block w-full text-sm file:mr-4 file:py-2 file:px-4 file:rounded-xl file:border-0
                            file:bg-[#0B1B3A] file:text-white hover:file:brightness-110"/>
              <div class="mt-2 text-xs text-slate-500">Wajib. Tanpa ini, kita nggak bisa ngitung apa-apa.</div>
            </div>

            <div class="rounded-2xl bg-slate-50 border border-slate-200 p-5">
              <div class="flex items-center justify-between">
                <div class="text-sm font-semibold">Dataset Diskon Pabrik <span class="text-xs text-slate-500">(required)</span></div>
                <span id="badgePromo" class="hidden text-[11px] px-2 py-1 rounded-full bg-emerald-100 text-emerald-700 border border-emerald-200">OK</span>
              </div>
              <input id="promo" type="file" accept=".xlsx,.xls"
                     class="mt-4 block w-full text-sm file:mr-4 file:py-2 file:px-4 file:rounded-xl file:border-0
                            file:bg-[#0B1B3A] file:text-white hover:file:brightness-110"/>
              <div class="mt-2 text-xs text-slate-500">Program pabrik yang jadi patokan Expected_Pabrik.</div>
            </div>

            <div class="rounded-2xl bg-slate-50 border border-slate-200 p-5">
              <div class="flex items-center justify-between">
                <div class="text-sm font-semibold">Data Channel by SUB <span class="text-xs text-slate-500">(required)</span></div>
                <span id="badgeChannel" class="hidden text-[11px] px-2 py-1 rounded-full bg-emerald-100 text-emerald-700 border border-emerald-200">OK</span>
              </div>
              <input id="channel" type="file" accept=".xlsx,.xls"
                     class="mt-4 block w-full text-sm file:mr-4 file:py-2 file:px-4 file:rounded-xl file:border-0
                            file:bg-[#0B1B3A] file:text-white hover:file:brightness-110"/>
              <div class="mt-2 text-xs text-slate-500">Biar program by channel nggak salah pilih.</div>
            </div>

            <div class="rounded-2xl bg-slate-50 border border-slate-200 p-5">
              <div class="flex items-center justify-between">
                <div class="text-sm font-semibold">Dataset Diskon Internal <span class="text-xs text-slate-400">(optional)</span></div>
                <span id="badgeInternal" class="hidden text-[11px] px-2 py-1 rounded-full bg-sky-100 text-sky-700 border border-sky-200">Loaded</span>
              </div>
              <input id="internal" type="file" accept=".xlsx,.xls"
                     class="mt-4 block w-full text-sm file:mr-4 file:py-2 file:px-4 file:rounded-xl file:border-0
                            file:bg-[#0B1B3A] file:text-white hover:file:brightness-110"/>
              <div class="mt-2 text-xs text-slate-500">Kalau diupload, Expected_Internal & FixClaim_Internal ikut dihitung.</div>
            </div>

            <div class="md:col-span-2">
              <button id="btn" type="submit" disabled
                      class="w-full rounded-2xl px-4 py-3 font-semibold text-white
                             bg-[#0B1B3A] hover:bg-[#0A1732] transition
                             disabled:opacity-50 disabled:cursor-not-allowed">
                Validate
              </button>

              <div class="mt-3 flex items-start gap-3">
                <div class="mt-0.5 h-2.5 w-2.5 rounded-full bg-slate-300" id="readyDot"></div>
                <div class="text-sm text-slate-700" id="msg">Upload 3 file wajib dulu, baru tombol Validate nyala.</div>
              </div>

              <div class="mt-3 grid md:grid-cols-3 gap-3">
                <div class="rounded-xl border border-slate-200 bg-white p-4">
                  <div class="text-xs text-slate-500">Status A</div>
                  <div class="mt-1 text-sm font-semibold text-slate-900">Tidak ada program cocok</div>
                  <div class="mt-1 text-xs text-slate-500">Actual ada, expected 0</div>
                </div>
                <div class="rounded-xl border border-slate-200 bg-white p-4">
                  <div class="text-xs text-slate-500">Status B</div>
                  <div class="mt-1 text-sm font-semibold text-slate-900">Ada selisih</div>
                  <div class="mt-1 text-xs text-slate-500">Selisih masuk TanpaTuan</div>
                </div>
                <div class="rounded-xl border border-slate-200 bg-white p-4">
                  <div class="text-xs text-slate-500">Status C</div>
                  <div class="mt-1 text-sm font-semibold text-slate-900">Sesuai</div>
                  <div class="mt-1 text-xs text-slate-500">Dalam toleransi</div>
                </div>
              </div>
            </div>
          </form>
        </div>
      </main>

      <!-- RIGHT -->
      <section class="xl:col-span-3 space-y-5">
        __PATCH_NOTES_HTML__

        <div class="rounded-2xl bg-white border border-slate-200 shadow-lg overflow-hidden">
          <div class="p-5 border-b border-slate-200">
            <div class="text-xs uppercase tracking-widest text-slate-500">Insight</div>
            <div class="text-lg font-semibold text-slate-900">Cara bacanya</div>
            <div class="mt-1 text-sm text-slate-600">
              Goal: bikin kamu gampang ngecek “ini diskon beneran program atau nyasar”.
            </div>
          </div>

          <div class="p-5 space-y-3 text-sm text-slate-700">
            <div class="rounded-xl border border-slate-200 bg-slate-50 p-4">
              <div class="font-semibold text-slate-900">Urutan klaim (penting)</div>
              <div class="mt-1">Actual (LDISCAMOUNT) dibagi mengikuti urutan di <b>MDSTRING</b> untuk
                <b>Pabrik</b>/<b>Internal</b>, sisa masuk <b>TanpaTuan</b>.</div>
            </div>

            <details class="rounded-xl border border-slate-200 bg-white p-4">
              <summary class="cursor-pointer font-semibold text-slate-900">Kenapa bisa “B”?</summary>
              <div class="mt-2 text-slate-700">
                Karena expected (pabrik+internal) beda sama actual. Selisihnya otomatis ditaruh ke TanpaTuan,
                biar gampang investigasi.
              </div>
            </details>

            <details class="rounded-xl border border-slate-200 bg-white p-4">
              <summary class="cursor-pointer font-semibold text-slate-900">Checklist sebelum validasi</summary>
              <ul class="mt-2 list-disc pl-5 space-y-1">
                <li>Pastikan 3 file wajib sudah hijau.</li>
                <li>Kalau internal belum ada, gap masuk TanpaTuan dulu.</li>
                <li>Kalau hasil “aneh”, cek kolom debug yang disediakan.</li>
              </ul>
            </details>
          </div>
        </div>
      </section>

    </div>
  </div>

<script>
let downloadUrl = null;

function showToast(title, body){
  const t = document.getElementById('toast');
  document.getElementById('toastTitle').textContent = title;
  document.getElementById('toastBody').textContent = body;
  t.classList.remove('hidden');
  setTimeout(() => t.classList.add('hidden'), 5000);
}

async function checkHealth(){
  try{
    const r = await fetch('/health');
    const j = await r.json();
    document.getElementById('apiStatus').textContent = j.status || 'ok';
    document.getElementById('apiStatus').classList.remove('pulse-soft');
  }catch(e){
    document.getElementById('apiStatus').textContent = 'offline';
  }
}
checkHealth();

document.getElementById('downloadBtn').addEventListener('click', () => {
  if(downloadUrl) window.location.href = downloadUrl;
});

function setDot(id, ok, optional=false){
  const el = document.getElementById(id);
  el.className = "h-2.5 w-2.5 rounded-full " + (ok ? "bg-emerald-400" : (optional ? "bg-slate-200" : "bg-slate-300"));
}

function updateReadyState(){
  const sales = document.getElementById('sales').files[0];
  const promo = document.getElementById('promo').files[0];
  const channel = document.getElementById('channel').files[0];
  const internal = document.getElementById('internal').files[0];

  const ready = !!(sales && promo && channel);
  document.getElementById('btn').disabled = !ready;

  document.getElementById('readyDot').className = "mt-0.5 h-2.5 w-2.5 rounded-full " + (ready ? "bg-emerald-400" : "bg-slate-300");
  document.getElementById('readyPill').textContent = ready ? "siap" : "belum siap";
  document.getElementById('readyPill').className = "text-[11px] px-2 py-1 rounded-full border " + (ready ? "border-emerald-200 bg-emerald-50 text-emerald-700" : "border-slate-200 bg-slate-50 text-slate-600");

  document.getElementById('msg').textContent = ready
    ? "Mantap. Kamu sudah bisa validate."
    : "Upload 3 file wajib dulu, baru tombol Validate nyala.";

  document.getElementById('nameSales').textContent = sales ? sales.name : "belum diupload";
  document.getElementById('namePromo').textContent = promo ? promo.name : "belum diupload";
  document.getElementById('nameChannel').textContent = channel ? channel.name : "belum diupload";
  document.getElementById('nameInternal').textContent = internal ? internal.name : "boleh kosong";

  setDot('dotSales', !!sales);
  setDot('dotPromo', !!promo);
  setDot('dotChannel', !!channel);
  setDot('dotInternal', !!internal, true);

  document.getElementById('badgeSales').classList.toggle('hidden', !sales);
  document.getElementById('badgePromo').classList.toggle('hidden', !promo);
  document.getElementById('badgeChannel').classList.toggle('hidden', !channel);
  document.getElementById('badgeInternal').classList.toggle('hidden', !internal);
}

['sales','promo','channel','internal'].forEach(id => {
  document.getElementById(id).addEventListener('change', updateReadyState);
});
updateReadyState();

document.getElementById('form').addEventListener('submit', async (e) => {
  e.preventDefault();
  const btn = document.getElementById('btn');
  const dBtn = document.getElementById('downloadBtn');

  const sales = document.getElementById('sales').files[0];
  const promo = document.getElementById('promo').files[0];
  const channel = document.getElementById('channel').files[0];
  const internal = document.getElementById('internal').files[0];

  if(!(sales && promo && channel)){
    showToast("Eh belum bisa 😅", "__REQUIRED_MISSING_MSG__");
    return;
  }

  btn.disabled = true;
  btn.textContent = 'Validating... (lagi ngecek diskon satu-satu 😄)';
  dBtn.disabled = true;

  const fd = new FormData();
  fd.append('sales', sales);
  fd.append('promo', promo);
  fd.append('channel', channel);
  if(internal) fd.append('internal', internal);

  try{
    const res = await fetch('/validate_json', { method: 'POST', body: fd });
    const j = await res.json();
    if(!res.ok || !j.ok) throw new Error(j.error || ('HTTP ' + res.status));

    document.getElementById('cntA').textContent = j.counts.A;
    document.getElementById('cntB').textContent = j.counts.B;
    document.getElementById('cntC').textContent = j.counts.C;

    downloadUrl = j.download_url;
    dBtn.disabled = false;

    showToast("Selesai ✅", "Download hasilnya lewat tombol 'Download Result' di sidebar kiri.");
  }catch(err){
    showToast("Waduh error 😭", err.message || String(err));
  }finally{
    btn.disabled = false;
    btn.textContent = 'Validate';
  }
});
</script>
</body>
</html>"""

def render_ui() -> str:
    """
    Render HTML UI.
    v16 FIX: keep all HTML/CSS/JS inside a single raw Python string to avoid SyntaxError.
    """
    # json-escape the message so it is safe inside JS string literal
    msg = json.dumps(REQUIRED_MISSING_MSG)[1:-1]
    return (
        UI_HTML
        .replace("__PATCH_VERSION__", str(PATCH_VERSION))
        .replace("__PATCH_TITLE__", str(PATCH_TITLE))
        .replace("__PATCH_NOTES_HTML__", str(PATCH_NOTES_HTML))
        .replace("__REQUIRED_MISSING_MSG__", msg)
    )

@app.get("/", response_class=HTMLResponse)

def home():
    return render_ui()

@app.get("/health")
def health():
    return {"status": "ok", "patch": PATCH_VERSION}

# ---------------------------
# Finalize
# ---------------------------
def finalize(sales_df: pd.DataFrame, sales_cols_fixed: List[str]) -> pd.DataFrame:
    # Ensure output columns exist before we reference them
    sales_df = sales_df.copy()
    for c, dv in [
        ("Expected_Pabrik", 0.0),
        ("Expected_Internal", 0.0),
        ("Expected_Total", 0.0),
        ("Actual_BonusQty", 0.0),
        ("Expected_Bonus_Pabrik", 0.0),
        ("Expected_Bonus_Internal", 0.0),
        ("Expected_Bonus_Total", 0.0),
        ("FixClaimBonus_Pabrik", 0.0),
        ("FixClaimBonus_Internal", 0.0),
        ("FixClaimBonus_TanpaTuan", 0.0),
        ("Bonus_Selisih", 0.0),
        ("FixClaim_Pabrik", 0.0),
        ("FixClaim_Internal", 0.0),
        ("FixClaim_TanpaTuan", 0.0),
        ("Fix Claim", 0.0),
        ("Selisih", 0.0),
        ("StatusValidasi", ""),
        ("PesanValidasi", ""),
        ("HAS_ANY_PROGRAM", False),
        ("HAS_ELIGIBLE_PROGRAM", False),
    ]:
        if c not in sales_df.columns:
            sales_df.loc[:, c] = dv

    actual = sales_df["LDISCAMOUNT"].astype(float).fillna(0.0)
    exp_p = sales_df["Expected_Pabrik"].astype(float).fillna(0.0)
    exp_i = sales_df["Expected_Internal"].astype(float).fillna(0.0)

    sales_df.loc[:, "Expected_Total"] = exp_p + exp_i

    use_mdstring_claim = all(
        c in sales_df.columns
        for c in ["_PCT_PARTS_PABRIK", "_PCT_PARTS_INTERNAL", "_RP_PABRIK"]
    )

    if use_mdstring_claim:
        def alloc_row(r):
            md_parts = normalize_pct_list(parse_mdstring_pct(r.get("MDSTRING", "")))
            if not md_parts:
                act = float(r.get("LDISCAMOUNT", 0.0) or 0.0)
                exp_p_row = float(r.get("Expected_Pabrik", 0.0) or 0.0)
                exp_i_row = float(r.get("Expected_Internal", 0.0) or 0.0)
                fix_p_row = min(act, exp_p_row)
                rem_row = max(act - fix_p_row, 0.0)
                fix_i_row = min(rem_row, exp_i_row)
                fix_t_row = max(rem_row - fix_i_row, 0.0)
                return pd.Series([fix_p_row, fix_i_row, fix_t_row])

            res = allocate_claim_by_mdstring(
                gross_amount=r.get("GROSSAMOUNT", 0.0),
                actual_discount=r.get("LDISCAMOUNT", 0.0),
                mdstring=r.get("MDSTRING", ""),
                rp_pabrik=r.get("_RP_PABRIK", 0.0),
                pct_pabrik=r.get("_PCT_PARTS_PABRIK", []),
                pct_internal=r.get("_PCT_PARTS_INTERNAL", []),
            )
            if res is None:
                act = float(r.get("LDISCAMOUNT", 0.0) or 0.0)
                exp_p_row = float(r.get("Expected_Pabrik", 0.0) or 0.0)
                exp_i_row = float(r.get("Expected_Internal", 0.0) or 0.0)
                fix_p_row = min(act, exp_p_row)
                rem_row = max(act - fix_p_row, 0.0)
                fix_i_row = min(rem_row, exp_i_row)
                fix_t_row = max(rem_row - fix_i_row, 0.0)
                return pd.Series([fix_p_row, fix_i_row, fix_t_row])

            fix_p_row, fix_i_row, fix_t_row = res
            return pd.Series([fix_p_row, fix_i_row, fix_t_row])

        alloc = sales_df.apply(alloc_row, axis=1)
        sales_df.loc[:, "FixClaim_Pabrik"] = alloc[0].values
        sales_df.loc[:, "FixClaim_Internal"] = alloc[1].values
        sales_df.loc[:, "FixClaim_TanpaTuan"] = alloc[2].values
        sales_df.loc[:, "Fix Claim"] = sales_df["FixClaim_Pabrik"] + sales_df["FixClaim_Internal"]
    else:
        # Allocate Actual -> Pabrik -> Internal -> TanpaTuan (legacy)
        fix_p = pd.concat([actual, exp_p], axis=1).min(axis=1)
        rem = (actual - fix_p).clip(lower=0.0)
        fix_i = pd.concat([rem, exp_i], axis=1).min(axis=1)
        rem2 = (rem - fix_i).clip(lower=0.0)

        sales_df.loc[:, "FixClaim_Pabrik"] = fix_p
        sales_df.loc[:, "FixClaim_Internal"] = fix_i
        sales_df.loc[:, "FixClaim_TanpaTuan"] = rem2
        sales_df.loc[:, "Fix Claim"] = fix_p + fix_i

    # ---------------------------
    # Bonus allocation (PCS)
    # Allocate Actual_BonusQty -> Expected_Bonus_Pabrik -> Expected_Bonus_Internal -> TanpaTuan
    # ---------------------------
    b_actual = sales_df["Actual_BonusQty"].astype(float).fillna(0.0)
    b_exp_p = sales_df["Expected_Bonus_Pabrik"].astype(float).fillna(0.0)
    b_exp_i = sales_df["Expected_Bonus_Internal"].astype(float).fillna(0.0)
    sales_df.loc[:, "Expected_Bonus_Total"] = b_exp_p + b_exp_i

    b_fix_p = pd.concat([b_actual, b_exp_p], axis=1).min(axis=1)
    b_rem = (b_actual - b_fix_p).clip(lower=0.0)
    b_fix_i = pd.concat([b_rem, b_exp_i], axis=1).min(axis=1)
    b_rem2 = (b_rem - b_fix_i).clip(lower=0.0)

    sales_df.loc[:, "FixClaimBonus_Pabrik"] = b_fix_p
    sales_df.loc[:, "FixClaimBonus_Internal"] = b_fix_i
    sales_df.loc[:, "FixClaimBonus_TanpaTuan"] = b_rem2
    sales_df.loc[:, "Bonus_Selisih"] = sales_df["Expected_Bonus_Total"].astype(float).fillna(0.0) - b_actual

    sales_df.loc[:, "Selisih"] = actual - (exp_p + exp_i)

    TOL = 1.0

    def status_row(r):
        act = float(r["LDISCAMOUNT"] or 0.0)
        exp = float(r["Expected_Total"] or 0.0)
        anyp = bool(r.get("HAS_ANY_PROGRAM", False))
        elig = bool(r.get("HAS_ELIGIBLE_PROGRAM", False))

        if act <= 0 and exp <= 0:
            return "C"
        if (not anyp) and act > 0:
            return "A"
        if anyp and (not elig) and act > 0 and exp <= 0:
            return "B"
        if abs(act - exp) <= TOL:
            return "C"
        return "B"

    sales_df.loc[:, "StatusValidasi"] = sales_df.apply(status_row, axis=1)

    def pesan_row(r):
        st = r["StatusValidasi"]
        act = float(r["LDISCAMOUNT"] or 0.0)
        exp = float(r["Expected_Total"] or 0.0)
        if st == "A":
            return "Tidak ada program yang cocok untuk item/outlet/channel ini (masuk TanpaTuan)"
        if st == "B":
            if bool(r.get("HAS_ANY_PROGRAM", False)) and (not bool(r.get("HAS_ELIGIBLE_PROGRAM", False))) and exp <= 0 and act > 0:
                return "Ada program di dataset, tapi faktur tidak memenuhi trigger/tier (expected 0). Masuk TanpaTuan."
            return f"Expected total {exp:.2f}, aktual {act:.2f}, selisih {(act-exp):.2f}. Selisih masuk TanpaTuan."
        return "Sesuai (toleransi)"

    sales_df.loc[:, "PesanValidasi"] = sales_df.apply(pesan_row, axis=1)

    out_cols = sales_cols_fixed + [
        "EffectiveChannel",
        "FixClaim_Pabrik", "FixClaim_Internal", "FixClaim_TanpaTuan", "Fix Claim",
        "Expected_Pabrik", "Expected_Internal", "Expected_Total",
        "Actual_BonusQty", "Expected_Bonus_Pabrik", "Expected_Bonus_Internal", "Expected_Bonus_Total",
        "FixClaimBonus_Pabrik", "FixClaimBonus_Internal", "FixClaimBonus_TanpaTuan", "Bonus_Selisih",
        "Selisih", "StatusValidasi", "PesanValidasi",
        "Debug_ProgramKeysEligible", "Debug_ProgramKeysApplied",
        "Debug_TriggerUnit", "Debug_TriggerUnitSource", "Debug_TriggerMetric", "Debug_PickedTier",
        "Debug_SkipReason",
        "Debug_ProgramLock_ClaimedPct", "Debug_ProgramLock_SelectedPctPrograms"
    ]
    return sales_df[out_cols].copy()



def write_excel(out_df: pd.DataFrame, out_path: str):
    os.makedirs(os.path.dirname(out_path), exist_ok=True)
    with pd.ExcelWriter(out_path, engine="openpyxl") as writer:
        out_df.to_excel(writer, index=False, sheet_name="RESULT")

# ---------------------------
# Load channel mapping
# ---------------------------
def load_channel_map(channel_bytes: bytes) -> Dict[str, str]:
    df = pd.read_excel(io.BytesIO(channel_bytes))
    # accept either column names:
    # - "KODE OUTLET" + "CHANNEL" (your current template)
    # - "SUB" + "CHANNEL_CODE"
    cols = {c.strip().upper(): c for c in df.columns}
    sub_col = cols.get("KODE OUTLET") or cols.get("SUB")
    ch_col = cols.get("CHANNEL") or cols.get("CHANNEL_CODE") or cols.get("CHANNELNAME") or cols.get("CHANNEL_NAME")
    if not sub_col or not ch_col:
        raise ValueError("Data Channel by SUB harus punya kolom 'KODE OUTLET'/'SUB' dan 'CHANNEL' (contoh: KODE OUTLET, CHANNEL).")
    df[sub_col] = df[sub_col].apply(s)
    df[ch_col] = df[ch_col].apply(s)
    mp = {}
    for _, r in df.iterrows():
        if s(r[sub_col]) and s(r[ch_col]):
            mp[s(r[sub_col])] = s(r[ch_col])
    return mp

# ---------------------------
# Engine
# ---------------------------
def run_engine(sales_bytes: bytes, promo_bytes: bytes, channel_bytes: bytes, internal_bytes: Optional[bytes]) -> pd.DataFrame:
    sales_df = pd.read_excel(io.BytesIO(sales_bytes))
    promo_df = pd.read_excel(io.BytesIO(promo_bytes))

    # Load channel map (required)
    channel_map = load_channel_map(channel_bytes)

    # Load internal (optional; used in v15)
    internal_rules = load_internal_rules(internal_bytes)
    if internal_bytes:
        try:
            internal_df = pd.read_excel(io.BytesIO(internal_bytes))
        except:
            internal_df = None

    sales_cols_fixed = [
        "SUBNAME", "SUB", "SUBADDRESS", "SUBKOTA", "JPSNAMA_CHANNEL",
        "BRG", "BRGNAME", "UNIT", "PACKAGING", "INVOICEDATE", "INVOICENO",
        "SALESORDER", "SALESMAN", "QTYSTR", "QTYPCS", "QTY", "QTYBONUSSTR",
        "PRICE", "GROSSAMOUNT", "MDSTRING", "LDISCAMOUNT", "DPP", "TAXVAL", "NETAMOUNT"
    ]
    for c in sales_cols_fixed:
        if c in ["QTYPCS", "QTY", "QTYBONUSSTR", "PRICE", "GROSSAMOUNT", "LDISCAMOUNT", "DPP", "TAXVAL", "NETAMOUNT"]:
            ensure_col(sales_df, c, 0.0)
        else:
            ensure_col(sales_df, c, "")

    for c in ["SUBNAME", "SUB", "SUBADDRESS", "SUBKOTA", "JPSNAMA_CHANNEL", "BRG", "BRGNAME",
              "UNIT", "PACKAGING", "INVOICENO", "SALESORDER", "SALESMAN", "QTYSTR", "MDSTRING"]:
        sales_df[c] = sales_df[c].apply(s)

    sales_df = to_float_series(
        sales_df,
        ["QTYPCS", "QTY", "QTYBONUSSTR", "PRICE", "GROSSAMOUNT", "LDISCAMOUNT", "DPP", "TAXVAL", "NETAMOUNT"]
    )
    sales_df = sales_df.copy()
    sales_df["_ROWID"] = range(len(sales_df))

    # Effective channel (from SUB map)
    def eff_channel(row):
        sub = s(row.get("SUB", ""))
        if sub in channel_map and channel_map[sub]:
            return channel_map[sub]
        return s(row.get("JPSNAMA_CHANNEL", ""))

    sales_df["EffectiveChannel"] = sales_df.apply(eff_channel, axis=1)

    promo_needed = [
        "KODE_BARANG", "PROMO_LABEL", "PROMO_GROUP_ID", "PROMO_GROUP", "PROMO_ACTIVE",
        "TIER_NO", "TRIGGER_QTY", "TRIGGER_UNIT", "BENEFIT_TYPE", "BENEFIT_VALUE", "BENEFIT_UNIT"
    ]
    for c in promo_needed:
        ensure_col(promo_df, c, "")

    promo_df["KODE_BARANG"] = promo_df["KODE_BARANG"].apply(s)
    promo_df["PROMO_LABEL"] = promo_df["PROMO_LABEL"].apply(s)
    promo_df["PROMO_GROUP_ID"] = promo_df["PROMO_GROUP_ID"].apply(s)
    promo_df["PROMO_GROUP"] = promo_df["PROMO_GROUP"].apply(s)
    promo_df["TRIGGER_UNIT"] = promo_df["TRIGGER_UNIT"].apply(s)

    promo_df["TRIGGER_QTY"] = promo_df["TRIGGER_QTY"].apply(parse_number_id)
    promo_df["TIER_NO"] = pd.to_numeric(promo_df["TIER_NO"], errors="coerce").fillna(0).astype(int)

    promo_df["BENEFIT_UNIT"] = promo_df["BENEFIT_UNIT"].apply(s)
    promo_df["BENEFIT_TYPE"] = promo_df["BENEFIT_TYPE"].apply(s).str.upper()
    promo_df["BENEFIT_VALUE"] = promo_df["BENEFIT_VALUE"].apply(s)

    if "PROMO_ACTIVE" in promo_df.columns:
        def is_active(v):
            if pd.isna(v):
                return True
            if isinstance(v, bool):
                return v
            return str(v).strip().lower() in ["true", "1", "yes", "y"]
        promo_df = promo_df[promo_df["PROMO_ACTIVE"].apply(is_active)].copy()

    # outputs + debug
    sales_df.loc[:, "HAS_ANY_PROGRAM"] = False
    sales_df.loc[:, "HAS_ELIGIBLE_PROGRAM"] = False
    sales_df.loc[:, "Expected_Pabrik"] = 0.0

    sales_df.loc[:, "Debug_ProgramKeysEligible"] = ""
    sales_df.loc[:, "Debug_ProgramKeysApplied"] = ""
    sales_df.loc[:, "Debug_TriggerUnit"] = ""
    sales_df.loc[:, "Debug_TriggerUnitSource"] = ""
    sales_df.loc[:, "Debug_TriggerMetric"] = 0.0
    sales_df.loc[:, "Debug_PickedTier"] = 0
    sales_df.loc[:, "Debug_SkipReason"] = ""
    sales_df.loc[:, "Debug_ProgramLock_ClaimedPct"] = ""
    sales_df.loc[:, "Debug_ProgramLock_SelectedPctPrograms"] = ""
    sales_df.loc[:, "_PCT_PARTS_PABRIK"] = [list() for _ in range(len(sales_df))]
    sales_df.loc[:, "_PCT_PARTS_INTERNAL"] = [list() for _ in range(len(sales_df))]
    sales_df.loc[:, "_RP_PABRIK"] = 0.0

    # Build candidate rows by channel (use EffectiveChannel!)
    merged = sales_df.merge(promo_df, left_on="BRG", right_on="KODE_BARANG", how="left", suffixes=("", "_P"))
    merged["CHANNEL_OK"] = merged.apply(
        lambda r: channel_ok(r.get("PROMO_GROUP", ""), r.get("EffectiveChannel", ""), r.get("PROMO_GROUP_ID", ""), r.get("SUB", "")),
        axis=1
    )
    cand = merged[(merged["KODE_BARANG"].notna()) & (merged["CHANNEL_OK"] == True)].copy()
    if cand.empty:
        return finalize(sales_df, sales_cols_fixed)

    any_rowids = cand["_ROWID"].dropna().astype(int).unique().tolist()
    sales_df.loc[sales_df["_ROWID"].isin(any_rowids), "HAS_ANY_PROGRAM"] = True

    cand["PGID"] = cand["PROMO_GROUP_ID"].apply(s)
    cand["PLABEL"] = cand["PROMO_LABEL"].apply(s)
    cand["PROGRAM_KEY"] = cand["PGID"] + "||" + cand["PLABEL"]
    cand["IS_NON_GROUP"] = cand["PGID"].str.upper().eq("NON_GROUP")

    # Program scope per invoice+program_key
    program_scopes: Dict[Tuple[str, str], List[int]] = {}
    program_defs: Dict[Tuple[str, str], Dict] = {}
    for (inv, program_key), g in cand.groupby(["INVOICENO", "PROGRAM_KEY"], sort=True):
        inv = s(inv); program_key = s(program_key)
        rowids = g["_ROWID"].dropna().astype(int).unique().tolist()
        idxs = sales_df.index[sales_df["_ROWID"].isin(rowids)].tolist()
        program_scopes[(inv, program_key)] = idxs
        program_defs[(inv, program_key)] = {
            "pgid": s(g["PGID"].iloc[0]),
            "plabel": s(g["PLABEL"].iloc[0]),
            "is_non_group": bool(g["IS_NON_GROUP"].iloc[0])
        }
        for idx in idxs:
            cur = sales_df.at[idx, "Debug_ProgramKeysEligible"]
            sales_df.at[idx, "Debug_ProgramKeysEligible"] = (cur + (";" if cur else "") + program_key)

    # PROGRAM LOCK (DISC_PCT grouped only) — uses mdstring per invoice
    inv_claimed_pct: Dict[str, Set[float]] = {}
    for inv, g in sales_df.groupby("INVOICENO"):
        claimed = []
        for md in g["MDSTRING"].tolist():
            claimed.extend(parse_mdstring_pct(md))
        claimed = [round(x, 4) for x in claimed if abs(x) > 1e-9]
        inv_claimed_pct[s(inv)] = set(claimed)

    inv_selected_pct_programs: Dict[str, Set[str]] = {}
    for inv, g in cand.groupby("INVOICENO"):
        inv = s(inv)
        claimed = inv_claimed_pct.get(inv, set())
        if not claimed:
            inv_selected_pct_programs[inv] = set()
            continue

        scores: Dict[str, int] = {}
        for program_key in g["PROGRAM_KEY"].unique().tolist():
            program_key = s(program_key)
            if program_defs.get((inv, program_key), {}).get("is_non_group", False):
                continue
            idxs = program_scopes.get((inv, program_key), [])
            if not idxs:
                continue
            scope = sales_df.loc[idxs]
            sub = s(scope["SUB"].iloc[0])
            eff_channel = s(scope["EffectiveChannel"].iloc[0])
            pgid = program_defs[(inv, program_key)]["pgid"]
            plabel = program_defs[(inv, program_key)]["plabel"]

            brgs = scope["BRG"].apply(s).unique().tolist()
            prog_rows = promo_df[
                (promo_df["PROMO_GROUP_ID"].apply(s) == pgid) &
                (promo_df["PROMO_LABEL"].apply(s) == plabel) &
                (promo_df["KODE_BARANG"].apply(s).isin(brgs))
            ].copy()
            if prog_rows.empty:
                continue

            prog_rows = prog_rows[prog_rows.apply(lambda r: channel_ok(r.get("PROMO_GROUP", ""), eff_channel, r.get("PROMO_GROUP_ID", ""), sub), axis=1)].copy()
            if prog_rows.empty:
                continue

            pct_rows = prog_rows[prog_rows["BENEFIT_TYPE"].str.upper() == "DISC_PCT"]
            if pct_rows.empty:
                continue

            program_pcts: Set[float] = set()
            for v in pct_rows["BENEFIT_VALUE"].tolist():
                for p in parse_pct_chain(s(v)):
                    if abs(p) > 1e-9:
                        program_pcts.add(round(p, 4))
            if not program_pcts:
                continue

            score = len(program_pcts.intersection(claimed))
            scores[program_key] = score

        if not scores:
            inv_selected_pct_programs[inv] = set()
            continue

        max_score = max(scores.values())
        if max_score <= 0:
            inv_selected_pct_programs[inv] = set()
        else:
            inv_selected_pct_programs[inv] = {k for k, sc in scores.items() if sc == max_score}

    for idx, r in sales_df.iterrows():
        inv = s(r["INVOICENO"])
        claimed = sorted(inv_claimed_pct.get(inv, set()))
        selected = sorted(inv_selected_pct_programs.get(inv, set()))
        sales_df.at[idx, "Debug_ProgramLock_ClaimedPct"] = ",".join([str(x).rstrip("0").rstrip(".") for x in claimed])
        sales_df.at[idx, "Debug_ProgramLock_SelectedPctPrograms"] = ";".join(selected)

    # Compute expected
    rp_line = pd.Series(0.0, index=sales_df.index)
    pct_tasks: List[Dict] = []
    eligible_rowids = set()

    # PASS 1 - RP
    for (inv, program_key) in sorted(program_scopes.keys()):
        idxs = program_scopes[(inv, program_key)]
        if not idxs:
            continue

        scope = sales_df.loc[idxs].copy()
        sub = s(scope["SUB"].iloc[0])
        eff_channel = s(scope["EffectiveChannel"].iloc[0])
        pgid = program_defs[(inv, program_key)]["pgid"]
        plabel = program_defs[(inv, program_key)]["plabel"]
        is_non_group = program_defs[(inv, program_key)]["is_non_group"]

        brgs = scope["BRG"].apply(s).unique().tolist()
        prog_rows = promo_df[
            (promo_df["PROMO_GROUP_ID"].apply(s) == pgid) &
            (promo_df["PROMO_LABEL"].apply(s) == plabel) &
            (promo_df["KODE_BARANG"].apply(s).isin(brgs))
        ].copy()
        if prog_rows.empty:
            continue

        prog_rows = prog_rows[prog_rows.apply(lambda r: channel_ok(r.get("PROMO_GROUP", ""), eff_channel, r.get("PROMO_GROUP_ID", ""), sub), axis=1)].copy()
        if prog_rows.empty:
            continue

        trigger_unit, tu_source = choose_trigger_unit_satpam(prog_rows)
        if trigger_unit is None:
            for idx in idxs:
                sales_df.at[idx, "Debug_SkipReason"] = add_reason(sales_df.at[idx, "Debug_SkipReason"], "SKIP: trigger unit UNKNOWN (rp)")
                sales_df.at[idx, "Debug_TriggerUnitSource"] = "UNKNOWN"
            continue

        if not is_non_group:
            metric = float(scope["GROSSAMOUNT"].sum() or 0.0) if trigger_unit == "GROSSAMOUNT" else float(scope.apply(lambda r: qty_in_unit(r, trigger_unit), axis=1).sum() or 0.0)
            picked_tier, tier_rows = pick_best_tier(prog_rows, metric)
            if tier_rows.empty:
                continue

            tier_rows = dedupe_grouped_benefits(tier_rows)

            for idx in idxs:
                eligible_rowids.add(int(sales_df.at[idx, "_ROWID"]))
                sales_df.at[idx, "Debug_TriggerUnit"] = trigger_unit
                sales_df.at[idx, "Debug_TriggerUnitSource"] = tu_source
                sales_df.at[idx, "Debug_TriggerMetric"] = metric
                sales_df.at[idx, "Debug_PickedTier"] = picked_tier

            disc_rp_rows = tier_rows[tier_rows["BENEFIT_TYPE"].str.upper() == "DISC_RP"].copy()
            if disc_rp_rows.empty:
                continue

            line_gross = scope["GROSSAMOUNT"].astype(float); sum_gross = float(line_gross.sum() or 0.0)
            line_pcs = scope.apply(lambda r: qty_in_unit(r, "PCS"), axis=1).astype(float); sum_pcs = float(line_pcs.sum() or 0.0)
            line_ctn = scope.apply(lambda r: qty_in_unit(r, "CTN"), axis=1).astype(float); sum_ctn = float(line_ctn.sum() or 0.0)

            for _, tr in disc_rp_rows.iterrows():
                bunit = norm(tr.get("BENEFIT_UNIT", "PCS"))
                rp = parse_number_id(tr.get("BENEFIT_VALUE", "0"))
                rp_dpp = rp / 1.11

                if bunit == "GROSSAMOUNT":
                    total_rp = rp_dpp
                    add = (total_rp * (line_gross / sum_gross)) if sum_gross > 0 else 0.0
                elif bunit == "PCS":
                    total_rp = rp_dpp * sum_pcs
                    add = (total_rp * (line_pcs / sum_pcs)) if sum_pcs > 0 else 0.0
                elif bunit in ["CTN", "KRT"]:
                    total_rp = rp_dpp * sum_ctn
                    add = (total_rp * (line_ctn / sum_ctn)) if sum_ctn > 0 else 0.0
                else:
                    total_rp = rp_dpp * sum_pcs
                    add = (total_rp * (line_pcs / sum_pcs)) if sum_pcs > 0 else 0.0

                if hasattr(add, "index"):
                    for idx in idxs:
                        rp_line.loc[idx] += float(add.loc[idx])
                else:
                    for idx in idxs:
                        rp_line.loc[idx] += float(add)

                for idx in idxs:
                    cur = sales_df.at[idx, "Debug_ProgramKeysApplied"]
                    sales_df.at[idx, "Debug_ProgramKeysApplied"] = (cur + (";" if cur else "") + program_key)

        else:
            for idx in idxs:
                line = sales_df.loc[idx]
                brg = s(line["BRG"])
                rows_item = prog_rows[prog_rows["KODE_BARANG"].apply(s) == brg].copy()
                if rows_item.empty:
                    continue

                trigger_unit_line, tu_source_line = choose_trigger_unit_satpam(rows_item)
                if trigger_unit_line is None:
                    sales_df.at[idx, "Debug_SkipReason"] = add_reason(sales_df.at[idx, "Debug_SkipReason"], "SKIP: trigger unit UNKNOWN (rp/non_group)")
                    sales_df.at[idx, "Debug_TriggerUnitSource"] = "UNKNOWN"
                    continue

                metric = float(line["GROSSAMOUNT"]) if trigger_unit_line == "GROSSAMOUNT" else qty_in_unit(line, trigger_unit_line)
                picked_tier, tier_rows = pick_best_tier(rows_item, metric)
                if tier_rows.empty:
                    continue

                eligible_rowids.add(int(line["_ROWID"]))
                sales_df.at[idx, "Debug_TriggerUnit"] = trigger_unit_line
                sales_df.at[idx, "Debug_TriggerUnitSource"] = tu_source_line
                sales_df.at[idx, "Debug_TriggerMetric"] = metric
                sales_df.at[idx, "Debug_PickedTier"] = picked_tier

                disc_rp_rows = tier_rows[tier_rows["BENEFIT_TYPE"].str.upper() == "DISC_RP"].copy()
                if disc_rp_rows.empty:
                    continue

                rp_add = 0.0
                for _, tr in disc_rp_rows.iterrows():
                    bunit = norm(tr.get("BENEFIT_UNIT", "PCS"))
                    rp = parse_number_id(tr.get("BENEFIT_VALUE", "0"))
                    rp_dpp = rp / 1.11
                    rp_add += rp_dpp * qty_in_unit(line, bunit)

                if rp_add:
                    rp_line.loc[idx] += rp_add
                    cur = sales_df.at[idx, "Debug_ProgramKeysApplied"]
                    sales_df.at[idx, "Debug_ProgramKeysApplied"] = (cur + (";" if cur else "") + program_key)

    sales_df.loc[:, "_RP_PABRIK"] = rp_line.values

    # PASS 2 - PCT collect (with lock)
    for (inv, program_key) in sorted(program_scopes.keys()):
        idxs = program_scopes[(inv, program_key)]
        if not idxs:
            continue
        scope = sales_df.loc[idxs].copy()
        sub = s(scope["SUB"].iloc[0])
        eff_channel = s(scope["EffectiveChannel"].iloc[0])
        pgid = program_defs[(inv, program_key)]["pgid"]
        plabel = program_defs[(inv, program_key)]["plabel"]
        is_non_group = program_defs[(inv, program_key)]["is_non_group"]

        if not is_non_group:
            selected = inv_selected_pct_programs.get(s(inv), set())
            if selected and (program_key not in selected):
                for idx in idxs:
                    sales_df.at[idx, "Debug_SkipReason"] = add_reason(sales_df.at[idx, "Debug_SkipReason"], f"LOCK_SKIP: pct program {program_key} not matching MDSTRING")
                continue

        brgs = scope["BRG"].apply(s).unique().tolist()
        prog_rows = promo_df[
            (promo_df["PROMO_GROUP_ID"].apply(s) == pgid) &
            (promo_df["PROMO_LABEL"].apply(s) == plabel) &
            (promo_df["KODE_BARANG"].apply(s).isin(brgs))
        ].copy()
        if prog_rows.empty:
            continue
        prog_rows = prog_rows[prog_rows.apply(lambda r: channel_ok(r.get("PROMO_GROUP", ""), eff_channel, r.get("PROMO_GROUP_ID", ""), sub), axis=1)].copy()
        if prog_rows.empty:
            continue

        trigger_unit, tu_source = choose_trigger_unit_satpam(prog_rows)
        if trigger_unit is None:
            for idx in idxs:
                sales_df.at[idx, "Debug_SkipReason"] = add_reason(sales_df.at[idx, "Debug_SkipReason"], "SKIP: trigger unit UNKNOWN (pct)")
                sales_df.at[idx, "Debug_TriggerUnitSource"] = "UNKNOWN"
            continue

        if is_non_group:
            for idx in idxs:
                line = sales_df.loc[idx]
                brg = s(line["BRG"])
                rows_item = prog_rows[prog_rows["KODE_BARANG"].apply(s) == brg].copy()
                if rows_item.empty:
                    continue

                trigger_unit_line, tu_source_line = choose_trigger_unit_satpam(rows_item)
                if trigger_unit_line is None:
                    sales_df.at[idx, "Debug_SkipReason"] = add_reason(sales_df.at[idx, "Debug_SkipReason"], "SKIP: trigger unit UNKNOWN (pct/non_group)")
                    sales_df.at[idx, "Debug_TriggerUnitSource"] = "UNKNOWN"
                    continue

                metric = float(line["GROSSAMOUNT"]) if trigger_unit_line == "GROSSAMOUNT" else qty_in_unit(line, trigger_unit_line)
                picked_tier, tier_rows = pick_best_tier(rows_item, metric)
                if tier_rows.empty:
                    continue
                disc_pct_rows = tier_rows[tier_rows["BENEFIT_TYPE"].str.upper() == "DISC_PCT"].copy()
                if disc_pct_rows.empty:
                    continue
                pct_parts = []
                for _, tr in disc_pct_rows.iterrows():
                    pct_parts.extend(parse_pct_chain(s(tr.get("BENEFIT_VALUE", ""))))
                if pct_parts:
                    pct_tasks.append({"indices": [idx], "pct_parts": pct_parts, "program_key": program_key})
                    cur = sales_df.at[idx, "_PCT_PARTS_PABRIK"]
                    if not isinstance(cur, list):
                        cur = []
                    cur.extend(pct_parts)
                    sales_df.at[idx, "_PCT_PARTS_PABRIK"] = cur
        else:
            metric = float(scope["GROSSAMOUNT"].sum() or 0.0) if trigger_unit == "GROSSAMOUNT" else float(scope.apply(lambda r: qty_in_unit(r, trigger_unit), axis=1).sum() or 0.0)
            picked_tier, tier_rows = pick_best_tier(prog_rows, metric)
            if tier_rows.empty:
                continue

            tier_rows = dedupe_grouped_benefits(tier_rows)

            disc_pct_rows = tier_rows[tier_rows["BENEFIT_TYPE"].str.upper() == "DISC_PCT"].copy()
            if disc_pct_rows.empty:
                continue

            pct_parts_scope = []
            for _, tr in disc_pct_rows.iterrows():
                pct_parts_scope.extend(parse_pct_chain(s(tr.get("BENEFIT_VALUE", ""))))
            if pct_parts_scope:
                pct_tasks.append({"indices": idxs, "pct_parts": pct_parts_scope, "program_key": program_key})
                for idx in idxs:
                    cur = sales_df.at[idx, "_PCT_PARTS_PABRIK"]
                    if not isinstance(cur, list):
                        cur = []
                    cur.extend(pct_parts_scope)
                    sales_df.at[idx, "_PCT_PARTS_PABRIK"] = cur

    # Apply % after rp_line known
    expected = rp_line.copy()
    for task in pct_tasks:
        idxs = task["indices"]; pct_parts = task["pct_parts"]; program_key = task.get("program_key", "")
        if not idxs or not pct_parts:
            continue
        scope = sales_df.loc[idxs].copy()
        rem = (scope["GROSSAMOUNT"].astype(float) - rp_line.loc[idxs]).clip(lower=0.0)
        base = float(rem.sum() or 0.0)
        if base <= 0:
            continue
        pct_total = sequential_pct_discount(base, pct_parts)
        if pct_total <= 0:
            continue
        srem = float(rem.sum() or 0.0)
        shares = (rem / srem) if srem > 0 else 0.0
        if hasattr(shares, "iloc"):
            for i, idx in enumerate(scope.index):
                expected.loc[idx] += float(pct_total * shares.iloc[i])

        for idx in idxs:
            cur = sales_df.at[idx, "Debug_ProgramKeysApplied"]
            if program_key:
                sales_df.at[idx, "Debug_ProgramKeysApplied"] = (cur + (";" if cur else "") + program_key)

    sales_df.loc[:, "Expected_Pabrik"] = expected.values
    sales_df.loc[sales_df["_ROWID"].isin(list(eligible_rowids)), "HAS_ELIGIBLE_PROGRAM"] = True

    # ---------------------------
    # INTERNAL expected (v15)
    # ---------------------------
    sales_df.loc[:, "Expected_Internal"] = 0.0
    if internal_rules is not None and (not internal_rules.empty):
        for inv, g in sales_df.groupby("INVOICENO", sort=False):
            inv = s(inv)
            idxs = g.index.tolist()
            if not idxs:
                continue

            invoice_gross = float(g["GROSSAMOUNT"].sum() or 0.0)
            eff_channel = s(g["EffectiveChannel"].iloc[0])
            sub = s(g["SUB"].iloc[0])

            r0 = internal_rules[internal_rules["CHANNEL"].apply(lambda x: internal_channel_match(x, eff_channel))].copy()
            r0 = r0[(r0["SUB"].apply(lambda x: (s(x) == "") or (norm(x) == norm(sub))))].copy()
            if r0.empty:
                continue

            rem_line = (g["GROSSAMOUNT"].astype(float) - g["Expected_Pabrik"].astype(float)).clip(lower=0.0)
            rem_total = float(rem_line.sum() or 0.0)
            if rem_total <= 0:
                continue

            used_any_discount = False

            # Item-specific rules first (if any)
            for brg, gi in g.groupby("BRG", sort=False):
                brg = s(brg)
                rr_item = r0[(r0["KODE_BARANG"].apply(lambda x: norm(x) == norm(brg)))].copy()
                if rr_item.empty:
                    continue
                picked = pick_internal_rule(rr_item, invoice_gross)
                if picked.empty:
                    continue
                pct_parts = []
                for v in picked["DISC_PCT"].tolist():
                    pct_parts.extend(parse_pct_chain(s(v)))
                if not pct_parts:
                    continue

                gi_idxs = gi.index.tolist()
                gi_rem = rem_line.loc[gi_idxs]
                base = float(gi_rem.sum() or 0.0)
                if base <= 0:
                    continue
                disc = sequential_pct_discount(base, pct_parts)
                if disc <= 0:
                    continue
                for idx in gi_idxs:
                    cur = sales_df.at[idx, "_PCT_PARTS_INTERNAL"]
                    if not isinstance(cur, list):
                        cur = []
                    cur.extend(pct_parts)
                    sales_df.at[idx, "_PCT_PARTS_INTERNAL"] = cur
                shares = gi_rem / float(gi_rem.sum() or 1.0)
                for j, idx in enumerate(gi_idxs):
                    sales_df.at[idx, "Expected_Internal"] += float(disc * shares.iloc[j])
                used_any_discount = True

            # General rule if no item-specific matched
            if not used_any_discount:
                rr_gen = r0[r0["KODE_BARANG"].apply(lambda x: s(x) == "")].copy()
                picked = pick_internal_rule(rr_gen, invoice_gross)
                if picked.empty:
                    continue
                pct_parts = []
                for v in picked["DISC_PCT"].tolist():
                    pct_parts.extend(parse_pct_chain(s(v)))
                if not pct_parts:
                    continue
                disc = sequential_pct_discount(rem_total, pct_parts)
                if disc <= 0:
                    continue
                for idx in idxs:
                    cur = sales_df.at[idx, "_PCT_PARTS_INTERNAL"]
                    if not isinstance(cur, list):
                        cur = []
                    cur.extend(pct_parts)
                    sales_df.at[idx, "_PCT_PARTS_INTERNAL"] = cur
                shares = rem_line / float(rem_total or 1.0)
                for idx in idxs:
                    sales_df.at[idx, "Expected_Internal"] += float(disc * shares.loc[idx])

    
# ---------------------------
    # BONUS satpam (v16+bonus)
    # Bonus definition:
    # - MDSTRING contains 100% (free goods) -> treated as BONUS line
    # - Expected bonus is computed from Dataset Diskon (pabrik) where BENEFIT_TYPE = BONUS_QTY/BONUS
    #   using the same Trigger/Tier rules as discount engine (NON_GROUP per-line; grouped per-invoice).
    # - Expected bonus is allocated to bonus lines (MDSTRING=100%) for the eligible item(s).
    # ---------------------------
    sales_df.loc[:, "Actual_BonusQty"] = sales_df.apply(
        lambda r: float(qty_in_unit(r, "PCS")) if mdstring_is_bonus(r.get("MDSTRING", "")) else 0.0,
        axis=1
    )
    compute_expected_bonus_from_rules(
        sales_df=sales_df,
        rules_df=promo_df,
        channel_col="EffectiveChannel",
        expected_col="Expected_Bonus_Pabrik",
        debug_reason_prefix="BONUS_PABRIK"
    )
    # Internal bonus: template internal currently focuses on discount pct; keep 0 unless future internal rules add bonus columns.
    sales_df.loc[:, "Expected_Bonus_Internal"] = 0.0
    return finalize(sales_df, sales_cols_fixed)

# ---------------------------
# Endpoints
# ---------------------------
@app.post("/validate_json")
async def validate_json(
    sales: UploadFile = File(None),
    promo: UploadFile = File(None),
    channel: UploadFile = File(None),
    internal: UploadFile = File(None),
):
    # Server-side guard (in case someone calls API directly)
    if sales is None or promo is None or channel is None:
        return JSONResponse(status_code=400, content={"ok": False, "error": REQUIRED_MISSING_MSG})

    try:
        sales_bytes = await sales.read()
        promo_bytes = await promo.read()
        channel_bytes = await channel.read()
        internal_bytes = None
        if internal is not None:
            try:
                internal_bytes = await internal.read()
            except:
                internal_bytes = None

        out_df = run_engine(sales_bytes, promo_bytes, channel_bytes, internal_bytes)

        file_id = str(uuid.uuid4())[:8]
        base_dir = os.path.dirname(os.path.abspath(__file__))
        out_dir = os.path.join(base_dir, "output")
        out_path = os.path.join(out_dir, f"hasil_validasi_{file_id}.xlsx")
        write_excel(out_df, out_path)

        counts = out_df["StatusValidasi"].value_counts(dropna=False).to_dict()
        return JSONResponse({
            "ok": True,
            "file_id": file_id,
            "download_url": f"/download/{file_id}",
            "counts": {"A": int(counts.get("A", 0)), "B": int(counts.get("B", 0)), "C": int(counts.get("C", 0))},
        })
    except Exception as e:
        return JSONResponse(status_code=500, content={"ok": False, "error": str(e), "trace": traceback.format_exc()})

@app.post("/validate")
async def validate(
    sales: UploadFile = File(None),
    promo: UploadFile = File(None),
    channel: UploadFile = File(None),
    internal: UploadFile = File(None),
):
    if sales is None or promo is None or channel is None:
        return JSONResponse(status_code=400, content={"ok": False, "error": REQUIRED_MISSING_MSG})

    try:
        sales_bytes = await sales.read()
        promo_bytes = await promo.read()
        channel_bytes = await channel.read()
        internal_bytes = None
        if internal is not None:
            try:
                internal_bytes = await internal.read()
            except:
                internal_bytes = None

        out_df = run_engine(sales_bytes, promo_bytes, channel_bytes, internal_bytes)

        base_dir = os.path.dirname(os.path.abspath(__file__))
        out_dir = os.path.join(base_dir, "output")
        out_path = os.path.join(out_dir, "hasil_validasi.xlsx")
        write_excel(out_df, out_path)

        return FileResponse(
            out_path,
            media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            filename="hasil_validasi.xlsx"
        )
    except Exception as e:
        return JSONResponse(status_code=500, content={"ok": False, "error": str(e), "trace": traceback.format_exc()})

@app.get("/download/{file_id}")
def download(file_id: str):
    base_dir = os.path.dirname(os.path.abspath(__file__))
    out_path = os.path.join(base_dir, "output", f"hasil_validasi_{file_id}.xlsx")
    if not os.path.exists(out_path):
        return JSONResponse(status_code=404, content={"detail": "File not found"})
    return FileResponse(
        out_path,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        filename="hasil_validasi.xlsx"
    )
