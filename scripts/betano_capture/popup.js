const statusLabel = document.getElementById("status");
const exportButton = document.getElementById("export");
let exporting = false;

async function request(type) {
  const response = await chrome.runtime.sendMessage({ type });
  if (!response?.ok) throw new Error("No se pudo leer el historial local.");
  return response.data;
}

async function refreshSummary() {
  try {
    const { count, latest } = await request("summary");
    const description = count === 1 ? "captura guardada" : "capturas guardadas";
    statusLabel.textContent = count
      ? `${count} ${description}. Última: ${new Date(latest.observedAtUtc).toLocaleString("es-AR")}.`
      : "Abrí un partido de Betano y entrá en un mercado de jugador para iniciar la captura.";
    exportButton.disabled = exporting || count === 0;
  } catch (error) {
    statusLabel.textContent = error.message;
  }
}

chrome.runtime.onMessage.addListener((message) => {
  if (message.type === "history-changed") refreshSummary();
});
refreshSummary();

exportButton.addEventListener("click", async () => {
  exporting = true;
  exportButton.disabled = true;
  try {
    const captures = await request("export");
    const file = new Blob([JSON.stringify({ schemaVersion: 1, captures }, null, 2)], {
      type: "application/json",
    });
    const href = URL.createObjectURL(file);
    const link = document.createElement("a");
    link.href = href;
    link.download = `betano-${new Date().toISOString().replaceAll(":", "-")}.json`;
    link.click();
    setTimeout(() => URL.revokeObjectURL(href), 1000);
  } catch (error) {
    statusLabel.textContent = error.message;
  } finally {
    exporting = false;
    exportButton.disabled = false;
  }
});
