"""Deterministic Parlay (Combinada) Builder, DuckDB persistence, and automatic boxscore grader."""

from __future__ import annotations

import json
import math
import threading
import uuid
from collections.abc import Callable
from datetime import date
from pathlib import Path
from typing import Any

import duckdb

from nba_stats.api.paper_trading import (
    GRADING_METHOD_AUTO,
    GRADING_METHOD_MANUAL,
    GRADING_METHOD_UNKNOWN,
    PAPER_TRADING_WRITE_LOCK,
    VALID_PARLAY_LEG_STATUSES,
    classify_parlay_odds_source,
    compute_odds_transparency,
    evaluate_parlay_legs,
    extract_stat_value,
    is_dnp,
    is_game_finalized,
    is_synthetic_game_id,
    record_grading_audit,
    settle_pick_outcome,
    summarize_performance,
    utc_now_naive,
)
from nba_stats.api.schemas import ParlayBuildRequest, SaveParlayRequest
from nba_stats.data.schema import init_schema
from nba_stats.data.storage import (
    IdempotencyContext,
    check_idempotency_in_tx,
    record_idempotency_in_tx,
)


def estimate_leg_probability(item: dict[str, Any]) -> float:
    """Estimate realistic single-leg hit probability (bounded 0.42–0.78) from real trends + ML."""
    l10_pct = float((item.get("l10") or {}).get("pct") or 50.0) / 100.0
    l5_pct = float((item.get("l5") or {}).get("pct") or l10_pct * 100.0) / 100.0
    l20_pct = float((item.get("l20") or {}).get("pct") or l10_pct * 100.0) / 100.0

    # Shrink empirical hit rates slightly toward 0.52 so small samples don't overfit
    empirical = 0.50 * l10_pct + 0.25 * l5_pct + 0.25 * l20_pct
    prob = 0.72 * empirical + 0.28 * 0.52

    ml_agrees = bool(item.get("ml_agrees", False))
    abs_edge = abs(float(item.get("ml_edge") or 0.0))
    if ml_agrees:
        # Sweet spot observed in live performance: Edge 1.0 - 4.0
        if 1.0 <= abs_edge <= 4.0:
            prob += 0.05
        elif abs_edge > 4.0:
            prob += 0.025
        else:
            prob += 0.015
    else:
        prob -= 0.03

    if bool(item.get("blowout_risk")) and str(item.get("recommended_side")) == "OVER":
        prob -= 0.05
    if str(item.get("injury_status") or "") == "DTD":
        prob -= 0.04
    if bool(item.get("is_back_to_back")) and str(item.get("recommended_side")) == "OVER":
        prob -= 0.015

    return round(max(0.42, min(0.78, prob)), 4)


def _format_leg(item: dict[str, Any], locked: bool) -> dict[str, Any]:
    est_prob = estimate_leg_probability(item)
    return {
        "pick_id": str(item["id"]),
        "game_id": str(item.get("game_id") or ""),
        "game_date": str(item.get("game_date") or "")[:10] or None,
        "player_id": int(item["player_id"]),
        "player_name": str(item["player_name"]),
        "team_abbreviation": str(item["team_abbreviation"]),
        "opponent_abbreviation": str(item["opponent_abbreviation"]),
        "is_home": bool(item.get("is_home", False)),
        "is_back_to_back": bool(item.get("is_back_to_back", False)),
        "injury_status": item.get("injury_status"),
        "blowout_risk": bool(item.get("blowout_risk", False)),
        "stat": str(item["stat"]),
        "bookmaker": str(item.get("bookmaker") or ""),
        "line": float(item["line"]),
        "side": str(item["recommended_side"]),
        "odds_decimal": round(float(item["odds_decimal"]), 2),
        "odds_source": item.get("odds_source"),
        "ml_projection": round(float(item["ml_projection"]), 1),
        "ml_edge": round(float(item["ml_edge"]), 1),
        "ml_agrees": bool(item.get("ml_agrees", False)),
        "l10_pct": float((item.get("l10") or {}).get("pct") or 0.0),
        "l10_hits": int((item.get("l10") or {}).get("hits") or 0),
        "l10_total": int((item.get("l10") or {}).get("total") or 0),
        "conviction_score": int(item.get("conviction_score") or 0),
        "est_prob": est_prob,
        "locked": locked,
    }


def _summarize_parlay(
    legs: list[dict[str, Any]],
    target_odds: float,
    strategy: str,
) -> dict[str, Any]:
    combined_odds = 1.0
    joint_prob = 1.0
    warnings: list[str] = []

    for leg in legs:
        combined_odds *= max(1.01, float(leg["odds_decimal"]))
        joint_prob *= float(leg["est_prob"])
        if leg.get("blowout_risk") and leg.get("side") == "OVER":
            warnings.append(f"{leg['player_name']}: riesgo de paliza")
        if leg.get("injury_status") == "DTD":
            warnings.append(f"{leg['player_name']}: DTD (lesión)")
        if leg.get("is_back_to_back"):
            warnings.append(f"{leg['player_name']}: Back-to-Back")

    combined_odds = round(combined_odds, 2)
    joint_prob_pct = round(joint_prob * 100.0, 1)
    implied_prob_pct = round((1.0 / combined_odds) * 100.0, 1) if combined_odds > 0 else 0.0
    ev_pct = round(((joint_prob * combined_odds) - 1.0) * 100.0, 1)
    avg_conviction = (
        round(sum(int(leg["conviction_score"]) for leg in legs) / len(legs), 1)
        if legs
        else 0.0
    )

    return {
        "strategy": strategy,
        "legs": legs,
        "num_legs": len(legs),
        "combined_odds": combined_odds,
        "target_odds": round(target_odds, 2),
        "odds_diff": round(combined_odds - target_odds, 2),
        "estimated_prob_pct": joint_prob_pct,
        "implied_prob_pct": implied_prob_pct,
        "ev_pct": ev_pct,
        "avg_conviction": avg_conviction,
        "warnings": list(dict.fromkeys(warnings))[:4],
    }


def build_parlay_recommendations(
    board_items: list[dict[str, Any]],
    request: ParlayBuildRequest,
) -> dict[str, Any]:
    """Build up to `max_results` optimal parlay suggestions matching target_odds and locked picks.

    Allows the same player multiple times with different stats by default (deduplicates by pick_id).
    """
    by_id = {str(item["id"]): item for item in board_items}
    excluded_set = set(request.excluded_pick_ids)

    # 1. Resolve locked picks (preserving user order, unique by pick_id)
    locked_items: list[dict[str, Any]] = []
    seen_locked_ids: set[str] = set()
    for pid in request.locked_pick_ids:
        if pid in by_id and pid not in seen_locked_ids:
            locked_items.append(by_id[pid])
            seen_locked_ids.add(pid)

    locked_legs = [_format_leg(it, locked=True) for it in locked_items]
    locked_odds = 1.0
    for lg in locked_legs:
        locked_odds *= max(1.01, float(lg["odds_decimal"]))

    max_legs = max(request.max_legs, len(locked_legs))
    min_legs = min(max(request.min_legs, len(locked_legs)), max_legs)
    is_exact = bool(request.exact_legs and min_legs == max_legs)

    # If locked picks already satisfy exact leg count, or reach target_odds in auto mode, return them directly
    if locked_legs and (
        (is_exact and len(locked_legs) == max_legs)
        or (not is_exact and len(locked_legs) >= min_legs and locked_odds >= request.target_odds * 0.95)
    ):
        single = _summarize_parlay(locked_legs, request.target_odds, "Tus picks fijados")
        return {
            "target_odds": request.target_odds,
            "locked_count": len(locked_legs),
            "candidates_evaluated": 0,
            "parlays": [single],
            "note": (
                f"Combinada armada con tus {len(locked_legs)} picks fijados."
                if is_exact
                else "Tus picks fijados ya alcanzan la cuota objetivo."
            ),
        }

    # 2. Filter candidate pool for auto-completion
    allowed_stats = (
        {s.strip().lower() for s in request.allowed_stats if s.strip()}
        if request.allowed_stats
        else None
    )
    locked_players = {int(lg["player_id"]) for lg in locked_legs}
    locked_games = {str(lg["game_id"]) for lg in locked_legs if lg.get("game_id")}

    def _filter_pool(strict: bool) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for item in board_items:
            item_id = str(item["id"])
            if item_id in seen_locked_ids or item_id in excluded_set:
                continue
            if request.game_id and str(item.get("game_id") or "") != str(request.game_id):
                continue
            if allowed_stats and str(item["stat"]).lower() not in allowed_stats:
                continue
            if request.one_per_player and int(item["player_id"]) in locked_players:
                continue
            if request.one_per_game and str(item.get("game_id") or "") in locked_games:
                continue
            if strict:
                if request.require_ml_agrees and not bool(item.get("ml_agrees")):
                    continue
                if (
                    request.exclude_blowout
                    and bool(item.get("blowout_risk"))
                    and str(item.get("recommended_side")) == "OVER"
                ):
                    continue
                if request.exclude_dtd and str(item.get("injury_status") or "") == "DTD":
                    continue
            out.append(item)
        return out

    pool_raw = _filter_pool(strict=True)
    relaxed_note: str | None = None
    if len(pool_raw) < max(1, min_legs - len(locked_legs)):
        pool_raw = _filter_pool(strict=False)
        if pool_raw:
            relaxed_note = "Se relajaron filtros de calidad para encontrar suficientes patas."

    candidates = [_format_leg(it, locked=False) for it in pool_raw]
    # Rank candidates by estimated probability & conviction score, cap to top 28 for instant search
    candidates.sort(
        key=lambda c: (c["est_prob"], c["conviction_score"], abs(c["ml_edge"])),
        reverse=True,
    )
    candidates = candidates[:28]

    # 3. Search valid combinations (beam/DFS)
    target = float(request.target_odds)
    min_target = target * 0.88
    max_target = target * 1.45
    slots_min = max(0, min_legs - len(locked_legs))
    slots_max = max(0, max_legs - len(locked_legs))

    found: list[tuple[list[dict[str, Any]], float, float]] = []  # (legs, odds, prob)
    best_fallback: tuple[list[dict[str, Any]], float, float] | None = None
    best_fallback_dist = float("inf")

    locked_prob = 1.0
    for lg in locked_legs:
        locked_prob *= float(lg["est_prob"])

    def _dfs(
        start_idx: int,
        chosen: list[dict[str, Any]],
        cur_odds: float,
        cur_prob: float,
        used_players: set[int],
        used_games: set[str],
    ) -> None:
        nonlocal best_fallback, best_fallback_dist
        k = len(chosen)
        if k >= slots_min:
            dist = abs(math.log(max(cur_odds, 1.01) / max(target, 1.01)))
            if dist < best_fallback_dist and (k > 0 or len(locked_legs) > 0):
                best_fallback_dist = dist
                best_fallback = (locked_legs + chosen, cur_odds, cur_prob)

            if is_exact or (min_target <= cur_odds <= max_target):
                found.append((locked_legs + chosen, cur_odds, cur_prob))
                if len(found) >= 400:
                    return

        if k >= slots_max or (not is_exact and cur_odds > max_target) or len(found) >= 400:
            return

        for idx in range(start_idx, len(candidates)):
            cand = candidates[idx]
            pid = int(cand["player_id"])
            gid = str(cand.get("game_id") or "")
            if request.one_per_player and pid in used_players:
                continue
            if request.one_per_game and gid and gid in used_games:
                continue

            next_odds = cur_odds * max(1.01, float(cand["odds_decimal"]))
            # Prune if already way above max_target (only in target-odds auto mode)
            if not is_exact and next_odds > max_target * 1.15:
                continue

            if request.one_per_player:
                used_players.add(pid)
            if request.one_per_game and gid:
                used_games.add(gid)

            _dfs(
                idx + 1,
                chosen + [cand],
                next_odds,
                cur_prob * float(cand["est_prob"]),
                used_players,
                used_games,
            )

            if request.one_per_player:
                used_players.discard(pid)
            if request.one_per_game and gid:
                used_games.discard(gid)

            if len(found) >= 400:
                return

    _dfs(
        0,
        [],
        locked_odds,
        locked_prob,
        set(locked_players),
        set(locked_games),
    )

    if not found and best_fallback is not None:
        found.append(best_fallback)

    if not found:
        return {
            "target_odds": target,
            "locked_count": len(locked_legs),
            "candidates_evaluated": len(candidates),
            "parlays": [],
            "note": "No se encontraron suficientes picks para armar una combinada con estos filtros.",
        }

    # 4. Select up to `max_results` distinct parlays by strategy
    selected: list[dict[str, Any]] = []
    seen_signatures: set[frozenset[str]] = set()

    def _pick_best(
        strategy_name: str,
        key_fn,
    ) -> None:
        if len(selected) >= request.max_results:
            return
        ranked = sorted(found, key=key_fn, reverse=True)
        for legs, _odds, _prob in ranked:
            sig = frozenset(str(lg["pick_id"]) for lg in legs)
            if sig in seen_signatures:
                continue
            seen_signatures.add(sig)
            selected.append(_summarize_parlay(legs, target, strategy_name))
            return

    # Strategy 1: Más Segura (highest joint probability)
    _pick_best("Más Segura", lambda x: (x[2], -abs(x[1] - target)))
    # Strategy 2: Mejor Balance / EV (highest EV = prob * odds)
    _pick_best("Mejor Balance (EV)", lambda x: (x[2] * x[1], x[2]))
    # Strategy 3: Cuota Exacta (closest to target_odds, tie-break by probability)
    _pick_best("Cuota Exacta", lambda x: (-abs(x[1] - target), x[2]))

    return {
        "target_odds": target,
        "locked_count": len(locked_legs),
        "candidates_evaluated": len(candidates),
        "parlays": selected,
        "note": relaxed_note,
    }


class ParlayService:
    """Persists user-saved parlays in DuckDB and grades them automatically against NBA boxscores."""

    def __init__(self, duckdb_path: Path) -> None:
        self.duckdb_path = duckdb_path
        self._schema_lock = threading.Lock()
        self._schema_ready = False

    def _connect_rw(self) -> duckdb.DuckDBPyConnection:
        con = duckdb.connect(str(self.duckdb_path))
        if not self._schema_ready:
            with self._schema_lock:
                if not self._schema_ready:
                    init_schema(con)
                    self._schema_ready = True
        return con

    def save_parlay(
        self,
        req: SaveParlayRequest,
        *,
        idempotency: IdempotencyContext | None = None,
        on_commit: Callable[[], None] | None = None,
    ) -> dict[str, Any]:
        ref_date = date.fromisoformat(req.game_date[:10])
        parlay_id = f"parlay_{ref_date.isoformat()}_{uuid.uuid4().hex[:8]}"
        now_ts = utc_now_naive()

        legs_payload = []
        for lg in req.legs:
            dumped = lg.model_dump()
            leg_gid = str(dumped.get("game_id") or "").strip() or None
            leg_gdate = str(dumped.get("game_date") or "").strip()[:10] or ref_date.isoformat()
            dumped["game_id"] = leg_gid
            dumped["game_date"] = leg_gdate
            dumped["status"] = "PENDING"
            dumped["actual_value"] = None
            dumped["grading_method"] = None
            dumped["graded_at"] = None
            legs_payload.append(dumped)

        result_payload = {
            "parlay_id": parlay_id,
            "game_date": ref_date.isoformat(),
            "label": req.label.strip() or "Combinada",
            "combined_odds": round(float(req.combined_odds), 2),
            "legs_total": len(legs_payload),
            "status": "PENDING",
        }

        with PAPER_TRADING_WRITE_LOCK, self._connect_rw() as con:
            con.execute("BEGIN TRANSACTION")
            try:
                cached = check_idempotency_in_tx(con, idempotency)
                if cached is not None:
                    con.execute("ROLLBACK")
                    return {
                        **cached["response"],
                        "_idempotent_replay": True,
                        "_operation_id": cached["operation_id"],
                    }

                con.execute(
                    """
                    INSERT INTO tracked_parlays (
                        parlay_id, game_date, label, target_odds, combined_odds,
                        estimated_prob, stake_units, legs_json, status,
                        legs_won, legs_lost, legs_void, legs_total,
                        effective_odds, profit_units, created_at, graded_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'PENDING', 0, 0, 0, ?, ?, NULL, ?, NULL)
                    """,
                    [
                        parlay_id,
                        ref_date,
                        req.label.strip() or "Combinada",
                        req.target_odds,
                        round(float(req.combined_odds), 2),
                        req.estimated_prob,
                        round(float(req.stake_units), 2),
                        json.dumps(legs_payload, ensure_ascii=False),
                        len(legs_payload),
                        round(float(req.combined_odds), 2),
                        now_ts,
                    ],
                )
                record_idempotency_in_tx(con, idempotency, result_payload, status_code=200)
                con.execute("COMMIT")
            except Exception:
                con.execute("ROLLBACK")
                raise
            if on_commit is not None:
                on_commit()

        return result_payload

    def delete_parlay(
        self,
        parlay_id: str,
        *,
        idempotency: IdempotencyContext | None = None,
        on_commit: Callable[[], None] | None = None,
    ) -> bool | dict[str, Any]:
        with PAPER_TRADING_WRITE_LOCK, self._connect_rw() as con:
            con.execute("BEGIN TRANSACTION")
            try:
                cached = check_idempotency_in_tx(con, idempotency)
                if cached is not None:
                    con.execute("ROLLBACK")
                    return {
                        **cached["response"],
                        "_idempotent_replay": True,
                        "_operation_id": cached["operation_id"],
                    }
                existing = con.execute(
                    "SELECT COUNT(*) FROM tracked_parlays WHERE parlay_id = ?",
                    [parlay_id],
                ).fetchall()[0][0]
                if not existing:
                    con.execute("ROLLBACK")
                    return False
                con.execute("DELETE FROM tracked_parlays WHERE parlay_id = ?", [parlay_id])
                resp_body = {"status": "deleted", "parlay_id": parlay_id}
                record_idempotency_in_tx(con, idempotency, resp_body, status_code=200)
                con.execute("COMMIT")
            except Exception:
                con.execute("ROLLBACK")
                raise
            if on_commit is not None:
                on_commit()
            return True

    def grade_pending_parlays(
        self,
        force_regrade: bool = False,
        game_date_str: str | None = None,
        override_manual: bool = False,
        actor_role: str = "system",
        override_unknown: bool = False,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """Grade parlays with PENDING status or PENDING legs against finalized NBA boxscores.

        - Lost parlays with remaining PENDING legs continue grading those legs as boxscores arrive.
        - Legs graded manually ('MANUAL') are preserved unless override_manual=True.
        - Historical settled legs of unknown origin ('UNKNOWN' or NULL on settled leg) are
          preserved on force_regrade unless override_unknown=True.
        - Each parlay update + its leg audit events run atomically inside a DuckDB transaction.
        """
        now_ts = utc_now_naive()
        now_iso = now_ts.isoformat() + "Z"
        graded = 0
        legs_graded = 0
        wins = 0
        losses = 0
        voids = 0
        skipped_manual = 0
        skipped_unknown = 0
        affected_parlay_ids: list[str] = []
        target_date = date.fromisoformat(game_date_str[:10]) if game_date_str else None

        with PAPER_TRADING_WRITE_LOCK, self._connect_rw() as con:
            finalized_cache: dict[str, bool] = {}

            def _is_finalized_cached(gid_val: str) -> bool:
                if gid_val not in finalized_cache:
                    finalized_cache[gid_val] = is_game_finalized(con, gid_val)
                return finalized_cache[gid_val]

            clauses: list[str] = []
            params: list[Any] = []
            if not force_regrade:
                clauses.append(
                    "(status = 'PENDING' OR (legs_won + legs_lost + legs_void) < legs_total)"
                )
            if target_date is not None:
                clauses.append("game_date = ?")
                params.append(target_date)
            where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""

            pending_rows = con.execute(
                f"""
                SELECT parlay_id, game_date, stake_units, legs_json, status, graded_at
                FROM tracked_parlays
                {where_sql}
                """,
                params,
            ).fetchall()

            for parlay_id, gdate, stake_units, legs_json, prev_parlay_status, prev_graded_at in pending_rows:
                legs: list[dict[str, Any]] = json.loads(legs_json)
                any_changed = False
                pending_audits: list[dict[str, Any]] = []

                for lg in legs:
                    prev_leg_status = lg.get("status") or "PENDING"
                    prev_leg_actual = lg.get("actual_value")
                    prev_leg_method = lg.get("grading_method")

                    if prev_leg_method == GRADING_METHOD_MANUAL and not override_manual:
                        if force_regrade or prev_leg_status == "PENDING":
                            skipped_manual += 1
                        continue
                    is_unknown_settled = (
                        prev_leg_status != "PENDING"
                        and (prev_leg_method is None or prev_leg_method == GRADING_METHOD_UNKNOWN)
                    )
                    if is_unknown_settled and not override_unknown:
                        if force_regrade:
                            skipped_unknown += 1
                        continue
                    if not force_regrade and prev_leg_status != "PENDING":
                        continue

                    pid = int(lg["player_id"])
                    stat = str(lg["stat"])
                    line = float(lg["line"])
                    side = str(lg["side"]).upper()

                    leg_date = gdate
                    if lg.get("game_date"):
                        try:
                            leg_date = date.fromisoformat(str(lg["game_date"])[:10])
                        except ValueError:
                            leg_date = gdate

                    gid = str(lg.get("game_id") or "").strip()
                    synthetic_gid = is_synthetic_game_id(gid)
                    if not synthetic_gid:
                        log_rows = con.execute(
                            """
                            SELECT game_id, min, pts, reb, ast, stl, blk, tov, fg3m
                            FROM player_game_logs
                            WHERE player_id = ?
                              AND game_id = ?
                            LIMIT 1
                            """,
                            [pid, gid],
                        ).fetchall()
                    else:
                        log_rows = con.execute(
                            """
                            SELECT game_id, min, pts, reb, ast, stl, blk, tov, fg3m
                            FROM player_game_logs
                            WHERE player_id = ?
                              AND game_date = ?
                            LIMIT 1
                            """,
                            [pid, leg_date],
                        ).fetchall()

                    if not log_rows:
                        if not synthetic_gid:
                            candidate_gid = gid
                        else:
                            t_abbr = str(lg.get("team_abbreviation") or "").strip().upper()
                            o_abbr = str(lg.get("opponent_abbreviation") or "").strip().upper()
                            team_rows: list[tuple[Any, ...]] = []
                            if t_abbr:
                                team_rows = con.execute(
                                    """
                                    SELECT DISTINCT game_id
                                    FROM player_game_logs
                                    WHERE game_date = ?
                                      AND UPPER(team_abbreviation) = ?
                                    LIMIT 2
                                    """,
                                    [leg_date, t_abbr],
                                ).fetchall()
                            if not team_rows and o_abbr:
                                team_rows = con.execute(
                                    """
                                    SELECT DISTINCT game_id
                                    FROM player_game_logs
                                    WHERE game_date = ?
                                      AND UPPER(team_abbreviation) = ?
                                    LIMIT 2
                                    """,
                                    [leg_date, o_abbr],
                                ).fetchall()
                            candidate_gid = str(team_rows[0][0]) if len(team_rows) == 1 else ""
                            if candidate_gid:
                                lg["game_id"] = candidate_gid

                        if candidate_gid and _is_finalized_cached(candidate_gid):
                            lg["status"] = "VOID"
                            lg["actual_value"] = None
                            lg["grading_method"] = GRADING_METHOD_AUTO
                            lg["graded_at"] = now_iso
                            any_changed = True
                            legs_graded += 1
                            if prev_leg_status != "VOID" or prev_leg_method != GRADING_METHOD_AUTO:
                                pending_audits.append(
                                    {
                                        "sub_entity_id": str(lg.get("pick_id") or ""),
                                        "action": "FORCE_REGRADE" if force_regrade else "AUTO_GRADE",
                                        "prev_status": str(prev_leg_status),
                                        "new_status": "VOID",
                                        "prev_actual_value": float(prev_leg_actual) if prev_leg_actual is not None else None,
                                        "new_actual_value": None,
                                        "prev_grading_method": str(prev_leg_method) if prev_leg_method else None,
                                        "new_grading_method": GRADING_METHOD_AUTO,
                                        "note": "DNP (absent from finalized boxscore)",
                                    }
                                )
                        elif force_regrade and prev_leg_status != "PENDING":
                            lg["status"] = "PENDING"
                            lg["actual_value"] = None
                            lg["grading_method"] = None
                            lg["graded_at"] = None
                            any_changed = True
                        continue

                    resolved_gid = str(log_rows[0][0]).strip() if synthetic_gid else gid
                    if not _is_finalized_cached(resolved_gid):
                        continue

                    if synthetic_gid and resolved_gid:
                        lg["game_id"] = resolved_gid

                    m_min, pts, reb, ast, stl, blk, tov, fg3m = [
                        float(x or 0.0) for x in log_rows[0][1:]
                    ]
                    if is_dnp(m_min):
                        lg["status"] = "VOID"
                        lg["actual_value"] = None
                        lg["grading_method"] = GRADING_METHOD_AUTO
                        lg["graded_at"] = now_iso
                        any_changed = True
                        legs_graded += 1
                        if prev_leg_status != "VOID" or prev_leg_method != GRADING_METHOD_AUTO:
                            pending_audits.append(
                                {
                                    "sub_entity_id": str(lg.get("pick_id") or ""),
                                    "action": "FORCE_REGRADE" if force_regrade else "AUTO_GRADE",
                                    "prev_status": str(prev_leg_status),
                                    "new_status": "VOID",
                                    "prev_actual_value": float(prev_leg_actual) if prev_leg_actual is not None else None,
                                    "new_actual_value": None,
                                    "prev_grading_method": str(prev_leg_method) if prev_leg_method else None,
                                    "new_grading_method": GRADING_METHOD_AUTO,
                                    "note": "DNP (0 min played)",
                                }
                            )
                        continue

                    actual = extract_stat_value(
                        stat,
                        min_played=m_min,
                        pts=pts,
                        reb=reb,
                        ast=ast,
                        stl=stl,
                        blk=blk,
                        tov=tov,
                        fg3m=fg3m,
                    )
                    new_leg_status = settle_pick_outcome(side, line, actual)
                    lg["actual_value"] = actual
                    lg["status"] = new_leg_status
                    lg["grading_method"] = GRADING_METHOD_AUTO
                    lg["graded_at"] = now_iso
                    any_changed = True
                    legs_graded += 1
                    if (
                        prev_leg_status != new_leg_status
                        or prev_leg_actual != actual
                        or prev_leg_method != GRADING_METHOD_AUTO
                    ):
                        pending_audits.append(
                            {
                                "sub_entity_id": str(lg.get("pick_id") or ""),
                                "action": "FORCE_REGRADE" if force_regrade else "AUTO_GRADE",
                                "prev_status": str(prev_leg_status),
                                "new_status": new_leg_status,
                                "prev_actual_value": float(prev_leg_actual) if prev_leg_actual is not None else None,
                                "new_actual_value": actual,
                                "prev_grading_method": str(prev_leg_method) if prev_leg_method else None,
                                "new_grading_method": GRADING_METHOD_AUTO,
                                "note": None,
                            }
                        )

                summary = evaluate_parlay_legs(legs, float(stake_units or 1.0))
                new_status = summary["status"]
                profit = summary["profit_units"]
                if new_status == "PENDING":
                    graded_at = None
                else:
                    graded_at = prev_graded_at if (prev_parlay_status == new_status and prev_graded_at is not None) else now_ts

                status_transitioned = new_status != prev_parlay_status
                if new_status != "PENDING" and (status_transitioned or force_regrade):
                    graded += 1
                    if new_status == "WIN":
                        wins += 1
                    elif new_status == "LOSS":
                        losses += 1
                    elif new_status == "VOID":
                        voids += 1

                if any_changed or status_transitioned:
                    affected_parlay_ids.append(str(parlay_id))
                    if not dry_run:
                        con.execute("BEGIN TRANSACTION")
                        try:
                            con.execute(
                                """
                                UPDATE tracked_parlays
                                SET legs_json = ?, status = ?, legs_won = ?, legs_lost = ?,
                                    legs_void = ?, effective_odds = ?, profit_units = ?, graded_at = ?
                                WHERE parlay_id = ?
                                """,
                                [
                                    json.dumps(legs, ensure_ascii=False),
                                    new_status,
                                    summary["legs_won"],
                                    summary["legs_lost"],
                                    summary["legs_void"],
                                    summary["effective_odds"],
                                    profit,
                                    graded_at,
                                    parlay_id,
                                ],
                            )
                            for aud in pending_audits:
                                record_grading_audit(
                                    con,
                                    entity_type="PARLAY_LEG",
                                    entity_id=str(parlay_id),
                                    actor_role=actor_role,
                                    created_at=now_ts,
                                    **aud,
                                )
                            con.execute("COMMIT")
                        except Exception:
                            con.execute("ROLLBACK")
                            raise

        out: dict[str, Any] = {
            "graded": graded,
            "legs_graded": legs_graded,
            "wins": wins,
            "losses": losses,
            "voids": voids,
            "skipped_manual": skipped_manual,
            "skipped_unknown": skipped_unknown,
        }
        if dry_run:
            out["dry_run"] = True
            out["affected_parlay_ids"] = affected_parlay_ids
        return out

    def manual_grade_leg(
        self,
        parlay_id: str,
        pick_id: str,
        status: str | None = None,
        actual_value: float | None = None,
        actor_role: str = "user",
        *,
        idempotency: IdempotencyContext | None = None,
        on_commit: Callable[[], None] | None = None,
    ) -> dict[str, Any] | None:
        """Manually grade a single leg of a saved parlay atomically with audit & idempotency."""
        if status is None and actual_value is None:
            raise ValueError("Debés indicar un estado o un valor real para la pata.")

        now_ts = utc_now_naive()
        now_iso = now_ts.isoformat() + "Z"
        with PAPER_TRADING_WRITE_LOCK, self._connect_rw() as con:
            con.execute("BEGIN TRANSACTION")
            try:
                cached = check_idempotency_in_tx(con, idempotency)
                if cached is not None:
                    con.execute("ROLLBACK")
                    return {
                        **cached["response"],
                        "_idempotent_replay": True,
                        "_operation_id": cached["operation_id"],
                    }

                row = con.execute(
                    """
                    SELECT
                        parlay_id, CAST(game_date AS VARCHAR), label, target_odds,
                        combined_odds, estimated_prob, stake_units, legs_json,
                        CAST(created_at AS VARCHAR)
                    FROM tracked_parlays
                    WHERE parlay_id = ?
                    LIMIT 1
                    """,
                    [parlay_id],
                ).fetchone()
                if row is None:
                    con.execute("ROLLBACK")
                    return None

                legs: list[dict[str, Any]] = json.loads(row[7])
                target_leg: dict[str, Any] | None = None
                for lg in legs:
                    if str(lg.get("pick_id")) == pick_id:
                        target_leg = lg
                        break
                if target_leg is None:
                    con.execute("ROLLBACK")
                    raise KeyError(f"Pata '{pick_id}' no encontrada en la combinada '{parlay_id}'.")

                prev_leg_status = str(target_leg.get("status") or "PENDING")
                prev_leg_actual = target_leg.get("actual_value")
                prev_leg_method = target_leg.get("grading_method")

                line = float(target_leg["line"])
                side = str(target_leg["side"]).upper()
                clean_actual = round(float(actual_value), 2) if actual_value is not None else None

                if status is not None:
                    new_leg_status = str(status).strip().upper()
                else:
                    assert clean_actual is not None
                    new_leg_status = settle_pick_outcome(side, line, clean_actual)

                if new_leg_status not in VALID_PARLAY_LEG_STATUSES:
                    raise ValueError(f"Estado inválido: {new_leg_status}")

                target_leg["status"] = new_leg_status
                target_leg["actual_value"] = None if new_leg_status == "PENDING" else clean_actual
                target_leg["grading_method"] = None if new_leg_status == "PENDING" else GRADING_METHOD_MANUAL
                target_leg["graded_at"] = None if new_leg_status == "PENDING" else now_iso

                stake = float(row[6] or 1.0)
                summary = evaluate_parlay_legs(legs, stake)
                new_status = summary["status"]
                profit = summary["profit_units"]
                graded_at = None if new_status == "PENDING" else now_ts

                result_payload = {
                    "parlay_id": str(row[0]),
                    "game_date": str(row[1])[:10],
                    "label": str(row[2]),
                    "target_odds": float(row[3]) if row[3] is not None else None,
                    "combined_odds": float(row[4]),
                    "estimated_prob": float(row[5]) if row[5] is not None else None,
                    "stake_units": stake,
                    "legs": legs,
                    "status": new_status,
                    "legs_won": summary["legs_won"],
                    "legs_lost": summary["legs_lost"],
                    "legs_push": summary["legs_push"],
                    "legs_void": summary["legs_void"],
                    "legs_total": len(legs),
                    "effective_odds": summary["effective_odds"],
                    "profit_units": profit,
                    "created_at": str(row[8])[:19],
                }

                con.execute(
                    """
                    UPDATE tracked_parlays
                    SET legs_json = ?, status = ?, legs_won = ?, legs_lost = ?,
                        legs_void = ?, effective_odds = ?, profit_units = ?, graded_at = ?
                    WHERE parlay_id = ?
                    """,
                    [
                        json.dumps(legs, ensure_ascii=False),
                        new_status,
                        summary["legs_won"],
                        summary["legs_lost"],
                        summary["legs_void"],
                        summary["effective_odds"],
                        profit,
                        graded_at,
                        parlay_id,
                    ],
                )
                record_grading_audit(
                    con,
                    entity_type="PARLAY_LEG",
                    entity_id=str(parlay_id),
                    sub_entity_id=str(pick_id),
                    action="MANUAL_GRADE",
                    actor_role=actor_role,
                    prev_status=prev_leg_status,
                    new_status=new_leg_status,
                    prev_actual_value=float(prev_leg_actual) if prev_leg_actual is not None else None,
                    new_actual_value=target_leg["actual_value"],
                    prev_grading_method=str(prev_leg_method) if prev_leg_method else None,
                    new_grading_method=target_leg["grading_method"],
                    created_at=now_ts,
                )
                record_idempotency_in_tx(con, idempotency, result_payload, status_code=200)
                con.execute("COMMIT")
            except Exception:
                con.execute("ROLLBACK")
                raise
            if on_commit is not None:
                on_commit()

        return result_payload

    def get_parlay_history(self, limit: int = 100) -> dict[str, Any]:
        """Return accumulated Win Rate, ROI, Yield, net units, and list of tracked parlays."""
        with self._connect_rw() as con:
            rows = con.execute(
                """
                SELECT
                    parlay_id, CAST(game_date AS VARCHAR), label, target_odds,
                    combined_odds, estimated_prob, stake_units, legs_json,
                    status, legs_won, legs_lost, legs_void, legs_total,
                    effective_odds, profit_units, CAST(created_at AS VARCHAR)
                FROM tracked_parlays
                ORDER BY created_at DESC
                """
            ).fetchall()

        all_parlays = []
        for r in rows:
            legs = json.loads(r[7])
            legs_push = sum(1 for lg in legs if lg.get("status") == "PUSH")
            all_parlays.append(
                {
                    "parlay_id": str(r[0]),
                    "game_date": str(r[1])[:10],
                    "label": str(r[2]),
                    "target_odds": float(r[3]) if r[3] is not None else None,
                    "combined_odds": float(r[4]),
                    "odds_source": classify_parlay_odds_source(legs),
                    "estimated_prob": float(r[5]) if r[5] is not None else None,
                    "stake_units": float(r[6]),
                    "legs": legs,
                    "status": str(r[8]),
                    "legs_won": int(r[9]),
                    "legs_lost": int(r[10]),
                    "legs_push": legs_push,
                    "legs_void": int(r[11]),
                    "legs_total": int(r[12]),
                    "effective_odds": float(r[13]) if r[13] is not None else float(r[4]),
                    "profit_units": float(r[14]) if r[14] is not None else None,
                    "created_at": str(r[15])[:19],
                }
            )

        summary = summarize_performance(all_parlays, default_stake=1.0)
        settled_parlays = [p for p in all_parlays if p["status"] in ("WIN", "LOSS", "VOID")]
        odds_transparency = compute_odds_transparency(settled_parlays or all_parlays)
        avg_odds = (
            round(sum(float(p["combined_odds"]) for p in all_parlays) / len(all_parlays), 2)
            if all_parlays
            else None
        )

        return {
            "overall": {
                **summary,
                "avg_odds": avg_odds,
            },
            "odds_transparency": odds_transparency,
            "parlays": all_parlays[:limit],
        }
