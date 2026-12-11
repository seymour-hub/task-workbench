import { Fragment, useMemo } from "react";

// A small, dependency-free renderer for the markdown Hermes writes: headings,
// bold, inline code, links, lists, fenced code, tables and separator lines.
// Text is rendered as React nodes only, never as raw HTML.

type Block =
  | { kind: "p"; text: string }
  | { kind: "h"; text: string }
  | { kind: "code"; text: string }
  | { kind: "list"; items: string[]; ordered: boolean }
  | { kind: "table"; head: string[]; rows: string[][] }
  | { kind: "hr" };

const INLINE = /(\*\*[^*\n]+\*\*|`[^`\n]+`|\[[^\]\n]+\]\([^)\s]+\))/g;
const HEADING = /^\s*#{1,6}\s+(.*)$/;
const RULE = /^\s*(-{3,}|\*{3,}|_{3,}|━{3,}|—{3,})\s*$/;
// A line with two or more pipe-separated cells; two in a row make a table.
const hasCells = (line: string) =>
  line.includes("|") && line.split("|").filter((cell) => cell.trim()).length >= 2;
const ITEM = /^\s*([-*+]|\d+[.)、])\s+(.*)$/;

function cells(line: string): string[] {
  return line
    .replace(/^\s*\|/, "")
    .replace(/\|\s*$/, "")
    .split("|")
    .map((cell) => cell.trim());
}

export function parseMarkdownLite(text: string): Block[] {
  const lines = (text || "").replace(/\r\n/g, "\n").split("\n");
  const blocks: Block[] = [];
  let index = 0;
  while (index < lines.length) {
    const line = lines[index];
    if (!line.trim()) {
      index += 1;
      continue;
    }
    if (/^\s*```/.test(line)) {
      const body: string[] = [];
      index += 1;
      while (index < lines.length && !/^\s*```/.test(lines[index])) {
        body.push(lines[index]);
        index += 1;
      }
      index += 1;
      blocks.push({ kind: "code", text: body.join("\n") });
      continue;
    }
    const heading = line.match(HEADING);
    if (heading) {
      blocks.push({ kind: "h", text: heading[1].replace(/[#*_\s]+$/, "") });
      index += 1;
      continue;
    }
    if (RULE.test(line)) {
      blocks.push({ kind: "hr" });
      index += 1;
      continue;
    }
    if (hasCells(line) && index + 1 < lines.length && hasCells(lines[index + 1])) {
      const rows: string[][] = [];
      while (index < lines.length && hasCells(lines[index])) {
        rows.push(cells(lines[index]));
        index += 1;
      }
      const body = rows.filter((row) => row.some((cell) => !/^:?-{2,}:?$/.test(cell)));
      blocks.push({ kind: "table", head: body[0] || [], rows: body.slice(1) });
      continue;
    }
    const item = line.match(ITEM);
    if (item) {
      const ordered = /^\s*\d/.test(line);
      const items: string[] = [];
      while (index < lines.length) {
        const match = lines[index].match(ITEM);
        if (!match) break;
        items.push(match[2]);
        index += 1;
      }
      blocks.push({ kind: "list", items, ordered });
      continue;
    }
    const body = [line.trim()];
    index += 1;
    while (
      index < lines.length &&
      lines[index].trim() &&
      !/^\s*(```|#{1,6}\s|[-*+]\s|\d+[.)、]\s)/.test(lines[index]) &&
      !hasCells(lines[index])
    ) {
      body.push(lines[index].trim());
      index += 1;
    }
    blocks.push({ kind: "p", text: body.join("\n") });
  }
  return blocks;
}

function inline(text: string, prefix: string) {
  return text.split(INLINE).map((part, position) => {
    const key = `${prefix}-${position}`;
    if (!part) return null;
    if (part.length > 4 && part.startsWith("**") && part.endsWith("**")) {
      return (
        <strong key={key} className="font-semibold text-mist-100">
          {part.slice(2, -2)}
        </strong>
      );
    }
    if (part.length > 2 && part.startsWith("`") && part.endsWith("`")) {
      return (
        <code key={key} className="rounded bg-ink-750 px-1 py-0.5 text-[0.9em] text-brand-300">
          {part.slice(1, -1)}
        </code>
      );
    }
    const link = part.match(/^\[([^\]]+)\]\(([^)]+)\)$/);
    if (link) {
      return (
        <a
          key={key}
          href={link[2]}
          target="_blank"
          rel="noreferrer"
          className="text-brand-300 underline decoration-brand-500/40 hover:decoration-brand-400"
        >
          {link[1]}
        </a>
      );
    }
    return <Fragment key={key}>{part}</Fragment>;
  });
}

export default function MarkdownLite({ text }: { text: string }) {
  const blocks = useMemo(() => parseMarkdownLite(text), [text]);
  return (
    <div className="space-y-2 text-[13.5px] leading-6 text-mist-100">
      {blocks.map((block, index) => {
        const prefix = `b${index}`;
        if (block.kind === "p") {
          return (
            <p key={prefix} className="whitespace-pre-wrap break-words">
              {inline(block.text, prefix)}
            </p>
          );
        }
        if (block.kind === "h") {
          return (
            <p key={prefix} className="mt-3 text-[14.5px] font-semibold text-mist-100">
              {inline(block.text, prefix)}
            </p>
          );
        }
        if (block.kind === "code") {
          return (
            <pre
              key={prefix}
              className="my-2 overflow-x-auto rounded-lg border border-ink-700 bg-ink-900 p-3 text-[12px] leading-5 text-mist-200"
            >
              <code>{block.text}</code>
            </pre>
          );
        }
        if (block.kind === "list") {
          const Tag = block.ordered ? "ol" : "ul";
          return (
            <Tag key={prefix} className={block.ordered ? "list-decimal pl-5" : "list-disc pl-5"}>
              {block.items.map((item, position) => (
                <li key={`${prefix}-${position}`} className="whitespace-pre-wrap break-words">
                  {inline(item, `${prefix}-${position}`)}
                </li>
              ))}
            </Tag>
          );
        }
        if (block.kind === "table") {
          const columns = Math.max(block.head.length, ...block.rows.map((row) => row.length));
          return (
            <div key={prefix} className="my-2 overflow-x-auto rounded-lg border border-ink-700">
              <table className="w-full border-collapse text-[12.5px]">
                <thead>
                  <tr className="bg-ink-800 text-left text-mist-200">
                    {Array.from({ length: columns }).map((_, column) => (
                      <th key={column} className="border-b border-ink-700 px-2.5 py-1.5 font-medium">
                        {inline(block.head[column] || "", `${prefix}-h${column}`)}
                      </th>
                    ))}
                  </tr>
                </thead>
                <tbody>
                  {block.rows.map((row, position) => (
                    <tr key={position} className="border-b border-ink-700/60 last:border-b-0">
                      {Array.from({ length: columns }).map((_, column) => (
                        <td key={column} className="px-2.5 py-1.5 align-top text-mist-300">
                          {inline(row[column] || "", `${prefix}-r${position}-${column}`)}
                        </td>
                      ))}
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          );
        }
        return <div key={prefix} className="my-3 h-px bg-ink-700/70" />;
      })}
    </div>
  );
}
