import { useEffect, useRef, useState } from "react";

export function PwaUpdateNotice() {
  const waitingWorker = useRef<ServiceWorker | null>(null);
  const dismissedWorker = useRef<ServiceWorker | null>(null);
  const reloadRequested = useRef(false);
  const reloadTimer = useRef<number | null>(null);
  const [updateReady, setUpdateReady] = useState(false);
  const [updating, setUpdating] = useState(false);
  const [dismissed, setDismissed] = useState(false);

  useEffect(() => {
    if (!import.meta.env.PROD || !("serviceWorker" in navigator)) return;

    const workers = navigator.serviceWorker;
    let controller = workers.controller;
    let registration: ServiceWorkerRegistration | undefined;
    let installing: ServiceWorker | null = null;
    let disposed = false;

    function clearReloadTimer() {
      if (reloadTimer.current !== null) {
        window.clearTimeout(reloadTimer.current);
        reloadTimer.current = null;
      }
    }

    function showWaitingUpdate() {
      const waiting = registration?.waiting;
      if (waiting && registration?.active) {
        waitingWorker.current = waiting;
        if (dismissedWorker.current !== waiting) {
          setDismissed(false);
        }
        setUpdateReady(true);
      }
    }

    function watchInstallation() {
      installing?.removeEventListener("statechange", showWaitingUpdate);
      installing = registration?.installing ?? null;
      installing?.addEventListener("statechange", showWaitingUpdate);
      showWaitingUpdate();
    }

    function onControllerChange() {
      const previous = controller;
      controller = workers.controller;
      if (!previous || !controller) return;
      clearReloadTimer();
      waitingWorker.current = null;
      dismissedWorker.current = null;
      if (reloadRequested.current) window.location.reload();
      else {
        setDismissed(false);
        setUpdateReady(true);
      }
    }

    function checkForUpdate() {
      if (document.visibilityState === "visible") {
        void registration?.update().catch(() => undefined);
        showWaitingUpdate();
      }
    }

    workers.addEventListener("controllerchange", onControllerChange);
    document.addEventListener("visibilitychange", checkForUpdate);
    void workers.register("/sw.js", { updateViaCache: "none" }).then((registered) => {
      if (disposed) return;
      registration = registered;
      registration.addEventListener("updatefound", watchInstallation);
      watchInstallation();
      checkForUpdate();
    }).catch(() => undefined);

    return () => {
      disposed = true;
      clearReloadTimer();
      workers.removeEventListener("controllerchange", onControllerChange);
      document.removeEventListener("visibilitychange", checkForUpdate);
      registration?.removeEventListener("updatefound", watchInstallation);
      installing?.removeEventListener("statechange", showWaitingUpdate);
    };
  }, []);

  if (!updateReady || dismissed) return null;

  function update() {
    if (updating) return;
    setUpdating(true);
    reloadRequested.current = true;

    const waiting = waitingWorker.current;
    if (waiting && (waiting.state === "installed" || waiting.state === "activating")) {
      if (waiting.state === "installed") {
        waiting.postMessage({ type: "SKIP_WAITING" });
      }
      // Fallback if controllerchange is delayed by another open tab/window
      reloadTimer.current = window.setTimeout(() => {
        window.location.reload();
      }, 1800);
    } else {
      window.location.reload();
    }
  }

  function dismiss() {
    if (updating) return;
    dismissedWorker.current = waitingWorker.current;
    setDismissed(true);
  }

  return (
    <aside
      role="status"
      aria-live="polite"
      className="fixed inset-x-3 bottom-[calc(4.5rem+env(safe-area-inset-bottom))] z-[200] mx-auto flex max-w-lg flex-col gap-2.5 rounded-xl border border-amber-500/50 bg-[var(--bg-panel)] p-3.5 text-sm shadow-2xl sm:bottom-4 sm:flex-row sm:items-center sm:justify-between sm:gap-3"
    >
      <div className="flex items-center justify-between gap-2 sm:contents">
        <span>Hay una nueva versión de NBA Stats.</span>
        <button
          type="button"
          onClick={dismiss}
          disabled={updating}
          aria-label="Cerrar aviso"
          className="min-h-8 min-w-8 cursor-pointer touch-manipulation rounded-md px-2 py-1 text-xs font-medium text-[var(--text-muted)] transition-colors hover:bg-[var(--bg-hover)] hover:text-[var(--text-primary)] disabled:cursor-not-allowed disabled:opacity-50 sm:order-3"
        >
          ×
        </button>
      </div>
      <button
        type="button"
        onClick={update}
        disabled={updating}
        className="min-h-11 w-full cursor-pointer touch-manipulation select-none rounded-lg bg-amber-400 px-4 py-2.5 text-center font-semibold text-slate-950 transition-transform hover:bg-amber-300 active:scale-[0.98] active:bg-amber-500 disabled:cursor-wait disabled:opacity-75 sm:order-2 sm:w-auto sm:shrink-0"
      >
        {updating ? "Actualizando..." : "Actualizar y recargar"}
      </button>
    </aside>
  );
}
