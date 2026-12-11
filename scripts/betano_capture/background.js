importScripts("markets.js");

let databasePromise;

function database() {
  databasePromise ??= new Promise((resolve, reject) => {
    const request = indexedDB.open("nba-stats-betano", 1);
    request.onupgradeneeded = () => {
      request.result.createObjectStore("snapshots", { keyPath: "id", autoIncrement: true });
      request.result.createObjectStore("eventSignatures", { keyPath: "eventId" });
    };
    request.onsuccess = () => resolve(request.result);
    request.onerror = () => {
      databasePromise = undefined;
      reject(request.error);
    };
  });
  return databasePromise;
}

async function persist(snapshot) {
  const db = await database();
  return new Promise((resolve, reject) => {
    const tx = db.transaction(["snapshots", "eventSignatures"], "readwrite");
    const signatures = tx.objectStore("eventSignatures");
    const signature = JSON.stringify(snapshot.selections);
    const previous = signatures.get(snapshot.eventId);
    let id;
    previous.onsuccess = () => {
      const last = previous.result;
      if (last && last.observedAtUtc >= snapshot.observedAtUtc) return;
      if (last?.signature !== signature) {
        const saved = tx.objectStore("snapshots").add(snapshot);
        saved.onsuccess = () => { id = saved.result; };
      }
      signatures.put({ eventId: snapshot.eventId, observedAtUtc: snapshot.observedAtUtc, signature });
    };
    tx.oncomplete = () => resolve(id);
    tx.onabort = () => reject(tx.error);
  });
}

async function readHistory(all) {
  const db = await database();
  return new Promise((resolve, reject) => {
    const store = db.transaction("snapshots", "readonly").objectStore("snapshots");
    if (all) {
      const request = store.getAll();
      request.onsuccess = () => resolve(request.result);
      request.onerror = () => reject(request.error);
      return;
    }
    const count = store.count();
    const last = store.openCursor(null, "prev");
    store.transaction.oncomplete = () => resolve({
      count: count.result,
      latest: last.result?.value,
    });
    store.transaction.onabort = () => reject(store.transaction.error);
  });
}

async function handle(message, sender) {
  if (message.type === "capture") {
    const event = sender.url && BetanoMarkets.parseEventUrl(sender.url);
    const snapshot = message.snapshot;
    if (!event || event.eventId !== snapshot?.eventId ||
        !Array.isArray(snapshot.selections) || !snapshot.selections.length) {
      throw new Error("Captura fuera de una página de partido de Betano");
    }
    const id = await persist({
      ...event,
      observedAtUtc: snapshot.observedAtUtc,
      source: "betano_ar_browser",
      selections: snapshot.selections,
    });
    if (id !== undefined) chrome.runtime.sendMessage({ type: "history-changed" }).catch(() => {});
    return id;
  }
  if (sender.url !== chrome.runtime.getURL("popup.html")) throw new Error("Origen no admitido");
  if (message.type === "summary") return readHistory(false);
  if (message.type === "export") return readHistory(true);
  throw new Error("Mensaje no reconocido");
}

chrome.runtime.onMessage.addListener((message, sender, respond) => {
  handle(message, sender).then(
    (data) => respond({ ok: true, data }),
    (error) => respond({ ok: false, error: error?.message ?? "No se pudo guardar la captura" }),
  );
  return true;
});
