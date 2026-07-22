#!/usr/bin/env python3
"""
Layer 2 — Optimized Trexsim Expression Generator.

Emits highly targeted Trexsim alpha expressions focusing exclusively on 
proven IR > 0.10 structures: Sub-industry Neutralized Time-Series Ranking, 
Fundamental Volatility Anchoring, and Intraday/Macro correlations.
"""
import argparse, itertools, json, hashlib, csv, os, re

# ----------------------------------------------------------------------------
# 1. OPTIMIZED BASE TEMPLATES (IR > 0.07 TARGETS)
#    {d}, {d2} are horizon slots filled from `horizons`.
# ----------------------------------------------------------------------------
BASES = [
    # ---- Heavy Hitters: Sub-Industry Neutralized Reversion -----------------
    dict(name="opt_subind_decay", 
         expr="-ts_rank(cs_indneut(ts_decay_linear(ret1, {d}), subindustry), 9)", 
         horizons=[5, 8, 13], sign=+1, family="reversal_subind",
         paper="Derived from 0.111 IR Ledger Winner (Cleaned idiosyncratic momentum)"),
         
    dict(name="opt_subind_gap", 
         expr="-ts_rank(cs_indneut((open - ts_delay(close, 1))/at_zero2nan(ts_delay(close, 1)), subindustry), {d})", 
         horizons=[5, 9, 20], sign=+1, family="reversal_subind",
         paper="Overnight gap fade strictly peer-neutralized"),

    # ---- Heavy Hitters: Fundamental Volatility Anchoring -------------------
    dict(name="fund_fcf_dip", 
         expr="cs_rank((ts_delay(close, {d}) - close) / at_zero2nan(close)) * cs_rank(ts_fill(free_cash_flow_to_total_debt_ttm))", 
         horizons=[4, 7, 10], sign=+1, family="fundamental_anchor",
         paper="Derived from 0.116 IR Ledger Winner (High FCF buying on dips)"),
         
    dict(name="fund_roe_dip", 
         expr="cs_rank((ts_delay(close, {d}) - close) / at_zero2nan(close)) * cs_rank(ts_fill(return_on_equity))", 
         horizons=[4, 7, 10], sign=+1, family="fundamental_anchor",
         paper="High ROE buying on dips"),
         
    dict(name="fund_ebitda_dip", 
         expr="cs_rank((ts_delay(close, {d}) - close) / at_zero2nan(close)) * cs_rank(ts_fill(ebitda_margin))", 
         horizons=[4, 7, 10], sign=+1, family="fundamental_anchor",
         paper="High EBITDA margin buying on dips"),

    # ---- High-Quality Intraday Arbitrage -----------------------------------
    dict(name="intra_vwap_rev", 
         expr="-(close - vwap_last_hour) / at_zero2nan(vwap_last_hour)", 
         horizons=[None], sign=+1, family="intraday_rev",
         paper="Intraday VWAP reversion (End of day settlement arbitrage)"),
         
    dict(name="intra_vol_shock", 
         expr="cs_rank(-(close_price_last_hour - close) / at_zero2nan(close)) * cs_rank(volume_last_hour / at_zero2nan(ts_mean(volume, 20)))", 
         horizons=[None], sign=+1, family="intraday_rev",
         paper="Late-day price drop confirmed by extreme late volume"),
         
    dict(name="intra_trend_strength", 
         expr="cs_zscore(vwap_last_hour / at_zero2nan(vwap_first_hour))", 
         horizons=[None], sign=+1, family="intraday_trend",
         paper="First to last hour VWAP institutional buying trend"),

    # ---- Macro-Conditioned Shifts ------------------------------------------
    dict(name="macro_vix_shift", 
         expr="np.where(ret1_vix > 0.05, -(close - open) / at_zero2nan(open), -ts_decay_linear(ret1, {d}))", 
         horizons=[5, 10], sign=+1, family="macro_cond",
         paper="High VIX forces aggressive intraday reversion, otherwise standard decay"),
         
    dict(name="macro_fomc_hedge", 
         expr="np.where(days_since_last_fomc_meeting < 3, -ts_diff(close, 2), ts_rank(ret20, {d}))", 
         horizons=[20, 60], sign=+1, family="macro_cond",
         paper="Post-FOMC strict short reversion, otherwise trend following"),
         
    dict(name="macro_gold_hedge", 
         expr="cs_rank(ts_corr2(ret1, ret1_gld, {d})) * cs_rank(ret20)", 
         horizons=[20, 40, 60], sign=+1, family="macro_cond",
         paper="Stocks trending positively while correlating with Gold (Safe Haven Momentum)"),
]

# ----------------------------------------------------------------------------
# 2. STRICT GRAMMAR AXES
# ----------------------------------------------------------------------------
# Tightened to prevent structural noise. Bases are already heavily engineered.
TRANSFORMS = [
    ("raw",    "{x}"),
    ("rank",   "cs_rank({x})"),
    ("zscore", "cs_zscore({x})"),
]
NEUTS = [
    ("none",   "{x}"),
    ("subind", "cs_indneut({x},subindustry)"),
]

# Families where neutralization or transformations are mathematically destructive
NO_NEUT_FAMILIES = {"reversal_subind", "intraday_trend", "intraday_rev"}
PRE_NORMED = {"opt_subind_decay", "opt_subind_gap", "fund_fcf_dip", "fund_roe_dip", "fund_ebitda_dip"}

VAR_RE = re.compile(r'\b(open|high|low|close|volume|vwap_first_hour|vwap_last_hour|ret1|ret5|ret10|ret20|mktcap|industry|sector|subindustry|ebitda_margin|ev_to_t12m_free_cash_flow|free_cash_flow_to_total_debt_ttm|price_to_book_ratio|net_debt_to_ebitda|return_on_equity|ret1_vix|ret1_spx|ret1_gld|close_price_last_hour|volume_last_hour|days_since_last_fomc_meeting)\b')
CUSTOM_OPS = ["ts_decay_linear","ts_cov","ts_corr2","ts_argmax","ts_argmin","signedpower","ts_sma_cn","cs_scale1"]

def est_lookback(expr):
    nums = [int(n) for n in re.findall(r"(?:,|\()\s*(\d{1,3})\s*(?:\)|,)", expr)]
    base = max(nums) if nums else 20
    if "231" in expr or "252" in expr or "483" in expr: base = max(base, 505 if "483" in expr else 260)
    return base + 55

def turnover_bucket(family, expr):
    if family in ("fundamental_anchor", "macro_cond"): return "low"
    if any(k in expr for k in ("vwap_last_hour", "close_price_last_hour", "ret1_vix")): return "high"
    return "mid"

def gen(max_per_base=None):
    out, seen = [], set()
    for b in BASES:
        h2s = b.get("horizons2", [None])
        combos = []
        for d, d2 in itertools.product(b["horizons"], h2s):
            e = b["expr"]
            if d  is not None: e = e.replace("{d}", str(d))
            if d2 is not None: e = e.replace("{d2}", str(d2))
            combos.append(e)
        for core in combos:
            transforms = [("raw","{x}")] if b["name"] in PRE_NORMED else TRANSFORMS
            neuts = [("none","{x}")] if b["family"] in NO_NEUT_FAMILIES or b["name"] in PRE_NORMED else NEUTS
            for (tn, tt), (nn, nt) in itertools.product(transforms, neuts):
                signed = nt.format(x=core)
                body   = tt.format(x=signed)
                signs  = [ "+", "-" ] if b.get("sign", 0) == 0 else [ "+" ] 
                for s in signs:
                    expr = body if s == "+" else "-(%s)" % body
                    key  = hashlib.md5(expr.encode()).hexdigest()
                    if key in seen: continue
                    seen.add(key)
                    out.append(dict(
                        id=f"{b['name']}__{tn}__{nn}__{s}{len(out):05d}",
                        family=b["family"], base=b["name"], paper=b["paper"],
                        transform=tn, neut=nn, sign=s,
                        expression="alpha = " + expr,
                        needs=sorted(set(VAR_RE.findall(expr))),
                        custom_ops=[c for c in CUSTOM_OPS if c in expr],
                        lookback=est_lookback(expr),
                        turnover=turnover_bucket(b["family"], expr),
                        jkp="high_conviction",
                    ))
    return out

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default=".")
    args = ap.parse_args()
    rows = gen()
    jl = os.path.join(args.out, "expressions.jsonl")
    with open(jl, "w") as f:
        for r in rows: f.write(json.dumps(r) + "\n")
    cs = os.path.join(args.out, "expressions_summary.csv")
    with open(cs, "w", newline="") as f:
        w = csv.writer(f); w.writerow(["id","family","base","transform","neut","lookback","turnover","jkp","expression"])
        for r in rows: w.writerow([r["id"],r["family"],r["base"],r["transform"],r["neut"],r["lookback"],r["turnover"],r["jkp"],r["expression"]])
    fams = {}
    for r in rows: fams[r["family"]] = fams.get(r["family"],0)+1
    print(f"Generated {len(rows)} highly targeted expressions -> {jl}")
    print("Family Breakdown:")
    for k,v in sorted(fams.items(), key=lambda kv:-kv[1]): print(f"  {k:20s} {v}")

if __name__ == "__main__":
    main()