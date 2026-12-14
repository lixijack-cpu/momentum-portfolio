# Systematic Equity Strategy

**Live Dashboard:** [lixijack-cpu.github.io/momentum-portfolio](https://lixijack-cpu.github.io/momentum-portfolio/)

A systematic, point-in-time US equity strategy combining fundamental and market signals with
dynamic regime-based risk management. Equity exposure steps down in defensive regimes.

| Track | Mandate |
|---|---|
| Retail | Integer-share paper account. Since November 2026 it can invest a portion of its cash reserve in cross-asset hedges including gold, Treasuries, the US dollar (USD), and defensive equity hedges. The backtest predates this sleeve. |
| Institutional | Simulated diversified equity portfolio with monthly model targets and daily closing marks. |
| Institutional Hedged | Experimental simulated long/short portfolio with a macro ETF sleeve and a short overlay. |
| Shadow | Simulated alternative sizing model that controls tail drawdown. Its forward track follows a fixed target basket. |

**Backtested Performance (Dec 2005 – Jun 2026, 247 out-of-sample months, net of costs)**

| Metric | Retail Track | Institutional Track | Shadow Track | S&P 500 |
|---|---:|---:|---:|---:|
| CAGR | 17.11% | 14.00% | 12.28% | 11.04% |
| Sharpe Ratio | 0.921 | 0.942 | 1.076 | 0.642 |
| Max Drawdown (month-end) | −20.92% | −19.51% | −10.56% | — |
| Max Drawdown (daily marks) | −29.60% | −26.70% | −17.95% | −55.19% |

Drawdown is quoted on both bases because month-end sampling structurally understates it, and
both legs of the excess-return figure are measured over the same window.

**Live Paper Trading:** July 2026 → Present

## Method

Point-in-time data with no look-ahead and no survivorship bias. Every figure on the dashboard
is computed from a certified walk-forward run — the equity curve, crash windows, sector
history, and monthly returns are all measured, none are illustrative.

The 2011 EU debt crisis is reported even though the strategy underperformed the S&P 500 in
that window. A stress table in which every row wins is not a stress table.

Portfolio-level figures (NAV, returns, drawdowns, sector weights) are published after each
close. A 30-day execution embargo protects active positions. Adding shares to an open
position restarts its window. Completed exits are disclosed.
Each book publishes a daily salted SHA-256 commitment to its unmasked holdings. Once eligible
for disclosure, the underlying book and salt can be used to verify the original digest.

## Files

| File | Purpose |
|---|---|
| `index.html` | The dashboard — a single self-contained file |
| `*_snapshot.json` | Data feeds, published from the private research pipeline |
| `.github/workflows/pages.yml` | Validates the feeds and deploys the site to GitHub Pages |

*Personal research project. Not investment advice.*
