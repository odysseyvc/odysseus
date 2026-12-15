---
name: lp-update
description: "Compiling quarterly LP updates and fund portfolio reviews: aggregating recorded company updates, TVPI/DPI/RVPI fund rollups, reserve allocation math, and watchlist alerts."
---

# LP Reporting & Portfolio Accounting

Synthesize fund-level performance and company-by-company highlights from recorded updates without inventing missing figures.

## Data Gathering
1. Call `portfolio_fund_summary` for deterministic fund totals (`invested`, `fmv`, `realized`, `TVPI`, `DPI`, `RVPI`, per-company MOIC, and anomaly/overdue watchlist).
2. Call `portfolio_show` (overall or for specific flagged companies) for latest period trends: ARR, MRR, cash, burn, runway, NRR/GRR, burn multiple, and Rule of 40.
3. For follow-on reserve or pacing questions ("should we defend pro-rata or concentrate in breakout winners?"), call `round_maths` and `vc_fund_math` instead of computing dilution, MOIC, or IRR in your head.

## Output Structure
1. **Fund Headline**: Paid-in / Invested, Realized, Unrealized FMV, Gross TVPI, DPI, RVPI (distinguishing reported figures vs any missing marks marked "Not given").
2. **Top Performers / Markups**: 2-4 companies showing accelerating growth, strong NRR/efficiency, or recent up-rounds.
3. **Watchlist & Anomalies**: companies with <6 months runway, rising burn, NRR <100%, burn multiple >3x, or overdue updates (stating exact periods).
4. **Follow-On & Capital Deployment**: pro-rata requirements and implied fund-returner math from `vc_fund_math` / `round_maths`.

Keep every figure tied to its period and company update. Never extrapolate missing FMV or revenue as reported fact.
