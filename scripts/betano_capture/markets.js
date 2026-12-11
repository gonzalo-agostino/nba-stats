const BetanoMarkets = (() => {
  const marketNames = new Map([
    ["puntos", "pts"],
    ["rebotes", "reb"],
    ["asistencias", "ast"],
    ["puntos rebotes asistencias", "pra"],
    ["puntos rebotes", "pr"],
    ["puntos asistencias", "pa"],
    ["rebotes asistencias", "ra"],
  ]);
  const selectionLabel = /^Bet on (?:(M[aá]s de|Menos(?: de)?) )?(\d+(?:[.,]\d+)?)(\+)? with odds (\d+(?:[.,]\d+)?)\.$/iu;
  const marketHeader = '[data-qa^="market-type-id-"]';
  const playerHeader = '[data-qa="player-name-in-table"]';
  const selectionNode = '[data-qa="event-selection"][data-selnid]';

  function parseEventUrl(value) {
    const url = new URL(value);
    if (url.protocol !== "https:" || !["www.betano.bet.ar", "betano.bet.ar"].includes(url.hostname)) {
      return null;
    }
    const match = url.pathname.match(/^\/cuotas-de-partido\/[^/]+\/(\d+)\/?$/);
    return match ? { eventId: match[1], eventUrl: url.origin + url.pathname } : null;
  }

  function parseMarket(label) {
    const name = label.toLowerCase().normalize("NFD").replace(/\p{M}/gu, "")
      .replace(/\s+mas\s*\/\s*menos$/, "")
      .replace(/\s+y\s+|\s*[,/+&-]\s*/g, " ").replace(/\s+/g, " ").trim();
    return marketNames.get(name);
  }

  function parseSelection(node) {
    if (node.hasAttribute("disabled") || node.getAttribute("aria-disabled") === "true") return null;
    const match = node.getAttribute("aria-label")?.match(selectionLabel);
    if (!match) return null;
    const [, side, value, plus, price] = match;
    if (Boolean(side) === Boolean(plus)) return null;
    const line = Number(value.replace(",", "."));
    const oddsDecimal = Number(price.replace(",", "."));
    const selectionId = node.getAttribute("data-selnid");
    if (!/^\d+$/.test(selectionId) || !Number.isFinite(line) || line <= 0 ||
        !Number.isFinite(oddsDecimal) || oddsDecimal <= 1 ||
        (plus && !Number.isInteger(line))) return null;

    return {
      selectionId, line, oddsDecimal,
      side: plus ? "at_least" : side.toLowerCase().startsWith("menos") ? "under" : "over",
    };
  }

  function readSelections(root) {
    const bySelection = new Map();
    const conflictingIds = new Set();

    for (const container of root.querySelectorAll(".table-layout-container")) {
      let market;
      let marketLabel;
      let player;
      for (const node of container.querySelectorAll([marketHeader, playerHeader, selectionNode].join(","))) {
        if (node.closest(".table-layout-container") !== container) continue;
        if (node.matches(marketHeader)) {
          marketLabel = node.textContent.trim();
          market = parseMarket(marketLabel);
          player = undefined;
        } else if (node.matches(playerHeader)) {
          player = node.textContent.replace(/\s+/g, " ").trim();
        } else if (market && player) {
          const selection = parseSelection(node);
          if (!selection) continue;
          const row = { ...selection, market, marketLabel, player };
          const previous = bySelection.get(row.selectionId);
          if (previous && JSON.stringify(previous) !== JSON.stringify(row)) {
            conflictingIds.add(row.selectionId);
          }
          bySelection.set(row.selectionId, row);
        }
      }
    }

    return [...bySelection.values()]
      .filter((row) => !conflictingIds.has(row.selectionId))
      .sort((left, right) => left.selectionId.localeCompare(right.selectionId));
  }

  return { parseEventUrl, readSelections };
})();
