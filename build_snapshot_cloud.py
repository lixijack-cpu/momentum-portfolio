#!/usr/bin/env python3
"""Refresh the public dashboard's live prices without rebuilding the book.

``portfolio_snapshot.json`` is produced by the research pipeline and is the only
source of truth for the dashboard.  Between rebalances the book is buy-and-hold,
so the share counts are fixed and the only things that legitimately move day to
day are the prices.  This script therefore *updates* the published snapshot in
place; it never rebuilds it and never reads a holdings file.

An earlier version rebuilt holdings from a full model allocation and re-derived
the live NAV from a different book.  Both are the wrong book: the retail page
publishes the small account.  That is the regression the validation gate below
exists to prevent.

Every certified section -- headline, the backtest/simulation/SPY curves, crash
table, sector history, notes -- is carried through untouched.  ``monthly_returns``
is frozen for every month the backtest covers; only the months the funded account
has actually been running are rebuilt here, because those move every session and
are the account's own marks rather than research output.
The gate runs against the finished payload *before* anything is written, and any
failure leaves the file on disk exactly as it was.

Depends only on pandas, yfinance, and the standard library.
"""
from __future__ import annotations

import argparse
import copy
import json
import math
import re
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pandas as pd


# The exact top-level shape index.html reads.  No more, no less.
EXPECTED_TOP_LEVEL = (
    "schema_version",
    "generated_at",
    "as_of",
    "headline",
    "equity_curve",
    "live",
    "crash_table",
    "sector_history",
    "sector_conviction",
    "monthly_returns",
    "holdings",
    "notes",
    "regime",
)

# Snapshots published before the conviction panel shipped remain refreshable until the
# research builder replaces them. A price-only refresh may preserve one of these two
# exact shapes; it may never add or remove the section itself.
LEGACY_TOP_LEVEL = tuple(
    key for key in EXPECTED_TOP_LEVEL if key != "sector_conviction"
)

# Certified research output.  Nothing here may modify these.
FROZEN_TOP_LEVEL = (
    "schema_version",
    "headline",
    "crash_table",
    "sector_history",
    "sector_conviction",
    "notes",
)
FROZEN_CURVES = ("backtest", "simulation", "spy")

# ``monthly_returns`` is deliberately absent from FROZEN_TOP_LEVEL.  It is not
# wholly frozen and not wholly writable: every month the backtest covers is
# certified research output, while the months since the account was funded are
# its own marks and move daily.  ``_validate_monthly_returns`` enforces that
# split, and the boundary is read off ``live.inception_date`` rather than
# hard-coded to a month that would silently rot.
_MONTH_LABEL = re.compile(r"[0-9]{4}-[0-9]{2}")

# Fields every position must carry.  The research pipeline also ships display
# fields alongside them -- ``rationale`` today, something else tomorrow -- so the
# gate checks that these are PRESENT rather than that they are all there is.
# Pinning the exact tuple is what silently stopped this script for five days:
# ``rationale`` was added on 2026-08-14 and every run after it skipped with
# "Position RELY fields changed" while still reporting success.
REQUIRED_POSITION_FIELDS = ("ticker", "name", "sector", "weight", "value", "shares", "price")

# The only position fields a price refresh is allowed to move.  Everything else
# a position carries is frozen, whether or not this script knows what it means.
PRICED_POSITION_FIELDS = ("weight", "value", "price")

# A single session cannot plausibly move a diversified 10-name book this far.
# Anything larger is a bad Yahoo print, not a real return.  Checked step by step
# across a backfill: over several sessions the end-to-end move is a compounded
# return, not a bad print.
MAX_NAV_MOVE = 0.25

# Tolerate the odd halted or delisted name, but refuse to mark the whole book
# to market off a handful of quotes.
MIN_PRICE_COVERAGE = 0.8

# Ceiling on sessions written in one run.  The price panel is a month long, so
# this never binds in normal operation -- it exists so a corrupt or empty base
# curve cannot balloon the published history in a single pass.
MAX_BACKFILL_SESSIONS = 25

# The cloud refreshes the live-window benchmark from Yahoo when available. The
# research-side payload also carries a value measured from its local SPY cache,
# which remains the fallback when this provider-specific request fails.
BENCHMARK_TICKER = "SPY"

# Positions entered within the public embargo window are published with an opaque
# label and no price or share count. They carry sector, weight and value only, so
# they still reconcile to NAV but cannot be repriced from a public quote.
_MASKED_TICKER = re.compile(r"LOCKED-(?:SHORT-)?(?:#[1-9][0-9]*|SECTOR-#[1-9][0-9]*|ACTIVE|MACRO)")


def is_masked(position: dict) -> bool:
    return bool(_MASKED_TICKER.fullmatch(str(position.get("ticker", ""))))


def is_short(position: dict, snapshot: dict) -> bool:
    return (str(position.get("side", "")).upper() == "SHORT"
            or snapshot.get("account") == "hedged" and position.get("weight", 0) < 0)


class SnapshotUpdateError(RuntimeError):
    """Raised when the snapshot cannot be refreshed safely."""


# ---------------------------------------------------------------------------
# Price retrieval
# ---------------------------------------------------------------------------


def _extract_close(download: pd.DataFrame, symbols: list[str]) -> pd.DataFrame:
    """Normalise yfinance's several response shapes into a Close-price frame."""

    if download.empty:
        raise SnapshotUpdateError("Yahoo Finance returned no price observations")

    if isinstance(download.columns, pd.MultiIndex):
        close = None
        for level in range(download.columns.nlevels):
            if "Close" in download.columns.get_level_values(level):
                close = download.xs("Close", axis=1, level=level, drop_level=True)
                break
        if close is None:
            raise SnapshotUpdateError("Yahoo Finance response has no Close field")
    else:
        if "Close" not in download.columns:
            raise SnapshotUpdateError("Yahoo Finance response has no Close field")
        close = download[["Close"]].copy()
        close.columns = [symbols[0]]

    if isinstance(close, pd.Series):
        close = close.to_frame(name=symbols[0])
    close.columns = [str(column).strip().upper() for column in close.columns]
    close.index = pd.to_datetime(close.index, errors="coerce")
    if getattr(close.index, "tz", None) is not None:
        close.index = close.index.tz_localize(None)
    close = close.loc[~close.index.isna()].sort_index()
    close = close.loc[:, ~close.columns.duplicated(keep="last")]
    return close.apply(pd.to_numeric, errors="coerce")


def _download_closes(tickers: list[str]) -> pd.DataFrame:
    # A month of sessions, not five days: a scheduled run that GitHub drops must
    # be recoverable on the next run rather than leaving a permanent hole in the
    # curve.  Still a single request.
    import yfinance as yf
    raw = yf.download(
        tickers,
        period="1mo",
        interval="1d",
        auto_adjust=False,
        progress=False,
        threads=True,
    )
    close = _extract_close(raw, tickers)

    # During the session yfinance labels the moving last trade as today's Close.
    # It is not a closing price yet and makes repeated same-day runs non-idempotent.
    # Today's row becomes eligible only once the regular session has actually ended.
    now_et = pd.Timestamp.now(tz="America/New_York")
    close = close.loc[close.index.date <= now_et.date()]
    if now_et.weekday() < 5 and now_et.strftime("%H:%M") < "16:00":
        close = close.loc[close.index.date < now_et.date()]
    if close.empty:
        raise SnapshotUpdateError("Yahoo Finance returned no completed closing sessions")

    # Post-close fallback: Yahoo's historical endpoint sometimes returns an
    # all-NaN row for today immediately after 16:00 ET while its servers
    # finalise the bar.  The LaunchAgent fires at 16:30 ET, so this window is
    # real.  Fill the last row via fast_info when that happens so the daily
    # push is never blocked by a transient Yahoo delay.
    if (
        now_et.weekday() < 5
        and now_et.strftime("%H:%M") >= "16:00"
        and not close.empty
        and close.iloc[-1].isna().all()
        and close.index[-1].date() == now_et.date()
    ):
        for t in tickers:
            try:
                fi = yf.Ticker(t).fast_info
                price = fi.get("last_price") or fi.get("lastPrice")
                if price and float(price) > 0:
                    close.loc[close.index[-1], t] = float(price)
            except Exception:  # noqa: BLE001
                pass  # leave NaN; the main loop will mark the position stale

    return close


def _benchmark_series(inception: str, price_as_of: str) -> "pd.Series | None":
    """SPY closes clamped to the book's own live window, or None if unavailable.

    A second request rather than another ticker on the holdings download: that one
    asks for ``period="1mo"``, which stopped covering the live window almost as soon
    as the account opened.  This one is anchored on the inception date, so the window
    keeps working as the track record lengthens.

    ``auto_adjust=True`` on purpose.  The account sweeps dividends into cash, so its
    NAV is a total return; the published headline benchmark is likewise a
    dividend-adjusted close.  Measuring against a price-only index would quietly book
    SPY's dividend yield as our alpha.

    Both ends are clamped to the book's own window.  The opening mark is the first
    session on or after inception, which is what resolves an inception date that
    falls on a weekend.  The closing mark is the last session on or before the day
    the book was actually priced -- that keeps the two returns measured over
    identical spans, and it also subsumes the incomplete-bar guard in
    ``_download_closes``, because ``price_as_of`` is already a completed session.
    """

    import yfinance as yf
    raw = yf.download(
        BENCHMARK_TICKER,
        start=inception,
        interval="1d",
        auto_adjust=True,
        progress=False,
        threads=False,
    )
    closes = _extract_close(raw, [BENCHMARK_TICKER])
    if BENCHMARK_TICKER not in closes.columns:
        return None

    series = closes[BENCHMARK_TICKER].dropna()
    series = series.loc[series > 0.0]
    series = series.loc[
        (series.index >= pd.Timestamp(inception))
        & (series.index <= pd.Timestamp(price_as_of))
    ]
    return None if series.empty else series


def _benchmark_series_for(
    ticker: str, inception: str, price_as_of: str
) -> "pd.Series | None":
    """Generic version of ``_benchmark_series`` for any index ETF (e.g. IWM).

    Uses ``auto_adjust=True`` for total-return consistency.
    """
    import yfinance as yf
    raw = yf.download(
        ticker,
        start=inception,
        interval="1d",
        auto_adjust=True,
        progress=False,
        threads=False,
    )
    closes = _extract_close(raw, [ticker])
    if ticker not in closes.columns:
        return None
    series = closes[ticker].dropna()
    series = series.loc[series > 0.0]
    series = series.loc[
        (series.index >= pd.Timestamp(inception))
        & (series.index <= pd.Timestamp(price_as_of))
    ]
    return None if series.empty else series


def _series_return(series: "pd.Series | None") -> float | None:
    """Total return across a clamped close series, or None if it cannot be measured."""

    if series is None or series.empty:
        return None
    first = float(series.iloc[0])
    last = float(series.iloc[-1])
    if first <= 0.0 or last <= 0.0:
        return None
    return round(last / first - 1.0, 8)


def _benchmark_return(inception: str, price_as_of: str) -> float | None:
    """Cumulative SPY return over the live window, or None if it cannot be measured."""

    return _series_return(_benchmark_series(inception, price_as_of))


def _live_monthly_returns(
    curve: list[dict],
    inception_nav: float,
    rebase_factor: float,
    series: "pd.Series | None",
) -> list[dict]:
    """Month-by-month live returns for the heatmap tail.

    The strategy leg comes off ``equity_curve.live``, whose values are NAV multiplied by
    ``rebase_factor``.  That factor is a constant, so it cancels in every ratio and the
    points are used as published -- the deposit anchor is simply scaled into the same
    units to match.

    The first live month is measured from the $10,000 deposit rather than from the first
    mark: the opening mark is already a mark-to-market of a deployed book, so anchoring on
    it erases the funding-day cost and overstates the account.  SPY is baselined on the
    first session on or after inception, which is exactly how ``_benchmark_return``
    measures it -- that is what makes these months compound back to
    ``live.benchmark_return`` instead of drifting away from the live block.

    Returns an empty list if any live month has no benchmark to sit against.  A strategy
    cell with an invented SPY cell next to it is worse than a blank row.
    """

    if not curve or series is None or series.empty:
        return []
    anchor = float(inception_nav) * float(rebase_factor)
    if anchor <= 0.0:
        return []

    # Both dicts keep the LAST observation of each month; the curve and the close
    # series are already date-ascending.
    nav_by_month: dict[str, float] = {}
    for point in curve:
        nav_by_month[str(point["d"])[:7]] = float(point["v"])
    spy_by_month: dict[str, float] = {}
    for stamp, close in series.items():
        spy_by_month[stamp.strftime("%Y-%m")] = float(close)

    rows: list[dict] = []
    previous_nav = anchor
    previous_spy = float(series.iloc[0])
    for month in sorted(nav_by_month):
        nav = nav_by_month[month]
        spy_close = spy_by_month.get(month)
        if spy_close is None or previous_spy <= 0.0 or previous_nav <= 0.0:
            return []
        rows.append(
            {
                "month": month,
                "strategy": round(nav / previous_nav - 1.0, 6),
                "spy": round(spy_close / previous_spy - 1.0, 6),
                "partial": True,
            }
        )
        previous_nav, previous_spy = nav, spy_close
    return rows


def _merge_monthly_returns(snapshot: dict, rows: list[dict]) -> None:
    """Swap the live tail of ``monthly_returns`` in place, leaving the backtest alone."""

    if not rows:
        return
    months = snapshot.get("monthly_returns")
    if not isinstance(months, list):
        return
    floor = rows[0]["month"]
    snapshot["monthly_returns"] = [
        row for row in months if str(row.get("month", "")) < floor
    ] + rows


def _session_prices(
    closes: pd.DataFrame, positions: list[dict], session: pd.Timestamp
) -> tuple[dict[str, float], list[str], int]:
    """Each ticker's last usable close on or before ``session``.

    Returns the prices, the tickers that had no usable close at all, and how many
    names actually *printed on* ``session``.

    A ticker with no fresh quote keeps the price already in the snapshot rather
    than failing the run -- a halted or delisted name should not freeze the whole
    dashboard.  Carrying the previous close forward is also what makes a
    backfilled session valuable: a name that did not print that day is held at its
    last real price, never at zero.

    The printed count is reported separately because carrying prices forward would
    otherwise make every session look fully covered: a day on which two names
    printed and eight were held over is a stale mark wearing a fresh date, and the
    coverage floor exists precisely to reject it.
    """

    window = closes.loc[closes.index <= session]
    prices: dict[str, float] = {}
    stale: list[str] = []
    printed = 0

    for position in positions:
        ticker = str(position["ticker"])
        series = (
            window[ticker].dropna()
            if ticker in window.columns
            else pd.Series(dtype="float64")
        )
        series = series.loc[series > 0.0]
        if series.empty:
            prices[ticker] = float(position["price"])
            stale.append(ticker)
            continue
        prices[ticker] = float(series.iloc[-1])
        if series.index[-1] == session:
            printed += 1

    return prices, stale, printed


def _session_nav(positions: list[dict], prices: dict[str, float], cash: float) -> float:
    """NAV implied by ``prices``, rounded exactly as the published values are.

    Position values are rounded before they are summed so this reconciles to the
    stored ``value`` fields to the cent, which is what the validation gate checks.
    """

    return round(
        sum(
            round(float(p["shares"]) * round(prices[str(p["ticker"])], 4), 2)
            for p in positions
        )
        + cash,
        2,
    )


# ---------------------------------------------------------------------------
# Snapshot update
# ---------------------------------------------------------------------------


def _number(value: object, label: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise SnapshotUpdateError(f"{label} must be a finite number")
    return float(value)


def validate_verification(snapshot):
    if re.search(r'"(?:salt|canonical_json)"\s*:', json.dumps(snapshot), flags=re.IGNORECASE):
        raise SnapshotUpdateError("Private commitment material in snapshot")
    if "verification" not in snapshot:
        return
    v = snapshot["verification"]
    fields = {"schema", "algorithm", "salted", "as_of", "holdings_sha256", "embargo_days", "reveal_eligible_after"}
    if (not isinstance(v, dict) or set(v) != fields or v["schema"] != "commitment-v1"
            or v["algorithm"] != "sha256" or v["salted"] is not True
            or v["embargo_days"] != 30 or v["as_of"] != snapshot.get("as_of")
            or not isinstance(v["holdings_sha256"], str) or not re.fullmatch(r"[0-9a-f]{64}", v["holdings_sha256"])):
        raise SnapshotUpdateError("Invalid public verification commitment")
    try:
        eligible = datetime.strptime(v["as_of"], "%Y-%m-%d") + timedelta(days=30)
    except (TypeError, ValueError) as exc:
        raise SnapshotUpdateError("Invalid commitment date") from exc
    if v["reveal_eligible_after"] != eligible.date().isoformat():
        raise SnapshotUpdateError("Invalid commitment reveal date")


def validate_input(base: dict) -> float:
    """Check the input mark before any market request; return its explicit/legacy cash."""
    validate_verification(base)
    if base.get("schema_version") == "hedged-1.0":
        validate_hedged_snapshot(base)
        return base["cash"]
    live, holdings = base["live"], base["holdings"]
    nav = _number(live["nav"], "live.nav")
    if nav <= 0:
        raise SnapshotUpdateError("live.nav must be positive")
    mark = live.get("last_updated")
    if not mark or holdings.get("as_of") != mark or base.get("as_of") != mark:
        raise SnapshotUpdateError("Input holdings date must equal live.last_updated and as_of")
    if holdings.get("price_as_of", mark) != mark:
        raise SnapshotUpdateError("Input price_as_of must equal live.last_updated")
    tickers = set()
    total = 0.0
    short_book = any(is_short(p, base) for p in holdings['positions'])
    for p in holdings["positions"]:
        if p["ticker"] in tickers:
            raise SnapshotUpdateError("Input contains duplicate tickers")
        tickers.add(p["ticker"])
        weight = _number(p['weight'], 'weight')
        value = _number(p['value'], 'value')
        if weight == 0 or (weight < 0) != is_short(p, base) or (short_book and abs(weight - value / nav) > 1e-5):
            raise SnapshotUpdateError('Input weight must match side and value / NAV')
        if is_masked(p):
            if p.get("shares") is not None or p.get("price") is not None:
                raise SnapshotUpdateError("Masked position must not publish shares or price")
            value = _number(p["value"], "value")
            if value == 0 or (value < 0) != is_short(p, base):
                raise SnapshotUpdateError("Masked position value must match its long/short side")
            total += value
            continue
        shares = _number(p["shares"], "shares")
        price = _number(p["price"], "price")
        value = _number(p["value"], "value")
        short = is_short(p, base)
        if price <= 0 or shares == 0 or value == 0 or (shares < 0) != short or (value < 0) != short or (not short and shares != int(shares)):
            raise SnapshotUpdateError("Input shares/price/value must be positive; shares must be integer")
        if abs(value - round(shares * price, 2)) > .011:
            raise SnapshotUpdateError("Input value does not equal shares * price")
        total += value
    cash = _number(live["cash"], "live.cash") if "cash" in live else round(nav - total, 2)
    if cash < 0 or ("cash" not in live and cash > .15 * nav):
        raise SnapshotUpdateError("Legacy cash must be within 0 to 15% of NAV; explicit cash cannot be negative")
    if abs(total + cash - nav) > .05:
        raise SnapshotUpdateError("Input positions + cash do not reconcile to NAV")
    if any(is_short(p, base) for p in holdings['positions']):
        weights = [_number(p['weight'], 'weight') for p in holdings['positions']]
        if abs(sum(weights) + cash / nav - 1) > 1e-6 or sum(abs(w) for w in weights) > 1.50 + 1e-10:
            raise SnapshotUpdateError("Invalid short accounting or gross exposure above 1.50")
    curve = base["equity_curve"]["live"]
    factor = _number(live["rebase_factor"], "rebase_factor")
    if factor <= 0 or not curve or curve[-1]["d"] != mark:
        raise SnapshotUpdateError("Input curve must end on live.last_updated with a positive rebase_factor")
    tolerance = .005 * factor + .0000005 * nav + .011
    if abs(_number(curve[-1]["v"], "curve value") - nav * factor) > tolerance:
        raise SnapshotUpdateError("Input curve tail does not equal NAV * rebase_factor")
    return cash


def _observed_prices(closes: pd.DataFrame, positions: list[dict], mark: str) -> dict[str, float]:
    """Require a complete observed close on the base date (or preceding weekend close)."""
    window = closes.loc[closes.index <= pd.Timestamp(mark)]
    if window.empty:
        raise SnapshotUpdateError(f"No independent prices for base mark {mark}")
    row = window.iloc[-1]
    if (pd.Timestamp(mark) - window.index[-1]).days > 3:
        raise SnapshotUpdateError(f"Independent prices are stale for {mark}")
    result = {}
    for p in positions:
        value = float(row.get(p["ticker"], float("nan")))
        if not math.isfinite(value) or value <= 0:
            raise SnapshotUpdateError(f"Missing independent base close for {p['ticker']} on {mark}")
        result[p["ticker"]] = value
    return result


def _verify_legacy_cash(base: dict, closes: pd.DataFrame, cash: float) -> None:
    """Residual arithmetic alone is circular: require independent marks and continuity."""
    positions, live = base["holdings"]["positions"], base["live"]
    prices = _observed_prices(closes, positions, live["last_updated"])
    if abs(_session_nav(positions, prices, cash) - live["nav"]) > .50:
        raise SnapshotUpdateError("Legacy input positions disagree with observed base closes")
    curve = base["equity_curve"]["live"]
    if len(curve) < 2:
        raise SnapshotUpdateError("Legacy cash has no prior mark for independent reconciliation")
    previous = curve[-2]
    previous_prices = _observed_prices(closes, positions, previous["d"])
    previous_nav = float(previous["v"]) / float(live["rebase_factor"])
    if abs(_session_nav(positions, previous_prices, cash) - previous_nav) > .50:
        raise SnapshotUpdateError("Legacy cash discontinuity; rebuild from the ledger with explicit cash")


def update_snapshot(base: dict) -> tuple[dict, dict]:
    """Return a price-refreshed copy of ``base`` plus a summary of what moved."""

    if base.get("account") == "hedged" or base.get("schema_version") == "hedged-1.0":
        validate_hedged_snapshot(base)
        raise SnapshotUpdateError("Hedged disclosure must be refreshed by the private engine; public repricing is disabled")

    if "verification" in base:
        raise SnapshotUpdateError("Committed marks require a new private engine commitment")
    snapshot = copy.deepcopy(base)

    holdings = snapshot.get("holdings")
    if not isinstance(holdings, dict) or not isinstance(holdings.get("positions"), list):
        raise SnapshotUpdateError("snapshot.holdings.positions is missing or not a list")
    positions = holdings["positions"]
    if not positions:
        raise SnapshotUpdateError("snapshot.holdings.positions is empty")
    if any(is_masked(p) for p in positions):
        raise SnapshotUpdateError(
            "Snapshot contains embargoed positions; reprice the unmasked private "
            "snapshot instead"
        )

    live = snapshot.get("live")
    if not isinstance(live, dict):
        raise SnapshotUpdateError("snapshot.live is missing")
    base_nav = float(live["nav"])
    rebase_factor = float(live["rebase_factor"])
    inception_nav = float(live["inception_nav"])

    cash = validate_input(base)

    closes = _download_closes([str(p["ticker"]) for p in positions])
    if "cash" not in live:
        _verify_legacy_cash(base, closes, cash)
    base_prices = _observed_prices(closes, positions, live["last_updated"])

    # Live curve: fill every completed session the curve is missing, replace
    # today's point on a re-run, and refuse to walk backwards into already
    # published history.  Yahoo's close dates ARE the exchange's trading days,
    # so no holiday calendar is needed to know which sessions should exist.
    curve = snapshot["equity_curve"]["live"]
    last_published = str(curve[-1]["d"]) if curve else ""
    newest = closes.index[-1].strftime("%Y-%m-%d")
    if last_published > newest:
        raise SnapshotUpdateError(
            f"Latest close {newest} predates the published curve "
            f"({last_published}); refusing to rewrite history"
        )

    pending = [ts for ts in closes.index if ts.strftime("%Y-%m-%d") > last_published]
    if not pending:
        # The newest close is already published; re-mark it so a same-day re-run
        # stays idempotent rather than becoming a no-op.
        pending = [closes.index[-1]]
    if len(pending) > MAX_BACKFILL_SESSIONS:
        pending = pending[-MAX_BACKFILL_SESSIONS:]

    prices: dict[str, float] = {}
    stale: list[str] = []
    nav = base_nav
    written: list[str] = []
    skipped: list[str] = []

    for offset, session in enumerate(pending):
        session_iso = session.strftime("%Y-%m-%d")
        is_final = offset == len(pending) - 1
        session_prices, session_stale, printed = _session_prices(
            closes, positions, session
        )
        coverage = printed / len(positions)
        if coverage < MIN_PRICE_COVERAGE:
            # The newest session has to be trustworthy -- it sets the published
            # NAV.  An older backfill session is optional, so a thin one is left
            # as a hole rather than costing the whole update.
            if is_final:
                raise SnapshotUpdateError(
                    f"Only {coverage:.0%} of holdings printed a close on "
                    f"{session_iso} (need {MIN_PRICE_COVERAGE:.0%})"
                )
            skipped.append(session_iso)
            continue

        session_nav = _session_nav(positions, session_prices, cash)
        if session_nav <= 0.0:
            raise SnapshotUpdateError(
                f"Refreshed NAV is not positive on {session_iso}: {session_nav}"
            )

        point = {"d": session_iso, "v": round(session_nav * rebase_factor, 2)}
        if curve and str(curve[-1]["d"]) == session_iso:
            curve[-1] = point
        else:
            curve.append(point)
        written.append(session_iso)
        prices, stale, nav = session_prices, session_stale, session_nav

    if not written:
        raise SnapshotUpdateError("No session had enough priced holdings to publish")

    # Only the last session marks the book: the snapshot carries one set of
    # prices, and the validation gate requires the final curve point to equal
    # NAV * rebase_factor at ``as_of``.
    price_as_of = written[-1]
    for position in positions:
        # Value is derived from the price as STORED, not as fetched: the gate
        # recomputes shares * price from the published fields, so rounding the
        # price after multiplying leaves the two disagreeing on a large holding.
        price = round(prices[str(position["ticker"])], 4)
        position["price"] = price
        position["value"] = round(float(position["shares"]) * price, 2)
    for position in positions:
        position["weight"] = round(float(position["value"]) / nav, 8)

    holdings["as_of"] = price_as_of  # last_rebalance is owned by the research pipeline
    holdings["price_as_of"] = price_as_of
    implied_move = sum(float(p["shares"]) * (p["price"] - base_prices[p["ticker"]]) for p in positions)
    if abs(nav - base_nav - implied_move) > .50:
        raise SnapshotUpdateError("NAV change disagrees with holdings-implied price move by more than $0.50")
    live["nav"] = nav
    live["cash"] = cash
    live["since_inception_return"] = round(nav / inception_nav - 1.0, 8)
    live["days_live"] = len(curve)
    live["last_updated"] = price_as_of
    refresh_account_exposure(snapshot)

    # Caught here rather than left to main(): the book has already been remarked at
    # this point, and losing a whole day of prices because Yahoo would not serve one
    # extra symbol is a bad trade.  --require-update would also turn it into a red
    # CI run for something that costs the page nothing.
    benchmark: float | None = None
    benchmark_series = None
    try:
        benchmark_series = _benchmark_series(str(live["inception_date"]), price_as_of)
        benchmark = _series_return(benchmark_series)
    except Exception as exc:  # noqa: BLE001 - the price refresh outranks the benchmark
        print(
            f"benchmark refresh skipped: {type(exc).__name__}: {exc}",
            file=sys.stderr,
        )

    if benchmark is None:
        benchmark = live.get("benchmark_return")
    elif "spy_live" in snapshot["equity_curve"]:
        # Same series as the benchmark just measured. When the refresh fails, the
        # carried benchmark and the published spy_live still describe one window.
        snapshot["equity_curve"]["spy_live"] = _spy_live_points(benchmark_series, inception_nav)

    # The research-side builder measures this window from its local SPY cache. Preserve
    # that value when Yahoo drops only the benchmark request; excess return is still
    # recomputed below from the newly marked NAV rather than copied from the payload.
    live["benchmark_return"] = benchmark
    live["excess_return"] = (
        None
        if benchmark is None
        else round(float(live["since_inception_return"]) - benchmark, 8)
    )

    # IWM (Russell 2000) secondary benchmark — used by the hero card to show
    # performance vs. small-cap index.  Same window, same total-return basis.
    benchmark_iwm: float | None = None
    try:
        benchmark_iwm = _series_return(
            _benchmark_series_for("IWM", str(live["inception_date"]), price_as_of)
        )
    except Exception as exc:  # noqa: BLE001
        print(
            f"IWM benchmark refresh skipped: {type(exc).__name__}: {exc}",
            file=sys.stderr,
        )
    if benchmark_iwm is None:
        benchmark_iwm = live.get("benchmark_return_iwm")
    live["benchmark_return_iwm"] = benchmark_iwm
    live["excess_return_iwm"] = (
        None
        if benchmark_iwm is None
        else round(float(live["since_inception_return"]) - benchmark_iwm, 8)
    )

    # Heatmap tail.  Rebuilt from the SAME close series the live block was measured
    # against, so the grid and the hero card cannot drift apart -- one fetch, one
    # baseline, two consumers.  The certified backtest months are untouched, and a
    # missing benchmark leaves the whole section exactly as the research pipeline
    # published it.
    live_months = _live_monthly_returns(
        curve, inception_nav, rebase_factor, benchmark_series
    )
    _merge_monthly_returns(snapshot, live_months)

    snapshot["as_of"] = price_as_of
    snapshot["generated_at"] = (
        datetime.now(timezone.utc).replace(microsecond=0).isoformat()
    )

    summary = {
        "price_as_of": price_as_of,
        "positions": len(positions),
        "stale": stale,
        "nav": nav,
        "base_nav": base_nav,
        "nav_change": nav / base_nav - 1.0,
        "live_days": len(curve),
        "cash": cash,
        "backfilled": written[:-1],
        "skipped": skipped,
        "live_months": [row["month"] for row in live_months],
    }
    return snapshot, summary


# ---------------------------------------------------------------------------
# Validation gate
# ---------------------------------------------------------------------------


SPY_LIVE_TOLERANCE = 1e-4


def _spy_live_points(series: "pd.Series", inception_nav: float) -> list[dict]:
    """``equity_curve.spy_live``: the benchmark window normalised to the live start.

    Built from exactly the close series that ``live.benchmark_return`` is measured on
    (first session on or after inception through the latest mark), so the published
    curve and the S&P 500 card cannot describe different windows.
    """

    first = float(series.iloc[0])
    return [
        {"d": stamp.strftime("%Y-%m-%d"), "v": round(inception_nav * float(close) / first, 2)}
        for stamp, close in series.items()
    ]


def validate_spy_live(snapshot: dict) -> None:
    """``equity_curve.spy_live`` is optional; when present it must reconcile exactly.

    It is not frozen: SPY is dividend-adjusted, so an ex-dividend date inside the live
    window legitimately rescales earlier normalised points. What may never drift is
    its relationship to the live block: it starts at the deposit base on the first
    live session, never runs past the latest mark, and its end-to-end return is
    ``live.benchmark_return``.
    """

    curve = snapshot.get("equity_curve", {})
    if "spy_live" not in curve:
        return
    points = curve["spy_live"]
    live = snapshot["live"]
    if not isinstance(points, list) or len(points) < 1:
        raise SnapshotUpdateError("equity_curve.spy_live must be a non-empty list")
    dates: list[str] = []
    for point in points:
        if not isinstance(point, dict) or set(point) != {"d", "v"}:
            raise SnapshotUpdateError("equity_curve.spy_live points must be {d, v}")
        value = _number(point["v"], "equity_curve.spy_live.v")
        if value <= 0.0:
            raise SnapshotUpdateError("equity_curve.spy_live contains a non-positive value")
        dates.append(str(point["d"]))
    if dates != sorted(dates) or len(set(dates)) != len(dates):
        raise SnapshotUpdateError("equity_curve.spy_live dates are not strictly increasing")
    live_curve = curve.get("live") or []
    first_mark = str(live_curve[0]["d"]) if live_curve else str(live["inception_date"])
    if dates[0] != first_mark or dates[0] < str(live["inception_date"]):
        raise SnapshotUpdateError(
            f"equity_curve.spy_live must start on the first live session {first_mark}, got {dates[0]}"
        )
    if dates[-1] > str(live["last_updated"]):
        raise SnapshotUpdateError("equity_curve.spy_live runs past live.last_updated")
    base = float(live["inception_nav"])
    if abs(float(points[0]["v"]) - base) > 0.005:
        raise SnapshotUpdateError(f"equity_curve.spy_live must start at the deposit base {base:.2f}")
    benchmark = live.get("benchmark_return")
    if benchmark is None:
        raise SnapshotUpdateError("equity_curve.spy_live requires live.benchmark_return")
    implied = float(points[-1]["v"]) / float(points[0]["v"]) - 1.0
    if abs(implied - float(benchmark)) > SPY_LIVE_TOLERANCE:
        raise SnapshotUpdateError(
            f"equity_curve.spy_live return {implied:.6f} does not reconcile to "
            f"live.benchmark_return {float(benchmark):.6f}"
        )


def _canonical(value: object) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


def _validate_monthly_returns(base: dict, updated: dict) -> None:
    """Append-or-update only, and only from the live inception month forward.

    Every month the backtest covers is certified research output and is frozen exactly as
    if it were still listed in ``FROZEN_TOP_LEVEL``.  The months since the account was
    funded are not research output -- they are its own marks, and they move every session
    -- so the refresher owns that tail and nothing else.

    The boundary is read off ``live.inception_date`` rather than hard-coded to a month
    that would silently rot -- and off the BASE snapshot, not the updated one.  Reading it
    from the payload under inspection would let a backdated inception move the floor and
    unfreeze history underneath it.  ``validate`` does hold that field immutable, but it
    checks later in the pass, so taking the floor from ``base`` keeps this gate correct
    on its own rather than dependent on the order of the checks around it.
    """

    old = base.get("monthly_returns")
    new = updated.get("monthly_returns")
    if not isinstance(new, list) or not new:
        raise SnapshotUpdateError("monthly_returns is missing or empty")
    if not isinstance(old, list):
        raise SnapshotUpdateError("base monthly_returns is missing or not a list")

    floor = str(base["live"]["inception_date"])[:7]
    as_of_month = str(updated["as_of"])[:7]

    frozen_old = [row for row in old if str(row.get("month", "")) < floor]
    frozen_new = [row for row in new if str(row.get("month", "")) < floor]
    if _canonical(frozen_new) != _canonical(frozen_old):
        raise SnapshotUpdateError(
            f"Certified months before {floor} were modified "
            f"({len(frozen_old)} -> {len(frozen_new)} rows)"
        )

    labels = [str(row.get("month", "")) for row in new]
    if labels != sorted(labels):
        raise SnapshotUpdateError("monthly_returns is not sorted by month")
    if len(set(labels)) != len(labels):
        raise SnapshotUpdateError("monthly_returns has duplicate months")

    for row in new:
        month = str(row.get("month", ""))
        if not _MONTH_LABEL.fullmatch(month):
            raise SnapshotUpdateError(f"monthly_returns has a malformed month {month!r}")
        if month > as_of_month:
            raise SnapshotUpdateError(
                f"monthly_returns reaches {month}, past as_of {as_of_month}"
            )
        for field in ("strategy", "spy"):
            value = row.get(field)
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise SnapshotUpdateError(
                    f"monthly_returns[{month}].{field} is not a number: {value!r}"
                )
            if not -1.0 < float(value) < 1.0:
                raise SnapshotUpdateError(
                    f"monthly_returns[{month}].{field} is out of range: {value!r}"
                )


def _validate_sector_conviction(snapshot: dict) -> None:
    """Enforce the score-free public contract before a snapshot can be written."""

    payload = snapshot.get("sector_conviction")
    if not isinstance(payload, dict) or not payload:
        raise SnapshotUpdateError("sector_conviction is missing or empty")

    seen_tickers: set[str] = set()
    for sector, rows in payload.items():
        if not isinstance(sector, str) or not sector.strip():
            raise SnapshotUpdateError("sector_conviction has a blank sector")
        if not isinstance(rows, list) or not 1 <= len(rows) <= 5:
            raise SnapshotUpdateError(
                f"sector_conviction[{sector!r}] must contain one to five names"
            )
        for row in rows:
            if not isinstance(row, dict) or set(row) != {"ticker", "name"}:
                raise SnapshotUpdateError(
                    f"sector_conviction[{sector!r}] exposes fields other than ticker/name"
                )
            ticker = row["ticker"]
            name = row["name"]
            if (
                not isinstance(ticker, str)
                or not ticker.strip()
                or not isinstance(name, str)
                or not name.strip()
            ):
                raise SnapshotUpdateError(
                    f"sector_conviction[{sector!r}] has a blank ticker or name"
                )
            if ticker in seen_tickers:
                raise SnapshotUpdateError(
                    f"sector_conviction repeats ticker {ticker!r}"
                )
            seen_tickers.add(ticker)


HEDGED_FIELDS = frozenset({"schema_version", "account", "as_of", "nav", "cash", "cash_weight",
                          "gross_exposure", "net_exposure", "sector_weights", "holdings",
                          "live", "equity_curve", "regime"})
HEDGED_POSITION_FIELDS = frozenset({"ticker", "side", "sector", "weight", "value", "target_weight"})
HEDGED_LIVE_FIELDS = frozenset({"nav", "inception_date", "inception_nav", "since_inception_return",
    "daily_return", "daily_pnl", "days_live", "last_updated", "benchmark_return", "excess_return",
    "benchmark_return_iwm", "excess_return_iwm", "benchmark_daily_return", "benchmark_daily_return_iwm"})


def _validate_hedged_performance(snapshot: dict) -> None:
    """Validate only observed forward marks and their rounded display statistics."""
    live, curves, regime = (snapshot[k] for k in ('live', 'equity_curve', 'regime'))
    if not isinstance(live, dict) or set(live) != HEDGED_LIVE_FIELDS:
        raise SnapshotUpdateError('Invalid hedged live field allowlist')
    if not isinstance(curves, dict) or set(curves) != {'live', 'spy'}:
        raise SnapshotUpdateError('Hedged curves may contain only live and SPY forward marks')
    if not isinstance(regime, dict) or set(regime) != {'state', 'sleeve', 'as_of', 'signal_as_of'}:
        raise SnapshotUpdateError('Invalid hedged regime allowlist')
    if (regime['state'] not in REGIME_STATES
            or regime['sleeve'] not in {'INFLATION_RATES', 'DEFLATION_CREDIT', 'MIXED', 'UNCLASSIFIED', 'DEFENSIVE_MACRO'}
            or regime['as_of'] != snapshot['as_of']):
        raise SnapshotUpdateError('Invalid hedged public regime/sleeve/date')
    def date(value):
        try:
            if not isinstance(value, str) or datetime.strptime(value, '%Y-%m-%d').strftime('%Y-%m-%d') != value:
                raise ValueError()
        except ValueError:
            raise SnapshotUpdateError('Invalid hedged forward date') from None
        return value
    start, end = date(live['inception_date']), date(live['last_updated'])
    if start > end or end != snapshot['as_of'] or date(regime['signal_as_of']) > end:
        raise SnapshotUpdateError('Hedged performance dates must match the live window')
    dates = None
    for key in ('live', 'spy'):
        points = curves[key]
        if not isinstance(points, list) or not points:
            raise SnapshotUpdateError('Hedged forward curve is empty')
        labels = []
        for point in points:
            if not isinstance(point, dict) or set(point) != {'d', 'v'}:
                raise SnapshotUpdateError('Invalid hedged curve point allowlist')
            labels.append(date(point['d']))
            if _number(point['v'], 'curve value') <= 0:
                raise SnapshotUpdateError('Hedged curve values must be positive')
        if labels != sorted(set(labels)) or labels[0] != start or labels[-1] != end:
            raise SnapshotUpdateError('Hedged curve must have unique ordered forward-only dates')
        if dates is not None and labels != dates:
            raise SnapshotUpdateError('Hedged SPY curve must align to every live mark')
        dates = labels
    if isinstance(live['days_live'], bool) or not isinstance(live['days_live'], int) or live['days_live'] != len(dates):
        raise SnapshotUpdateError('Hedged days_live must count forward marks')
    for field in HEDGED_LIVE_FIELDS - {'inception_date', 'last_updated'}:
        _number(live[field], 'live.' + field)
    if live['inception_nav'] != 10000. or live['nav'] != round(snapshot['nav'], 2):
        raise SnapshotUpdateError('Hedged live NAV/inception capital mismatch')
    if curves['live'][-1]['v'] != live['nav'] or curves['spy'][0]['v'] != live['inception_nav']:
        raise SnapshotUpdateError('Hedged curve tail or benchmark rebase mismatch')
    if curves['live'][0]['v'] != live['inception_nav']:
        raise SnapshotUpdateError('Hedged forward curve must start at inception capital')
    checks = [(live['since_inception_return'], snapshot['nav'] / live['inception_nav'] - 1, 5.01e-7)]
    previous = curves['live'][-2]['v'] if len(dates) > 1 else live['nav']
    checks += [(live['daily_pnl'], live['nav'] - previous, .011),
               (live['daily_return'], live['nav'] / previous - 1, 1.01e-6),
               (live['benchmark_return'], curves['spy'][-1]['v'] / live['inception_nav'] - 1, 1.01e-6)]
    spy_previous = curves['spy'][-2]['v'] if len(dates) > 1 else curves['spy'][-1]['v']
    checks.append((live['benchmark_daily_return'], curves['spy'][-1]['v'] / spy_previous - 1, 1.51e-6))
    for suffix in ('', '_iwm'):
        checks.append((live['excess_return' + suffix],
                       live['since_inception_return'] - live['benchmark_return' + suffix], 5.01e-7))
        if live['benchmark_return' + suffix] <= -1 or live['benchmark_daily_return' + suffix] <= -1:
            raise SnapshotUpdateError('Invalid hedged benchmark return')
    if len(dates) == 1 and any(live[k] != 0 for k in ('daily_pnl', 'daily_return', 'benchmark_return',
            'benchmark_return_iwm', 'benchmark_daily_return', 'benchmark_daily_return_iwm')):
        raise SnapshotUpdateError('Hedged first session must use its inception baseline')
    if any(abs(actual - expected) > tolerance for actual, expected, tolerance in checks):
        raise SnapshotUpdateError('Hedged performance does not reconcile to NAV/curves/benchmarks')


def validate_hedged_snapshot(snapshot: dict) -> None:
    """Fail closed on extra data, broken signed accounting, and masked identifiers.

    Public payloads contain no entry timestamps, quotes, shares, model parameters,
    or historical research. Only the private exporter can establish embargo maturity.
    """
    validate_verification(snapshot)
    if set(snapshot) - {"verification"} != HEDGED_FIELDS or snapshot.get('schema_version') != 'hedged-1.0' or snapshot.get('account') != 'hedged':
        raise SnapshotUpdateError('Invalid hedged metadata allowlist')
    mark = snapshot['as_of']
    try:
        if not isinstance(mark, str) or datetime.strptime(mark, '%Y-%m-%d').strftime('%Y-%m-%d') != mark:
            raise ValueError()
    except ValueError:
        raise SnapshotUpdateError('Invalid hedged date') from None
    nav, cash = _number(snapshot['nav'], 'nav'), _number(snapshot['cash'], 'cash')
    if nav <= 0 or cash < 0:
        raise SnapshotUpdateError('Invalid hedged NAV/cash')
    holdings = snapshot['holdings']
    if not isinstance(holdings, dict) or set(holdings) != {'as_of', 'positions'} or holdings['as_of'] != mark:
        raise SnapshotUpdateError('Invalid hedged holdings metadata/date')
    positions = holdings['positions']
    if not isinstance(positions, list) or not positions:
        raise SnapshotUpdateError('Empty hedged holdings')
    seen, sectors = set(), {}
    for p in positions:
        aggregate = isinstance(p, dict) and is_masked(p) and not re.fullmatch(r"LOCKED-(?:SHORT-)?#\d+", p["ticker"])
        fields = HEDGED_POSITION_FIELDS | ({"name", "position_count"} if aggregate else set())
        if not isinstance(p, dict) or set(p) != fields:
            raise SnapshotUpdateError('Hedged position violates metadata allowlist')
        ticker, sector, side = p['ticker'], p['sector'], p['side']
        if not isinstance(ticker, str) or not (is_masked(p) or re.fullmatch(r'[A-Z][A-Z0-9.\-]*', ticker)) or ticker in seen:
            raise SnapshotUpdateError('Invalid/duplicate hedged ticker')
        if ticker.startswith("LOCKED-") and not is_masked(p):
            raise SnapshotUpdateError("Unknown lock identifier")
        if aggregate and (type(p["position_count"]) is not int or p["position_count"] < (2 if "-SECTOR-" in ticker else 1)
                          or not isinstance(p["name"], str)):
            raise SnapshotUpdateError("Invalid aggregate position")
        seen.add(ticker)
        if not isinstance(sector, str) or not sector.strip() or side not in ('LONG', 'SHORT'):
            raise SnapshotUpdateError('Invalid hedged sector/side')
        weight, value, target = (_number(p[k], k) for k in ('weight', 'value', 'target_weight'))
        if any(v == 0 or (v < 0) != (side == 'SHORT') for v in (weight, value, target)):
            raise SnapshotUpdateError('Hedged side/value/weight signs disagree')
        if is_masked(p) and ticker.startswith('LOCKED-SHORT-') != (side == 'SHORT'):
            raise SnapshotUpdateError('Hedged lock must match side')
        if abs(value / nav - weight) > 1e-10:
            raise SnapshotUpdateError('Hedged weight must equal value / NAV')
        sectors[sector] = sectors.get(sector, 0.) + weight
    net = math.fsum(p['weight'] for p in positions)
    gross = math.fsum(abs(p['weight']) for p in positions)
    if gross > 1.50 + 1e-10:
        raise SnapshotUpdateError('Hedged gross exposure exceeds 1.50')
    checks = [(net + cash / nav, 1.), (snapshot['cash_weight'], cash / nav),
              (snapshot['net_exposure'], net), (snapshot['gross_exposure'], gross)]
    if any(abs(_number(a, 'exposure') - b) > 1e-10 for a, b in checks):
        raise SnapshotUpdateError('Hedged net holdings + cash = 1 or exposure mismatch')
    if abs(math.fsum(p['value'] for p in positions) + cash - nav) > 1e-8:
        raise SnapshotUpdateError('Hedged values + cash must equal NAV')
    weights = snapshot['sector_weights']
    # Singleton sectors are pooled separately per side. Only their combined
    # signed residuals can be independently reconciled from public rows.
    pooled = [p for p in positions if p["ticker"] in {"LOCKED-ACTIVE", "LOCKED-SHORT-ACTIVE"}]
    if pooled:
        sectors.pop("Multi-Sector (Embargoed)", None)
    if isinstance(weights, dict) and "Macro ETFs" in sectors and "Macro ETF" in weights:
        weights = weights.copy()
        weights["Macro ETFs"] = _number(weights.pop("Macro ETF"), "macro sector weight") + _number(
            weights.get("Macro ETFs", 0.), "macro sector weight")
        if "Macro ETF" in sectors:
            sectors["Macro ETFs"] += sectors.pop("Macro ETF")
    if not isinstance(weights, dict) or not set(sectors) <= set(weights):
        raise SnapshotUpdateError("Invalid sector weights")
    residuals = [_number(w, "sector weight") - sectors.get(k, 0.) for k, w in weights.items()]
    if (abs(math.fsum(weights.values()) - net) > 1e-10
            or (not pooled and set(weights) != set(sectors))
            or sum(max(r, 0) for r in residuals) > sum(max(p["weight"], 0) for p in pooled) + 1e-10):
        raise SnapshotUpdateError("Hedged sector weights do not reconcile")
    if seen.intersection({"LOCKED-MACRO", "LOCKED-SHORT-MACRO"}) and snapshot["regime"].get("sleeve") != "DEFENSIVE_MACRO":
        raise SnapshotUpdateError("Embargoed macro sleeve disclosed")
    _validate_hedged_performance(snapshot)
    # Scan values too: a secret added to a label must fail closed.
    serialized = json.dumps(snapshot, separators=(',', ':'), allow_nan=False)
    if len(serialized.encode('utf-8')) + 1 >= 15_000:
        raise SnapshotUpdateError('Hedged snapshot exceeds the 15 KB payload budget')
    text = serialized.casefold()
    forbidden = ('suescore', 'valuescore', 'revmomscore', 'finalscore', 'mlscore', 'integratedscore',
                 'tipief_63', 'c3_kill', 'orderly_bear', 'permno', 'raw_score')
    if any(term in text for term in forbidden):
        raise SnapshotUpdateError('Hedged privacy firewall rejected proprietary data')


def validate_account_exposure(snapshot: dict) -> None:
    """Every track publishes all invested holdings and cash as fractions of NAV."""
    if snapshot.get('schema_version') == 'hedged-1.0':
        validate_hedged_snapshot(snapshot)
        return
    live, holdings, regime = snapshot['live'], snapshot['holdings'], snapshot['regime']
    nav = _number(live.get('nav'), 'live.nav')
    cash = _number(live.get('cash'), 'live.cash')
    if nav <= 0 or cash < 0:
        raise SnapshotUpdateError('Invalid exposure NAV/cash')
    net = sum(_number(p.get('weight'), 'position.weight') for p in holdings['positions'])
    gross = sum(abs(p['weight']) for p in holdings['positions'])
    if any(p['weight'] < 0 and not is_short(p, snapshot) for p in holdings['positions']):
        raise SnapshotUpdateError('Negative holding weight')
    if gross > 1.50 + 1e-10:
        raise SnapshotUpdateError('Gross exposure exceeds 1.50')
    if regime.get('weight_basis') != 'fraction_of_nav':
        raise SnapshotUpdateError('Exposure weight_basis must be fraction_of_nav')
    checks = [
        ('holdings + cash = 1', net + cash / nav, 1.),
        ('gross_exposure matches holdings', _number(regime.get('gross_exposure'), 'gross_exposure'), gross),
        ('cash_weight matches cash', _number(regime.get('cash_weight'), 'cash_weight'), cash / nav),
        ('holdings.cash_weight matches cash', _number(holdings.get('cash_weight'), 'holdings.cash_weight'), cash / nav),
        ('equity + macro = gross_exposure', _number(regime.get('equity_weight'), 'equity_weight')
         + _number(regime.get('macro_etf_weight'), 'macro_etf_weight'), gross),
    ]
    for label, actual, expected in checks:
        if abs(actual - expected) > 1e-4:
            raise SnapshotUpdateError(f'{label}: {actual:.8f} != {expected:.8f}')
    for position in holdings['positions']:
        if abs(_number(position.get('value'), 'position.value') / nav - position['weight']) > 1e-5:
            raise SnapshotUpdateError('Position weight must equal value / NAV')
    if regime.get('as_of') != snapshot['as_of'] or holdings.get('as_of') != snapshot['as_of']:
        raise SnapshotUpdateError('Exposure date must match account as_of')
    validate_verification(snapshot)
    validate_macro_signal(regime)
    macro = math.fsum(abs(p["weight"]) for p in holdings["positions"] if p["ticker"] in regime["macro_holdings"])
    if abs(macro - regime["macro_etf_weight"]) > 1e-4:
        raise SnapshotUpdateError("Macro holdings do not match sleeve weight")
    if "verification" in snapshot or regime.get("macro_signal_status") == "Withheld (30-day embargo)":
        macro_names = regime["macro_holdings"]
        held_names = {p["ticker"] for p in holdings["positions"]}
        if len(set(macro_names)) != len(macro_names) or not set(macro_names) <= held_names:
            raise SnapshotUpdateError("Unheld or duplicate macro holding")
        if "LOCKED-MACRO" in macro_names and regime.get("macro_sleeve_label") != "Defensive Macro Sleeve":
            raise SnapshotUpdateError("Invalid defensive macro label")
        if regime["macro_signal_longs"] or regime["macro_signal_cash"]:
            raise SnapshotUpdateError("Embargoed scanner tickers disclosed")
        if ("LOCKED-MACRO" in regime["macro_holdings"]) != any(p["ticker"] == "LOCKED-MACRO" for p in holdings["positions"]):
            raise SnapshotUpdateError("Macro lock missing from positions or regime")


REGIME_STATES = frozenset({'risk_on', 'trend_off', 'neutral', 'risk_off', 'vol_spike'})


def validate_macro_signal(regime: dict) -> None:
    """The macro regime signal is published beside, never instead of, exposure."""
    if regime.get('state') not in REGIME_STATES:
        raise SnapshotUpdateError(f"regime.state must be a macro regime signal, got {regime.get('state')!r}")
    if regime.get('deployment_state') not in ('fully_invested', 'partly_invested'):
        raise SnapshotUpdateError('regime.deployment_state is missing')
    signal_as_of = regime.get('signal_as_of')
    if not isinstance(signal_as_of, str) or signal_as_of > str(regime.get('as_of')):
        raise SnapshotUpdateError('regime.signal_as_of must not follow the account mark')
    for key in ('macro_holdings', 'macro_signal_longs', 'macro_signal_cash'):
        values = regime.get(key)
        if not isinstance(values, list) or not all(isinstance(v, str) and v for v in values):
            raise SnapshotUpdateError(f'regime.{key} must be a list of tickers')
    for legacy in ('macro_longs', 'macro_cash'):
        if legacy in regime:
            raise SnapshotUpdateError(f'Ambiguous legacy regime field {legacy}')


def refresh_account_exposure(snapshot: dict) -> None:
    """A pure price refresh updates NAV fractions without changing membership."""
    regime = snapshot.get('regime', {})
    if regime.get('weight_basis') != 'fraction_of_nav':
        return  # Legacy inputs are migrated by the engine's next full rebuild.
    holdings, live = snapshot['holdings'], snapshot['live']
    gross = sum(abs(p['weight']) for p in holdings['positions'])
    macro = sum(abs(p['weight']) for p in holdings['positions'] if p['ticker'] in regime['macro_holdings'])
    # ``state`` is the macro regime signal and is never rewritten by a price refresh.
    regime.update(gross_exposure=round(gross, 6), equity_weight=round(gross - macro, 6),
                  macro_etf_weight=round(macro, 6), cash_weight=round(live['cash'] / live['nav'], 6),
                  deployment_state='fully_invested' if gross >= .95 else 'partly_invested',
                  as_of=holdings['as_of'])
    holdings.update(cash=live['cash'], cash_weight=regime['cash_weight'])


def validate(base: dict, updated: dict) -> None:
    """Refuse to publish anything that is not a pure price refresh of ``base``."""

    if base.get('schema_version') == 'hedged-1.0':
        validate_hedged_snapshot(base)
        validate_hedged_snapshot(updated)
        if base != updated:
            raise SnapshotUpdateError('Hedged disclosure may only be replaced by the private exporter')
        return

    expected_shape = (
        EXPECTED_TOP_LEVEL if "sector_conviction" in base else LEGACY_TOP_LEVEL
    )
    if "verification" in base:
        validate_verification(base)
        validate_verification(updated)
        if (base["verification"] != updated.get("verification") or base["holdings"] != updated["holdings"]
                or any(base["live"][k] != updated["live"][k] for k in ("nav", "cash"))):
            raise SnapshotUpdateError("Committed holdings changed")
        expected_shape += ("verification",)
    if tuple(base) != expected_shape:
        raise SnapshotUpdateError(
            "Base top-level keys changed.\n  expected: "
            f"{list(expected_shape)}\n  got:      {list(base)}"
        )
    if tuple(updated) != expected_shape:
        raise SnapshotUpdateError(
            "Top-level keys changed.\n  expected: "
            f"{list(expected_shape)}\n  got:      {list(updated)}"
        )

    for key in FROZEN_TOP_LEVEL:
        if key == "sector_conviction" and key not in base:
            continue
        if _canonical(updated[key]) != _canonical(base[key]):
            raise SnapshotUpdateError(f"Certified section '{key}' was modified")
    if "sector_conviction" in updated:
        _validate_sector_conviction(updated)
    _validate_monthly_returns(base, updated)
    for name in FROZEN_CURVES:
        if _canonical(updated["equity_curve"][name]) != _canonical(
            base["equity_curve"][name]
        ):
            raise SnapshotUpdateError(f"Certified curve 'equity_curve.{name}' was modified")
    base_keys, new_keys = tuple(base["equity_curve"]), tuple(updated["equity_curve"])
    # spy_live is the one additive key: it may appear once, and never disappear.
    if new_keys != base_keys and not ("spy_live" not in base_keys and new_keys == base_keys + ("spy_live",)):
        raise SnapshotUpdateError("equity_curve keys changed")

    old_positions = base["holdings"]["positions"]
    new_positions = updated["holdings"]["positions"]
    if len(new_positions) != len(old_positions):
        raise SnapshotUpdateError(
            f"Holdings count changed: {len(old_positions)} -> {len(new_positions)}. "
            "The dashboard publishes the small account, not the production book."
        )
    if updated["holdings"]["last_rebalance"] != base["holdings"]["last_rebalance"]:
        raise SnapshotUpdateError("holdings.last_rebalance was modified")

    for old, new in zip(old_positions, new_positions):
        missing = [f for f in REQUIRED_POSITION_FIELDS if f not in new]
        if missing:
            raise SnapshotUpdateError(
                f"Position {new.get('ticker')} is missing required field(s): {missing}"
            )
        if tuple(new) != tuple(old):
            raise SnapshotUpdateError(
                f"Position {new.get('ticker')} fields changed: "
                f"{list(old)} -> {list(new)}"
            )
        # Everything the refresh does not price is frozen, including fields this
        # script has no opinion about.
        for field in tuple(new):
            if field in PRICED_POSITION_FIELDS:
                continue
            if _canonical(new[field]) != _canonical(old[field]):
                raise SnapshotUpdateError(
                    f"Position {old['ticker']}.{field} changed: "
                    f"{old[field]!r} -> {new[field]!r}"
                )
        if is_masked(new):
            if _canonical(new) != _canonical(old):
                raise SnapshotUpdateError(f"Masked position {new['ticker']} was repriced")
            continue
        if not isinstance(new["price"], (int, float)) or new["price"] <= 0:
            raise SnapshotUpdateError(f"Position {new['ticker']} has a non-positive price")
        if new["weight"] == 0 or (new["weight"] < 0) != is_short(new, updated):
            raise SnapshotUpdateError(f"Position {new['ticker']} has a non-positive weight")
        expected_value = round(float(new["shares"]) * float(new["price"]), 2)
        if abs(float(new["value"]) - expected_value) > 0.01:
            raise SnapshotUpdateError(
                f"Position {new['ticker']} breaks value == shares * price"
            )

    total_weight = sum(float(p["weight"]) for p in new_positions)
    if any(is_short(p, updated) for p in new_positions):
        if sum(abs(p['weight']) for p in new_positions) > 1.50 + 1e-10:
            raise SnapshotUpdateError('Gross exposure exceeds 1.50')
    elif total_weight > 1.0 + 1e-6:
        raise SnapshotUpdateError(f"Weights sum to {total_weight:.6f}, above 100%")

    live = updated["live"]
    for field in ("inception_date", "inception_nav", "rebase_factor"):
        if live[field] != base["live"][field]:
            raise SnapshotUpdateError(f"live.{field} was modified")

    # The live view needs both numbers or neither: rendering a return with no
    # benchmark beside it, or an alpha with nothing to attribute it to, is worse
    # than not offering the view.
    benchmark = live.get("benchmark_return")
    excess = live.get("excess_return")
    if (benchmark is None) != (excess is None):
        raise SnapshotUpdateError(
            "live.benchmark_return and live.excess_return must be set together"
        )
    if benchmark is not None:
        implied = float(live["since_inception_return"]) - float(benchmark)
        if abs(float(excess) - implied) > 1e-6:
            raise SnapshotUpdateError(
                f"live.excess_return {float(excess):.8f} is not "
                f"since_inception_return - benchmark_return ({implied:.8f})"
            )

    nav = float(live["nav"])
    cash = validate_input(base)
    validate_input(updated)
    if _number(live.get("cash"), "live.cash") != cash:
        raise SnapshotUpdateError("Cloud refresh changed cash despite having no trades")
    implied_move = sum(float(old["shares"]) * (float(new["price"]) - float(old["price"]))
                       for old, new in zip(old_positions, new_positions)
                       if not is_masked(old))
    if abs(nav - float(base["live"]["nav"]) - implied_move) > .50:
        raise SnapshotUpdateError("NAV change disagrees with holdings-implied price move")
    if base.get('regime', {}).get('weight_basis') == 'fraction_of_nav':
        expected_exposure = copy.deepcopy(updated)
        expected_exposure['regime'] = copy.deepcopy(base['regime'])
        refresh_account_exposure(expected_exposure)
        if expected_exposure['regime'] != updated['regime']:
            raise SnapshotUpdateError('Exposure must follow observed holdings and cash')
        validate_account_exposure(updated)
    elif updated.get('regime') != base.get('regime'):
        raise SnapshotUpdateError("Certified section 'regime' was modified")
    expected_nav = sum(float(p["value"]) for p in new_positions) + cash
    if abs(nav - expected_nav) > 0.02:
        raise SnapshotUpdateError(
            f"live.nav {nav:.2f} does not reconcile to positions plus cash {expected_nav:.2f}"
        )

    curve = updated["equity_curve"]["live"]
    base_curve = base["equity_curve"]["live"]
    dates = [str(point["d"]) for point in curve]
    if dates != sorted(dates) or len(set(dates)) != len(dates):
        raise SnapshotUpdateError("equity_curve.live dates are not strictly increasing")
    if base_curve and _canonical(curve[0]) != _canonical(base_curve[0]):
        raise SnapshotUpdateError("The live inception anchor was modified")
    if len(curve) < len(base_curve):
        raise SnapshotUpdateError("equity_curve.live lost points")

    # Move guard, session by session.  Anchored on the last point this update
    # left untouched, so it covers both an appended backfill and a re-marked
    # final point.  Checking end-to-end instead would flag a multi-session gap's
    # compounded return as if it were a bad print.
    first_changed = len(base_curve)
    for index, point in enumerate(base_curve):
        if index >= len(curve) or _canonical(curve[index]) != _canonical(point):
            first_changed = index
            break
    values = [float(p["v"]) for p in curve[max(first_changed - 1, 0):]]
    for earlier, later in zip(values, values[1:]):
        if earlier <= 0.0:
            raise SnapshotUpdateError("equity_curve.live contains a non-positive value")
        step = later / earlier - 1.0
        if abs(step) > MAX_NAV_MOVE:
            raise SnapshotUpdateError(
                f"NAV moved {step:+.2%} in one session (limit {MAX_NAV_MOVE:.0%}); "
                "this looks like a bad price, not a return"
            )

    if live["days_live"] != len(curve):
        raise SnapshotUpdateError("live.days_live disagrees with the live curve length")
    rebase_factor = float(live["rebase_factor"])
    expected_v = round(nav * rebase_factor, 2)
    # The research snapshot stores NAV to cents and the plotting factor to six
    # decimals, while the plotted point is calculated from their unrounded sources.
    # Bound exactly that propagation instead of requiring an impossible two-cent
    # identity when the factor is around 26x.
    rounding_tolerance = (
        0.005 * abs(rebase_factor) + 0.0000005 * abs(nav) + 0.011
    )
    if abs(float(curve[-1]["v"]) - expected_v) > rounding_tolerance:
        raise SnapshotUpdateError("The last live point is not NAV * rebase_factor")
    if str(curve[-1]["d"]) != str(updated["as_of"]):
        raise SnapshotUpdateError("as_of disagrees with the last live point")

    validate_spy_live(updated)

    # Must serialise cleanly: NaN/Infinity would produce JSON the browser rejects.
    json.dumps(updated, separators=(",", ":"), allow_nan=False)


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--output",
        default="portfolio_snapshot.json",
        help="Snapshot to refresh in place (also the base it is built from)",
    )
    parser.add_argument(
        "--input",
        default=None,
        help="Read the base from here instead of --output",
    )
    parser.add_argument(
        "--require-update",
        action="store_true",
        help=(
            "Exit non-zero if the refresh is skipped. The published file is still "
            "left untouched; this only makes the failure visible to CI."
        ),
    )
    args = parser.parse_args()

    destination = Path(args.output)
    source = Path(args.input) if args.input else destination

    # Anything that goes wrong from here on leaves the published file untouched.
    # Not writing is strictly safer than rewriting: a rewrite can fail mid-flight.
    #
    # Exiting 0 on a skip keeps a Yahoo outage from taking the page down, but on
    # its own it also hides a real breakage behind a green tick -- which is how a
    # schema change went unnoticed for five days.  --require-update lets the
    # scheduled job stay loud while keeping the same never-rewrite guarantee.
    try:
        base = json.loads(source.read_text(encoding="utf-8"))
        updated, summary = update_snapshot(base)
        validate(base, updated)
    except Exception as exc:  # noqa: BLE001 - the dashboard must never go down
        print(f"snapshot refresh skipped: {type(exc).__name__}: {exc}", file=sys.stderr)
        print(f"keeping the last known good snapshot at {destination}", file=sys.stderr)
        return 1 if args.require_update else 0

    payload = json.dumps(updated, separators=(",", ":"), allow_nan=False) + "\n"
    temporary = destination.with_suffix(destination.suffix + ".tmp")
    temporary.write_text(payload, encoding="utf-8")
    temporary.replace(destination)

    print(
        f"refreshed {destination}: {summary['positions']} holdings priced "
        f"{summary['price_as_of']}, NAV {summary['base_nav']:,.2f} -> "
        f"{summary['nav']:,.2f} ({summary['nav_change']:+.2%}), "
        f"{summary['live_days']} live days, cash {summary['cash']:,.2f}"
    )
    if summary["backfilled"]:
        print(
            f"  BACKFILL: filled {len(summary['backfilled'])} missing session(s) "
            f"({', '.join(summary['backfilled'])})"
        )
    if summary["skipped"]:
        print(
            "  skipped (too few holdings priced): " + ", ".join(summary["skipped"])
        )
    if summary["stale"]:
        print("  kept previous price for: " + ", ".join(summary["stale"]))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
