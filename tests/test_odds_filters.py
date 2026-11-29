"""Unit tests for OddsService auto-tracking filter rules."""

from __future__ import annotations

from nba_stats.api.odds import AUTO_TRACK_EXCLUDED_STATS, DEFAULT_MIN_EDGE_BY_STAT


def test_auto_track_excludes_fg3m_and_blk() -> None:
    assert "fg3m" in AUTO_TRACK_EXCLUDED_STATS
    assert "blk" in AUTO_TRACK_EXCLUDED_STATS
    assert "pts" not in AUTO_TRACK_EXCLUDED_STATS
    assert "ast" not in AUTO_TRACK_EXCLUDED_STATS


def test_combo_edge_thresholds_are_stricter() -> None:
    assert DEFAULT_MIN_EDGE_BY_STAT["pra"] == 3.5
    assert DEFAULT_MIN_EDGE_BY_STAT["pa"] == 2.8
    assert DEFAULT_MIN_EDGE_BY_STAT["pr"] == 2.5
    assert DEFAULT_MIN_EDGE_BY_STAT["pts"] == 1.8
    assert DEFAULT_MIN_EDGE_BY_STAT["ast"] == 1.0
