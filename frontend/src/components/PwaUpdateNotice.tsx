import { useEffect, useRef, useState } from "react";

export function PwaUpdateNotice() {
  const waitingWorker = useRef<ServiceWorker | null>(null);
  const reloadRequested = useRef(false);
  const [updateReady, setUpdateReady] = useState(false);

  useEffect(() => {
    if (!import.meta.env.PROD || !("serviceWorker" in navigator)) return;

    const workers = navigator.serviceWorker;
    let controller = workers.controller;
    let registration: ServiceWorkerRegistration | undefined;
    let installing: ServiceWorker | null = null;
    let disposed = false;

    function showWaitingUpdate() {
      const waiting = registration?.waiting;
      if (waiting && registration?.active) {
        waitingWorker.current = waiting;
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
      waitingWorker.current = null;
      if (reloadRequested.current) window.location.reload();
      else setUpdateReady(true);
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
      workers.removeEventListener("controllerchange", onControllerChange);
      document.removeEventListener("visibilitychange", checkForUpdate);
      registration?.removeEventListener("updatefound", watchInstallation);
      installing?.removeEventListener("statechange", showWaitingUpdate);
    };
  }, []);

  if (!updateReady) return null;

  function update() {
    const waiting = waitingWorker.current;
    if (waiting?.state === "installed") {
      reloadRequested.current = true;
      waiting.postMessage({ type: "SKIP_WAITING" });
    } else {
      window.location.reload();
    }
  }

  return (
    <aside role="status" className="fixed inset-x-3 bottom-4 z-[200] mx-auto flex max-w-lg flex-wrap items-center justify-between gap-3 rounded-lg border border-amber-500/40 bg-[var(--bg-panel)] p-3 text-sm shadow-lg">
      <span>Hay una nueva versión de NBA Stats.</span>
      <button type="button" onClick={update} className="rounded-md bg-amber-400 px-3 py-2 font-semibold text-slate-950">
        Actualizar y recargar
      </button>
    </aside>
  );
}
