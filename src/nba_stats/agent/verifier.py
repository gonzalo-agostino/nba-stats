"""Deterministic numerical faithfulness verifier for LLM analyst explanations."""

from __future__ import annotations

import re
import unicodedata
from typing import Any

from nba_stats.simulator.schemas import SimulationResult

# Matches stat-anchored numbers like "28.4 PTS", "PTS: 28.4", "+3.2 MIN", "45.1 PRA"
STAT_PATTERN = re.compile(
    r"(?:(?P<sign1>[+-])?\s*(?P<num1>\d+(?:\.\d+)?)\s*(?P<stat1>pts|puntos|reb|rebotes|ast|asistencias|pra|pr|pa|ra|min|minutos|stl|robos|blk|bloqueos|tapones|tov|pérdidas|perdidas|pf|faltas|fga|tiros|ftm|libres)\b)"
    r"|(?:(?P<stat2>pts|puntos|reb|rebotes|ast|asistencias|pra|pr|pa|ra|min|minutos|stl|robos|blk|bloqueos|tapones|tov|pérdidas|perdidas|pf|faltas|fga|tiros|ftm|libres)\s*[:=de]+\s*(?P<sign2>[+-])?\s*(?P<num2>\d+(?:\.\d+)?))",
    flags=re.IGNORECASE,
)

STAT_NORMALIZE: dict[str, str] = {
    "pts": "pts",
    "puntos": "pts",
    "reb": "reb",
    "rebotes": "reb",
    "ast": "ast",
    "asistencias": "ast",
    "pra": "pra",
    "pr": "pr",
    "pa": "pa",
    "ra": "ra",
    "min": "min",
    "minutos": "min",
    "stl": "stl",
    "robos": "stl",
    "blk": "blk",
    "bloqueos": "blk",
    "tapones": "blk",
    "tov": "tov",
    "pérdidas": "tov",
    "perdidas": "tov",
    "pf": "pf",
    "faltas": "pf",
    "fga": "fga",
    "tiros": "fga",
    "ftm": "ftm",
    "libres": "ftm",
}

# Context keywords that indicate a number refers to a SHAP/model contribution rather than a total projection
_SHAP_CONTEXT_RE = re.compile(
    r"\b(shap|contribuci[oó]n|impacto|driver|efecto|ajuste|delta|suma|resta|empuja|frena|residual)\b",
    flags=re.IGNORECASE,
)

# Phrases indicating a rate denominator ("por 36 min", "en 240 minutos") — never a stat projection
_RATE_DENOM_RE = re.compile(r"\b(?:por|per|/)\s*$", flags=re.IGNORECASE)

# Percentage claims (e.g., "55.5%", "4.6%")
_PERCENT_PATTERN = re.compile(r"(?P<sign>[+-])?\s*(?P<num>\d+(?:\.\d+)?)\s*%")

# Unsourced market/performance claims that SimulationResult does NOT provide
_UNSOURCED_ODDS_RE = re.compile(
    r"(?:\b(?:cuota|odds)\s*(?:de|:)?\s*(?P<odds1>\d+(?:\.\d+)?))|(?:@\s*(?P<odds2>\d+\.\d+))",
    flags=re.IGNORECASE,
)
_UNSOURCED_LINE_RE = re.compile(
    r"\b(?:l[ií]nea|line|over|under)\s*(?:de|:)?\s*(?P<line>\d+(?:\.\d+)?)\b",
    flags=re.IGNORECASE,
)
_UNSOURCED_PERF_RE = re.compile(
    r"\b(?:roi|yield|win\s*rate|hit\s*rate)\s*(?:de|:)?\s*[+-]?\d+(?:\.\d+)?\s*%?",
    flags=re.IGNORECASE,
)
_CAUSAL_SHAP_RE = re.compile(
    r"\b(?:demuestra\s+causalmente|prueba\s+causal|causa\s+directa\s+comprobada)\b",
    flags=re.IGNORECASE,
)


def _norm_text(value: str) -> str:
    nfkd = unicodedata.normalize("NFKD", value)
    return "".join(ch for ch in nfkd if not unicodedata.combining(ch)).lower().strip()


def _feature_belongs_to_stat(feature_name: str, stat: str) -> bool:
    """Return True only when a SHAP feature's raw value is expressed in the same unit as `stat`."""
    fname = feature_name.lower()
    if fname.endswith("_pct") or "pct" in fname or "rating" in fname or "pace" in fname:
        return False
    if stat == "min":
        return fname == "pred_min" or fname.startswith("min_") or "minutes" in fname or fname.endswith("_min")
    if stat == "pts":
        return fname.startswith("pts_") or fname in ("opp_pts_allowed_10", "dvp_pts_10", "wowy_delta_pts_p36")
    if stat == "reb":
        return fname.startswith("reb_") or fname in ("opp_reb_allowed_10", "oreb_avg_10", "dreb_avg_10")
    if stat == "ast":
        return fname.startswith("ast_") or fname == "opp_ast_allowed_10"
    if stat == "fga":
        return fname.startswith(("fga_", "fg3a_")) or fname == "opp_fg3a_allowed_10"
    if stat == "ftm":
        return fname.startswith(("ftm_", "fta_"))
    if stat == "tov":
        return fname.startswith("tov_") or fname == "opp_tov_forced_10"
    if stat in ("stl", "blk"):
        return fname.startswith(f"{stat}_") or fname == "opp_missing_def_stocks"
    return fname.startswith(f"{stat}_")


def _allowed_values_for_stat(
    result: SimulationResult,
    stat: str,
    *,
    include_shap_contrib: bool = False,
    extra_context: dict[str, Any] | None = None,
) -> list[float]:
    """Return strictly stat-scoped allowed numeric values for `stat` (zero cross-stat SHAP leakage)."""
    allowed = [
        float(getattr(result.base_projection, stat)),
        float(getattr(result.scenario_projection, stat)),
        float(getattr(result.deltas, stat)),
        abs(float(getattr(result.deltas, stat))),
    ]
    if stat == "min":
        allowed.append(float(result.missing_team_minutes))

    if result.opponent_defense is not None:
        od = result.opponent_defense
        opp_map: dict[str, list[float]] = {
            "min": [od.opp_missing_minutes],
            "pts": [od.pts_allowed_10, od.def_rating_10]
            + ([od.dvp_pts_10] if od.dvp_pts_10 is not None else []),
            "reb": [od.reb_allowed_10],
            "ast": [od.ast_allowed_10],
            "tov": [od.tov_forced_10],
            "fga": [od.fg3a_allowed_10],
            "stl": [od.opp_missing_def_stocks],
            "blk": [od.opp_missing_def_stocks],
        }
        for val in opp_map.get(stat, []):
            allowed.extend([float(val), abs(float(val))])

    if result.wowy_context is not None:
        wowy_map: dict[str, list[float]] = {
            "min": [result.wowy_context.raw_delta_min, result.wowy_context.shrunk_delta_min],
            "pts": [result.wowy_context.raw_delta_pts, result.wowy_context.shrunk_delta_pts_p36],
            "reb": [result.wowy_context.raw_delta_reb],
            "ast": [result.wowy_context.raw_delta_ast],
        }
        for val in wowy_map.get(stat, []):
            allowed.extend([float(val), abs(float(val))])

    # ONLY inspect SHAP drivers for THIS specific stat (never cross-contaminate across stats)
    for d in result.shap_drivers.get(stat, []):
        if d.value is not None and _feature_belongs_to_stat(d.feature, stat):
            allowed.extend([float(d.value), abs(float(d.value))])
        if include_shap_contrib:
            allowed.extend([float(d.shap_value), abs(float(d.shap_value))])

    if extra_context:
        sel_stat = str(extra_context.get("selected_stat") or "").lower()
        sel_line = extra_context.get("selected_line")
        if sel_stat == stat and isinstance(sel_line, (int, float)):
            allowed.append(float(sel_line))
            edge = round(float(getattr(result.scenario_projection, stat)) - float(sel_line), 2)
            allowed.extend([edge, abs(edge)])

    return allowed


def _allowed_percentages(result: SimulationResult) -> list[float]:
    """Return allowed percentage values (0-100 scale) present in SimulationResult."""
    allowed: list[float] = []
    if result.missing_team_usage_pct:
        allowed.append(float(result.missing_team_usage_pct) * 100.0)
        allowed.append(float(result.missing_team_usage_pct))
    if result.opponent_defense is not None:
        efg = float(result.opponent_defense.efg_allowed_10)
        allowed.append(efg * 100.0 if efg <= 1.5 else efg)
    for drivers in result.shap_drivers.values():
        for d in drivers:
            if d.value is not None and "pct" in d.feature.lower():
                val = float(d.value)
                allowed.append(val * 100.0 if abs(val) <= 1.5 else val)
    return allowed


def _check_entity_swap(text: str, result: SimulationResult) -> list[str]:
    """Detect if the text attributes the target player's projection to an OUT player instead."""
    errors: list[str] = []
    target_norm = _norm_text(result.player_name)
    target_parts = target_norm.split()
    target_last = target_parts[-1] if target_parts else ""
    out_names = [
        n for n in (*result.out_players_resolved, *result.opp_out_players_resolved)
        if _norm_text(n) != target_norm
    ]
    if not out_names:
        return errors

    for sentence in re.split(r"(?<=[.!?])\s+|\n+", text):
        s_norm = _norm_text(sentence)
        if not s_norm or target_norm in s_norm or (len(target_last) >= 4 and target_last in s_norm):
            continue
        for out_name in out_names:
            out_norm = _norm_text(out_name)
            last_name = out_norm.split()[-1] if out_norm.split() else ""
            name_pat = re.escape(out_norm)
            if len(last_name) >= 5:
                name_pat = f"(?:{name_pat}|{re.escape(last_name)})"
            if re.search(
                rf"\b{name_pat}\b.{{0,25}}\b(?:proyecta|alcanza|sube\s+a|baja\s+a|termina\s+con)\s+\d+(?:\.\d+)?\s*(?:pts|puntos|reb|ast|pra|min)\b",
                s_norm,
            ):
                errors.append(
                    f"Contaminación de entidad: se atribuyó una proyección a '{out_name}' "
                    f"cuando el jugador simulado es '{result.player_name}'."
                )
    return errors


def verify_analysis_numbers(
    text: str,
    result: SimulationResult,
    tolerance: float = 0.2,
    *,
    extra_context: dict[str, Any] | None = None,
) -> tuple[bool, list[str]]:
    """Verify that every stat-linked number, percentage, and claim in `text` matches `result`."""
    errors: list[str] = []
    if not text or not text.strip():
        return False, ["El análisis generado está vacío."]

    # 1. Stat-anchored numbers (strictly scoped by stat; no cross-stat SHAP leakage)
    for match in STAT_PATTERN.finditer(text):
        raw_stat = (match.group("stat1") or match.group("stat2") or "").lower()
        raw_num = match.group("num1") or match.group("num2")
        sign = match.group("sign1") or match.group("sign2") or ""
        if not raw_num or raw_stat not in STAT_NORMALIZE:
            continue

        stat = STAT_NORMALIZE[raw_stat]
        value = float(f"{sign}{raw_num}")

        # Ignore rate denominators such as "por 36 min" or "por 36 minutos"
        prefix = text[max(0, match.start() - 12) : match.start()]
        if stat == "min" and abs(value - 36.0) < 0.01 and _RATE_DENOM_RE.search(prefix):
            continue

        window = text[max(0, match.start() - 45) : min(len(text), match.end() + 45)]
        is_shap_ctx = bool(sign) or bool(_SHAP_CONTEXT_RE.search(window))

        allowed = _allowed_values_for_stat(
            result,
            stat,
            include_shap_contrib=is_shap_ctx,
            extra_context=extra_context,
        )

        if not any(abs(value - ref) <= tolerance for ref in allowed):
            expected_scen = getattr(result.scenario_projection, stat)
            expected_base = getattr(result.base_projection, stat)
            expected_delta = getattr(result.deltas, stat)
            errors.append(
                f"Cifra inconsistente para {stat.upper()}: se citó '{sign}{raw_num}', "
                f"pero el modelo proyecta escenario={expected_scen}, base={expected_base}, "
                f"delta={expected_delta:+.2f}."
            )

    # 2. Percentages must come from SimulationResult (e.g. eFG%, USG%, missing_team_usage_pct)
    allowed_pcts = _allowed_percentages(result)
    for m in _PERCENT_PATTERN.finditer(text):
        val = float(f"{m.group('sign') or ''}{m.group('num')}")
        if not allowed_pcts or not any(abs(abs(val) - abs(ref)) <= max(tolerance, 0.5) for ref in allowed_pcts):
            errors.append(
                f"Porcentaje no respaldado por el resultado ML: '{m.group(0).strip()}'."
            )

    # 3. Unsourced market odds, lines, or performance claims
    for m in _UNSOURCED_ODDS_RE.finditer(text):
        errors.append(
            f"Cuota no respaldada en el contexto de simulación: '{m.group(0).strip()}'."
        )

    sel_line = (extra_context or {}).get("selected_line")
    for m in _UNSOURCED_LINE_RE.finditer(text):
        cited_line = float(m.group("line"))
        if sel_line is None or abs(cited_line - float(sel_line)) > 0.05:
            errors.append(
                f"Línea de mercado no respaldada en la simulación: '{m.group(0).strip()}'."
            )

    for m in _UNSOURCED_PERF_RE.finditer(text):
        errors.append(
            f"Métrica de rendimiento/mercado no disponible en esta simulación: '{m.group(0).strip()}'."
        )

    # 4. SHAP must not be presented as causal proof
    if _CAUSAL_SHAP_RE.search(text):
        errors.append(
            "Los valores SHAP son atribuciones del modelo y no deben presentarse como evidencia causal."
        )

    # 5. Entity swap check
    errors.extend(_check_entity_swap(text, result))

    return len(errors) == 0, errors
