"""Deterministic contextual numerical verifier and fallback renderer for /api/v1/chat."""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field
from typing import Any

from nba_stats.agent.verifier import STAT_NORMALIZE, STAT_PATTERN
from nba_stats.simulator.schemas import ALL_STAT_KEYS


def _norm_text(value: str) -> str:
    nfkd = unicodedata.normalize("NFKD", value)
    return "".join(ch for ch in nfkd if not unicodedata.combining(ch)).lower().strip()


@dataclass(frozen=True)
class NumericFact:
    """Single contextualized numeric fact extracted from a tool response."""

    entity: str
    metric: str
    value: float
    scenario: str
    source: str
    unit: str
    game_date: str | None = None
    stat: str | None = None


@dataclass
class ChatToolEvidence:
    """Structured evidence registry built from all tool executions in a single chat turn."""

    facts: list[NumericFact] = field(default_factory=list)
    entities: dict[str, str] = field(default_factory=dict)  # norm_name -> display_name
    entity_aliases: dict[str, str] = field(default_factory=dict)  # alias_norm -> entity_norm
    tool_outputs: list[dict[str, Any]] = field(default_factory=list)
    tool_errors: list[dict[str, str]] = field(default_factory=list)

    @property
    def has_successful_data(self) -> bool:
        return any(item.get("ok", False) for item in self.tool_outputs)

    def register_entity(self, display_name: str) -> str:
        norm = _norm_text(display_name)
        if not norm:
            return "unknown"
        self.entities[norm] = display_name
        self.entity_aliases[norm] = norm
        parts = norm.split()
        if len(parts) >= 2 and len(parts[-1]) >= 4:
            # Only register last name as alias if it doesn't collide with a different player
            last = parts[-1]
            existing = self.entity_aliases.get(last)
            if existing is None:
                self.entity_aliases[last] = norm
            elif existing != norm:
                self.entity_aliases[last] = "__ambiguous__"
        return norm

    def add_fact(
        self,
        *,
        entity: str,
        metric: str,
        value: float | None,
        scenario: str,
        source: str,
        unit: str,
        game_date: str | None = None,
        stat: str | None = None,
    ) -> None:
        if value is None or isinstance(value, bool):
            return
        try:
            fval = float(value)
        except (TypeError, ValueError):
            return
        self.facts.append(
            NumericFact(
                entity=entity,
                metric=metric,
                value=fval,
                scenario=scenario,
                source=source,
                unit=unit,
                game_date=game_date,
                stat=stat,
            )
        )

    def match_facts(
        self,
        *,
        metric: str,
        value: float,
        tolerance: float,
        entity: str | None = None,
        stat: str | None = None,
    ) -> bool:
        candidates = [f for f in self.facts if f.metric == metric]
        if entity is not None and entity in self.entities:
            candidates = [f for f in candidates if f.entity == entity]
        if stat is not None:
            stat_scoped = [f for f in candidates if f.stat == stat or f.stat is None]
            candidates = stat_scoped
        return any(abs(value - f.value) <= tolerance for f in candidates)


def _parse_hit_rate_str(raw: str | None) -> tuple[int | None, int | None, float | None]:
    if not raw:
        return None, None, None
    m = re.search(r"(\d+)\s*/\s*(\d+)\s*\((\d+(?:\.\d+)?)%\)", str(raw))
    if not m:
        return None, None, None
    return int(m.group(1)), int(m.group(2)), float(m.group(3))


def extract_tool_evidence(tool_records: list[dict[str, Any]]) -> ChatToolEvidence:
    """Build a contextualized ChatToolEvidence registry from structured tool outputs."""
    ev = ChatToolEvidence()

    for rec in tool_records:
        tool_name = str(rec.get("tool") or "unknown")
        payload = rec.get("payload")
        if not isinstance(payload, dict):
            ev.tool_errors.append({"tool": tool_name, "error": "Respuesta inválida de herramienta."})
            continue

        if payload.get("error"):
            ev.tool_errors.append({"tool": tool_name, "error": str(payload["error"])})
            ev.tool_outputs.append({"tool": tool_name, "ok": False, "payload": payload})
            continue

        ev.tool_outputs.append({"tool": tool_name, "ok": True, "payload": payload})

        if tool_name == "simulate_player_what_if":
            player_name = str(payload.get("player_name") or "")
            ent = ev.register_entity(player_name)
            for out_p in payload.get("teammates_out") or []:
                ev.register_entity(str(out_p))
            for out_p in payload.get("opponents_out") or []:
                ev.register_entity(str(out_p))

            base_p = payload.get("base_projection") or {}
            scen_p = payload.get("scenario_projection") or {}
            deltas_p = payload.get("deltas") or {}
            for k in ALL_STAT_KEYS:
                if k in base_p:
                    ev.add_fact(entity=ent, metric=k, value=base_p[k], scenario="base", source=tool_name, unit="stat")
                if k in scen_p:
                    ev.add_fact(entity=ent, metric=k, value=scen_p[k], scenario="scenario", source=tool_name, unit="stat")
                if k in deltas_p:
                    dval = float(deltas_p[k])
                    ev.add_fact(entity=ent, metric=k, value=dval, scenario="delta", source=tool_name, unit="stat")
                    ev.add_fact(entity=ent, metric=k, value=abs(dval), scenario="delta_abs", source=tool_name, unit="stat")

            od = payload.get("opponent_defense")
            if isinstance(od, dict):
                ev.add_fact(entity=ent, metric="pts", value=od.get("pts_allowed_10"), scenario="opponent_defense", source=tool_name, unit="stat")
                ev.add_fact(entity=ent, metric="pts", value=od.get("def_rating_10"), scenario="opponent_defense", source=tool_name, unit="stat")
                ev.add_fact(entity=ent, metric="pts", value=od.get("dvp_pts_10"), scenario="opponent_defense", source=tool_name, unit="stat")
                ev.add_fact(entity=ent, metric="reb", value=od.get("reb_allowed_10"), scenario="opponent_defense", source=tool_name, unit="stat")
                ev.add_fact(entity=ent, metric="ast", value=od.get("ast_allowed_10"), scenario="opponent_defense", source=tool_name, unit="stat")
                ev.add_fact(entity=ent, metric="tov", value=od.get("tov_forced_10"), scenario="opponent_defense", source=tool_name, unit="stat")
                ev.add_fact(entity=ent, metric="fga", value=od.get("fg3a_allowed_10"), scenario="opponent_defense", source=tool_name, unit="stat")
                ev.add_fact(entity=ent, metric="min", value=od.get("opp_missing_minutes"), scenario="opponent_defense", source=tool_name, unit="stat")
                ev.add_fact(entity=ent, metric="stl", value=od.get("opp_missing_def_stocks"), scenario="opponent_defense", source=tool_name, unit="stat")
                ev.add_fact(entity=ent, metric="blk", value=od.get("opp_missing_def_stocks"), scenario="opponent_defense", source=tool_name, unit="stat")

            wowy = payload.get("wowy_context")
            if isinstance(wowy, dict):
                for key, m_name in (
                    ("raw_delta_min", "min"),
                    ("shrunk_delta_min", "min"),
                    ("raw_delta_pts", "pts"),
                    ("shrunk_delta_pts_p36", "pts"),
                    ("raw_delta_reb", "reb"),
                    ("raw_delta_ast", "ast"),
                ):
                    if wowy.get(key) is not None:
                        val = float(wowy[key])
                        ev.add_fact(entity=ent, metric=m_name, value=val, scenario="wowy", source=tool_name, unit="stat")
                        ev.add_fact(entity=ent, metric=m_name, value=abs(val), scenario="wowy_abs", source=tool_name, unit="stat")
                ev.add_fact(entity=ent, metric="sample_size", value=wowy.get("sample_games_without"), scenario="wowy", source=tool_name, unit="games")
                ev.add_fact(entity=ent, metric="sample_size", value=wowy.get("sample_games_with"), scenario="wowy", source=tool_name, unit="games")

        elif tool_name == "get_top_props_today":
            gdate = str(payload.get("game_date") or "") or None
            ev.add_fact(entity="board", metric="sample_size", value=payload.get("total_props_available"), scenario="prop_board", source=tool_name, unit="games", game_date=gdate)
            for item in payload.get("top_props") or []:
                ent = ev.register_entity(str(item.get("player") or ""))
                stat = str(item.get("stat") or "").lower()
                ev.add_fact(entity=ent, metric="line", value=item.get("line"), scenario="prop_board", source=tool_name, unit="stat", game_date=gdate, stat=stat)
                ev.add_fact(entity=ent, metric=stat, value=item.get("line"), scenario="market_line", source=tool_name, unit="stat", game_date=gdate, stat=stat)
                ev.add_fact(entity=ent, metric=stat, value=item.get("ml_proj"), scenario="prop_board_ml", source=tool_name, unit="stat", game_date=gdate, stat=stat)
                if item.get("ml_edge") is not None:
                    edge_v = float(item["ml_edge"])
                    ev.add_fact(entity=ent, metric="edge", value=edge_v, scenario="prop_board", source=tool_name, unit="stat", game_date=gdate, stat=stat)
                    ev.add_fact(entity=ent, metric="edge", value=abs(edge_v), scenario="prop_board", source=tool_name, unit="stat", game_date=gdate, stat=stat)
                    ev.add_fact(entity=ent, metric=stat, value=edge_v, scenario="edge", source=tool_name, unit="stat", game_date=gdate, stat=stat)
                    ev.add_fact(entity=ent, metric=stat, value=abs(edge_v), scenario="edge", source=tool_name, unit="stat", game_date=gdate, stat=stat)
                ev.add_fact(entity=ent, metric="odds", value=item.get("odds"), scenario="prop_board", source=tool_name, unit="decimal_odds", game_date=gdate, stat=stat)
                ev.add_fact(entity=ent, metric="conviction", value=item.get("conviction"), scenario="prop_board", source=tool_name, unit="score", game_date=gdate, stat=stat)
                for w_key in ("l5", "l10", "l20"):
                    hits, total, pct = _parse_hit_rate_str(item.get(w_key))
                    if pct is not None:
                        ev.add_fact(entity=ent, metric="hit_rate", value=pct, scenario=f"prop_board_{w_key}", source=tool_name, unit="pct", game_date=gdate, stat=stat)
                    if total is not None:
                        ev.add_fact(entity=ent, metric="sample_size", value=total, scenario=f"prop_board_{w_key}", source=tool_name, unit="games", game_date=gdate, stat=stat)
                    if hits is not None:
                        ev.add_fact(entity=ent, metric="sample_size", value=hits, scenario=f"prop_board_{w_key}", source=tool_name, unit="games", game_date=gdate, stat=stat)

        elif tool_name == "recommend_parlay":
            gdate = str(payload.get("game_date") or "") or None
            for p in payload.get("parlays") or []:
                ev.add_fact(entity="parlay", metric="odds", value=p.get("combined_odds"), scenario="theoretical_parlay", source=tool_name, unit="decimal_odds", game_date=gdate)
                for leg in p.get("legs") or []:
                    ent = ev.register_entity(str(leg.get("player_name") or ""))
                    stat = str(leg.get("stat") or "").lower()
                    ev.add_fact(entity=ent, metric="line", value=leg.get("line"), scenario="parlay_leg", source=tool_name, unit="stat", game_date=gdate, stat=stat)
                    ev.add_fact(entity=ent, metric=stat, value=leg.get("line"), scenario="market_line", source=tool_name, unit="stat", game_date=gdate, stat=stat)
                    ev.add_fact(entity=ent, metric="odds", value=leg.get("odds_decimal"), scenario="parlay_leg", source=tool_name, unit="decimal_odds", game_date=gdate, stat=stat)
                    ev.add_fact(entity=ent, metric=stat, value=leg.get("ml_projection"), scenario="parlay_leg_ml", source=tool_name, unit="stat", game_date=gdate, stat=stat)
                    ev.add_fact(entity=ent, metric="hit_rate", value=leg.get("l10_pct"), scenario="parlay_leg_l10", source=tool_name, unit="pct", game_date=gdate, stat=stat)
                    ev.add_fact(entity=ent, metric="conviction", value=leg.get("conviction_score"), scenario="parlay_leg", source=tool_name, unit="score", game_date=gdate, stat=stat)

        elif tool_name == "get_win_rate_performance":
            def _ingest_perf_bucket(
                bucket: Any,
                scenario_label: str,
                source_name: str = tool_name,
            ) -> None:
                if not isinstance(bucket, dict):
                    return
                ev.add_fact(entity="portfolio", metric="win_rate", value=bucket.get("win_rate_pct"), scenario=scenario_label, source=source_name, unit="pct")
                ev.add_fact(entity="portfolio", metric="roi", value=bucket.get("roi_pct"), scenario=scenario_label, source=source_name, unit="pct")
                ev.add_fact(entity="portfolio", metric="yield", value=bucket.get("yield_pct"), scenario=scenario_label, source=source_name, unit="pct")
                ev.add_fact(entity="portfolio", metric="net_units", value=bucket.get("net_units"), scenario=scenario_label, source=source_name, unit="units")
                ev.add_fact(entity="portfolio", metric="odds", value=bucket.get("avg_odds"), scenario=scenario_label, source=source_name, unit="decimal_odds")
                for k in ("total", "wins", "losses", "pushes", "voids", "pending"):
                    ev.add_fact(entity="portfolio", metric="sample_size", value=bucket.get(k), scenario=scenario_label, source=source_name, unit="games")

            _ingest_perf_bucket(payload.get("singles_overall"), "paper_trading_singles")
            _ingest_perf_bucket(payload.get("parlays_overall"), "paper_trading_parlays")
            for b in payload.get("singles_by_stat") or []:
                _ingest_perf_bucket(b, "paper_trading_by_stat")
            for b in payload.get("singles_by_edge") or []:
                _ingest_perf_bucket(b, "paper_trading_by_edge")
            for b in payload.get("singles_by_date") or []:
                _ingest_perf_bucket(b, "paper_trading_by_date")

        elif tool_name == "get_today_slate_and_injuries":
            gdate = str(payload.get("game_date") or "") or None
            games = payload.get("games") or []
            ev.add_fact(entity="slate", metric="sample_size", value=len(games), scenario="slate", source=tool_name, unit="games", game_date=gdate)
            for inj_list in (payload.get("injuries") or {}).values():
                for rec_inj in inj_list or []:
                    if isinstance(rec_inj, dict) and rec_inj.get("player_name"):
                        ev.register_entity(str(rec_inj["player_name"]))

    return ev


# Regexes for contextual claim extraction in chat replies
_ODDS_PATTERN = re.compile(
    r"(?:\b(?:cuota|odds|cuota\s+combinada|cuota\s+te[oó]rica)\s*(?:de|:|objetivo)?\s*x?(?P<o1>\d+(?:\.\d+)?))"
    r"|(?:@\s*(?P<o2>\d+\.\d+))"
    r"|(?:\bx(?P<o3>\d+\.\d{1,2})\b)",
    flags=re.IGNORECASE,
)
_LINE_PATTERN = re.compile(
    r"\b(?:over|under|l[ií]nea)\s*(?:de|:)?\s*(?P<line>\d+(?:\.\d+)?)(?:\s*(?P<stat>pts|puntos|reb|rebotes|ast|asistencias|pra|pr|pa|ra|min|stl|blk|tov|fg3m))?\b",
    flags=re.IGNORECASE,
)
_METRIC_FILLER = r"(?:\s+(?:actual|hist[oó]rico|hist[oó]rica|total|acumulado|acumulada|real|reciente|de|del|es|en|fue|est[aá]))*"
_ROI_PATTERN = re.compile(
    rf"\broi{_METRIC_FILLER}\s*[:=]?\s*(?P<sign>[+-])?\s*(?P<val>\d+(?:\.\d+)?)\s*%",
    flags=re.IGNORECASE,
)
_YIELD_PATTERN = re.compile(
    rf"\byield{_METRIC_FILLER}\s*[:=]?\s*(?P<sign>[+-])?\s*(?P<val>\d+(?:\.\d+)?)\s*%",
    flags=re.IGNORECASE,
)
_WIN_RATE_PATTERN = re.compile(
    rf"\b(?:win\s*rate|wr){_METRIC_FILLER}\s*[:=]?\s*(?P<val>\d+(?:\.\d+)?)\s*%",
    flags=re.IGNORECASE,
)
_HIT_RATE_PATTERN = re.compile(
    rf"\b(?:hit\s*rate|l5|l10|l20){_METRIC_FILLER}\s*[:=]?\s*(?:\d+\s*/\s*\d+\s*\(?)?(?P<val>\d+(?:\.\d+)?)\s*%",
    flags=re.IGNORECASE,
)
_UNITS_PATTERN = re.compile(
    r"(?P<sign>[+-])?\s*(?P<val>\d+(?:\.\d+)?)\s*(?:u\b|unidades\b)",
    flags=re.IGNORECASE,
)
_RATE_DENOM_RE = re.compile(r"\b(?:por|per|/)\s*$", flags=re.IGNORECASE)

_UNSUPPORTED_PROBABILITY_PATTERN = re.compile(
    r"\b(?:probabilidad conjunta|ev(?:\s+estimado)?|valor esperado)"
    r"\s*(?:de|es(?: de)?|:|=)?\s*[+-]?\d"
    r"|\bprobabilidad(?:\s+(?:estimada|de acierto))?"
    r"\s*(?:de|es(?: de)?|:|=)?\s*\d+(?:[.,]\d+)?\s*(?:%|por ciento)"
    r"|\b\d+(?:[.,]\d+)?\s*(?:%|por ciento)\s+de\s+(?:probabilidad|ev)\b",
    flags=re.IGNORECASE,
)

# Statistical honesty patterns (Section 14)
_HONESTY_RULES: list[tuple[re.Pattern[str], str]] = [
    (
        re.compile(
            r"(?:hit\s*rate|conviction|l10|l5|l20).{0,55}probabilidad\s+calibrada"
            r"|probabilidad\s+calibrada.{0,55}(?:hit\s*rate|conviction|l10|l5|l20)"
            r"|\bprobabilidad\s+calibrada\b",
            flags=re.IGNORECASE,
        ),
        "Honestidad estadística: no se puede presentar Hit Rate, Conviction Score ni estimaciones heurísticas como probabilidad calibrada.",
    ),
    (
        re.compile(
            r"(?:garantiza|garant[ií]a|asegura|seguro).{0,45}(?:roi|ganancia|rentabilidad|beneficio|retorno)",
            flags=re.IGNORECASE,
        ),
        "Honestidad estadística: no se puede presentar el ROI histórico o simulado como garantía de rendimiento futuro.",
    ),
    (
        re.compile(
            r"cuota\s+(?:real|oficial)\s+(?:de\s+)?(?:casa\s+de\s+apuestas|bookmaker|sgp)",
            flags=re.IGNORECASE,
        ),
        "Honestidad estadística: las cuotas combinadas del constructor son cuotas teóricas multiplicadas, no cuotas oficiales SGP de una casa de apuestas.",
    ),
]


def _resolve_clause_entity(clause: str, pos: int, ev: ChatToolEvidence) -> str | None:
    """Identify which known player entity in `ev` is being discussed at character offset `pos`."""
    clause_norm = _norm_text(clause[:pos])
    best_ent: str | None = None
    best_idx = -1
    for alias, target_ent in ev.entity_aliases.items():
        if target_ent == "__ambiguous__" or len(alias) < 3:
            continue
        idx = clause_norm.rfind(alias)
        if idx > best_idx:
            best_idx = idx
            best_ent = target_ent
    if best_ent is not None:
        return best_ent

    # Fallback: check full clause if entity appears after the number (e.g. "25.2 PTS para Jamal Murray")
    full_norm = _norm_text(clause)
    found = {
        target_ent
        for alias, target_ent in ev.entity_aliases.items()
        if target_ent != "__ambiguous__" and len(alias) >= 3 and alias in full_norm
    }
    if len(found) == 1:
        return next(iter(found))

    # If only 1 player exists across the entire evidence registry, scope to that player
    if len(ev.entities) == 1:
        return next(iter(ev.entities))
    return None


def verify_chat_reply(
    text: str,
    evidence: ChatToolEvidence,
    tolerance: float = 0.25,
) -> tuple[bool, list[str]]:
    """Verify all numeric and statistical-honesty claims in a chat reply against tool evidence."""
    errors: list[str] = []
    if not text or not text.strip():
        return False, ["La respuesta generada está vacía."]

    # 1. Statistical honesty checks (apply even when numbers match)
    for pattern, err_msg in _HONESTY_RULES:
        if pattern.search(text):
            errors.append(err_msg)

    if _UNSUPPORTED_PROBABILITY_PATTERN.search(re.sub(r"[*_`]", "", text)):
        errors.append("Probabilidades y EV: usá las métricas observadas por separado sin estimar estos valores.")

    # 2. Split into lines / sentences to preserve entity context
    clauses = [c.strip() for c in re.split(r"\n+|(?<=[.!?])\s+", text) if c.strip()]
    last_entity: str | None = None

    for clause in clauses:
        # Update active entity if this clause names exactly one known player
        clause_norm = _norm_text(clause)
        mentioned = {
            target_ent
            for alias, target_ent in evidence.entity_aliases.items()
            if target_ent != "__ambiguous__" and len(alias) >= 3 and alias in clause_norm
        }
        if len(mentioned) == 1:
            last_entity = next(iter(mentioned))

        # 2a. Stat-anchored numbers (PTS, REB, AST, MIN, PRA, etc.)
        for m in STAT_PATTERN.finditer(clause):
            raw_stat = (m.group("stat1") or m.group("stat2") or "").lower()
            raw_num = m.group("num1") or m.group("num2")
            sign = m.group("sign1") or m.group("sign2") or ""
            if not raw_num or raw_stat not in STAT_NORMALIZE:
                continue
            stat = STAT_NORMALIZE[raw_stat]
            val = float(f"{sign}{raw_num}")

            # Ignore "por 36 min" rate denominators
            prefix = clause[max(0, m.start() - 12) : m.start()]
            if stat == "min" and abs(val - 36.0) < 0.01 and _RATE_DENOM_RE.search(prefix):
                continue

            ent = _resolve_clause_entity(clause, m.start(), evidence) or last_entity
            if not evidence.match_facts(metric=stat, value=val, tolerance=tolerance, entity=ent):
                ent_label = evidence.entities.get(ent, ent) if ent else "entidad"
                errors.append(
                    f"Cifra no verificada para {stat.upper()} ({ent_label}): '{sign}{raw_num}' "
                    f"no coincide con los resultados de las herramientas."
                )

        # 2b. Market lines (OVER/UNDER/línea X.X)
        for m in _LINE_PATTERN.finditer(clause):
            line_val = float(m.group("line"))
            raw_st = (m.group("stat") or "").lower()
            stat_key = STAT_NORMALIZE.get(raw_st) if raw_st else None
            ent = _resolve_clause_entity(clause, m.start(), evidence) or last_entity
            if not evidence.match_facts(metric="line", value=line_val, tolerance=0.1, entity=ent, stat=stat_key):
                errors.append(
                    f"Línea de mercado no verificada: '{m.group(0).strip()}' no aparece en los datos reales."
                )

        # 2c. Odds / Cuotas
        for m in _ODDS_PATTERN.finditer(clause):
            raw_o = m.group("o1") or m.group("o2") or m.group("o3")
            if not raw_o:
                continue
            odds_val = float(raw_o)
            # Check either entity-scoped odds or parlay combined odds
            ent = _resolve_clause_entity(clause, m.start(), evidence) or last_entity
            matched = evidence.match_facts(metric="odds", value=odds_val, tolerance=0.05, entity=ent)
            if not matched:
                matched = evidence.match_facts(metric="odds", value=odds_val, tolerance=0.05, entity="parlay")
            if not matched and ent is None:
                matched = evidence.match_facts(metric="odds", value=odds_val, tolerance=0.05)
            if not matched:
                errors.append(
                    f"Cuota no verificada: '{m.group(0).strip()}' no coincide con las cuotas de las herramientas."
                )

        # 2d. Paper Trading metrics (strictly separated: ROI vs Yield vs Win Rate vs Units)
        for m in _ROI_PATTERN.finditer(clause):
            val = float(f"{m.group('sign') or ''}{m.group('val')}")
            if not evidence.match_facts(metric="roi", value=val, tolerance=0.2):
                errors.append(
                    f"ROI no verificado: '{m.group(0).strip()}' no coincide con el ROI real (no confundir con Yield ni Win Rate)."
                )

        for m in _YIELD_PATTERN.finditer(clause):
            val = float(f"{m.group('sign') or ''}{m.group('val')}")
            if not evidence.match_facts(metric="yield", value=val, tolerance=0.2):
                errors.append(
                    f"Yield no verificado: '{m.group(0).strip()}' no coincide con el Yield real (no confundir con ROI)."
                )

        for m in _WIN_RATE_PATTERN.finditer(clause):
            val = float(m.group("val"))
            if not evidence.match_facts(metric="win_rate", value=val, tolerance=0.2):
                errors.append(
                    f"Win Rate no verificado: '{m.group(0).strip()}' no coincide con el historial real."
                )

        for m in _HIT_RATE_PATTERN.finditer(clause):
            val = float(m.group("val"))
            ent = _resolve_clause_entity(clause, m.start(), evidence) or last_entity
            if not evidence.match_facts(metric="hit_rate", value=val, tolerance=0.5, entity=ent):
                errors.append(
                    f"Hit Rate no verificado: '{m.group(0).strip()}' no coincide con la frecuencia histórica de las herramientas."
                )

        for m in _UNITS_PATTERN.finditer(clause):
            val = float(f"{m.group('sign') or ''}{m.group('val')}")
            if not evidence.match_facts(metric="net_units", value=val, tolerance=0.15):
                errors.append(
                    f"Unidades netas no verificadas: '{m.group(0).strip()}' no coincide con el historial real."
                )

    return len(errors) == 0, errors


def render_deterministic_chat_fallback(
    evidence: ChatToolEvidence,
    *,
    reason: str | None = None,
) -> str:
    """Render a concise, 100% tool-grounded Spanish summary without any LLM hallucination risk."""
    sections: list[str] = []

    if reason:
        sections.append(f"_{reason}_")

    for rec in evidence.tool_outputs:
        tool = rec["tool"]
        payload = rec["payload"]
        if not rec["ok"]:
            err = payload.get("error") or "Error desconocido."
            candidates = payload.get("candidates")
            line = f"- **No se pudo recuperar información ({tool}):** {err}"
            if candidates:
                line += f" Candidatos: {', '.join(str(c) for c in candidates)}."
            sections.append(line)
            continue

        if tool == "simulate_player_what_if":
            p_name = payload.get("player_name", "Jugador")
            tm = payload.get("team", "")
            opp = payload.get("opponent", "AVG")
            loc = "Local" if payload.get("is_home") else "Visitante"
            b2b = " · B2B" if payload.get("is_back_to_back") else ""
            sp = payload.get("scenario_projection") or {}
            dl = payload.get("deltas") or {}
            parts = [
                (
                    f"**{p_name} ({tm} vs {opp}, {loc}{b2b}) — Proyección puntual ML:** "
                    f"{sp.get('pts', 0):.1f} PTS ({dl.get('pts', 0):+.1f}), "
                    f"{sp.get('reb', 0):.1f} REB ({dl.get('reb', 0):+.1f}), "
                    f"{sp.get('ast', 0):.1f} AST ({dl.get('ast', 0):+.1f}), "
                    f"{sp.get('pra', 0):.1f} PRA ({dl.get('pra', 0):+.1f}), "
                    f"{sp.get('min', 0):.1f} MIN ({dl.get('min', 0):+.1f})."
                )
            ]
            if payload.get("teammates_out"):
                parts.append(f"Bajas propias: {', '.join(payload['teammates_out'])}.")
            if payload.get("opponents_out"):
                parts.append(f"Bajas del rival: {', '.join(payload['opponents_out'])}.")
            if payload.get("unrelated_players_notes"):
                parts.extend(str(n) for n in payload["unrelated_players_notes"])
            sections.append(" ".join(parts))

        elif tool == "get_top_props_today":
            top = payload.get("top_props") or []
            gdate = payload.get("game_date") or "hoy"
            if not top:
                sections.append(f"**Props Board ({gdate}):** no hay picks disponibles con esos filtros.")
            else:
                lines = [f"**Top Props ({gdate}) — datos del tablero (Conviction Score heurístico, no probabilidad calibrada):**"]
                for it in top[:5]:
                    odds_tag = "cuota estimada" if it.get("odds_source") == "ESTIMATED" else "cuota observada"
                    lines.append(
                        f"- {it['player']} ({it['team']} vs {it['opp']}): {it['side']} {it['line']} {it['stat']} "
                        f"@{float(it['odds']):.2f} ({odds_tag}) · ML {float(it['ml_proj']):.1f} · Hit Rate L10 {it['l10']}"
                    )
                sections.append("\n".join(lines))

        elif tool == "recommend_parlay":
            parlays = payload.get("parlays") or []
            if not parlays:
                sections.append("**Combinadas:** no se encontraron combinaciones válidas con esos criterios.")
            else:
                p0 = parlays[0]
                leg_sources = {
                    "BOOKMAKER": "cuota observada",
                    "ESTIMATED_FALLBACK": "cuota estimada",
                }
                legs_txt = ", ".join(
                    f"{lg['player_name']} {lg['side']} {lg['line']} {str(lg['stat']).upper()} "
                    f"(@{float(lg['odds_decimal']):.2f}, {leg_sources.get(lg.get('odds_source'), 'origen desconocido')})"
                    for lg in (p0.get("legs") or [])
                )
                sections.append(
                    f"**Combinada sugerida · cuota teórica x{float(p0['combined_odds']):.2f}.** {legs_txt}. "
                    "La cuota resulta de multiplicar los precios individuales. "
                    "La probabilidad conjunta y el EV no están disponibles."
                )

        elif tool == "get_today_slate_and_injuries":
            games = payload.get("games") or []
            gdate = payload.get("game_date") or "hoy"
            matchups = ", ".join(str(g.get("matchup")) for g in games[:8]) or "sin partidos programados"
            sections.append(f"**Cartelera ({gdate}):** {len(games)} partidos ({matchups}).")

        elif tool == "get_win_rate_performance":
            ov = payload.get("singles_overall") or {}
            wr = f"{float(ov['win_rate_pct']):.1f}%" if ov.get("win_rate_pct") is not None else "N/D"
            roi = f"{float(ov['roi_pct']):+.1f}%" if ov.get("roi_pct") is not None else "N/D"
            yld = f"{float(ov['yield_pct']):+.1f}%" if ov.get("yield_pct") is not None else "N/D"
            units = f"{float(ov.get('net_units', 0.0)):+.2f}u"
            sections.append(
                f"**Historial de Paper Trading (no garantiza rendimiento futuro):** "
                f"Record {ov.get('wins', 0)}-{ov.get('losses', 0)} · Win Rate {wr} · ROI {roi} · Yield {yld} · {units}."
            )

    if not sections:
        return (
            "No pude recuperar datos verificables para responder esta consulta en este momento. "
            "Probá especificar el jugador, equipo o mercado que querés analizar."
        )

    return "\n\n".join(sections)
