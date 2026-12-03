import { readFileSync, writeFileSync } from "node:fs";
import { resolve } from "node:path";
import ts from "../frontend/node_modules/typescript/lib/typescript.js";

async function runMatrix() {
  const fields = ["estimated_prob_pct", "implied_prob_pct", "ev_pct"];
  const results = [];
  for (const frontend of ["old", "new"]) {
    for (const backend of ["old", "new"]) {
      const { buildParlay, sendChatMessages } = await import(`./api-${frontend}-${backend}.mjs`);
      for (const [route, send] of [
        ["build-parlay", async () => (await buildParlay({ target_odds: 3.5 })).parlays[0]],
        ["chat", async () => {
          const reply = await sendChatMessages([{ role: "user", content: "Prueba local" }]);
          return reply.cards[0].parlays[0];
        }],
      ]) {
        const shouldReject = frontend === "old" && backend === "new";
        const label = `${frontend} frontend / ${backend} backend / ${route}`;
        try {
          const parlay = await send();
          if (frontend === "old") parlay.estimated_prob_pct.toFixed(1);
          const validMetrics = backend === "new"
            ? fields.every((field) => parlay[field] === null)
            : fields.every((field) => Number.isFinite(parlay[field]));
          results.push(`${!shouldReject && validMetrics ? "PASS 200" : "FAIL payload"} — ${label}`);
        } catch (error) {
          // The old API client throws a plain Error carrying the server's detail on HTTP 409.
          const expected = shouldReject && error?.constructor === Error
            && error.message.startsWith("Actualizá NBA Stats");
          results.push(`${expected ? "PASS 409" : `FAIL ${error}`} — ${label}`);
        }
      }
    }
  }
  const passed = results.filter((line) => line.startsWith("PASS")).length;
  document.querySelector("#results").textContent = `${passed}/8 passed\n\n${results.join("\n")}`;
}

const [, , previous, output] = process.argv;
for (const [frontend, source] of [["old", previous], ["new", process.cwd()]]) {
  for (const [backend, port] of [["old", 4192], ["new", 4193]]) {
    for (const module of ["api", "auth"]) {
      const suffix = `${frontend}-${backend}.mjs`;
      const code = readFileSync(resolve(source, `frontend/src/lib/${module}.ts`), "utf8")
        .replace("import.meta.env.VITE_API_BASE_URL", JSON.stringify(`http://127.0.0.1:${port}`))
        .replace('"@/lib/auth"', JSON.stringify(`./auth-${suffix}`));
      const { outputText } = ts.transpileModule(code, {
        compilerOptions: { target: ts.ScriptTarget.ES2022, module: ts.ModuleKind.ESNext },
      });
      writeFileSync(resolve(output, `${module}-${suffix}`), outputText);
    }
  }
}
writeFileSync(resolve(output, "matrix.mjs"), `(${runMatrix.toString()})().catch((error) => {
  document.querySelector("#results").textContent = String(error);
});`);
writeFileSync(resolve(output, "index.html"), `<!doctype html>
<html lang="en"><head><meta charset="utf-8"><title>NBA Stats API contract matrix</title></head>
<body><h1>NBA Stats API contract matrix</h1><pre id="results">Running…</pre>
<script type="module" src="/matrix.mjs"></script></body></html>`);
