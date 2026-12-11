"""Read LudoProps quotes or compare them with a Betano market HTML capture."""

import argparse
import json
import re
import unicodedata
from datetime import UTC, datetime
from decimal import Decimal
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urlencode
from urllib.request import urlopen

MARKETS = {
    "puntos": "pts",
    "rebotes": "reb",
    "asistencias": "ast",
    "puntos + rebotes + asistencias": "pra",
    "puntos + rebotes": "pr",
    "puntos + asistencias": "pa",
    "rebotes + asistencias": "ra",
}
SELECTION = re.compile(
    r"Bet on (Más de |Menos(?: de)? )?(\d+(?:[.,]\d+)?)(\+)? with odds (\d+(?:[.,]\d+)?)\."
)
VOID_TAGS = {
    "area",
    "base",
    "br",
    "col",
    "embed",
    "hr",
    "img",
    "input",
    "link",
    "meta",
    "param",
    "source",
    "track",
    "wbr",
}


def normalized(value):
    value = unicodedata.normalize("NFKD", value.lower())
    return " ".join("".join(c for c in value if not unicodedata.combining(c)).split())


class BetanoMarkets(HTMLParser):
    def __init__(self):
        super().__init__()
        self.market = None
        self.player = None
        self.capture = None
        self.quotes = []

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        marker = attrs.get("data-qa") or ""
        if marker.startswith("market-type-id-") or marker == "player-name-in-table":
            kind = "market" if marker.startswith("market-type-id-") else "player"
            self.capture = (kind, [], [tag])
        elif self.capture and tag not in VOID_TAGS:
            self.capture[2].append(tag)

        if marker != "event-selection" or self.market is None or not self.player:
            return
        match = SELECTION.fullmatch(attrs.get("aria-label") or "")
        if match is None or "disabled" in attrs or attrs.get("aria-disabled") == "true":
            return
        side, raw_line, milestone, raw_odds = match.groups()
        if bool(side) == bool(milestone):
            return
        line = Decimal(raw_line.replace(",", "."))
        side = "under" if side and side.startswith("Menos") else "over"
        if milestone:
            line -= Decimal("0.5")
        odds = Decimal(raw_odds.replace(",", "."))
        if line > 0 and odds > 1:
            self.quotes.append((self.player, self.market, line, side, odds))

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        if tag not in VOID_TAGS:
            self.handle_endtag(tag)

    def handle_data(self, data):
        if self.capture:
            self.capture[1].append(data)

    def handle_endtag(self, tag):
        if not self.capture or tag not in self.capture[2]:
            return
        kind, content, stack = self.capture
        while stack.pop() != tag:
            pass
        if stack:
            return
        self.capture = None
        label = " ".join(" ".join(content).split())
        if kind == "player":
            self.player = label
        else:
            self.player = None
            self.market = MARKETS.get(normalized(label).removesuffix(" mas/menos"))


def fetch(endpoint, **params):
    url = f"https://ludoprops.com/api/{endpoint}?{urlencode(params)}"
    with urlopen(url, timeout=10) as response:
        return json.load(response, parse_float=Decimal)


def ficha(player_id, market, game_id):
    data = fetch("ficha", id=player_id, prop=market)
    if data.get("jugador", {}).get("id") != player_id:
        return None, "player_unmatched"
    if (data.get("proximo") or {}).get("game_id") != game_id:
        return None, "fixture_unmatched"
    if data.get("estado", {}).get("prop") != market or data["estado"].get("periodo") != "J":
        return None, "market_unmatched"
    return data, None


def main_quote(data):
    quote = data.get("casa") if data else None
    if not isinstance(quote, dict):
        return None
    for key, minimum in (("linea", 0), ("mas", 1), ("menos", 1)):
        value = quote.get(key)
        if type(value) not in (int, Decimal) or not Decimal(value).is_finite():
            return None
        if value <= minimum:
            return None
    return {key: quote[key] for key in ("linea", "mas", "menos")}


def collect(game, market, player_id):
    tipoff = datetime.fromisoformat(game["fecha_utc"])
    if game["estado"] != 1 or datetime.now(UTC) >= tipoff:
        raise ValueError("The game is outside the pregame window")
    players = [
        player
        for team in (game["local"], game["visita"])
        for player in team["jugadores"]
        if player_id is None or player["id"] == player_id
    ]
    if not players:
        raise ValueError("The selected player does not appear in the game roster")
    results = []
    for player in players:
        if datetime.now(UTC) >= tipoff:
            break
        data, status = ficha(player["id"], market, game["game_id"])
        received = datetime.now(UTC)
        if received >= tipoff:
            break
        quote = main_quote(data)
        results.append(
            {
                "player": player["nombre"],
                "player_id": player["id"],
                "market": market,
                "received_at_utc": received.isoformat(),
                "quote": quote,
                "result": status or ("reported" if quote else "missing"),
            }
        )
    return results


def compare(capture, game):
    players = {}
    for team in (game["local"], game["visita"]):
        for player in team["jugadores"]:
            name = normalized(player["nombre"])
            players.setdefault(name, set()).add(player["id"])

    results = []
    for player, market in sorted({(row[0], row[1]) for row in capture.quotes}):
        ids = players.get(normalized(player), set())
        group = [row for row in capture.quotes if row[:2] == (player, market)]
        if len(ids) != 1:
            results.append({"player": player, "market": market, "result": "player_unmatched"})
            continue
        data, status = ficha(next(iter(ids)), market, game["game_id"])
        if status:
            results.append({"player": player, "market": market, "result": status})
            continue
        prices = {(row["linea"], "over"): row["cuota"] for row in data.get("betano_esc") or []}
        main = main_quote(data)
        if main:
            prices[(main["linea"], "over")] = main["mas"]
            prices[(main["linea"], "under")] = main["menos"]
        for _, _, line, side, betano in sorted(set(group)):
            ludo = prices.get((line, side))
            results.append(
                {
                    "player": player,
                    "market": market,
                    "line": line,
                    "side": side,
                    "betano": betano,
                    "ludoprops": ludo,
                    "result": "missing"
                    if ludo is None
                    else "match"
                    if ludo == betano
                    else "different",
                }
            )

    return results


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--html", type=Path, help="Optional HTML for a head-to-head comparison")
    cli.add_argument("--game-id", required=True, help="Official NBA game ID for both sources")
    cli.add_argument("--market", choices=list(MARKETS.values()), default="pts")
    cli.add_argument("--player-id", type=int, help="Limit the automatic collection to one player")
    args = cli.parse_args()
    game = fetch("partido", id=args.game_id)
    if game.get("game_id") != args.game_id:
        cli.error("LudoProps returned a different NBA game")
    if args.html:
        capture = BetanoMarkets()
        capture.feed(args.html.read_text(encoding="utf-8-sig"))
        capture.close()
        if not capture.quotes:
            cli.error("No supported Betano player selections found in the HTML")
        results = compare(capture, game)
    else:
        try:
            results = collect(game, args.market, args.player_id)
        except ValueError as error:
            cli.error(str(error))
    report = {
        "game_id": args.game_id,
        "tipoff_utc": game["fecha_utc"],
        "checked_at_utc": datetime.now(UTC).isoformat(),
        "source": "ludoprops",
        "results": results,
    }
    print(json.dumps(report, default=str, indent=2))


if __name__ == "__main__":
    main()
