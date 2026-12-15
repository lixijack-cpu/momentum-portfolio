#!/usr/bin/env python3
"""Tests for the monthly_returns half of the snapshot gate.

Run with plain ``python test_snapshot_gate.py``.  This repo has no pytest and no
requirements.txt -- it installs pandas and yfinance in the workflow and nothing else --
so the harness here is a handful of asserts rather than a framework.

``monthly_returns`` is the one certified section the refresher is allowed to touch, and
it may only touch the months since the account was funded.  Everything below exists to
keep that boundary honest: the five-day silent outage this dashboard already survived
came from a gate that was pinned too tightly, and the two-month stale heatmap came from
one that was not checked at all.
"""
from __future__ import annotations

import copy
import json
import math
import re
import subprocess
import sys
import tempfile
from datetime import date, timedelta
from pathlib import Path
from unittest.mock import patch

import build_snapshot_cloud as b

SNAPSHOT = Path(__file__).with_name("portfolio_snapshot.json")

FAILURES: list[str] = []


def check(name: str, fn) -> None:
    try:
        fn()
    except AssertionError as exc:
        FAILURES.append(f"{name}: {exc}")
        print(f"FAIL  {name}\n        {exc}")
    except Exception as exc:  # noqa: BLE001 - a crash is a failure like any other
        FAILURES.append(f"{name}: {type(exc).__name__}: {exc}")
        print(f"ERROR {name}\n        {type(exc).__name__}: {exc}")
    else:
        print(f"ok    {name}")


def rejects(base: dict, updated: dict, fragment: str) -> None:
    try:
        b._validate_monthly_returns(base, updated)
    except b.SnapshotUpdateError as exc:
        assert fragment in str(exc), f"expected {fragment!r} in {str(exc)!r}"
        return
    raise AssertionError(f"expected rejection mentioning {fragment!r}, got none")


def fixture() -> dict:
    """A minimal snapshot shaped like the real one, funded 2026-07-26."""

    return {
        "as_of": "2026-08-21",
        "live": {"inception_date": "2026-07-26"},
        "monthly_returns": [
            {"month": "2026-05", "strategy": 0.021569, "spy": 0.052626},
            {"month": "2026-06", "strategy": 0.068685, "spy": -0.010293},
        ],
    }


def tail(month: str, strategy: float = 0.02, spy: float = 0.01) -> dict:
    return {"month": month, "strategy": strategy, "spy": spy, "partial": True}


# --------------------------------------------------------------------------
# The boundary
# --------------------------------------------------------------------------


def test_tail_append_is_allowed() -> None:
    base = fixture()
    updated = copy.deepcopy(base)
    updated["monthly_returns"] += [tail("2026-07"), tail("2026-08")]
    b._validate_monthly_returns(base, updated)


def test_tail_update_is_allowed() -> None:
    """The running month moves every session; that is the whole point of the exemption."""

    base = fixture()
    base["monthly_returns"].append(tail("2026-08", strategy=0.01))
    updated = copy.deepcopy(base)
    updated["monthly_returns"][-1] = tail("2026-08", strategy=0.022011)
    b._validate_monthly_returns(base, updated)


def test_certified_month_edit_is_rejected() -> None:
    base = fixture()
    updated = copy.deepcopy(base)
    updated["monthly_returns"][0]["strategy"] = 0.9
    rejects(base, updated, "Certified months before 2026-07 were modified")


def test_dropping_a_certified_month_is_rejected() -> None:
    base = fixture()
    updated = copy.deepcopy(base)
    del updated["monthly_returns"][0]
    rejects(base, updated, "Certified months before 2026-07 were modified")


def test_backdating_inception_cannot_unfreeze_history() -> None:
    """Moving the floor under a certified month does not make rewriting it legal.

    The floor comes from ``base``, so a backdated ``inception_date`` in the payload under
    inspection buys nothing.  ``validate`` also holds that field immutable, but it checks
    later in the pass -- this gate does not lean on that ordering.
    """

    base = fixture()
    updated = copy.deepcopy(base)
    updated["live"]["inception_date"] = "2026-05-01"
    updated["monthly_returns"][0]["strategy"] = 0.031415
    rejects(base, updated, "Certified months before 2026-07 were modified")


# --------------------------------------------------------------------------
# Shape of the tail itself
# --------------------------------------------------------------------------


def test_out_of_order_month_is_rejected() -> None:
    base = fixture()
    updated = copy.deepcopy(base)
    updated["monthly_returns"] += [tail("2026-08"), tail("2026-07")]
    rejects(base, updated, "not sorted")


def test_duplicate_month_is_rejected() -> None:
    base = fixture()
    updated = copy.deepcopy(base)
    updated["monthly_returns"] += [tail("2026-07"), tail("2026-07")]
    rejects(base, updated, "duplicate")


def test_month_ahead_of_as_of_is_rejected() -> None:
    base = fixture()
    updated = copy.deepcopy(base)
    updated["monthly_returns"] += [tail("2026-07"), tail("2026-08"), tail("2026-09")]
    rejects(base, updated, "past as_of")


def test_malformed_month_is_rejected() -> None:
    base = fixture()
    updated = copy.deepcopy(base)
    updated["monthly_returns"].append(tail("2026-7"))
    rejects(base, updated, "malformed month")


def test_out_of_range_return_is_rejected() -> None:
    base = fixture()
    updated = copy.deepcopy(base)
    updated["monthly_returns"].append(tail("2026-07", strategy=1.5))
    rejects(base, updated, "out of range")


def test_percent_scale_is_rejected() -> None:
    """A sibling writer publishes percents under different key names; catch the mix-up."""

    base = fixture()
    updated = copy.deepcopy(base)
    updated["monthly_returns"].append(tail("2026-07", strategy=1.7026, spy=1.0743))
    rejects(base, updated, "out of range")


def test_non_numeric_return_is_rejected() -> None:
    base = fixture()
    updated = copy.deepcopy(base)
    updated["monthly_returns"].append({"month": "2026-07", "strategy": None, "spy": 0.01})
    rejects(base, updated, "not a number")


def test_empty_monthly_returns_is_rejected() -> None:
    base = fixture()
    updated = copy.deepcopy(base)
    updated["monthly_returns"] = []
    rejects(base, updated, "missing or empty")


# --------------------------------------------------------------------------
# The live-month arithmetic
# --------------------------------------------------------------------------


def test_live_months_anchor_on_the_deposit() -> None:
    """First live month runs from $10,000, not from the first mark.

    Anchoring on the opening mark erases the funding-day cost and publishes +4.21%
    against a true +3.94%.
    """

    import pandas as pd

    rebase = 2.0
    curve = [
        {"d": "2026-07-26", "v": 9974.0 * rebase},
        {"d": "2026-07-31", "v": 10170.2610944072 * rebase},
        {"d": "2026-08-21", "v": 10394.1150326052 * rebase},
    ]
    series = pd.Series(
        [739.090027, 747.030029, 765.719971],
        index=pd.to_datetime(["2026-07-27", "2026-07-31", "2026-08-21"]),
    )
    rows = b._live_monthly_returns(curve, 10_000.0, rebase, series)

    assert [r["month"] for r in rows] == ["2026-07", "2026-08"], rows
    assert rows[0]["strategy"] == 0.017026, rows[0]
    assert rows[1]["strategy"] == 0.022011, rows[1]
    assert rows[0]["spy"] == 0.010743, rows[0]
    assert rows[1]["spy"] == 0.025019, rows[1]
    assert all(r["partial"] is True for r in rows), rows

    compounded = (1 + rows[0]["strategy"]) * (1 + rows[1]["strategy"]) - 1
    assert abs(compounded - 0.039412) < 5e-7, compounded
    benchmark = (1 + rows[0]["spy"]) * (1 + rows[1]["spy"]) - 1
    assert abs(benchmark - 0.036031) < 5e-7, benchmark


def test_rebase_factor_cancels() -> None:
    """The curve stores NAV x rebase_factor; every published figure is a ratio."""

    import pandas as pd

    series = pd.Series(
        [739.090027, 747.030029],
        index=pd.to_datetime(["2026-07-27", "2026-07-31"]),
    )
    out = []
    for rebase in (1.0, 14.856097, 500.0):
        curve = [{"d": "2026-07-31", "v": 10170.2610944072 * rebase}]
        out.append(b._live_monthly_returns(curve, 10_000.0, rebase, series))
    assert out[0] == out[1] == out[2], out


def test_missing_benchmark_month_publishes_nothing() -> None:
    """A strategy cell beside an invented SPY cell is worse than a blank row."""

    import pandas as pd

    curve = [{"d": "2026-07-31", "v": 1.0}, {"d": "2026-08-21", "v": 1.1}]
    series = pd.Series([739.090027], index=pd.to_datetime(["2026-07-27"]))
    assert b._live_monthly_returns(curve, 10_000.0, 1.0, series) == []
    assert b._live_monthly_returns(curve, 10_000.0, 1.0, None) == []
    assert b._live_monthly_returns([], 10_000.0, 1.0, series) == []


def test_merge_replaces_only_the_tail() -> None:
    snapshot = {
        "monthly_returns": [
            {"month": "2026-06", "strategy": 0.068685, "spy": -0.010293},
            {"month": "2026-07", "strategy": 0.0, "spy": 0.0},
        ]
    }
    b._merge_monthly_returns(snapshot, [tail("2026-07"), tail("2026-08")])
    assert [r["month"] for r in snapshot["monthly_returns"]] == [
        "2026-06",
        "2026-07",
        "2026-08",
    ]
    assert snapshot["monthly_returns"][0]["strategy"] == 0.068685
    assert snapshot["monthly_returns"][1]["strategy"] == 0.02


def test_merge_with_no_rows_is_a_noop() -> None:
    before = [{"month": "2026-06", "strategy": 0.068685, "spy": -0.010293}]
    snapshot = {"monthly_returns": copy.deepcopy(before)}
    b._merge_monthly_returns(snapshot, [])
    assert snapshot["monthly_returns"] == before


# --------------------------------------------------------------------------
# Against the real published payload
# --------------------------------------------------------------------------


def test_published_snapshot_passes_the_full_gate() -> None:
    if not SNAPSHOT.is_file():
        print("      (skipped: no portfolio_snapshot.json on disk)")
        return
    base = json.loads(SNAPSHOT.read_text())
    updated = copy.deepcopy(base)
    floor = str(base["live"]["inception_date"])[:7]
    if (
        str(base["monthly_returns"][-1]["month"]) < floor
        and str(base["as_of"]) <= "2026-08-21"
    ):
        updated["monthly_returns"] = base["monthly_returns"] + [
            tail("2026-07", 0.017026, 0.010743),
            tail("2026-08", 0.022011, 0.025019),
        ]
        updated["as_of"] = "2026-08-21"
    b.validate(base, updated)

    tampered = copy.deepcopy(updated)
    tampered["monthly_returns"][100] = dict(
        tampered["monthly_returns"][100], strategy=0.123456
    )
    rejects(base, tampered, "Certified months")


def test_holdings_ui_contract() -> None:
    """Exercise the browser renderer against holdings and conviction decoys."""

    test_file = Path(__file__).with_name("test_holdings_ui.js")
    completed = subprocess.run(
        ["node", str(test_file)],
        cwd=test_file.parent,
        capture_output=True,
        text=True,
        check=False,
    )
    output = "\n".join(part.strip() for part in (completed.stdout, completed.stderr) if part.strip())
    assert completed.returncode == 0, output


def test_dashboard_copy_contract() -> None:
    """Render every real book and verify snapshot-backed claims without network access."""

    test_file = Path(__file__).with_name("test_dashboard_copy.js")
    completed = subprocess.run(
        ["node", str(test_file)], cwd=test_file.parent,
        capture_output=True, text=True, check=False, timeout=30,
    )
    assert completed.returncode == 0, completed.stdout + completed.stderr


def test_sector_conviction_contract_is_score_free() -> None:
    clean = {
        "sector_conviction": {
            "Technology": [
                {"ticker": "AAA", "name": "Alpha Systems Inc"},
                {"ticker": "BBB", "name": "Beta Systems Inc"},
            ]
        }
    }
    b._validate_sector_conviction(clean)

    leaked = copy.deepcopy(clean)
    leaked["sector_conviction"]["Technology"][0]["raw_score"] = 0.99
    try:
        b._validate_sector_conviction(leaked)
    except b.SnapshotUpdateError as exc:
        assert "other than ticker/name" in str(exc), str(exc)
        return
    raise AssertionError("expected a raw-score field to be rejected")


def test_sector_conviction_is_frozen_by_full_gate() -> None:
    if not SNAPSHOT.is_file():
        print("      (skipped: no portfolio_snapshot.json on disk)")
        return
    legacy = json.loads(SNAPSHOT.read_text())
    if "sector_conviction" in legacy:
        base = copy.deepcopy(legacy)
    else:
        base = {}
        for key, value in legacy.items():
            base[key] = value
            if key == "sector_history":
                base["sector_conviction"] = {
                    "Technology": [{"ticker": "AAA", "name": "Alpha Systems Inc"}]
                }
    updated = copy.deepcopy(base)
    b.validate(base, updated)

    sector = next(iter(updated["sector_conviction"]))
    updated["sector_conviction"][sector][0]["name"] = "Altered Name"
    try:
        b.validate(base, updated)
    except b.SnapshotUpdateError as exc:
        assert "sector_conviction" in str(exc), str(exc)
        return
    raise AssertionError("expected sector_conviction mutation to be rejected")


def funded_fixture() -> dict:
    """Small offline book with the incident's exact NAV and cash."""
    result = json.loads(SNAPSHOT.read_text())
    result.pop("verification", None)
    result["regime"].update(macro_holdings=[], macro_signal_longs=[], macro_signal_cash=[])
    result["as_of"] = "2026-10-23"
    result["live"].update(nav=10711.61, cash=595.29, last_updated="2026-10-23",
                          days_live=2, rebase_factor=2, inception_nav=10000,
                          inception_date="2026-10-22", since_inception_return=.071161,
                          benchmark_return=None, excess_return=None,
                          benchmark_return_iwm=None, excess_return_iwm=None)
    result["equity_curve"]["live"] = [dict(d="2026-10-22", v=21252.8), dict(d="2026-10-23", v=21423.22)]
    # The fixture invents its own live window, so the real live-window SPY curve
    # (if the published snapshot carries one) no longer applies.
    result["equity_curve"].pop("spy_live", None)
    result["holdings"].update(as_of="2026-10-23", price_as_of="2026-10-23", positions=[
        dict(ticker="AAA", name="Alpha", sector="Tech", shares=100, price=101.1632,
             value=10116.32, weight=10116.32 / 10711.61, rationale="Fixture")])
    result["monthly_returns"] = [r for r in result["monthly_returns"] if r["month"] < "2026-10"]
    result["regime"]["signal_as_of"] = "2026-10-23"  # the backdated book cannot see later signals
    b.refresh_account_exposure(result)
    return result


def refresh_offline(base, *, future=False):
    import pandas as pd
    dates = ["2026-10-22", "2026-10-23"] + (["2026-10-26"] if future else [])
    prices = [100.3111, 101.1632] + ([102.0] if future else [])
    closes = pd.DataFrame({"AAA": prices}, index=pd.to_datetime(dates))
    series = pd.Series([100., 101.], index=pd.to_datetime(["2026-10-22", dates[-1]]))
    with patch.object(b, "_download_closes", return_value=closes), \
         patch.object(b, "_benchmark_series", return_value=series), \
         patch.object(b, "_benchmark_series_for", return_value=series):
        return b.update_snapshot(base)[0]


def test_consistent_input_passes_same_day_and_next_session_refresh():
    for future in (False, True):
        base = funded_fixture()
        updated = refresh_offline(base, future=future)
        b.validate(base, updated)
        assert updated["live"]["cash"] == 595.29
        assert updated["live"]["nav"] == (10795.29 if future else 10711.61)
        assert base["live"]["nav"] == 10711.61, "refresh mutated its input"


def test_stale_positions_correct_nav_fails_before_download():
    base = funded_fixture()
    base["holdings"]["positions"][0].update(price=98.6917, value=9869.17)
    with patch.object(b, "_download_closes", side_effect=AssertionError("must reject before fetching")):
        try:
            b.update_snapshot(base)
        except b.SnapshotUpdateError as exc:
            assert "Input positions + cash" in str(exc), str(exc)
        else:
            raise AssertionError("incident input was accepted")


def test_legacy_stale_positions_are_rejected_by_observed_closes():
    base = funded_fixture()
    del base["live"]["cash"]
    base["holdings"]["positions"][0].update(price=98.6917, value=9869.17)
    try:
        refresh_offline(base)
    except b.SnapshotUpdateError as exc:
        assert "observed base closes" in str(exc), str(exc)
        return
    raise AssertionError("legacy incident input was accepted")


def test_already_corrupted_legacy_cash_is_rejected():
    base = funded_fixture()
    del base["live"]["cash"]
    base["live"]["nav"] = 10958.76
    base["equity_curve"]["live"][-1]["v"] = 10958.76 * 2
    try:
        refresh_offline(base)
    except b.SnapshotUpdateError as exc:
        assert "cash discontinuity" in str(exc), str(exc)
        return
    raise AssertionError("phantom cash passed legacy continuity")


def test_legacy_consistent_input_gets_explicit_cash():
    base = funded_fixture()
    del base["live"]["cash"]
    updated = refresh_offline(base)
    b.validate(base, updated)
    assert updated["live"]["cash"] == 595.29


def test_cash_discontinuity_rejected_even_when_output_reconciles():
    base = funded_fixture()
    updated = refresh_offline(base)
    updated["live"]["cash"] += 1
    updated["live"]["nav"] += 1
    updated["equity_curve"]["live"][-1]["v"] += 2
    try:
        b.validate(base, updated)
    except b.SnapshotUpdateError as exc:
        assert "changed cash" in str(exc), str(exc)
        return
    raise AssertionError("cash discontinuity passed")


def test_invalid_cash_and_legacy_cash_bounds_rejected():
    for cash in (-1, float("nan"), float("inf"), None):
        base = funded_fixture()
        base["live"]["cash"] = cash
        try:
            b.validate_input(base)
        except b.SnapshotUpdateError:
            continue
        raise AssertionError(f"accepted invalid cash {cash}")
    base = funded_fixture()
    del base["live"]["cash"]
    base["holdings"]["positions"][0].update(value=8000, price=80)
    try:
        b.validate_input(base)
    except b.SnapshotUpdateError as exc:
        assert "15%" in str(exc), str(exc)
        return
    raise AssertionError("accepted excessive legacy cash")


def test_correct_cash_cannot_hide_stale_prices_and_nav():
    base = funded_fixture()
    base["holdings"]["positions"][0].update(value=9869.17, price=98.6917)
    base["live"]["nav"] = 10464.46
    base["equity_curve"]["live"][-1]["v"] = 10464.46 * 2
    try:
        refresh_offline(base)
    except b.SnapshotUpdateError as exc:
        assert "holdings-implied" in str(exc), str(exc)
        return
    raise AssertionError("stale mark with a fresh date was accepted")


def test_failed_refresh_preserves_output_file():
    base = funded_fixture()
    base["holdings"]["positions"][0].update(value=9869.17, price=98.6917)
    with tempfile.TemporaryDirectory() as directory:
        source, destination = Path(directory) / "bad.json", Path(directory) / "published.json"
        source.write_text(json.dumps(base))
        destination.write_text("previous published bytes\n")
        with patch.object(sys, "argv", ["builder", "--input", str(source), "--output", str(destination), "--require-update"]), \
             patch.object(b, "_download_closes", side_effect=AssertionError("network forbidden")):
            assert b.main() == 1
        assert destination.read_text() == "previous published bytes\n"



def masked_fixture() -> dict:
    """Funded fixture plus one embargoed position carried at value only."""
    base = funded_fixture()
    base["live"].update(nav=10711.61 + 500.0)
    base["equity_curve"]["live"][-1]["v"] = round((10711.61 + 500.0) * 2, 2)
    base["holdings"]["positions"].append(dict(
        ticker="LOCKED-#1", name="Active Position (30-Day Embargo)", sector="Tech",
        shares=None, price=None, value=500.0, weight=500.0 / 11211.61, rationale=None))
    for position in base['holdings']['positions']:
        position['weight'] = position['value'] / base['live']['nav']
    b.refresh_account_exposure(base)
    return base


def test_masked_position_passes_gate_unchanged():
    base = masked_fixture()
    b.validate_input(base)
    b.validate(base, copy.deepcopy(base))


def test_masked_position_may_not_carry_price_or_be_repriced():
    base = masked_fixture()
    leaked = copy.deepcopy(base)
    leaked["holdings"]["positions"][-1]["price"] = 50.0
    try:
        b.validate_input(leaked)
    except b.SnapshotUpdateError as exc:
        assert "must not publish" in str(exc), str(exc)
    else:
        raise AssertionError("masked price was accepted")
    with patch.object(b, "_download_closes", side_effect=AssertionError("network forbidden")):
        try:
            b.update_snapshot(base)
        except b.SnapshotUpdateError as exc:
            assert "embargoed" in str(exc), str(exc)
        else:
            raise AssertionError("masked snapshot was repriced")

def test_all_track_exposures_reconcile():
    dates = set()
    for name in ('portfolio', 'institutional', 'shadow'):
        payload = json.loads(SNAPSHOT.with_name(name + '_snapshot.json').read_text())
        b.validate_account_exposure(payload)
        dates.add(payload['as_of'])
        for field in ('gross_exposure', 'cash_weight', 'equity_weight'):
            bad = copy.deepcopy(payload)
            bad['regime'][field] += .02
            try:
                b.validate_account_exposure(bad)
            except b.SnapshotUpdateError:
                pass
            else:
                raise AssertionError(f'{name} accepted inconsistent {field}')
        bad = copy.deepcopy(payload)
        bad['live']['cash'] += bad['live']['nav'] * .02
        try:
            b.validate_account_exposure(bad)
        except b.SnapshotUpdateError as exc:
            assert 'holdings + cash = 1' in str(exc)
        else:
            raise AssertionError(f'{name} accepted invented cash')
    assert len(dates) == 1, f'track dates disagree: {dates}'


def test_regime_publishes_macro_signal_beside_account_exposure():
    for name in ('portfolio', 'institutional', 'shadow'):
        payload = json.loads(SNAPSHOT.with_name(name + '_snapshot.json').read_text())
        regime = payload['regime']
        assert regime['state'] in b.REGIME_STATES, regime['state']
        assert regime['deployment_state'] in ('fully_invested', 'partly_invested')
        assert regime['signal_as_of'] <= regime['as_of']
        if 'verification' in payload:
            assert regime['macro_signal_longs'] == regime['macro_signal_cash'] == []
            assert regime['macro_signal_status'] == 'Withheld (30-day embargo)'
        assert not {'macro_longs', 'macro_cash', 'target_weight'} & set(regime), name
        for mutate, message in (
            (lambda r: r.update(state='partly_invested'), 'macro regime signal'),
            (lambda r: r.update(signal_as_of='2999-01-01'), 'signal_as_of'),
            (lambda r: r.update(macro_signal_longs='UUP'), 'list of tickers'),
            (lambda r: r.update(macro_longs=[]), 'legacy'),
            (lambda r: r.pop('deployment_state'), 'deployment_state'),
        ):
            bad = copy.deepcopy(payload)
            mutate(bad['regime'])
            try:
                b.validate_account_exposure(bad)
            except b.SnapshotUpdateError as exc:
                assert message in str(exc), str(exc)
            else:
                raise AssertionError(f'{name} accepted {message} defect')
        refreshed = copy.deepcopy(payload)
        b.refresh_account_exposure(refreshed)
        assert refreshed['regime']['state'] == regime['state'], 'price refresh rewrote the regime signal'
        assert refreshed['regime']['macro_signal_longs'] == regime['macro_signal_longs']
        b.validate_account_exposure(refreshed)



def hedged_fixture():
    return json.loads(SNAPSHOT.with_name('institutional_hedged_snapshot.json').read_text())


def hedged_long_short_fixture():
    snapshot = hedged_fixture()
    nav = snapshot['nav']
    # Same-sector legs let equal and opposite trades preserve the sector weight too.
    snapshot['holdings']['positions'] = [
        dict(ticker='AAA', sector='Energy', side='LONG', weight=.375, target_weight=.375, value=.375 * nav),
        dict(ticker='BBB', sector='Energy', side='SHORT', weight=-.125, target_weight=-.125, value=-.125 * nav),
    ]
    snapshot.update(net_exposure=.25, gross_exposure=.50, cash_weight=.75, cash=.75 * nav,
                    sector_weights={'Energy': .25})
    b.validate_hedged_snapshot(snapshot)
    return snapshot


def test_hedged_public_snapshot_passes_gate():
    base = hedged_fixture()
    b.validate_input(base)
    b.validate_account_exposure(base)
    b.validate(base, copy.deepcopy(base))
    assert abs(base['gross_exposure'] - sum(abs(p['weight']) for p in base['holdings']['positions'])) < 1e-12
    assert abs(base['net_exposure'] + base['cash_weight'] - 1) < 1e-10
    assert all(b.HEDGED_POSITION_FIELDS <= set(p) for p in base['holdings']['positions'])


def test_hedged_extra_fields_and_secret_labels_are_rejected():
    for field in ('SUEScore', 'ValueScore', 'RevMomScore', 'FinalScore', 'MLScore',
                  'IntegratedScore', 'tipief_63', 'c3_kill', 'ORDERLY_BEAR', 'alias', 'shares', 'price', 'entry_date'):
        for nested in (False, True):
            bad = hedged_fixture()
            target = bad['holdings']['positions'][0] if nested else bad
            target[field] = {'secret': 1}
            try:
                b.validate_hedged_snapshot(bad)
            except b.SnapshotUpdateError:
                continue
            raise AssertionError(f'accepted leaked {field}')
    bad = hedged_fixture()
    bad['holdings']['positions'][0]['sector'] = 'ORDERLY_BEAR'
    try:
        b.validate_hedged_snapshot(bad)
    except b.SnapshotUpdateError:
        pass
    else:
        raise AssertionError('accepted proprietary data in label')


def test_hedged_accounting_and_lock_tampering_rejected():
    base = hedged_long_short_fixture()
    mutations = [
        lambda s: s.update(cash=s['cash'] + 1),
        lambda s: s.update(gross_exposure=1.6),
        lambda s: s.update(net_exposure=0),
        lambda s: s.update(cash_weight=0),
        lambda s: s['sector_weights'].update(Unknown=.1),
        lambda s: s['holdings']['positions'][0].update(weight=float('nan')),
        lambda s: s['holdings']['positions'][0].update(side='SHORT'),
        lambda s: s['holdings']['positions'][1].update(side='LONG'),
        lambda s: s['holdings']['positions'][-1].update(ticker='LOCKED-#999'),
    ]
    for mutate in mutations:
        bad = copy.deepcopy(base)
        mutate(bad)
        try:
            b.validate_hedged_snapshot(bad)
        except b.SnapshotUpdateError:
            continue
        raise AssertionError('accepted hedged accounting/lock defect')


def test_hedged_gross_uses_absolute_weights():
    bad = hedged_long_short_fixture()
    long, short = bad['holdings']['positions']
    # Add equal long and short exposure: net and cash stay unchanged, gross breaches.
    for p, delta in ((long, 1.), (short, -1.)):
        p['weight'] += delta
        p['value'] = p['weight'] * bad['nav']
    bad['gross_exposure'] = abs(long['weight']) + abs(short['weight'])
    assert long['weight'] + short['weight'] == bad['net_exposure']
    try:
        b.validate_hedged_snapshot(bad)
    except b.SnapshotUpdateError as exc:
        assert 'gross exposure exceeds 1.50' in str(exc), str(exc)
    else:
        raise AssertionError('accepted gross leverage above 1.50')



def test_hedged_live_metrics_and_forward_curves_reconcile():
    base = hedged_fixture()
    b.validate_hedged_snapshot(base)
    live, curves = base['live'], base['equity_curve']
    assert set(curves) == {'live', 'spy'}
    assert live['nav'] == round(base['nav'], 2)
    assert curves['live'][-1]['v'] == live['nav']
    assert abs(live['since_inception_return'] - (base['nav'] / live['inception_nav'] - 1)) < 1e-6
    assert curves['spy'][0]['v'] == live['inception_nav']
    assert live['days_live'] == len(curves['live']) == len(curves['spy'])
    assert [p['d'] for p in curves['spy']] == [p['d'] for p in curves['live']]
    assert all(p['d'] >= live['inception_date'] for p in curves['live'])
    assert len(json.dumps(base, separators=(',', ':')).encode()) + 1 < 15000


def test_hedged_daily_return_cent_rounding_boundary():
    snapshot = hedged_fixture()
    live = snapshot['live']
    snapshot['nav'] = 9824.28
    points = snapshot['equity_curve']['live']
    points[-2]['v'], points[-1]['v'] = 9864.45, 9824.28
    since = round(snapshot['nav'] / live['inception_nav'] - 1, 6)
    live.update(nav=snapshot['nav'], since_inception_return=since,
                daily_pnl=-40.16, daily_return=-0.004071)
    for suffix in ('', '_iwm'):
        live['excess_return' + suffix] = round(since - live['benchmark_return' + suffix], 6)
    b._validate_hedged_performance(snapshot)

    live['daily_return'] = -0.004070
    try:
        b._validate_hedged_performance(snapshot)
    except b.SnapshotUpdateError as exc:
        assert 'does not reconcile' in str(exc)
    else:
        raise AssertionError('accepted daily return outside the rounding tolerance')


def test_hedged_performance_tampering_is_rejected():
    mutations = [
        lambda s: s['live'].update(nav=s['live']['nav'] + 1),
        lambda s: s['live'].update(since_inception_return=.5),
        lambda s: s['live'].update(excess_return=.5),
        lambda s: s['live'].update(excess_return_iwm=.5),
        lambda s: s['live'].update(benchmark_return=None),
        lambda s: s['live'].update(benchmark_return_iwm=float('nan')),
        lambda s: s['live'].update(daily_pnl=999.),
        lambda s: s['live'].update(daily_return=.5),
        lambda s: s['live'].update(benchmark_daily_return=.5),
        lambda s: s['live'].update(days_live=999),
        lambda s: s['live'].update(inception_nav=5000.),
        lambda s: s['live'].update(last_updated='2026-01-01'),
        lambda s: s['live'].update(FinalScore=1),
        lambda s: s['equity_curve'].update(backtest=[]),
        lambda s: s['equity_curve']['live'][-1].update(v=100),
        lambda s: s['equity_curve']['spy'][0].update(v=100),
        lambda s: s['equity_curve']['spy'].pop(),
        lambda s: s['equity_curve']['live'][0].update(d='2000-01-01'),
        lambda s: s['equity_curve']['spy'][0].update(MLScore=.5),
        lambda s: s['regime'].update(tipief_63=.5),
        lambda s: s['regime'].update(state='ORDERLY_BEAR'),
        lambda s: s['regime'].update(signal_as_of='2999-01-01'),
    ]
    for mutate in mutations:
        bad = hedged_fixture()
        mutate(bad)
        try:
            b.validate_hedged_snapshot(bad)
        except b.SnapshotUpdateError:
            continue
        raise AssertionError('accepted invalid hedged performance or private metadata')


def test_hedged_payload_budget_is_enforced():
    bad = hedged_long_short_fixture()
    p = bad['holdings']['positions'][0]
    old = p['sector']
    p['sector'] += 'X' * 15000
    bad['sector_weights'][old] -= p['weight']
    if not any(row['sector'] == old for row in bad['holdings']['positions']):
        del bad['sector_weights'][old]
    bad['sector_weights'][p['sector']] = p['weight']
    try:
        b.validate_hedged_snapshot(bad)
    except b.SnapshotUpdateError as exc:
        assert '15 KB' in str(exc)
    else:
        raise AssertionError('accepted oversized hedged payload')


def test_public_cloud_cannot_reprice_hedged_disclosure():
    with patch.object(b, '_download_closes', side_effect=AssertionError('network forbidden')):
        try:
            b.update_snapshot(hedged_fixture())
        except b.SnapshotUpdateError as exc:
            assert 'private engine' in str(exc)
        else:
            raise AssertionError('repriced public hedged book')


def test_signed_positions_require_explicit_short_side():
    base = funded_fixture()
    base['live']['cash'] += 250
    base['holdings']['positions'].append(dict(ticker='SHRT', name='Synthetic Short', sector='Tech',
        shares=-5, price=50., value=-250., weight=-250/base['live']['nav'], side='SHORT', rationale='Fixture'))
    b.refresh_account_exposure(base)
    b.validate_input(base)
    b.validate_account_exposure(base)
    b.validate(base, copy.deepcopy(base))
    bad = copy.deepcopy(base)
    del bad['holdings']['positions'][-1]['side']
    try:
        b.validate_input(bad)
    except b.SnapshotUpdateError:
        pass
    else:
        raise AssertionError('accepted negative values without SHORT side')


HEDGED_HISTORY_COLUMNS = ('dates', 'tickers', 'sides', 'shares', 'prices', 'values',
                          'daily_return_pct', 'daily_pnl', 'status')
HEDGED_HISTORY_FORBIDDEN = ('FinalScore', 'MLScore', 'SUEScore', 'ValueScore', 'IntegratedScore',
    'RevMomScore', 'alt_alpha_score', 'ORDERLY_BEAR', 'c3_kill', 'tipief_63', 'PERMNO_',
    'IBES', 'Compustat', 'WRDS', 'factor beta values', 'regime_multiplier', 'CDaR', 'Ledoit-Wolf')


def validate_hedged_history(payload):
    assert set(payload) == {'schema_version', 'book', 'as_of', 'live_daily'}
    assert payload['schema_version'] == 'hedged-history-1.0'
    assert payload['book'] == 'Hedged [Exp] ($10,000 Paper Simulation)'
    d = payload['live_daily']
    assert tuple(d) == HEDGED_HISTORY_COLUMNS, 'journal allowlist changed'
    assert all(isinstance(values, list) for values in d.values())
    assert len({len(values) for values in d.values()}) == 1
    assert d['dates'] and d['dates'] == sorted(d['dates'], reverse=True)
    assert payload['as_of'] == max(d['dates'])
    encoded = json.dumps(payload, allow_nan=False).casefold()
    assert not any(term.casefold() in encoded for term in HEDGED_HISTORY_FORBIDDEN)
    identifying = ('shares', 'prices', 'values', 'daily_return_pct', 'daily_pnl')
    for i, (stamp, ticker, side, status) in enumerate(zip(d['dates'], d['tickers'], d['sides'], d['status'])):
        assert re.fullmatch(r'\d{4}-\d{2}-\d{2}', stamp)
        assert side in ('LONG', 'SHORT') and status in ('IN', 'HOLD', 'OUT')
        if ticker.startswith('LOCKED-'):
            assert re.fullmatch(r'LOCKED-(?:SHORT-)?#[1-9][0-9]*', ticker)
            assert (side == 'SHORT') == ticker.startswith('LOCKED-SHORT-')
            assert status != 'OUT'
            assert all(d[column][i] is None for column in identifying), 'locked journal values leaked'
        else:
            assert all(isinstance(d[column][i], (int, float)) and math.isfinite(d[column][i]) for column in identifying)
            assert d['prices'][i] > 0 and d['shares'][i] != 0
            assert (d['shares'][i] < 0) == (side == 'SHORT')
            assert math.isclose(d['values'][i], d['shares'][i] * d['prices'][i], abs_tol=1e-8)


def assert_retail_execution_embargo(daily, as_of):
    """A named recent buy may be disclosed only after the holding spell closes."""
    cutoff = (date.fromisoformat(as_of) - timedelta(days=30)).isoformat()
    latest_exit = {}
    active = set()
    buys = []
    for stamp, ticker, status in zip(daily["dates"], daily["tickers"], daily["status"]):
        if ticker.startswith("LOCKED-"):
            continue
        if status == "OUT":
            latest_exit[ticker] = max(stamp, latest_exit.get(ticker, ""))
        elif stamp == as_of:
            active.add(ticker)
        if status == "IN" and stamp > cutoff:
            buys.append((stamp, ticker))
    for stamp, ticker in buys:
        assert ticker not in active and latest_exit.get(ticker, "") >= stamp, (
            f"Active Retail execution inside the disclosure window on {stamp}")


def test_retail_history_withholds_recent_open_spells_and_additions():
    published = json.loads(SNAPSHOT.with_name("retail_holdings_history.json").read_text())["live_daily"]
    as_of = json.loads(SNAPSHOT.read_text())["as_of"]
    assert max(published["dates"]) == as_of
    assert_retail_execution_embargo(published, as_of)

    # The holding is older than the window. A second acquisition is still private.
    history = dict(dates=["2026-01-01", "2026-01-23", "2026-02-02"],
                   tickers=["EXAMPLE"] * 3, status=["IN", "IN", "HOLD"])
    try:
        assert_retail_execution_embargo(history, "2026-02-02")
    except AssertionError:
        pass
    else:
        raise AssertionError("The journal gate accepted an identifiable add-on buy")
    history["status"][-1] = "OUT"
    assert_retail_execution_embargo(history, "2026-02-02")


def test_hedged_history_allowlist_embargo_and_snapshot_identity():
    payload = json.loads(SNAPSHOT.with_name('hedged_holdings_history.json').read_text())
    validate_hedged_history(payload)
    snapshot = hedged_fixture()
    assert payload['as_of'] == snapshot['as_of']
    d = payload['live_daily']
    current = {ticker for stamp, ticker, status in zip(d['dates'], d['tickers'], d['status'])
               if stamp == payload['as_of'] and status != 'OUT'}
    positions = snapshot['holdings']['positions']
    assert {t for t in current if not t.startswith('LOCKED-')} == {
        p['ticker'] for p in positions if not b.is_masked(p)}
    assert sum(p.get('position_count', 1) for p in positions) == len(current)
    assert SNAPSHOT.with_name('institutional_hedged_snapshot.json').stat().st_size < 15000


def test_hedged_history_rejects_leaks_nonfinite_and_extra_columns():
    base = json.loads(SNAPSHOT.with_name('hedged_holdings_history.json').read_text())
    validate_hedged_history(base)

    # The live book can have no embargoed rows once every entry is seven days old.
    # Prepend both sides on a copy so rejection coverage never depends on live trades.
    masked = copy.deepcopy(base)
    changes = []
    for i, (ticker, side) in enumerate((('LOCKED-#1', 'LONG'), ('LOCKED-SHORT-#1', 'SHORT'))):
        row = dict.fromkeys(HEDGED_HISTORY_COLUMNS)
        row.update(dates=base['as_of'], tickers=ticker, sides=side, status='IN')
        for column, value in row.items():
            masked['live_daily'][column].insert(i, value)
        changes += [(f'{ticker} leaks {col}',
                     lambda p, col=col, i=i: p['live_daily'][col].__setitem__(i, 123.45))
                    for col in ('shares', 'prices', 'values', 'daily_return_pct', 'daily_pnl')]
        wrong_side = 'SHORT' if side == 'LONG' else 'LONG'
        changes += [(f'{ticker} has wrong side',
                     lambda p, i=i, side=wrong_side: p['live_daily']['sides'].__setitem__(i, side)),
                    (f'{ticker} has OUT status',
                     lambda p, i=i: p['live_daily']['status'].__setitem__(i, 'OUT'))]
    validate_hedged_history(masked)

    changes += [(f'extra {col} column',
                 lambda p, col=col: p['live_daily'].update({col: [1] * len(p['live_daily']['dates'])}))
                for col in ('FinalScore', 'MLScore')]
    changes += [('nonfinite price', lambda p: p['live_daily']['prices'].__setitem__(2, float('nan'))),
                ('reversed dates', lambda p: p['live_daily']['dates'].reverse())]
    for description, change in changes:
        bad = copy.deepcopy(masked)
        change(bad)
        try:
            validate_hedged_history(bad)
        except (AssertionError, ValueError):
            continue
        raise AssertionError(f'accepted a malformed or leaking hedged journal: {description}')


# --------------------------------------------------------------------------
# equity_curve.spy_live: the live-window benchmark curve
# --------------------------------------------------------------------------


def _with_spy_live(payload: dict) -> dict:
    """Attach a synthetic spy_live that ends exactly on live.benchmark_return."""

    out = copy.deepcopy(payload)
    live = out["live"]
    dates = sorted({p["d"] for p in out["equity_curve"]["live"]})
    end = live["inception_nav"] * (1 + live["benchmark_return"])
    n = len(dates) - 1
    out["equity_curve"]["spy_live"] = [
        {"d": d, "v": round(end if i == n else live["inception_nav"] + (end - live["inception_nav"]) * i / n
                            + (15 if i % 2 else -15) * (i > 0), 2)}
        for i, d in enumerate(dates)
    ]
    return out


def _spy_live_rejects(payload: dict, fragment: str) -> None:
    try:
        b.validate_spy_live(payload)
    except b.SnapshotUpdateError as exc:
        assert fragment in str(exc), f"expected {fragment!r} in {str(exc)!r}"
        return
    raise AssertionError(f"expected spy_live rejection mentioning {fragment!r}")


def test_published_spy_live_reconciles_when_present() -> None:
    for name in ("portfolio", "institutional", "shadow"):
        payload = json.loads(SNAPSHOT.with_name(name + "_snapshot.json").read_text())
        b.validate_spy_live(payload)  # absent on older snapshots: a no-op
        points = payload["equity_curve"].get("spy_live")
        if points:
            implied = points[-1]["v"] / points[0]["v"] - 1
            assert abs(implied - payload["live"]["benchmark_return"]) <= 1e-4, (name, implied)
            assert points[0]["d"] == payload["equity_curve"]["live"][0]["d"], name
            assert points[-1]["d"] <= payload["live"]["last_updated"], name
        b.validate_spy_live(_with_spy_live(payload))


def test_spy_live_rejects_every_drift_from_the_live_block() -> None:
    good = _with_spy_live(json.loads(SNAPSHOT.read_text()))
    b.validate_spy_live(good)

    bad = copy.deepcopy(good)
    bad["equity_curve"]["spy_live"][-1]["v"] *= 1.01
    _spy_live_rejects(bad, "does not reconcile")
    bad = copy.deepcopy(good)
    bad["equity_curve"]["spy_live"] = bad["equity_curve"]["spy_live"][1:]
    _spy_live_rejects(bad, "first live session")
    bad = copy.deepcopy(good)
    bad["equity_curve"]["spy_live"][0]["v"] = 10_001.0
    _spy_live_rejects(bad, "deposit base")
    bad = copy.deepcopy(good)
    bad["equity_curve"]["spy_live"].append({"d": "2099-01-02", "v": 9_000.0})
    _spy_live_rejects(bad, "runs past")
    bad = copy.deepcopy(good)
    bad["equity_curve"]["spy_live"][1], bad["equity_curve"]["spy_live"][2] = (
        bad["equity_curve"]["spy_live"][2], bad["equity_curve"]["spy_live"][1])
    _spy_live_rejects(bad, "strictly increasing")
    bad = copy.deepcopy(good)
    bad["equity_curve"]["spy_live"][3]["v"] = -1.0
    _spy_live_rejects(bad, "non-positive")
    bad = copy.deepcopy(good)
    bad["equity_curve"]["spy_live"][3]["extra"] = 1
    _spy_live_rejects(bad, "{d, v}")
    bad = copy.deepcopy(good)
    bad["live"]["benchmark_return"] = None
    _spy_live_rejects(bad, "requires live.benchmark_return")


def test_spy_live_key_may_be_added_but_never_removed() -> None:
    base = json.loads(SNAPSHOT.read_text())
    base["equity_curve"].pop("spy_live", None)  # the pre-spy_live snapshot shape
    with_spy = _with_spy_live(base)
    b.validate(base, with_spy)          # additive introduction is allowed
    b.validate(with_spy, copy.deepcopy(with_spy))
    for before, after, label in (
        (with_spy, copy.deepcopy(base), "removal"),
        (base, {**copy.deepcopy(base), "equity_curve": {**base["equity_curve"], "other": []}}, "unknown key"),
    ):
        try:
            b.validate(before, after)
        except b.SnapshotUpdateError as exc:
            assert "equity_curve keys changed" in str(exc), str(exc)
        else:
            raise AssertionError(f"equity_curve {label} was accepted")
    broken = copy.deepcopy(with_spy)
    broken["equity_curve"]["spy_live"][-1]["v"] *= 1.05
    try:
        b.validate(with_spy, broken)
    except b.SnapshotUpdateError as exc:
        assert "does not reconcile" in str(exc), str(exc)
    else:
        raise AssertionError("unreconciled spy_live passed the full gate")


def test_fallback_spy_live_uses_the_benchmark_series() -> None:
    import pandas as pd

    series = pd.Series([739.09, 747.03, 701.10],
                       index=pd.to_datetime(["2026-07-27", "2026-07-28", "2026-11-20"]))
    points = b._spy_live_points(series, 10_000.0)
    assert [p["d"] for p in points] == ["2026-07-27", "2026-07-28", "2026-11-20"], points
    assert points[0]["v"] == 10_000.0, points
    assert abs(points[-1]["v"] / points[0]["v"] - 1 - b._series_return(series)) < 1e-6, points



def test_fallback_refresh_extends_spy_live_or_keeps_it_with_a_carried_benchmark() -> None:
    import pandas as pd

    base = funded_fixture()
    base["live"].update(benchmark_return=0.0, excess_return=base["live"]["since_inception_return"])
    base["equity_curve"]["spy_live"] = [{"d": "2026-10-22", "v": 10_000.0}]
    b.validate_spy_live(base)

    updated = refresh_offline(base, future=True)
    b.validate(base, updated)
    assert updated["equity_curve"]["spy_live"] == [
        {"d": "2026-10-22", "v": 10_000.0}, {"d": "2026-10-26", "v": 10_100.0}], updated["equity_curve"]["spy_live"]
    assert updated["live"]["benchmark_return"] == 0.01, updated["live"]

    closes = pd.DataFrame({"AAA": [100.3111, 101.1632, 102.0]},
                          index=pd.to_datetime(["2026-10-22", "2026-10-23", "2026-10-26"]))
    with patch.object(b, "_download_closes", return_value=closes), \
         patch.object(b, "_benchmark_series", side_effect=RuntimeError("yahoo down")), \
         patch.object(b, "_benchmark_series_for", return_value=None):
        carried = b.update_snapshot(base)[0]
    b.validate(base, carried)
    assert carried["live"]["benchmark_return"] == 0.0, carried["live"]
    assert carried["equity_curve"]["spy_live"] == base["equity_curve"]["spy_live"]


def test_verification_and_aggregate_locks():
    for suffix in ("#1", "ACTIVE", "SECTOR-#1", "MACRO"):
        for prefix in ("LOCKED-", "LOCKED-SHORT-"):
            assert b.is_masked(dict(ticker=prefix + suffix))
    v = dict(schema="commitment-v1", algorithm="sha256", salted=True, holdings_sha256="a"*64,
             as_of="2026-12-07", embargo_days=30, reveal_eligible_after="2027-01-06")
    snap = dict(as_of=v["as_of"], verification=v)
    b.validate_verification(snap)
    for defect in (dict(salt="secret"), dict(canonical_json="secret"), dict(salted=1),
                   dict(algorithm="md5"), dict(holdings_sha256="A"*64), dict(as_of="2026-12-06")):
        try:
            b.validate_verification(dict(snap, verification=dict(v, **defect)))
        except b.SnapshotUpdateError:
            continue
        raise AssertionError(f"Accepted verification defect {list(defect)}")


def test_standalone_market_commentary_disclosure():
    path = SNAPSHOT.with_name("market_commentary.json")
    # An optional brief may be withdrawn independently of the frozen snapshot.
    if path.exists():
        data = json.loads(path.read_text())
        assert set(data) == {"schema_version", "as_of", "period_label", "headline", "macro_tape",
                             "risk_posture", "themes", "disclaimer"}
        assert data["schema_version"] == "commentary-v1"
        assert data["period_label"] == date.fromisoformat(data["as_of"]).strftime("%B %Y")
        assert len(data["themes"]) == 3
        assert all(set(t) == {"region_or_area", "stance", "note"} for t in data["themes"])
        assert not re.search(r"(?<![\d.])(?:98\.50*|49\.250*|25(?:\.0+)?)\s*%|half\s+of\s+its\s+cash\s+floor|"
                             r"\b(?:salt|canonical_json|SUE|WRDS|Compustat|LOCKED)\b", json.dumps(data), re.I)
    assert "market_commentary" not in json.loads(SNAPSHOT.read_text())


def main() -> int:
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            check(name, fn)
    print()
    if FAILURES:
        print(f"{len(FAILURES)} failure(s)")
        return 1
    print("all snapshot gate tests passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
