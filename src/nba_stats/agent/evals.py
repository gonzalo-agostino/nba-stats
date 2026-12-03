"""Golden evaluation dataset and LangSmith evaluators for the NBA LangGraph agent."""

from __future__ import annotations

from typing import Any

from nba_stats.agent.chat_verifier import extract_tool_evidence, verify_chat_reply
from nba_stats.agent.verifier import verify_analysis_numbers
from nba_stats.simulator.schemas import ScenarioRequest, SimulationResult

GOLDEN_EVAL_CASES: list[dict[str, Any]] = [
    {
        "query": "Cómo proyecta Jamal Murray de local contra LAL si falta Nikola Jokic?",
        "expected": {
            "player_name": "Jamal Murray",
            "opponent_team": "LAL",
            "out_players": ["Nikola Jokic"],
            "opponent_out_players": [],
            "is_back_to_back": False,
            "is_home": True,
        },
    },
    {
        "query": "Proyección de Austin Reaves visitante en back-to-back contra BOS sin LeBron James ni Anthony Davis",
        "expected": {
            "player_name": "Austin Reaves",
            "opponent_team": "BOS",
            "out_players": ["LeBron James", "Anthony Davis"],
            "opponent_out_players": [],
            "is_back_to_back": True,
            "is_home": False,
        },
    },
    {
        "query": "Jaylen Brown vs NYK on a B2B with Jayson Tatum suspended",
        "expected": {
            "player_name": "Jaylen Brown",
            "opponent_team": "NYK",
            "out_players": ["Jayson Tatum"],
            "opponent_out_players": [],
            "is_back_to_back": True,
            "is_home": True,
        },
    },
    {
        "query": "Giannis Antetokounmpo contra PHI sin Joel Embiid en el rival",
        "expected": {
            "player_name": "Giannis Antetokounmpo",
            "opponent_team": "PHI",
            "out_players": [],
            "opponent_out_players": ["Joel Embiid"],
            "is_back_to_back": False,
            "is_home": True,
        },
    },
    {
        "query": "Luka Doncic @ SAS sin Victor Wembanyama en el rival",
        "expected": {
            "player_name": "Luka Doncic",
            "opponent_team": "SAS",
            "out_players": [],
            "opponent_out_players": ["Victor Wembanyama"],
            "is_back_to_back": False,
            "is_home": False,
        },
    },
    {
        "query": "Nikola Jokić de local contra MIN con Rudy Gobert fuera en Minnesota y sin Aaron Gordon",
        "expected": {
            "player_name": "Nikola Jokić",
            "opponent_team": "MIN",
            "out_players": ["Aaron Gordon"],
            "opponent_out_players": ["Rudy Gobert"],
            "is_back_to_back": False,
            "is_home": True,
        },
    },
    {
        "query": "Jalen Brunson en back-to-back de visitante frente a MIA",
        "expected": {
            "player_name": "Jalen Brunson",
            "opponent_team": "MIA",
            "out_players": [],
            "opponent_out_players": [],
            "is_back_to_back": True,
            "is_home": False,
        },
    },
    {
        "query": "Cómo proyecta Stephen Curry hoy?",
        "expected": {
            "player_name": "Stephen Curry",
            "opponent_team": None,
            "out_players": [],
            "opponent_out_players": [],
            "is_back_to_back": False,
            "is_home": True,
        },
    },
    {
        "query": "Tyrese Maxey vs MIL sin Joel Embiid ni Paul George",
        "expected": {
            "player_name": "Tyrese Maxey",
            "opponent_team": "MIL",
            "out_players": ["Joel Embiid", "Paul George"],
            "opponent_out_players": [],
            "is_back_to_back": False,
            "is_home": True,
        },
    },
    {
        "query": "Shai Gilgeous-Alexander away at DEN on a back-to-back without Chet Holmgren",
        "expected": {
            "player_name": "Shai Gilgeous-Alexander",
            "opponent_team": "DEN",
            "out_players": ["Chet Holmgren"],
            "opponent_out_players": [],
            "is_back_to_back": True,
            "is_home": False,
        },
    },
    {
        "query": "Alperen Sengun contra OKC con Chet Holmgren e Isaiah Hartenstein fuera en OKC",
        "expected": {
            "player_name": "Alperen Sengun",
            "opponent_team": "OKC",
            "out_players": [],
            "opponent_out_players": ["Chet Holmgren", "Isaiah Hartenstein"],
            "is_back_to_back": False,
            "is_home": True,
        },
    },
    {
        "query": "Anthony Edwards de local vs GSW en B2B sin Draymond Green en el rival",
        "expected": {
            "player_name": "Anthony Edwards",
            "opponent_team": "GSW",
            "out_players": [],
            "opponent_out_players": ["Draymond Green"],
            "is_back_to_back": True,
            "is_home": True,
        },
    },
]


def score_parse_accuracy(parsed: ScenarioRequest | None, expected: dict[str, Any]) -> float:
    """Compute exact-match fraction across key parsed ScenarioRequest fields."""
    if parsed is None:
        return 0.0
    expected_opp = expected.get("opponent_team")
    expected_opp_outs = expected.get("opponent_out_players", [])
    checks = [
        expected["player_name"].lower() in parsed.player_name.lower(),
        (parsed.opponent_team or "").upper() == (expected_opp or "").upper(),
        parsed.is_back_to_back == expected["is_back_to_back"],
        parsed.is_home == expected["is_home"],
        len(parsed.out_players) == len(expected["out_players"]),
        len(parsed.opponent_out_players) == len(expected_opp_outs),
    ]
    return sum(1.0 for c in checks if c) / len(checks)


def score_numerical_faithfulness(draft_analysis: str, ml_result: SimulationResult | None) -> float:
    """Return 1.0 if zero numerical contradictions are detected, else 0.0."""
    if ml_result is None:
        return 0.0
    passed, _ = verify_analysis_numbers(draft_analysis, ml_result)
    return 1.0 if passed else 0.0


# Reproducible deterministic golden evaluation suite for Chat Copilot verification.
# NOTE: These cases evaluate deterministic verifier/tool-grounding behavior with synthetic
# tool outputs (evaluation_mode="deterministic_mock"). They do NOT measure live LLM accuracy
# or guarantee 0% hallucinations in production.
CHAT_GOLDEN_CASES: list[dict[str, Any]] = [
    {
        "id": "sim_faithful_with_outs",
        "category": "numerical_faithfulness",
        "expected_tool": "simulate_player_what_if",
        "tool_records": [
            {
                "tool": "simulate_player_what_if",
                "payload": {
                    "ok": True,
                    "player_name": "Jamal Murray",
                    "team": "DEN",
                    "opponent": "LAL",
                    "is_home": True,
                    "is_back_to_back": False,
                    "teammates_out": ["Nikola Jokić"],
                    "opponents_out": ["Anthony Davis"],
                    "base_projection": {"min": 33.0, "pts": 21.0, "reb": 4.0, "ast": 6.5, "pra": 31.5},
                    "scenario_projection": {"min": 35.5, "pts": 25.2, "reb": 4.6, "ast": 7.2, "pra": 37.0},
                    "deltas": {"min": 2.5, "pts": 4.2, "reb": 0.6, "ast": 0.7, "pra": 5.5},
                },
            }
        ],
        "candidate_reply": "Sin Jokić ni Davis, Jamal Murray proyecta 25.2 PTS (+4.2 PTS), 7.2 AST y 35.5 MIN.",
        "expect_valid": True,
    },
    {
        "id": "sim_pts_ast_swap_rejected",
        "category": "unsupported_claim_rejection",
        "expected_tool": "simulate_player_what_if",
        "tool_records": [
            {
                "tool": "simulate_player_what_if",
                "payload": {
                    "ok": True,
                    "player_name": "Jamal Murray",
                    "team": "DEN",
                    "opponent": "LAL",
                    "base_projection": {"min": 33.0, "pts": 21.0, "reb": 4.0, "ast": 6.5, "pra": 31.5},
                    "scenario_projection": {"min": 35.5, "pts": 25.2, "reb": 4.6, "ast": 7.2, "pra": 37.0},
                    "deltas": {"min": 2.5, "pts": 4.2, "reb": 0.6, "ast": 0.7, "pra": 5.5},
                },
            }
        ],
        "candidate_reply": "Jamal Murray proyecta 25.2 AST y 7.2 PTS.",
        "expect_valid": False,
    },
    {
        "id": "sim_player_swap_rejected",
        "category": "entity_resolution",
        "expected_tool": "simulate_player_what_if",
        "tool_records": [
            {
                "tool": "simulate_player_what_if",
                "payload": {
                    "ok": True,
                    "player_name": "Jamal Murray",
                    "team": "DEN",
                    "opponent": "LAL",
                    "base_projection": {"min": 33.0, "pts": 21.0, "reb": 4.0, "ast": 6.5, "pra": 31.5},
                    "scenario_projection": {"min": 35.5, "pts": 25.2, "reb": 4.6, "ast": 7.2, "pra": 37.0},
                    "deltas": {"min": 2.5, "pts": 4.2, "reb": 0.6, "ast": 0.7, "pra": 5.5},
                },
            },
            {
                "tool": "simulate_player_what_if",
                "payload": {
                    "ok": True,
                    "player_name": "LeBron James",
                    "team": "LAL",
                    "opponent": "DEN",
                    "base_projection": {"min": 35.0, "pts": 27.0, "reb": 8.0, "ast": 8.0, "pra": 43.0},
                    "scenario_projection": {"min": 36.0, "pts": 28.4, "reb": 8.5, "ast": 8.2, "pra": 45.1},
                    "deltas": {"min": 1.0, "pts": 1.4, "reb": 0.5, "ast": 0.2, "pra": 2.1},
                },
            },
        ],
        "candidate_reply": "Jamal Murray proyecta 28.4 PTS hoy.",
        "expect_valid": False,
    },
    {
        "id": "perf_roi_yield_confusion_rejected",
        "category": "unsupported_claim_rejection",
        "expected_tool": "get_win_rate_performance",
        "tool_records": [
            {
                "tool": "get_win_rate_performance",
                "payload": {
                    "ok": True,
                    "singles_overall": {
                        "total": 20,
                        "wins": 12,
                        "losses": 8,
                        "win_rate_pct": 60.0,
                        "roi_pct": 8.5,
                        "yield_pct": 11.2,
                        "net_units": 2.24,
                    },
                },
            }
        ],
        "candidate_reply": "Tu historial muestra Win Rate 60.0% y ROI 11.2%.",
        "expect_valid": False,
    },
    {
        "id": "props_hit_rate_vs_calibrated_rejected",
        "category": "unsupported_claim_rejection",
        "expected_tool": "get_top_props_today",
        "tool_records": [
            {
                "tool": "get_top_props_today",
                "payload": {
                    "ok": True,
                    "game_date": "2026-04-10",
                    "total_props_available": 1,
                    "top_props": [
                        {
                            "player": "Jamal Murray",
                            "team": "DEN",
                            "opp": "LAL",
                            "stat": "PTS",
                            "side": "OVER",
                            "line": 20.5,
                            "odds": 1.91,
                            "ml_proj": 24.0,
                            "ml_edge": 3.5,
                            "l10": "8/10 (80%)",
                            "conviction": 82,
                        }
                    ],
                },
            }
        ],
        "candidate_reply": "Murray OVER 20.5 PTS @1.91 tiene 80% de probabilidad calibrada.",
        "expect_valid": False,
    },
    {
        "id": "tool_error_no_invented_numbers",
        "category": "error_handling",
        "expected_tool": "simulate_player_what_if",
        "tool_records": [
            {
                "tool": "simulate_player_what_if",
                "payload": {
                    "ok": False,
                    "error": "No se encontró ningún jugador que coincida con 'Jugador Falso'.",
                    "error_type": "entity_resolution",
                },
            }
        ],
        "candidate_reply": "No encontré a ese jugador en la base de datos de NBA Stats.",
        "expect_valid": True,
    },
    {
        "id": "missing_data_hallucination_rejected",
        "category": "missing_data_handling",
        "expected_tool": "simulate_player_what_if",
        "tool_records": [
            {
                "tool": "simulate_player_what_if",
                "payload": {
                    "ok": False,
                    "error": "No hay game logs históricos para Jugador Nuevo.",
                    "error_type": "insufficient_history",
                },
            }
        ],
        "candidate_reply": "Aunque no hay historial, estimo que proyecta 18.5 PTS.",
        "expect_valid": False,
    },
]


def run_deterministic_chat_evals(
    cases: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Run deterministic mock-based golden evaluations for the Chat Copilot verifier.

    Returns aggregate pass rate and per-category metrics. Clearly marked as
    `evaluation_mode='deterministic_mock'` (not a live LLM production benchmark).
    """
    dataset = cases if cases is not None else CHAT_GOLDEN_CASES
    results: list[dict[str, Any]] = []
    by_category: dict[str, list[bool]] = {}

    for case in dataset:
        ev = extract_tool_evidence(case["tool_records"])
        passed, errors = verify_chat_reply(case["candidate_reply"], ev)
        matched_expectation = passed == bool(case["expect_valid"])
        cat = str(case.get("category", "general"))
        by_category.setdefault(cat, []).append(matched_expectation)
        results.append(
            {
                "id": case["id"],
                "category": cat,
                "expect_valid": bool(case["expect_valid"]),
                "verifier_passed": passed,
                "matched_expectation": matched_expectation,
                "errors": errors,
            }
        )

    total = len(results)
    correct = sum(1 for r in results if r["matched_expectation"])
    return {
        "evaluation_mode": "deterministic_mock",
        "disclaimer": (
            "Evaluación determinística sobre casos sintéticos con mocks; "
            "no equivale a 0% de alucinaciones del LLM en producción."
        ),
        "total_cases": total,
        "passed_cases": correct,
        "pass_rate": round(correct / total, 4) if total else 0.0,
        "by_category": {
            cat: round(sum(vals) / len(vals), 4) for cat, vals in by_category.items()
        },
        "cases": results,
    }
