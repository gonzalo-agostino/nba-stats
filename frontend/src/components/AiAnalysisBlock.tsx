import type { ReactNode } from "react";
import { CheckCircle2, Sparkles } from "lucide-react";
import type { SimulationResult } from "@/lib/api";
import { cn, formatSigned } from "@/lib/utils";

interface AiAnalysisBlockProps {
  text: string;
  verified?: boolean;
  mlResult?: SimulationResult | null;
  compact?: boolean;
}

function renderInlineFormatted(line: string): ReactNode[] {
  const tokenRegex = /(\*\*[^*]+\*\*|`[^`]+`)/g;
  const parts = line.split(tokenRegex);

  return parts.map((part, idx) => {
    if (part.startsWith("**") && part.endsWith("**")) {
      return (
        <strong key={idx} className="font-semibold text-[var(--text-primary)]">
          {part.slice(2, -2)}
        </strong>
      );
    }
    if (part.startsWith("`") && part.endsWith("`")) {
      return (
        <code
          key={idx}
          className="num rounded bg-[var(--bg-subtle)] px-1 py-px text-[11px] font-medium text-amber-500"
        >
          {part.slice(1, -1)}
        </code>
      );
    }
    return <span key={idx}>{part}</span>;
  });
}

type MarkdownBlock =
  | { kind: "heading"; text: string }
  | { kind: "paragraph"; text: string; isConclusion: boolean }
  | { kind: "list"; items: string[] }
  | { kind: "table"; headers: string[]; rows: string[][] };

function parseMarkdownBlocks(raw: string): MarkdownBlock[] {
  const lines = raw.split(/\r?\n/);
  const blocks: MarkdownBlock[] = [];
  let i = 0;

  while (i < lines.length) {
    const trimmed = lines[i].trim();
    if (!trimmed) {
      i++;
      continue;
    }

    // Markdown table block
    if (trimmed.startsWith("|") && trimmed.endsWith("|")) {
      const tableLines: string[] = [];
      while (i < lines.length && lines[i].trim().startsWith("|")) {
        tableLines.push(lines[i].trim());
        i++;
      }
      const splitRow = (row: string) =>
        row
          .replace(/^\|/, "")
          .replace(/\|$/, "")
          .split("|")
          .map((c) => c.trim());
      if (tableLines.length >= 2) {
        const headers = splitRow(tableLines[0]);
        const dataLines = tableLines.slice(1).filter((l) => !/^\|[\s:|-]+\|$/.test(l));
        const rows = dataLines.map(splitRow);
        blocks.push({ kind: "table", headers, rows });
        continue;
      }
    }

    // Heading (### Title)
    const headingMatch = trimmed.match(/^#{1,4}\s+(.+)$/);
    if (headingMatch) {
      blocks.push({ kind: "heading", text: headingMatch[1].trim() });
      i++;
      continue;
    }

    // Bullet or numbered list
    if (/^([-*•]|\d+\.)\s+/.test(trimmed)) {
      const items: string[] = [];
      while (i < lines.length) {
        const l = lines[i].trim();
        if (/^([-*•]|\d+\.)\s+/.test(l)) {
          items.push(l.replace(/^([-*•]|\d+\.)\s+/, "").trim());
          i++;
        } else {
          break;
        }
      }
      blocks.push({ kind: "list", items });
      continue;
    }

    // Normal paragraph
    const isConclusion = /^((\*\*)?(conclusi[oó]n|recomendaci[oó]n|resumen))/i.test(trimmed);
    blocks.push({ kind: "paragraph", text: trimmed, isConclusion });
    i++;
  }

  return blocks;
}

export function AiAnalysisBlock({
  text,
  verified,
  mlResult,
  compact = false,
}: AiAnalysisBlockProps) {
  const blocks = parseMarkdownBlocks(text);

  return (
    <div className={cn("space-y-2", compact ? "text-xs" : "text-xs")}>
      {/* Optional ML Projection Summary Strip (e.g. from top LangGraph query bar) */}
      {mlResult ? (
        <div className="flex flex-wrap items-center justify-between gap-2 rounded-lg border border-[var(--border-hairline)] bg-[var(--bg-subtle)] px-3 py-2">
          <div className="flex flex-wrap items-center gap-1.5">
            <Sparkles className="h-3.5 w-3.5 text-amber-500" />
            <span className="font-bold text-[var(--text-primary)]">{mlResult.player_name}</span>
            <span className="num text-[11px] text-[var(--text-muted)]">
              ({mlResult.team_abbreviation} {mlResult.is_home ? "vs" : "@"}{" "}
              {mlResult.opponent_abbreviation})
            </span>
            {mlResult.is_back_to_back ? (
              <span className="rounded bg-amber-500/15 px-1 py-px text-[9px] font-semibold text-amber-500">
                B2B
              </span>
            ) : null}
            {verified ? (
              <span className="inline-flex items-center gap-0.5 rounded bg-emerald-500/15 px-1.5 py-px text-[10px] font-semibold text-emerald-500">
                <CheckCircle2 className="h-2.5 w-2.5" />
                Verificado
              </span>
            ) : null}
          </div>

          <div className="num flex flex-wrap items-center gap-3 text-[11px]">
            {(
              [
                { k: "min", label: "MIN" },
                { k: "pts", label: "PTS" },
                { k: "reb", label: "REB" },
                { k: "ast", label: "AST" },
                { k: "pra", label: "PRA" },
              ] as const
            ).map((st) => {
              const val = mlResult.scenario_projection[st.k];
              const delta = mlResult.deltas[st.k];
              return (
                <div key={st.k} className="flex items-baseline gap-1">
                  <span className="text-[10px] text-[var(--text-muted)]">{st.label}</span>
                  <span className="font-bold text-amber-500">{val.toFixed(1)}</span>
                  {Math.abs(delta) >= 0.1 ? (
                    <span
                      className={cn(
                        "text-[10px] font-semibold",
                        delta > 0 ? "text-emerald-500" : "text-rose-500"
                      )}
                    >
                      {formatSigned(delta, 1)}
                    </span>
                  ) : null}
                </div>
              );
            })}
          </div>
        </div>
      ) : null}

      {/* Clean Markdown content (paragraphs, lists, real tables, highlighted conclusion) */}
      <div className="space-y-2 leading-relaxed text-[var(--text-secondary)]">
        {blocks.map((b, idx) => {
          if (b.kind === "heading") {
            return (
              <h4
                key={idx}
                className="pt-1 text-xs font-bold tracking-tight text-[var(--text-primary)]"
              >
                {renderInlineFormatted(b.text)}
              </h4>
            );
          }
          if (b.kind === "table") {
            return (
              <div
                key={idx}
                className="overflow-x-auto rounded-lg border border-[var(--border-hairline)] bg-[var(--bg-panel)]"
              >
                <table className="w-full border-collapse text-[11px]">
                  <thead>
                    <tr className="border-b border-[var(--border-hairline)] bg-[var(--bg-subtle)] text-[10px] font-semibold text-[var(--text-muted)]">
                      {b.headers.map((h, hi) => (
                        <th key={hi} className="px-2.5 py-1.5 text-left whitespace-nowrap">
                          {renderInlineFormatted(h)}
                        </th>
                      ))}
                    </tr>
                  </thead>
                  <tbody className="divide-y divide-[var(--border-hairline)]">
                    {b.rows.map((row, ri) => (
                      <tr key={ri}>
                        {row.map((cell, ci) => (
                          <td
                            key={ci}
                            className="px-2.5 py-1.5 text-[var(--text-primary)] whitespace-nowrap"
                          >
                            {renderInlineFormatted(cell)}
                          </td>
                        ))}
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            );
          }
          if (b.kind === "list") {
            return (
              <ul key={idx} className="space-y-1 pl-0.5">
                {b.items.map((item, ii) => (
                  <li key={ii} className="flex items-start gap-2">
                    <span className="mt-2 h-1.5 w-1.5 shrink-0 rounded-full bg-amber-500" />
                    <span className="min-w-0 flex-1">{renderInlineFormatted(item)}</span>
                  </li>
                ))}
              </ul>
            );
          }
          if (b.isConclusion) {
            return (
              <div
                key={idx}
                className="rounded-lg border border-amber-500/35 bg-amber-500/10 px-3 py-2 text-[var(--text-primary)]"
              >
                {renderInlineFormatted(b.text)}
              </div>
            );
          }
          return (
            <p key={idx} className="text-[var(--text-secondary)]">
              {renderInlineFormatted(b.text)}
            </p>
          );
        })}
      </div>
    </div>
  );
}
