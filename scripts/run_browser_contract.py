"""Run the existing cross-version matrix in isolated Chromium; fail on any mismatch."""
import json
import re
import subprocess
import sys
import time
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import parse_qs, urlsplit
from urllib.request import urlopen

from playwright.sync_api import expect, sync_playwright

ROOT = Path(__file__).resolve().parents[1]


def check_update_all(browser):
    context = browser.new_context(service_workers="block")
    page = context.new_page()
    page.clock.set_fixed_time(datetime(2026, 12, 5, 17, tzinfo=UTC))
    game_date = "2026-12-05"
    requests = []
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.add_init_script("""
        localStorage.setItem("nba_props_board_v1", JSON.stringify({
            game_date: "2026-12-04", items: [], games: []
        }));
    """)
    payloads = {
        "/api/v1/auth/status": {"auth_required": False},
        "/api/v1/teams": [],
        "/api/v1/slate/today": {
            "game_date": game_date,
            "games": [{"game_id": "synthetic", "game_state": "pre", "commence_time_utc": "2026-12-06T00:30Z"}],
        },
        "/api/v1/props/board": {"game_date": game_date, "games": [], "items": []},
        "/api/v1/props/performance": {"by_stat": [], "by_edge_bucket": []},
        "/api/v1/props/parlays": {"overall": {"total": 0}, "parlays": []},
        "/api/v1/models/shadow/compare": {"rows": []},
        "/api/v1/sync": {"games_ingested": 2, "graded_picks": {"graded": 1}},
        "/api/v1/models/shadow/capture": {"captured_runs": 0, "skipped_games": [{"reason": "game_finished"}]},
        "/api/v1/props/snapshot": {
            "lines_available": 24,
            "picks_registered": 3,
            "shadow_capture": {"captured_runs": 2},
        },
    }

    def route_page(route):
        url = urlsplit(route.request.url)
        if url.netloc != "update.test":
            route.abort()
        elif url.path.startswith("/api/"):
            params = parse_qs(url.query)
            requests.append((route.request.method, url.path, params))
            payload = payloads.get(url.path, {})
            if url.path in {"/api/v1/slate/today", "/api/v1/props/board"}:
                payload = {**payload, "game_date": params.get("game_date", ["2026-12-04"])[0]}
            route.fulfill(json=payload)
        elif url.path == "/" or url.path.startswith("/assets/"):
            route.fulfill(path=ROOT / "frontend" / "dist" / (url.path.lstrip("/") or "index.html"))
        else:
            route.fulfill(status=404)

    def mutations():
        return [(path, params) for method, path, params in requests if method == "POST"]

    page.route("**/*", route_page)
    page.goto("http://update.test/")
    update = page.get_by_role("button", name="Actualizar todo", exact=True)
    expect(update).to_be_enabled()
    date_picker = page.locator('input[type="date"]').filter(visible=True)
    expect(date_picker).to_have_value(game_date)
    page.get_by_role("button", name="Sombra", exact=True).filter(visible=True).click()
    update.click()
    dialog = page.get_by_role("dialog", name="Opciones de actualización")
    expect(dialog).to_be_visible()
    dialog.get_by_role("button", name="Cancelar", exact=True).click()
    expect(dialog).to_have_count(0)
    assert not mutations(), requests

    update.click()
    expect(dialog).to_be_visible()
    dialog.get_by_role("button", name=re.compile(r"Solo gratis")).click()
    expect(page.get_by_role("status")).to_contain_text("no tiene partidos elegibles")
    assert mutations() == [
        ("/api/v1/sync", {}),
        ("/api/v1/models/shadow/capture", {"game_date": [game_date]}),
    ], requests
    assert all(params == {"game_date": [game_date]} for _, path, params in requests if path == "/api/v1/slate/today")

    requests.clear()
    update.click()
    expect(dialog).to_be_visible()
    dialog.get_by_role("button", name=re.compile(r"Ahorro")).click()
    expect(page.get_by_role("status")).to_contain_text("24 líneas disponibles (ahorro)")
    expect(page.get_by_role("status")).to_contain_text("2 capturas guardadas")
    assert mutations() == [
        ("/api/v1/sync", {}),
        ("/api/v1/props/snapshot", {"game_date": [game_date], "mode": ["saver"], "force_refresh": ["true"]}),
    ], requests

    requests.clear()
    update.click()
    expect(dialog).to_be_visible()
    dialog.get_by_role("button", name=re.compile(r"Completo \(10 stats\)")).click()
    expect(page.get_by_role("status")).to_contain_text("24 líneas disponibles (completo)")
    expect(page.get_by_role("status")).to_contain_text("2 capturas guardadas")
    assert mutations() == [
        ("/api/v1/sync", {}),
        ("/api/v1/props/snapshot", {"game_date": [game_date], "mode": ["full"], "force_refresh": ["true"]}),
    ], requests

    requests.clear()
    page.get_by_role("button", name="Props", exact=True).filter(visible=True).click()
    page.get_by_role("button", name="Día anterior", exact=True).click()
    expect(date_picker).to_have_value("2026-12-04")
    page.evaluate("document.dispatchEvent(new Event('visibilitychange'))")
    expect(date_picker).to_have_value(game_date)
    expect(update).to_be_enabled()

    page.clock.set_fixed_time(datetime(2026, 12, 6, 9, tzinfo=UTC))
    with page.expect_request(lambda req: "/props/board?game_date=2026-12-06" in req.url):
        page.evaluate("window.dispatchEvent(new PageTransitionEvent('pageshow', {persisted: true}))")
    expect(date_picker).to_have_value("2026-12-06")
    expect(update).to_be_enabled()
    assert not mutations(), requests
    assert not errors, errors
    context.close()


def _make_full_shadow_grade_payload(
    cohort: str = "market_lines",
    *,
    empty_market: bool = False,
    epoch: str = "v2",
) -> dict:
    zero_picks = {
        "picks": 0,
        "wins": 0,
        "losses": 0,
        "pushes": 0,
        "voids": 0,
        "decided": 0,
        "stake_win_loss": 0.0,
        "win_rate_pct": None,
        "win_rate_pct_ci95": None,
        "roi_pct": None,
        "roi_pct_ci95": None,
        "yield_pct": None,
        "net_units": 0.0,
        "net_units_ci95": None,
        "over_picks": 0,
        "under_picks": 0,
        "over_pct_of_picks": None,
        "over_record": "0-0",
        "under_record": "0-0",
    }

    def _picks(wins: int, losses: int, voids: int = 0, net_u: float = 0.0) -> dict:
        dec = wins + losses
        picks_n = dec + voids
        wr = round(wins / dec * 100.0, 2) if dec > 0 else None
        roi = round(net_u / dec * 100.0, 2) if dec > 0 else None
        return {
            **zero_picks,
            "picks": picks_n,
            "wins": wins,
            "losses": losses,
            "voids": voids,
            "decided": dec,
            "stake_win_loss": float(dec),
            "win_rate_pct": wr,
            "win_rate_pct_ci95": [round(wr - 5.0, 2), round(wr + 5.0, 2)] if wr is not None else None,
            "roi_pct": roi,
            "roi_pct_ci95": [round(roi - 6.0, 2), round(roi + 6.0, 2)] if roi is not None else None,
            "yield_pct": roi,
            "net_units": net_u,
            "net_units_ci95": [round(net_u - 1.5, 2), round(net_u + 1.5, 2)],
            "over_picks": wins,
            "under_picks": losses,
            "over_pct_of_picks": round(wins / picks_n * 100.0, 1) if picks_n > 0 else None,
            "over_record": f"{wins}-0",
            "under_record": f"0-{losses}",
        }

    def _stat_item(stat: str, is_bettable: bool, mae_a: float, mae_c: float, imp: float) -> dict:
        n_pg = 0 if (empty_market and cohort == "market_lines") else 24
        n_g = 0 if n_pg == 0 else 6
        return {
            "stat": stat,
            "is_core": stat in {"pts", "reb", "ast", "pra", "pr", "pa", "ra", "min"},
            "is_bettable": is_bettable,
            "is_flagship": stat in {"pts", "reb", "ast", "pra"},
            "formal_stage": "insufficient" if n_pg == 0 else "preliminary",
            "status": "insufficient_sample" if n_pg == 0 else "inconclusive",
            "status_reason": "empty" if n_pg == 0 else "preliminary",
            "n_paired": n_pg,
            "n_games": n_g,
            "min_games_required_formal": 30,
            "min_rows_required_formal": 300,
            "games_remaining_for_formal": max(0, 30 - n_g),
            "rows_remaining_for_formal": max(0, 300 - n_pg),
            "active": None if n_pg == 0 else {"mae": mae_a, "rmse": round(mae_a * 1.2, 2), "bias": -0.15},
            "candidate": None if n_pg == 0 else {"mae": mae_c, "rmse": round(mae_c * 1.2, 2), "bias": 0.05},
            "baselines": {},
            "head_to_head": {
                "candidate_wins": 15 if n_pg else 0,
                "active_wins": 8 if n_pg else 0,
                "ties": 1 if n_pg else 0,
                "candidate_win_rate_excl_ties_pct": 65.2 if n_pg else None,
            },
            "comparison": {
                "delta_mae_candidate_minus_active": None if n_pg == 0 else round(mae_c - mae_a, 3),
                "delta_mae_pct": None if n_pg == 0 else -imp,
                "improvement_mae_pct": None if n_pg == 0 else imp,
                "delta_mae_ci95": None if n_pg == 0 else [-0.85, -0.15],
                "delta_mae_pct_ci95": None if n_pg == 0 else [-12.0, -2.5],
                "p_value_two_sided": 0.03 if n_pg else None,
                "p_value_holm_core": 0.09 if n_pg else None,
                "p_value_holm_bettable": 0.07 if n_pg else None,
            },
        }

    bettable_stats = ["pts", "reb", "ast", "pra", "pr", "pa", "ra"]
    by_stat = {st: _stat_item(st, True, 4.2, 3.7, 11.9) for st in bettable_stats}
    by_stat["min"] = _stat_item("min", False, 5.1, 4.8, 5.88)
    by_stat["stl"] = _stat_item("stl", False, 0.7, 0.65, 7.14)
    by_stat["blk"] = _stat_item("blk", False, 0.6, 0.58, 3.33)
    n_games_eff = 0 if (empty_market and cohort == "market_lines") else 6
    n_pg_eff = 0 if n_games_eff == 0 else 24
    exclusions = {
        "odds_available_after_decision_cutoff": 5 if empty_market else 1,
        "odds_missing_availability_marker": 3 if empty_market else 0,
        "single_sided_or_incomplete_odds": 2 if empty_market else 1,
        "ambiguous_player_or_event_identity": 1 if empty_market else 0,
        "no_market_line_for_stat": 14 if empty_market else 2,
    }
    mkt_by_stat = [
        {
            "stat": st,
            "n_played_total": 25 if empty_market else 28,
            "n_with_line": 0 if empty_market else 24,
            "line_coverage_pct": 0.0 if empty_market else 85.7,
            "mae_active": None if empty_market else 4.2,
            "mae_candidate": None if empty_market else 3.7,
            "improvement_mae_pct": None if empty_market else 11.9,
            "bias_active": None if empty_market else -0.15,
            "bias_candidate": None if empty_market else 0.05,
            "directional_active_pct": None if empty_market else 52.0,
            "directional_candidate_pct": None if empty_market else 62.5,
            "delta_directional_pct": None if empty_market else 10.5,
            "active_picks": zero_picks if empty_market else _picks(4, 4, 0, -0.36),
            "candidate_picks": zero_picks if empty_market else _picks(7, 3, 1, 3.37),
        }
        for st in bettable_stats
    ]
    includes_v1 = epoch != "v2"
    return {
        "model_id": "lgbm-v1-phase14-20261123",
        "protocol_version": "shadow-eval-v2",
        "market_protocol_version": "shadow-market-v1",
        "auto_promotion_enabled": False,
        "dedup_rule": "canonical_matchup_latest_pre_tipoff",
        "epoch_info": {
            "current_epoch": "v2",
            "epoch_requested": epoch,
            "epoch_applied": epoch,
            "silent_fallback_occurred": False,
            "epoch_v2_start_utc": "2026-12-09T19:44:57+00:00",
            "epoch_v2_start_date": "2026-12-09",
            "promotion_eligible_epoch": "v2",
            "v1_legacy_prospective_snapshots": 120,
            "v2_prospective_snapshots": 240,
            "excluded_other_epoch_snapshots": 0 if epoch == "all" else (120 if epoch == "v2" else 240),
            "includes_contaminated_v1_history": includes_v1,
            "promotion_eligible": not includes_v1,
            "promotion_blocked_reason": "contains_v1_pre_parity_history" if includes_v1 else None,
        },
        "cohort_info": {
            "cohort_requested": cohort,
            "cohort_applied": cohort,
            "silent_fallback_occurred": False,
            "rotation_min_projected_minutes": 20.0,
            "counts": {
                "bettable_paired_rows": 0 if n_pg_eff == 0 else 168,
                "all_paired_rows": 0 if n_pg_eff == 0 else 240,
                "player_games": n_pg_eff,
                "games": n_games_eff,
            },
            "cohort_evaluable_player_games": n_pg_eff,
            "cohort_consecutive_nba_dates": n_games_eff,
        },
        "cohort_summary_counts": {
            "market_lines": {"bettable_paired_rows": 0 if empty_market else 168, "all_paired_rows": 0 if empty_market else 240, "player_games": 0 if empty_market else 24, "games": 0 if empty_market else 6},
            "rotation": {"bettable_paired_rows": 210, "all_paired_rows": 300, "player_games": 30, "games": 6},
            "all": {"bettable_paired_rows": 280, "all_paired_rows": 400, "player_games": 40, "games": 6},
        },
        "experiment": {
            "active_model_id": "legacy-prod-20261126",
            "candidate_model_id": "lgbm-v1-phase14-20261123",
            "rotation_policy": "raw",
            "protocol_version": "shadow-eval-v2",
            "excluded_other_experiments_snapshots": 0,
            "available_experiments": [],
        },
        "protocol": {
            "version": "shadow-eval-v2",
            "market_protocol_version": "shadow-market-v1",
            "bootstrap_cluster_unit": "game",
            "bootstrap_replicas": 2000,
            "bootstrap_seed": 20261204,
            "confidence_level": 0.95,
            "min_practical_mae_improvement_pct": 2.0,
            "multiple_comparison_method": "holm_bonferroni",
            "preliminary_stat_threshold": {"min_games": 10, "min_paired_rows": 100},
            "formal_stat_threshold": {"min_games": 30, "min_paired_rows": 300},
            "global_formal_threshold": {"min_consecutive_dates": 14, "target_player_game_rows": 2000, "require_all_core_stats_formal": True},
            "core_stats": bettable_stats + ["min"],
            "flagship_stats": ["pts", "reb", "ast", "pra"],
            "core_stat_weights": {st: round(1 / 8, 4) for st in bettable_stats + ["min"]},
            "bettable_core_stats": bettable_stats,
            "bettable_flagship_stats": ["pts", "reb", "ast", "pra"],
            "bettable_stat_weights": {st: round(1 / 7, 4) for st in bettable_stats},
            "auxiliary_driver_stats": ["min"],
            "auxiliary_secondary_stats": ["stl", "blk"],
            "rotation_min_projected_minutes": 20.0,
            "edge_thresholds_used": {"pts": 1.8},
            "aggregation_rule": "uniform_bettable_7",
        },
        "evaluation": {
            "formal_stage": "insufficient" if n_games_eff == 0 else "preliminary",
            "status": "insufficient_sample" if n_games_eff == 0 else "inconclusive",
            "status_reason": "empty" if n_games_eff == 0 else "preliminary",
            "is_formal_ready": False,
            "exploratory_status": "insufficient_sample" if n_games_eff == 0 else "candidate_superior",
            "exploratory_reason": "ok",
            "weighted_core_relative": {
                "stats_included": bettable_stats + ["min"],
                "weights_used": {st: 0.125 for st in bettable_stats + ["min"]},
                "n_games": n_games_eff,
                "weighted_improvement_mae_pct": None if n_games_eff == 0 else 11.1,
                "weighted_improvement_mae_pct_ci95": None if n_games_eff == 0 else [3.2, 18.4],
                "p_value_two_sided": None if n_games_eff == 0 else 0.012,
            },
            "core_stats_superior": [],
            "core_stats_inferior": [],
            "flagship_stats_inferior": [],
            "core_head_to_head": {"candidate_wins": 0 if n_games_eff == 0 else 120, "active_wins": 0 if n_games_eff == 0 else 65, "ties": 0 if n_games_eff == 0 else 5, "n_paired": 0 if n_games_eff == 0 else 190, "candidate_win_rate_excl_ties_pct": None if n_games_eff == 0 else 64.9},
            "weighted_bettable_relative": {
                "stats_included": bettable_stats,
                "weights_used": {st: round(1 / 7, 4) for st in bettable_stats},
                "n_games": n_games_eff,
                "weighted_improvement_mae_pct": None if n_games_eff == 0 else 11.9,
                "weighted_improvement_mae_pct_ci95": None if n_games_eff == 0 else [4.1, 19.2],
                "p_value_two_sided": None if n_games_eff == 0 else 0.009,
            },
            "bettable_head_to_head": {"candidate_wins": 0 if n_games_eff == 0 else 105, "active_wins": 0 if n_games_eff == 0 else 58, "ties": 0 if n_games_eff == 0 else 5, "n_paired": 0 if n_games_eff == 0 else 168, "candidate_win_rate_excl_ties_pct": None if n_games_eff == 0 else 64.4},
            "bettable_evaluation": {
                "formal_stage": "insufficient" if n_games_eff == 0 else "preliminary",
                "status": "insufficient_sample" if n_games_eff == 0 else "inconclusive",
                "status_reason": "ok",
                "is_formal_ready": False,
                "exploratory_status": "insufficient_sample" if n_games_eff == 0 else "candidate_superior",
                "exploratory_reason": "ok",
                "bettable_stats_superior": [] if n_games_eff == 0 else ["pts"],
                "bettable_stats_inferior": [],
                "bettable_flagship_inferior": [],
                "stats_present": bettable_stats,
                "stats_missing": [],
            },
            "minutes_diagnostic": by_stat["min"],
            "all_stats_head_to_head": {"candidate_wins": 120 if n_games_eff else 0, "active_wins": 65 if n_games_eff else 0, "ties": 5 if n_games_eff else 0, "n_paired": 190 if n_games_eff else 0, "candidate_win_rate_excl_ties_pct": 64.9 if n_games_eff else None},
        },
        "counts": {
            "raw_snapshots": 240,
            "excluded_non_prospective_snapshots": 0,
            "excluded_other_experiments_snapshots": 0,
            "deduplicated_prospective_snapshots": 240,
            "captured_player_games": 25,
            "pending_settlement_player_games": 0,
            "resolution_rejected_player_games": 0,
            "evaluable_player_games": n_pg_eff,
            "played_player_games": n_pg_eff,
            "distinct_games_eligible": n_games_eff,
            "predictions": {"captured_prospective": 240, "pending": 0, "resolution_rejected": 0, "resolved": 240, "eligible_paired": 168 if n_games_eff else 0},
        },
        "progress": {
            "observed_distinct_dates": n_games_eff,
            "consecutive_nba_dates": n_games_eff,
            "consecutive_dates_pct": round(n_games_eff / 14 * 100.0, 1),
            "evaluable_rows_pct": round(n_pg_eff / 2000 * 100.0, 1),
            "meets_minimum_consecutive_dates": False,
            "meets_target_rows": False,
            "verified_injury_capture_coverage": 96.0,
            "wowy_signal_coverage": 88.0,
        },
        "strata_counts": {"played": n_pg_eff, "confirmed_dnp": 1, "unknown_absence": 0},
        "by_stat": by_stat,
        "cumulative_evolution": {
            "core_weighted_relative": [{"game_date": "2026-12-05", "games_cum": 6, "player_games_cum": 24, "weighted_improvement_mae_pct_cum": 11.1}] if n_games_eff else [],
            "bettable_weighted_relative": [{"game_date": "2026-12-05", "games_cum": 6, "player_games_cum": 24, "weighted_improvement_mae_pct_cum": 11.9}] if n_games_eff else [],
            "by_stat": {"pts": [{"game_date": "2026-12-05", "mae_active_cum": 4.2, "mae_candidate_cum": 3.7, "improvement_pct_cum": 11.9, "n_paired_cum": 24}]} if n_games_eff else {},
        },
        "market_evaluation": {
            "protocol": {
                "version": "shadow-market-v1",
                "cohort_scope": cohort,
                "causality_rule": "observed_at <= available_at <= prediction_cutoff < tipoff",
                "decision_cutoff_field": "prediction_cutoff",
                "line_selection_policy": "latest_pre_decision_priority_book",
                "bookmaker_priority": ["fanduel", "draftkings"],
                "bettable_stats": bettable_stats,
                "edge_thresholds_used": {"pts": 1.8},
                "edge_thresholds_source": "DEFAULT_MIN_EDGE_BY_STAT",
                "auto_track_excluded_stats": ["min", "stl", "blk"],
                "no_synthetic_fallback_odds": True,
                "is_exploratory": True,
                "exploratory_min_games": 30,
                "exploratory_min_decided_picks": 100,
                "auto_promotion_enabled": False,
            },
            "coverage": {
                "total_bettable_played_rows": 25 if empty_market else 172,
                "matched_verified_rows": 0 if empty_market else 168,
                "coverage_pct": 0.0 if empty_market else 97.7,
                "matched_games": 0 if empty_market else 6,
                "total_games": 6,
                "matched_player_games": 0 if empty_market else 24,
                "dnp_matched_void_picks": 0 if empty_market else 1,
                "by_bookmaker": {} if empty_market else {"fanduel": 168},
                "exclusions": exclusions,
            },
            "directional_accuracy": {
                "n_total_with_line": 0 if empty_market else 168,
                "n_non_push": 0 if empty_market else 165,
                "pushes": 0 if empty_market else 3,
                "n_games": 0 if empty_market else 6,
                "active_correct": 0 if empty_market else 85,
                "active_acc_pct": None if empty_market else 51.52,
                "active_acc_pct_ci95": None if empty_market else [45.0, 58.0],
                "candidate_correct": 0 if empty_market else 104,
                "candidate_acc_pct": None if empty_market else 63.03,
                "candidate_acc_pct_ci95": None if empty_market else [56.0, 70.0],
                "delta_acc_pct": None if empty_market else 11.51,
                "delta_acc_pct_ci95": None if empty_market else [3.0, 19.5],
            },
            "paper_trading_h2h": {
                "active": zero_picks if empty_market else _picks(12, 10, 0, 0.92),
                "candidate": zero_picks if empty_market else _picks(17, 7, 1, 8.47),
                "comparison": {
                    "n_games": 0 if empty_market else 6,
                    "delta_win_rate_pct": None if empty_market else 16.29,
                    "delta_win_rate_pct_ci95": None if empty_market else [2.0, 29.0],
                    "delta_roi_pct": None if empty_market else 31.11,
                    "delta_roi_pct_ci95": None if empty_market else [5.0, 55.0],
                    "delta_net_units": 0.0 if empty_market else 7.55,
                    "delta_net_units_ci95": None if empty_market else [1.2, 13.8],
                },
            },
            "disagreements": {
                "opposite_sides_all_lines": {"n": 0 if empty_market else 18, "n_non_push": 0 if empty_market else 18, "pushes": 0, "n_games": 0 if empty_market else 5, "active_correct": 0 if empty_market else 6, "active_acc_pct": None if empty_market else 33.3, "candidate_correct": 0 if empty_market else 12, "candidate_acc_pct": None if empty_market else 66.7, "delta_acc_pct": None if empty_market else 33.4, "delta_acc_pct_ci95": None if empty_market else [8.0, 56.0]},
                "opposite_sides_picks": {"n": 0 if empty_market else 4, "n_games": 0 if empty_market else 3, "active": zero_picks if empty_market else _picks(1, 3, 0, -2.09), "candidate": zero_picks if empty_market else _picks(3, 1, 0, 1.73), "comparison": {"n_games": 0 if empty_market else 3, "delta_win_rate_pct": None if empty_market else 50.0, "delta_win_rate_pct_ci95": None, "delta_roi_pct": None if empty_market else 95.5, "delta_roi_pct_ci95": None, "delta_net_units": 0.0 if empty_market else 3.82, "delta_net_units_ci95": None}},
                "only_candidate_picks": {"n": 0 if empty_market else 11, "n_games": 0 if empty_market else 5, "candidate": zero_picks if empty_market else _picks(8, 2, 1, 5.28)},
                "only_active_picks": {"n": 0 if empty_market else 8, "n_games": 0 if empty_market else 4, "active": zero_picks if empty_market else _picks(4, 4, 0, -0.36)},
                "both_same_side_picks": {"n": 0 if empty_market else 10, "n_games": 0 if empty_market else 4, "summary": zero_picks if empty_market else _picks(6, 4, 0, 1.46)},
            },
            "by_stat": mkt_by_stat,
        },
        "over_under_calibration": {"available": False, "note": "Sin probabilidades O/U prospectivas."},
        "capture_observability": {
            "finalized_dates_count": 6,
            "pending_dates_count": 0,
            "official_games_on_finalized_dates": 6,
            "captured_games_on_finalized_dates": 6,
            "missed_games_on_finalized_dates": 0,
            "game_capture_coverage_pct": 100.0,
            "by_date": [],
        },
    }


def _make_legacy_v1_grade_payload() -> dict:
    full = _make_full_shadow_grade_payload("all", empty_market=False)
    ev = {k: v for k, v in full["evaluation"].items() if k in {"formal_stage", "status", "status_reason", "is_formal_ready", "exploratory_status", "exploratory_reason", "weighted_core_relative", "core_stats_superior", "core_stats_inferior", "flagship_stats_inferior", "core_head_to_head", "all_stats_head_to_head"}}
    return {
        "model_id": full["model_id"],
        "protocol_version": "shadow-eval-v1",
        "auto_promotion_enabled": False,
        "dedup_rule": full["dedup_rule"],
        "experiment": full["experiment"],
        "protocol": full["protocol"],
        "evaluation": ev,
        "counts": full["counts"],
        "progress": full["progress"],
        "strata_counts": full["strata_counts"],
        "by_stat": full["by_stat"],
        "cumulative_evolution": {
            "core_weighted_relative": full["cumulative_evolution"]["core_weighted_relative"],
            "by_stat": full["cumulative_evolution"]["by_stat"],
        },
        "over_under_calibration": full["over_under_calibration"],
        "capture_observability": full["capture_observability"],
    }


def _seed_real_shadow_backend_db(db_path: Path) -> None:
    from datetime import timedelta

    import duckdb

    from nba_stats.api.odds import OddsService
    from nba_stats.data.odds_history import (
        append_observations,
        parse_observations,
        publish_availability,
    )
    from nba_stats.data.prediction_history import (
        append_prediction_run,
        create_prediction_history,
        deterministic_prediction_id,
        publish_prediction_availability,
    )
    from nba_stats.data.schema import init_schema

    with duckdb.connect(str(db_path)) as con:
        init_schema(con)
        create_prediction_history(con)
        con.execute("INSERT INTO teams VALUES (1, 'DEN', 'Denver Nuggets', 'Nuggets', 'Denver', 'CO', 1976), (2, 'LAL', 'Los Angeles Lakers', 'Lakers', 'Los Angeles', 'CA', 1948)")
        con.execute("INSERT INTO players (player_id, full_name, position, pos_group, team_id, is_active) VALUES (203999, 'Nikola Jokic', 'C', 'C', 1, TRUE)")
        for idx, (gid, gd) in enumerate((("0022609001", "2026-12-05"), ("0022609002", "2026-12-06")), start=1):
            con.execute("INSERT INTO games VALUES (?, '2026-27', 'Regular Season', CAST(? AS DATE), 1, 2, 118, 110)", [gid, gd])
            con.execute("INSERT INTO player_game_logs (game_id, season, season_type, game_date, player_id, player_name, team_id, opp_team_id, is_home, wl, min, pts, reb, ast, stl, blk, tov, pf, fga, ftm) VALUES (?, '2026-27', 'Regular Season', CAST(? AS DATE), 203999, 'Nikola Jokic', 1, 2, TRUE, 'W', 240.0, 29.0, 12.0, 9.0, 1.0, 1.0, 2.0, 2.0, 18.0, 5.0)", [gid, gd])
            ts = datetime.fromisoformat(gd).replace(tzinfo=UTC) + timedelta(hours=19)
            cutoff = ts + timedelta(hours=2)
            tipoff = ts + timedelta(hours=4)
            ev = f"ev_real_{idx}"
            con.execute("INSERT INTO prop_lines VALUES (CAST(? AS DATE), ?, 'Denver Nuggets', 'Los Angeles Lakers', 'fanduel', 'Nikola Jokic', 'nikola jokic', 'pts', 25.5, 1.91, 1.91, ?)", [gd, ev, ts])
            cap = f"bbbb000{idx}-0000-4000-8000-000000000001"
            obs = parse_observations({"bookmakers": [{"key": "fanduel", "last_update": ts.isoformat(), "markets": [{"key": "player_points", "outcomes": [{"name": "Over", "point": 25.5, "price": 1.91, "description": "Nikola Jokic"}, {"name": "Under", "point": 25.5, "price": 1.91, "description": "Nikola Jokic"}]}]}]}, capture_id=cap, event_id=ev, observed_at=ts, storage_repo=None)
            OddsService._resolve_observation_players(con, obs)
            append_observations(con, obs)
            publish_availability(con, ts + timedelta(minutes=1), capture_ids=[cap])
            run_id = f"cccc000{idx}-0000-4000-8000-000000000001"
            meta = {"experimental": True, "not_included_in_official_picks": True, "model_id": "lgbm-v1-phase14-20261123", "active_model_id": "legacy-prod-20261126", "rotation_policy": "raw", "prospective_eligible": True, "retrospective": False, "tipoff_utc": tipoff.isoformat(), "active_value": 24.0, "method": "lgbm_v1"}
            append_prediction_run(con, {"run_id": run_id, "storage_repo": None, "source": "shadow_candidate", "game_id": gid, "game_date": gd, "team_id": 1, "opponent_team_id": 2, "prediction_cutoff": cutoff, "generated_at": cutoff, "model_version": "lgbm-v1-phase14-20261123", "model_artifact_sha256": "abc", "feature_version": "nba-pregame-v1", "config_json": json.dumps(meta), "injury_capture_id": None, "injury_provenance_status": "missing_reference", "injury_context_json": "{}", "completeness": "complete", "missing_reasons_json": "[]"}, [{"prediction_id": deterministic_prediction_id(run_id, 1), "run_id": run_id, "snapshot_ordinal": 1, "storage_repo": None, "game_id": gid, "nba_player_id": 203999, "player_name": "Nikola Jokic", "team_abbreviation": "DEN", "opponent_abbreviation": "LAL", "stat": "pts", "projected_value": 28.0, "projected_minutes": 35.0, "intermediate_json": json.dumps(meta), "prediction_cutoff": cutoff, "generated_at": cutoff, "model_version": "lgbm-v1-phase14-20261123", "model_artifact_sha256": "abc", "feature_version": "nba-pregame-v1", "features_json": "{}", "injury_capture_id": None, "injury_observation_ordinal": None, "injury_provenance_status": "missing_reference", "completeness": "complete", "missing_reasons_json": "[]"}])
            publish_prediction_availability(con, cutoff, run_ids=[run_id])


def check_shadow_full_and_cross_version(browser) -> dict[str, str]:
    import os
    import tarfile
    import tempfile
    import threading
    from unittest.mock import MagicMock

    import uvicorn

    from nba_stats.api.app import create_app
    from nba_stats.config import Settings

    def _run_shadow_ui_case(*, mode: str) -> list[str]:
        ctx = browser.new_context(service_workers="block")
        page = ctx.new_page()
        page.clock.set_fixed_time(datetime(2026, 12, 5, 17, tzinfo=UTC))
        errors: list[str] = []
        reqs: list[tuple[str, dict]] = []
        page.on("pageerror", lambda err: errors.append(str(err)))

        compare_rows = [
            {
                "run_id": "r1",
                "game_id": "0022600101",
                "game_date": "2026-12-05",
                "player_id": 203999,
                "player_name": "Nikola Jokic",
                "team_abbreviation": "DEN",
                "opponent_abbreviation": "LAL",
                "stat": "pts",
                "candidate_value": 29.4,
                "candidate_minutes": 35.0,
                "active_value": 24.5,
                "delta_candidate_minus_active": 4.9,
                "model_id": "lgbm-v1-phase14-20261123",
                "active_model_id": "legacy-prod-20261126",
                "feature_contract": "nba-pregame-v1",
                "prediction_cutoff": "2026-12-05T20:00:00Z",
                "prospective_eligible": True,
                "injury_capture_verified": True,
                "method": "lgbm_v1",
                "is_median_not_mean": False,
                "rotation_policy": "raw",
                "actual_value": 31.0,
                "actual_minutes": 36.0,
                "market_line": 26.5,
                "market_bookmaker": "fanduel",
                "market_over_odds": 1.91,
                "market_under_odds": 1.91,
                "active_side": "UNDER",
                "candidate_side": "OVER",
                "active_edge": 2.0,
                "candidate_edge": 2.9,
                "active_fires_pick": True,
                "candidate_fires_pick": True,
                "disagreement_type": "opposite_sides_picks",
                "market_ou_winner": "OVER",
            },
            {
                "run_id": "r2",
                "game_id": "0022600101",
                "game_date": "2026-12-05",
                "player_id": 1629008,
                "player_name": "Absent Starter",
                "team_abbreviation": "DEN",
                "opponent_abbreviation": "LAL",
                "stat": "pts",
                "candidate_value": 18.0,
                "candidate_minutes": 29.0,
                "active_value": 15.0,
                "delta_candidate_minus_active": 3.0,
                "model_id": "lgbm-v1-phase14-20261123",
                "active_model_id": "legacy-prod-20261126",
                "feature_contract": "nba-pregame-v1",
                "prediction_cutoff": "2026-12-05T20:00:00Z",
                "prospective_eligible": True,
                "injury_capture_verified": True,
                "method": "lgbm_v1",
                "is_median_not_mean": False,
                "rotation_policy": "raw",
                "actual_value": None,
                "actual_minutes": None,
                "market_line": 16.5,
                "market_bookmaker": "fanduel",
                "market_over_odds": 1.91,
                "market_under_odds": 1.91,
                "active_side": "UNDER",
                "candidate_side": "OVER",
                "active_edge": 1.5,
                "candidate_edge": 1.5,
                "active_fires_pick": False,
                "candidate_fires_pick": False,
                "disagreement_type": "opposite_sides_all_lines",
                "market_ou_winner": "VOID",
            },
        ]

        def handle_route(route):
            url = urlsplit(route.request.url)
            if url.netloc != "update.test":
                route.abort()
            elif url.path.startswith("/api/"):
                params = parse_qs(url.query)
                reqs.append((url.path, params))
                if url.path == "/api/v1/auth/status":
                    route.fulfill(json={"auth_required": False})
                elif url.path == "/api/v1/teams":
                    route.fulfill(json=[])
                elif url.path == "/api/v1/slate/today":
                    route.fulfill(json={"game_date": "2026-12-05", "games": []})
                elif url.path == "/api/v1/props/board":
                    route.fulfill(json={"game_date": "2026-12-05", "games": [], "items": []})
                elif url.path == "/api/v1/props/performance":
                    route.fulfill(json={"by_stat": [], "by_edge_bucket": []})
                elif url.path == "/api/v1/props/parlays":
                    route.fulfill(json={"overall": {"total": 0}, "parlays": []})
                elif url.path == "/api/v1/models/shadow/grade":
                    req_cohort = params.get("cohort", ["market_lines"])[0]
                    req_epoch = params.get("epoch", ["v2"])[0]
                    if mode == "legacy_v1":
                        route.fulfill(json=_make_legacy_v1_grade_payload())
                    elif mode == "empty_market":
                        route.fulfill(json=_make_full_shadow_grade_payload(req_cohort, empty_market=True, epoch=req_epoch))
                    else:
                        route.fulfill(json=_make_full_shadow_grade_payload(req_cohort, empty_market=False, epoch=req_epoch))
                elif url.path == "/api/v1/models/shadow/compare":
                    route.fulfill(json={"experimental": True, "not_included_in_official_picks": True, "available_dates": ["2026-12-05"], "count": len(compare_rows), "rows": compare_rows})
                else:
                    route.fulfill(json={})
            elif url.path == "/" or url.path.startswith("/assets/"):
                route.fulfill(path=ROOT / "frontend" / "dist" / (url.path.lstrip("/") or "index.html"))
            else:
                route.fulfill(status=404)

        page.route("**/*", handle_route)
        page.goto("http://update.test/")
        page.get_by_role("button", name="Sombra", exact=True).filter(visible=True).click()

        if mode == "full":
            expect(page.get_by_text("Resumen Relativo Ponderado (7 Props Apostables)")).to_be_visible()
            expect(page.get_by_text("Diagnóstico MIN")).to_be_visible()
            expect(page.get_by_text("Desacuerdos Separados (Lados opuestos vs Abstención selectiva)")).to_be_visible()
            expect(page.get_by_text("Choque de Picks (Edge)")).to_be_visible()
            expect(page.get_by_text(re.compile(r"Época: Época V2 · Limpia · limpia V2"))).to_be_visible()
            page.get_by_role("button", name=re.compile(r"^Histórico V1 \(Pre-paridad\)")).click()
            expect(page.get_by_text(re.compile(r"Histórico V1 pre-paridad incluido"))).to_be_visible()
            page.get_by_role("button", name=re.compile(r"^Época V2 · Limpia")).first.click()
            page.get_by_role("button", name=re.compile(r"^Rotación ≥20m")).click()
            expect(page.get_by_text("Cohorte aplicada: Rotación ≥20m · sin fallback")).to_be_visible()
            page.get_by_role("button", name=re.compile(r"^Todo el plantel")).click()
            expect(page.get_by_text("Cohorte aplicada: Todo el plantel · sin fallback")).to_be_visible()
            page.get_by_role("button", name=re.compile(r"Mostrar auxiliares")).click()
            expect(page.get_by_role("button", name=re.compile(r"Ocultar auxiliares"))).to_be_visible()
            page.get_by_role("button", name=re.compile(r"Inspección Individual")).click()
            expect(page.get_by_text("Absent Starter")).to_be_visible()
            expect(page.get_by_text("DNP", exact=True).first).to_be_visible()
            page.get_by_label("Solo con línea real").check()
            page.get_by_label("Solo desacuerdos").check()
            assert any(p == "/api/v1/models/shadow/compare" and pr.get("only_with_line") == ["true"] for p, pr in reqs), reqs
        elif mode == "empty_market":
            expect(page.get_by_text(re.compile(r"tiene 0 observaciones resueltas emparejadas \(sin fallback automático\)"))).to_be_visible()
            grade_cohorts = [pr.get("cohort", ["?"])[0] for p, pr in reqs if p == "/api/v1/models/shadow/grade"]
            assert grade_cohorts and all(c == "market_lines" for c in grade_cohorts), grade_cohorts
        elif mode == "legacy_v1":
            expect(page.get_by_text("Todo el plantel (backend heredado)")).to_be_visible()
            expect(page.get_by_text("Resumen Relativo Ponderado (8 Stats Core · backend heredado)")).to_be_visible()
            expect(page.get_by_text("Mejora relativa ponderada (8 stats core)")).to_be_visible()

        assert not errors, errors
        ctx.close()
        return errors

    _run_shadow_ui_case(mode="full")
    _run_shadow_ui_case(mode="empty_market")
    _run_shadow_ui_case(mode="legacy_v1")

    # Bidirectional Part 4: Real ce5b42b frontend/src/lib/api.ts talking over HTTP to real HEAD FastAPI (port 4194)
    old_fe_status = "failed"
    with tempfile.TemporaryDirectory(prefix="old-fe-new-be-") as tmp:
        tmp_path = Path(tmp)
        tar_path = tmp_path / "ce5b42b_fe.tar"
        src_dir = tmp_path / "fe_src"
        src_dir.mkdir()
        subprocess.run(["git", "archive", "-o", str(tar_path), "ce5b42b988a3cc0484c7817c1085829e0ef1fdc8", "frontend/src/lib/api.ts", "frontend/src/lib/auth.ts"], cwd=ROOT, check=True)
        with tarfile.open(tar_path) as tf:
            tf.extractall(src_dir, filter="data")
        lib_dir = src_dir / "frontend" / "src" / "lib"
        api_text = (lib_dir / "api.ts").read_text(encoding="utf-8").replace('"@/lib/auth"', '"./auth"')
        (lib_dir / "api.ts").write_text(api_text, encoding="utf-8")
        bundled_js = tmp_path / "old_api_bundle.mjs"
        esbuild_cmd = f"""
import {{ buildSync }} from {(ROOT / 'frontend' / 'node_modules' / 'esbuild' / 'lib' / 'main.js').as_uri()!r};
buildSync({{
  entryPoints: [{str(lib_dir / 'api.ts')!r}],
  bundle: true,
  format: 'esm',
  outfile: {str(bundled_js)!r},
  define: {{ 'import.meta.env.VITE_API_BASE_URL': '""' }},
}});
"""
        subprocess.run(["node", "--input-type=module", "-e", esbuild_cmd], cwd=ROOT, check=True)

        db_path = tmp_path / "real_shadow.duckdb"
        _seed_real_shadow_backend_db(db_path)
        data_dir = tmp_path / "data"
        (data_dir / "warehouse").mkdir(parents=True, exist_ok=True)
        import shutil
        shutil.copyfile(db_path, data_dir / "warehouse" / "nba.duckdb")
        old_env = {k: os.environ.get(k) for k in ("APP_ENV", "HF_DATASET_REPO", "HF_TOKEN", "THE_ODDS_API_KEY")}
        os.environ["APP_ENV"] = "test"
        for k in ("HF_DATASET_REPO", "HF_TOKEN", "THE_ODDS_API_KEY"):
            os.environ[k] = ""
        cfg = Settings(
            _env_file=None,
            project_root=ROOT,
            nba_stats_data_dir=data_dir,
            nba_stats_artifacts_dir=ROOT / "artifacts",
            app_env="test",
            hf_dataset_repo="",
            hf_token="",
            the_odds_api_key="",
            auth_bypass_local=False,
            auth_password="synthetic-password",
            auth_token_secret="synthetic-old-fe-new-be-contract-secret-min-32",
            storage_write_enabled=False,
            auto_sync_enabled=False,
        )
        app = create_app(settings=cfg, simulator=MagicMock(), odds_service=MagicMock(), slate_service=MagicMock(), injury_service=MagicMock(), enable_scheduler=False)
        server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=4194, log_level="warning"))
        th = threading.Thread(target=server.run, daemon=True)
        th.start()
        try:
            for _ in range(100):
                try:
                    urlopen("http://127.0.0.1:4194/api/v1/health", timeout=0.5).close()
                    break
                except OSError:
                    time.sleep(0.05)
            else:
                raise RuntimeError("FastAPI 4194 startup timeout")

            ctx4 = browser.new_context(service_workers="block")
            page4 = ctx4.new_page()
            errs4: list[str] = []
            page4.on("pageerror", lambda err: errs4.append(str(err)))

            def _route4(route):
                url = urlsplit(route.request.url)
                if url.netloc != "127.0.0.1:4194":
                    route.abort()
                elif url.path == "/__old_fe_harness.html":
                    route.fulfill(content_type="text/html", body='<!doctype html><html><body><script type="module" src="/__old_fe_api.js"></script></body></html>')
                elif url.path == "/__old_fe_api.js":
                    route.fulfill(content_type="application/javascript", path=bundled_js)
                else:
                    route.continue_()

            page4.route("**/*", _route4)
            page4.goto("http://127.0.0.1:4194/__old_fe_harness.html")
            res4 = page4.evaluate("""async () => {
                const mod = await import('/__old_fe_api.js');
                await mod.loginSession('synthetic-password');
                const grade = await mod.fetchShadowGrade({ modelId: 'lgbm-v1-phase14-20261123' });
                const cmp = await mod.fetchShadowComparisons({ modelId: 'lgbm-v1-phase14-20261123', stat: 'pts', prospectiveOnly: true, limit: 50 });
                return { grade, cmp };
            }""")
            assert not errs4, errs4
            g4, c4 = res4["grade"], res4["cmp"]
            assert g4["protocol_version"] == "shadow-eval-v1", g4["protocol_version"]
            assert g4["auto_promotion_enabled"] is False
            assert g4["evaluation"]["weighted_core_relative"]["n_games"] == 2
            assert len(g4["cumulative_evolution"]["core_weighted_relative"]) == 2
            assert "pts" in g4["by_stat"]
            assert c4["count"] >= 2 and c4["rows"][0]["market_bookmaker"] == "fanduel"
            ctx4.close()
            old_fe_status = "passed"
        finally:
            server.should_exit = True
            th.join(timeout=5)
            for k, val in old_env.items():
                if val is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = val

    return {
        "shadow_full_new_fe_new_be": "passed",
        "shadow_empty_market_no_fallback": "passed",
        "shadow_new_fe_legacy_be_ce5b42b": "passed",
        "shadow_old_fe_ce5b42b_real_new_be_http": old_fe_status,
    }


def main():
    reports = ROOT / 'reports'
    reports.mkdir(exist_ok=True)
    with (reports / 'browser-server.log').open('w') as log:
        server = subprocess.Popen([sys.executable, 'scripts/check_browser_contract.py'], cwd=ROOT, stdout=log, stderr=log)
        try:
            for _ in range(180):
                if server.poll() is not None:
                    raise RuntimeError('Matrix server exited; inspect reports/browser-server.log')
                try:
                    urlopen('http://127.0.0.1:4191/', timeout=1).close()
                    break
                except OSError:
                    time.sleep(0.5)
            else:
                raise RuntimeError('Matrix startup timeout')
            with sync_playwright() as pw:
                browser = pw.chromium.launch()
                check_update_all(browser)
                shadow_results = check_shadow_full_and_cross_version(browser)
                context = browser.new_context()
                blocked = []
                def route(request):
                    if request.request.url.startswith(('http://127.0.0.1:', 'http://localhost:')):
                        request.continue_()
                    else:
                        blocked.append(request.request.url)
                        request.abort()
                context.route('**/*', route)
                page = context.new_page()
                errors = []
                page.on('pageerror', lambda error: errors.append(str(error)))
                page.goto('http://127.0.0.1:4191/matrix.html')
                expect(page.locator("#results")).to_contain_text(re.compile(r"/8 passed"), timeout=30000)
                result = page.locator('#results').inner_text()
                (reports / 'chromium.json').write_text(json.dumps({'matrix': result, 'page_errors': errors, 'blocked': blocked}, indent=2))
                page.screenshot(path=str(reports / 'chromium.png'))
                assert result.startswith('8/8 passed'), result
                # Use real builder output, then simulate the structured eligibility rejection.
                payload = context.request.post('http://127.0.0.1:4193/api/v1/props/build-parlay?client_contract=2', data={'target_odds': 3.5}).json()
                saves = []
                def api_route(route):
                    if '/build-parlay' in route.request.url:
                        route.fulfill(json=payload)
                    elif '/props/parlays' in route.request.url:
                        saves.append(route.request.headers.get('idempotency-key'))
                        route.fulfill(status=422, json={'detail': {'code': 'PREGAME_ELIGIBILITY_VIOLATION', 'message': 'Fixture: partido iniciado'}})
                    else:
                        route.fulfill(json={})
                context.route('http://127.0.0.1:4193/**', api_route)
                page.goto('http://127.0.0.1:4191/')
                save = page.get_by_role('button', name='Guardar en Historial')
                expect(save).to_be_enabled()
                save.click()
                expect(page.get_by_text('Fixture: partido iniciado', exact=True)).to_be_visible()
                expect(save).to_be_enabled()
                expect(page.get_by_text('Combinada guardada en tu historial', exact=False)).to_have_count(0)
                save.click()
                expect(save).to_be_enabled()
                assert len(saves) == 2 and saves[0] and saves[0] == saves[1], saves
                # SW registration and controlling the harness after a reload.
                for _ in range(100):
                    if page.evaluate("() => navigator.serviceWorker.controller !== null"):
                        break
                    time.sleep(0.1)
                else:
                    raise AssertionError('Service Worker did not claim the page')
                context.request.post('http://127.0.0.1:4191/__test_update')
                page.evaluate("async () => { const r = await navigator.serviceWorker.getRegistration(); await r.update(); }")
                update = page.get_by_role('button', name='Actualizar y recargar')
                expect(update).to_be_visible(timeout=30000)
                with page.expect_navigation():
                    update.click()
                expect(page.get_by_role('button', name='Guardar en Historial')).to_be_enabled()
                expect(page.get_by_role('button', name='Actualizar y recargar')).to_have_count(0)
                assert not errors, errors
                (reports / 'ui.json').write_text(json.dumps({'eligibility_422': 'passed', 'retry_idempotency': 'passed', 'service_worker_control': 'passed', 'pwa_update_reload': 'passed', **shadow_results, 'page_errors': errors}, indent=2))
                browser.close()
                print(result)
                assert result.startswith('8/8 passed'), result
                assert not errors and not blocked, (errors, blocked)
        finally:
            # Parent handles SIGINT and terminates the API children on POSIX.
            if sys.platform == 'win32':
                subprocess.run(['taskkill', '/PID', str(server.pid), '/T', '/F'], capture_output=True, check=False)
            else:
                import signal
                server.send_signal(signal.SIGINT)
                server.wait(timeout=15)


if __name__ == '__main__':
    main()
