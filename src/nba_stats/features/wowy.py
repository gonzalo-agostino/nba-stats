"""Anti-leakage WOWY (With Or Without You), own-team absences, and opponent absences in DuckDB SQL."""

from __future__ import annotations

import duckdb
import pandas as pd

from nba_stats.config import FeaturesConfig


def compute_wowy_features(
    con: duckdb.DuckDBPyConnection,
    config: FeaturesConfig | None = None,
    *,
    game_id: str | None = None,
) -> pd.DataFrame:
    """Compute own-team absences, opponent absences, and shrunken WOWY deltas strictly prior to game_date."""
    cfg = config or FeaturesConfig()
    min_rot = float(cfg.rotation.min_avg_minutes)
    star_usg = float(cfg.rotation.star_usg_threshold)
    star_min = float(cfg.rotation.star_min_threshold)
    shrinkage_k = float(cfg.wowy.shrinkage_k)

    tables = {row[0] for row in con.execute("SHOW TABLES").fetchall()}
    required = {"injury_captures", "injury_capture_availability", "injury_observations"}
    scoped = game_id is not None
    team_filter = "\n          AND tg.team_id IN (SELECT team_id FROM target_games)" if scoped else ""
    confirmed = f"""
        SELECT tg.game_id, tg.team_id, o.nba_player_id AS player_id
        FROM team_games tg
        JOIN day_capture dc USING (game_id)
        JOIN injury_observations o USING (capture_id)
        JOIN teams t ON t.team_id = tg.team_id AND t.abbreviation = o.team_abbreviation
        WHERE dc.completeness IN ('complete', 'partial')
          AND o.nba_player_id IS NOT NULL
          AND (dc.provider_updated_at IS NULL OR dc.provider_updated_at <= dc.observed_at)
          AND o.observed_at <= dc.observed_at
          AND (o.provider_updated_at IS NULL OR o.provider_updated_at <= dc.observed_at){team_filter}
        GROUP BY tg.game_id, tg.team_id, o.nba_player_id
        HAVING COUNT(*) = 1 AND bool_and(o.status = 'OUT')
    """ if required <= tables else """
        SELECT game_id, team_id, player_id FROM player_game_logs WHERE FALSE
    """
    cutoff_join = (
        "LEFT JOIN feature_cutoffs f USING (game_id)" if "feature_cutoffs" in tables else ""
    )
    cutoff = "t.game_date::TIMESTAMP AT TIME ZONE 'America/New_York'"
    if cutoff_join:
        cutoff = f"COALESCE(f.cutoff, {cutoff})"
    if "feature_out_overrides" in tables:
        confirmed = f"""
            SELECT * FROM ({confirmed}) archived
            WHERE game_id NOT IN (SELECT game_id FROM feature_cutoffs)
            UNION ALL SELECT game_id, team_id, player_id FROM feature_out_overrides
        """
    dates_where = (
        """
        WHERE t.team_id IN (SELECT team_id FROM target_games)
          AND t.game_date <= (SELECT MAX(game_date) FROM target_games)
          AND (
              t.game_id = $target_game_id
              OR t.game_date BETWEEN (SELECT min_inj_date FROM injury_date_bounds)
                                 AND (SELECT max_inj_date FROM injury_date_bounds)
          )"""
        if scoped
        else ""
    )
    bounds_cte = (
        """    injury_date_bounds AS (
        SELECT
            (CAST(MIN(observed_at) AS DATE) - INTERVAL 2 DAYS)::DATE AS min_inj_date,
            (CAST(MAX(observed_at) AS DATE) + INTERVAL 2 DAYS)::DATE AS max_inj_date
        FROM injury_captures
        WHERE provider = 'espn_injuries'
    ),
"""
        if scoped
        else ""
    )
    capture_ctes = f"""
{bounds_cte}    dates AS (
        SELECT DISTINCT t.game_id, {cutoff} AS cutoff
        FROM team_games t {cutoff_join}{dates_where}
    ),
    day_capture AS (
        SELECT d.game_id, c.capture_id, c.observed_at, c.completeness, c.provider_updated_at
        FROM dates d
        JOIN injury_capture_availability a ON a.available_at <= d.cutoff
        JOIN injury_captures c USING (capture_id)
        WHERE c.provider = 'espn_injuries'
          AND c.observed_at BETWEEN d.cutoff - INTERVAL 24 HOURS AND a.available_at
        QUALIFY ROW_NUMBER() OVER (
            PARTITION BY d.game_id ORDER BY a.available_at DESC, c.observed_at DESC, c.capture_id
        ) = 1
    ),
    """ if required <= tables else ""

    candidate_cte = (
        """    candidate_player_ids AS (
        SELECT DISTINCT p2.player_id
        FROM player_game_logs p2
        JOIN target_games tg
          ON p2.season = tg.season
         AND p2.team_id = tg.team_id
         AND p2.game_date < tg.game_date
         AND DATEDIFF('day', p2.game_date, tg.game_date) <= 28
    ),
"""
        if scoped
        else ""
    )
    rolling_where = (
        "\n        WHERE p.player_id IN (SELECT player_id FROM candidate_player_ids)"
        if scoped
        else ""
    )

    query = f"""
    WITH team_games AS (
        SELECT DISTINCT game_id, team_id, season, game_date
        FROM team_game_logs
    ),
    target_games AS (
        SELECT * FROM team_games {"WHERE game_id = $target_game_id" if scoped else ""}
    ),
{candidate_cte}    player_rolling_15 AS (
        SELECT
            p.player_id,
            p.team_id,
            p.season,
            p.game_id,
            p.game_date,
            'UNK' AS pos_group,
            AVG(p.min) OVER (
                PARTITION BY p.player_id
                ORDER BY p.game_date, p.game_id
                ROWS BETWEEN 14 PRECEDING AND CURRENT ROW
            ) AS avg_min_15,
            AVG(COALESCE(p.usg_pct, 0.18)) OVER (
                PARTITION BY p.player_id
                ORDER BY p.game_date, p.game_id
                ROWS BETWEEN 14 PRECEDING AND CURRENT ROW
            ) AS avg_usg_15,
            AVG(COALESCE(p.stl, 0.0) + COALESCE(p.blk, 0.0)) OVER (
                PARTITION BY p.player_id
                ORDER BY p.game_date, p.game_id
                ROWS BETWEEN 14 PRECEDING AND CURRENT ROW
            ) AS avg_stocks_15
        FROM player_game_logs p{rolling_where}
    ),
    prior_candidates AS (
        SELECT
            tg.game_id,
            tg.team_id,
            tg.season,
            tg.game_date,
            pr.player_id,
            pr.pos_group,
            pr.avg_min_15,
            pr.avg_usg_15,
            pr.avg_stocks_15,
            ROW_NUMBER() OVER (
                PARTITION BY tg.game_id, tg.team_id, pr.player_id
                ORDER BY pr.game_date DESC, pr.game_id DESC
            ) AS rn,
            pr.team_id AS last_team_id
        FROM target_games tg
        JOIN player_rolling_15 pr
          ON pr.season = tg.season
         AND pr.game_date < tg.game_date
         AND DATEDIFF('day', pr.game_date, tg.game_date) <= 28
    ),
    expected_rotation AS (
        SELECT
            game_id,
            team_id,
            season,
            game_date,
            player_id,
            pos_group,
            avg_min_15,
            avg_usg_15,
            avg_stocks_15
        FROM prior_candidates
        WHERE rn = 1
          AND last_team_id = team_id
          AND avg_min_15 >= {min_rot}
    ),
    {capture_ctes}
    confirmed_out AS ({confirmed}),
    missing_players AS (
        SELECT
            er.game_id,
            er.team_id,
            er.season,
            er.game_date,
            er.player_id AS missing_player_id,
            er.pos_group AS missing_pos_group,
            er.avg_min_15 AS missing_min,
            er.avg_usg_15 AS missing_usg,
            er.avg_stocks_15 AS missing_stocks,
            CASE
                WHEN er.avg_usg_15 >= {star_usg} OR er.avg_min_15 >= {star_min} THEN 1
                ELSE 0
            END AS is_star
        FROM expected_rotation er
        JOIN confirmed_out o
          ON er.game_id = o.game_id AND er.team_id = o.team_id AND er.player_id = o.player_id
    ),
    team_missing_agg AS (
        SELECT
            game_id,
            team_id,
            SUM(missing_min) AS missing_team_minutes,
            SUM(missing_usg * missing_min) / 240.0 AS missing_team_usage_pct,
            SUM(missing_stocks) AS missing_def_stocks,
            MAX(is_star) AS star_teammate_out,
            COUNT(*) AS num_rotation_players_out,
            SUM(CASE WHEN missing_pos_group = 'G' THEN missing_min ELSE 0.0 END) AS missing_g_min,
            SUM(CASE WHEN missing_pos_group = 'F' THEN missing_min ELSE 0.0 END) AS missing_f_min,
            SUM(CASE WHEN missing_pos_group = 'C' THEN missing_min ELSE 0.0 END) AS missing_c_min,
            SUM(CASE WHEN missing_pos_group = 'G' THEN missing_usg * missing_min / 240.0 ELSE 0.0 END) AS missing_g_usg,
            SUM(CASE WHEN missing_pos_group = 'F' THEN missing_usg * missing_min / 240.0 ELSE 0.0 END) AS missing_f_usg,
            SUM(CASE WHEN missing_pos_group = 'C' THEN missing_usg * missing_min / 240.0 ELSE 0.0 END) AS missing_c_usg
        FROM missing_players
        GROUP BY game_id, team_id
    ),
    primary_missing_star AS (
        SELECT
            game_id,
            team_id,
            missing_player_id AS primary_missing_star_id
        FROM (
            SELECT
                game_id,
                team_id,
                missing_player_id,
                ROW_NUMBER() OVER (
                    PARTITION BY game_id, team_id
                    ORDER BY (missing_usg * missing_min) DESC, missing_player_id ASC
                ) AS rn
            FROM missing_players
            WHERE is_star = 1
        )
        WHERE rn = 1
    ),
    target_wowy_rows AS (
        SELECT
            p.game_id,
            p.player_id,
            p.team_id,
            p.game_date,
            pms.primary_missing_star_id
        FROM player_game_logs p
        JOIN primary_missing_star pms
          ON p.game_id = pms.game_id
         AND p.team_id = pms.team_id
        WHERE p.player_id <> pms.primary_missing_star_id{" AND p.game_id = $target_game_id" if scoped else ""}
    ),
    wowy_history AS (
        SELECT
            t.game_id,
            t.player_id,
            CASE WHEN star_pg.min > 0 THEN 0
                 WHEN star_pg.min = 0 OR ho.player_id IS NOT NULL THEN 1 END AS star_was_out,
            hist.min AS h_min,
            COALESCE(hist.usg_pct, 0.18) AS h_usg,
            CASE WHEN hist.min > 0 THEN 36.0 * hist.fga / hist.min END AS h_fga_p36,
            CASE WHEN hist.min > 0 THEN 36.0 * hist.pts / hist.min ELSE NULL END AS h_pts_p36,
            CASE WHEN hist.min > 0 THEN 36.0 * hist.reb / hist.min ELSE NULL END AS h_reb_p36,
            CASE WHEN hist.min > 0 THEN 36.0 * hist.ast / hist.min ELSE NULL END AS h_ast_p36
        FROM target_wowy_rows t
        JOIN player_game_logs hist
          ON hist.player_id = t.player_id
         AND hist.team_id = t.team_id
         AND hist.game_date < t.game_date
        LEFT JOIN player_game_logs star_pg
          ON star_pg.game_id = hist.game_id
         AND star_pg.team_id = hist.team_id
         AND star_pg.player_id = t.primary_missing_star_id
        LEFT JOIN confirmed_out ho
          ON ho.game_id = hist.game_id AND ho.team_id = hist.team_id
         AND ho.player_id = t.primary_missing_star_id
    ),
    wowy_agg AS (
        SELECT
            game_id,
            player_id,
            SUM(CASE WHEN star_was_out = 1 THEN 1 ELSE 0 END) AS n_out,
            SUM(CASE WHEN star_was_out = 0 THEN 1 ELSE 0 END) AS n_in,
            AVG(CASE WHEN star_was_out = 1 THEN h_min END) AS min_out,
            AVG(CASE WHEN star_was_out = 0 THEN h_min END) AS min_in,
            AVG(CASE WHEN star_was_out = 1 THEN h_usg END) AS usg_out,
            AVG(CASE WHEN star_was_out = 0 THEN h_usg END) AS usg_in,
            AVG(CASE WHEN star_was_out = 1 THEN h_pts_p36 END) AS pts_p36_out,
            AVG(CASE WHEN star_was_out = 0 THEN h_pts_p36 END) AS pts_p36_in,
            AVG(CASE WHEN star_was_out = 1 THEN h_reb_p36 END) AS reb_p36_out,
            AVG(CASE WHEN star_was_out = 0 THEN h_reb_p36 END) AS reb_p36_in,
            AVG(CASE WHEN star_was_out = 1 THEN h_ast_p36 END) AS ast_p36_out,
            AVG(CASE WHEN star_was_out = 0 THEN h_ast_p36 END) AS ast_p36_in,
            AVG(CASE WHEN star_was_out = 1 THEN h_fga_p36 END) AS fga_p36_out,
            AVG(CASE WHEN star_was_out = 0 THEN h_fga_p36 END) AS fga_p36_in
        FROM wowy_history
        GROUP BY game_id, player_id
    )
    SELECT
        p.game_id,
        p.player_id,
        CASE WHEN tma.team_id IS NULL THEN 'unknown' ELSE 'confirmed_out' END
            AS team_injury_evidence,
        CASE WHEN oma.team_id IS NULL THEN 'unknown' ELSE 'confirmed_out' END
            AS opponent_injury_evidence,
        -- Own team absences
        tma.missing_team_minutes AS missing_team_minutes,
        tma.missing_team_usage_pct AS missing_team_usage_pct,
        tma.star_teammate_out AS star_teammate_out,
        tma.num_rotation_players_out AS num_rotation_players_out,
        CASE 'UNK'
            WHEN 'G' THEN tma.missing_g_min
            WHEN 'F' THEN tma.missing_f_min
            WHEN 'C' THEN tma.missing_c_min
            ELSE NULL
        END AS missing_same_pos_minutes,
        CASE 'UNK'
            WHEN 'G' THEN tma.missing_g_usg
            WHEN 'F' THEN tma.missing_f_usg
            WHEN 'C' THEN tma.missing_c_usg
            ELSE NULL
        END AS missing_same_pos_usage,
        -- Opponent absences (defense weakened / blowout risk)
        oma.missing_team_minutes AS opp_missing_team_minutes,
        oma.missing_team_usage_pct AS opp_missing_team_usage_pct,
        oma.star_teammate_out AS opp_star_out,
        oma.missing_c_min AS opp_missing_center_minutes,
        oma.missing_def_stocks AS opp_missing_def_stocks,
        CASE 'UNK'
            WHEN 'G' THEN oma.missing_g_min
            WHEN 'F' THEN oma.missing_f_min
            WHEN 'C' THEN oma.missing_c_min
            ELSE NULL
        END AS opp_missing_same_pos_minutes,
        -- Individual shrunken WOWY deltas
        wa.n_in AS wowy_n_with,
        wa.min_out - wa.min_in AS wowy_raw_min,
        wa.usg_out - wa.usg_in AS wowy_raw_usg,
        wa.pts_p36_out - wa.pts_p36_in AS wowy_raw_pts_p36,
        wa.reb_p36_out - wa.reb_p36_in AS wowy_raw_reb_p36,
        wa.ast_p36_out - wa.ast_p36_in AS wowy_raw_ast_p36,
        wa.fga_p36_out - wa.fga_p36_in AS wowy_raw_fga_p36,
        wa.n_out AS wowy_sample_games,
        CASE
            WHEN COALESCE(wa.n_out, 0) > 0 AND COALESCE(wa.n_in, 0) > 0
            THEN (wa.n_out / (wa.n_out + {shrinkage_k})) * (wa.min_out - wa.min_in)
            ELSE NULL
        END AS wowy_delta_min,
        CASE
            WHEN COALESCE(wa.n_out, 0) > 0 AND COALESCE(wa.n_in, 0) > 0
            THEN (wa.n_out / (wa.n_out + {shrinkage_k})) * (wa.usg_out - wa.usg_in)
            ELSE NULL
        END AS wowy_delta_usg,
        CASE
            WHEN COALESCE(wa.n_out, 0) > 0 AND COALESCE(wa.n_in, 0) > 0
            THEN (wa.n_out / (wa.n_out + {shrinkage_k})) * (wa.pts_p36_out - wa.pts_p36_in)
            ELSE NULL
        END AS wowy_delta_pts_p36,
        CASE
            WHEN COALESCE(wa.n_out, 0) > 0 AND COALESCE(wa.n_in, 0) > 0
            THEN (wa.n_out / (wa.n_out + {shrinkage_k})) * (wa.reb_p36_out - wa.reb_p36_in)
            ELSE NULL
        END AS wowy_delta_reb_p36,
        CASE
            WHEN COALESCE(wa.n_out, 0) > 0 AND COALESCE(wa.n_in, 0) > 0
            THEN (wa.n_out / (wa.n_out + {shrinkage_k})) * (wa.ast_p36_out - wa.ast_p36_in)
            ELSE NULL
        END AS wowy_delta_ast_p36
    FROM player_game_logs p
    LEFT JOIN team_missing_agg tma
      ON p.game_id = tma.game_id
     AND p.team_id = tma.team_id
    LEFT JOIN team_missing_agg oma
      ON p.game_id = oma.game_id
     AND p.opp_team_id = oma.team_id
    LEFT JOIN wowy_agg wa
      ON p.game_id = wa.game_id
     AND p.player_id = wa.player_id
    {"WHERE p.game_id = $target_game_id" if scoped else ""}
    """
    params = {"target_game_id": game_id} if scoped else {}
    return con.execute(query, params).fetchdf()
