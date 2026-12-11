(() => {
  let timer;
  let lastSaved;

  function schedule() {
    if (timer !== undefined) return;
    timer = setTimeout(capture, 700);
  }

  async function capture() {
    timer = undefined;
    const event = BetanoMarkets.parseEventUrl(location.href);
    if (!event) return;
    const selections = BetanoMarkets.readSelections(document);
    if (!selections.length) return;

    // Betano can change the URL before it replaces the market cards.
    if (lastSaved && lastSaved.eventId !== event.eventId) {
      const previousSelectionIds = new Set(lastSaved.selectionIds);
      if (selections.some(({ selectionId }) => previousSelectionIds.has(selectionId))) return;
    }

    const signature = JSON.stringify(selections);
    if (lastSaved?.eventId === event.eventId && lastSaved.signature === signature) return;
    const snapshot = { ...event, observedAtUtc: new Date().toISOString(), selections };
    const saved = { eventId: event.eventId, selectionIds: selections.map((r) => r.selectionId), signature };
    lastSaved = saved;
    try {
      const result = await chrome.runtime.sendMessage({ type: "capture", snapshot });
      if (!result?.ok) throw new Error(result?.error ?? "Storage unavailable");
    } catch (error) {
      if (lastSaved === saved) lastSaved = undefined;
      console.warn("NBA Stats — captura Betano:", error);
    }
  }

  new MutationObserver(schedule).observe(document.documentElement, {
    subtree: true,
    childList: true,
    characterData: true,
    attributes: true,
    attributeFilter: ["aria-label", "aria-disabled", "disabled"],
  });
  addEventListener("pageshow", schedule);
  addEventListener("popstate", schedule);
  schedule();
})();
