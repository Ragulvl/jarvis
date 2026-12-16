import { Fragment, ReactNode, useState } from "react";
import { CheckIcon, CopyIcon } from "./Icons";

function CopyCodeButton({ code }: { code: string }) {
  const [copied, setCopied] = useState(false);
  const copy = () => {
    navigator.clipboard?.writeText(code).then(() => {
      setCopied(true);
      window.setTimeout(() => setCopied(false), 1800);
    }).catch(() => {});
  };
  return (
    <button type="button" className="md-copy" onClick={copy} aria-label="Copy code">
      {copied ? <CheckIcon size={12} /> : <CopyIcon size={12} />}
      <span>{copied ? "Copied!" : "Copy"}</span>
    </button>
  );
}

const ESCAPED_CHARS_RE = /\\([\\`*_{}[\]()#+\-.!|>~])/;
const INLINE_RE =
  /(`[^`\n]+`|\\([\\`*_{}[\]()#+\-.!|>~])|~~[^~\n]+~~|\*\*[^*\n]+\*\*|__[^_\n]+__|(?<![A-Za-z0-9_])_(?:[^_\s\n]|[^_\s\n][^_\n]*?[^_\s\n])_(?![A-Za-z0-9_])|\*[^*\n]+\*|\[[^\]]+\]\(https?:\/\/[^\s)]+\)|https?:\/\/[^\s<>()]+[^\s<>().,;!?])/g;

function renderInline(text: string): ReactNode[] {
  const out: ReactNode[] = [];
  let last = 0;
  let key = 0;
  for (const m of text.matchAll(INLINE_RE)) {
    const idx = m.index ?? 0;
    if (idx > last) out.push(text.slice(last, idx));
    const tok = m[0];
    if (tok.startsWith("`") && tok.endsWith("`")) {
      out.push(<code key={key++} className="md-code">{tok.slice(1, -1)}</code>);
    } else if (tok.length === 2 && ESCAPED_CHARS_RE.test(tok)) {
      out.push(tok[1]);
    } else if (tok.startsWith("~~") && tok.endsWith("~~")) {
      out.push(<del key={key++}>{renderInline(tok.slice(2, -2))}</del>);
    } else if ((tok.startsWith("**") && tok.endsWith("**")) || (tok.startsWith("__") && tok.endsWith("__"))) {
      out.push(<strong key={key++}>{renderInline(tok.slice(2, -2))}</strong>);
    } else if ((tok.startsWith("*") && tok.endsWith("*")) || (tok.startsWith("_") && tok.endsWith("_"))) {
      out.push(<em key={key++}>{renderInline(tok.slice(1, -1))}</em>);
    } else if (tok.startsWith("[")) {
      const sep = tok.indexOf("](");
      const label = tok.slice(1, sep);
      const url = tok.slice(sep + 2, -1);
      if (/^https?:\/\//i.test(url)) {
        out.push(
          <a key={key++} href={url} target="_blank" rel="noreferrer">
            {label}
          </a>,
        );
      } else {
        out.push(tok);
      }
    } else if (/^https?:\/\//i.test(tok)) {
      out.push(
        <a key={key++} href={tok} target="_blank" rel="noreferrer">
          {tok}
        </a>,
      );
    } else {
      out.push(tok);
    }
    last = idx + tok.length;
  }
  if (last < text.length) out.push(text.slice(last));
  return out;
}

const HEADING_RE = /^(#{1,6})\s+(.+)$/;
const HR_RE = /^[ \t]*(?:(?:-[ \t]*){3,}|(?:\*[ \t]*){3,}|(?:_[ \t]*){3,})$/;
const QUOTE_RE = /^\s*>\s?/;
const LIST_ITEM_RE = /^([ \t]*)([-*•]|\d+[.)])\s+(.*)$/;

const indentOf = (ws: string) => ws.replace(/\t/g, "    ").length;
const listKind = (marker: string): "ul" | "ol" => (/\d/.test(marker) ? "ol" : "ul");

function parseTableRow(line: string): string[] {
  const trimmed = line.trim().replace(/^\|/, "").replace(/\|$/, "");
  const cells: string[] = [];
  let cur = "";
  let inCode = false;
  for (let i = 0; i < trimmed.length; i++) {
    const ch = trimmed[i];
    if (ch === "\\" && i + 1 < trimmed.length && trimmed[i + 1] === "|") {
      cur += "|";
      i++;
      continue;
    }
    if (ch === "`") inCode = !inCode;
    if (ch === "|" && !inCode) {
      cells.push(cur.trim());
      cur = "";
    } else {
      cur += ch;
    }
  }
  cells.push(cur.trim());
  return cells;
}

type Align = "left" | "center" | "right" | undefined;

function parseTableAlign(line: string): Align[] | null {
  if (!line.includes("|")) return null;
  const cells = parseTableRow(line);
  if (!cells.length) return null;
  const aligns: Align[] = [];
  for (const c of cells) {
    if (!/^:?-{1,}:?$/.test(c)) return null;
    if (c.startsWith(":") && c.endsWith(":")) aligns.push("center");
    else if (c.endsWith(":")) aligns.push("right");
    else if (c.startsWith(":")) aligns.push("left");
    else aligns.push(undefined);
  }
  return aligns;
}

function isTableStart(lines: string[], idx: number): boolean {
  return idx + 1 < lines.length && lines[idx].includes("|") && parseTableAlign(lines[idx + 1]) !== null;
}

function parseList(lines: string[], startIdx: number, baseIndent: number, keyPrefix: string): [ReactNode, number] {
  const first = LIST_ITEM_RE.exec(lines[startIdx]);
  if (!first) return [null, startIdx];
  const kind = listKind(first[2]);
  const items: { parts: string[]; children: ReactNode[] }[] = [];
  let i = startIdx;
  let subSeq = 0;

  while (i < lines.length) {
    const line = lines[i];
    if (!line.trim()) break;
    const m = LIST_ITEM_RE.exec(line);
    if (!m) {
      if (HEADING_RE.test(line) || HR_RE.test(line) || QUOTE_RE.test(line) || isTableStart(lines, i)) break;
      const lineIndent = indentOf(/^[ \t]*/.exec(line)?.[0] ?? "");
      if (lineIndent >= baseIndent + 2 && items.length > 0) {
        items[items.length - 1].parts.push(line.trim());
        i++;
        continue;
      }
      break;
    }
    const ind = indentOf(m[1]);
    if (ind < baseIndent) break;
    if (ind === baseIndent) {
      if (listKind(m[2]) !== kind) break;
      items.push({ parts: [m[3]], children: [] });
      i++;
      continue;
    }
    if (items.length === 0) break;
    const [child, nextI] = parseList(lines, i, ind, `${keyPrefix}-${subSeq++}`);
    if (child) items[items.length - 1].children.push(child);
    if (nextI === i) break;
    i = nextI;
  }

  const ListTag = kind === "ul" ? "ul" : "ol";
  const node = (
    <ListTag key={keyPrefix}>
      {items.map((it, ii) => (
        <li key={ii}>
          {it.parts.map((pt, pi) => (
            <Fragment key={pi}>
              {pi > 0 && <br />}
              {renderInline(pt)}
            </Fragment>
          ))}
          {it.children}
        </li>
      ))}
    </ListTag>
  );
  return [node, i];
}

function renderHeading(level: number, content: ReactNode, key: string): ReactNode {
  if (level === 1) return <h3 key={key}>{content}</h3>;
  if (level === 2) return <h4 key={key}>{content}</h4>;
  if (level === 3) return <h5 key={key}>{content}</h5>;
  return <h6 key={key}>{content}</h6>;
}

function renderBlocks(chunk: string, keyPrefix: string): ReactNode[] {
  const lines = chunk.split(/\r?\n/);
  const nodes: ReactNode[] = [];
  let i = 0;
  let bKey = 0;

  while (i < lines.length) {
    const line = lines[i];
    if (!line.trim()) {
      i++;
      continue;
    }
    if (HR_RE.test(line)) {
      nodes.push(<hr key={`${keyPrefix}-hr-${bKey++}`} className="md-hr" />);
      i++;
      continue;
    }
    const heading = HEADING_RE.exec(line);
    if (heading) {
      nodes.push(renderHeading(heading[1].length, renderInline(heading[2]), `${keyPrefix}-h-${bKey++}`));
      i++;
      continue;
    }
    if (isTableStart(lines, i)) {
      const headers = parseTableRow(lines[i]);
      const aligns = parseTableAlign(lines[i + 1])!;
      const colCount = Math.max(headers.length, aligns.length);
      const rows: string[][] = [];
      i += 2;
      while (i < lines.length) {
        const r = lines[i];
        if (!r.trim() || !r.includes("|") || HR_RE.test(r) || HEADING_RE.test(r) || QUOTE_RE.test(r) || LIST_ITEM_RE.test(r)) break;
        rows.push(parseTableRow(r));
        i++;
      }
      nodes.push(
        <div key={`${keyPrefix}-tbl-${bKey++}`} className="md-table-wrap">
          <table className="md-table">
            <thead>
              <tr>
                {Array.from({ length: colCount }, (_, ci) => (
                  <th key={ci} style={aligns[ci] ? { textAlign: aligns[ci] } : undefined}>
                    {renderInline(headers[ci] ?? "")}
                  </th>
                ))}
              </tr>
            </thead>
            <tbody>
              {rows.map((row, ri) => (
                <tr key={ri}>
                  {Array.from({ length: colCount }, (_, ci) => (
                    <td key={ci} style={aligns[ci] ? { textAlign: aligns[ci] } : undefined}>
                      {renderInline(row[ci] ?? "")}
                    </td>
                  ))}
                </tr>
              ))}
            </tbody>
          </table>
        </div>,
      );
      continue;
    }
    if (QUOTE_RE.test(line)) {
      const quoteLines: string[] = [];
      while (i < lines.length && QUOTE_RE.test(lines[i])) {
        quoteLines.push(lines[i].replace(QUOTE_RE, ""));
        i++;
      }
      nodes.push(
        <blockquote key={`${keyPrefix}-q-${bKey++}`}>
          {quoteLines.map((ql, qi) => (
            <Fragment key={qi}>
              {qi > 0 && <br />}
              {renderInline(ql)}
            </Fragment>
          ))}
        </blockquote>,
      );
      continue;
    }
    const listMatch = LIST_ITEM_RE.exec(line);
    if (listMatch) {
      const [listNode, nextI] = parseList(lines, i, indentOf(listMatch[1]), `${keyPrefix}-l-${bKey++}`);
      if (listNode) nodes.push(listNode);
      i = nextI;
      continue;
    }
    const para: string[] = [];
    while (
      i < lines.length &&
      lines[i].trim() &&
      !HR_RE.test(lines[i]) &&
      !HEADING_RE.test(lines[i]) &&
      !isTableStart(lines, i) &&
      !QUOTE_RE.test(lines[i]) &&
      !LIST_ITEM_RE.test(lines[i])
    ) {
      para.push(lines[i]);
      i++;
    }
    nodes.push(
      <p key={`${keyPrefix}-p-${bKey++}`}>
        {para.map((pl, pi) => (
          <Fragment key={pi}>
            {pi > 0 && <br />}
            {renderInline(pl)}
          </Fragment>
        ))}
      </p>,
    );
  }
  return nodes;
}

/** XSS-safe, zero-dependency Markdown renderer supporting fenced code blocks, tables, HRs, headings, nested lists, blockquotes, and links. */
export default function Markdown({ text, trailing }: { text: string; trailing?: ReactNode }) {
  if (!text) return trailing ? <div className="markdown">{trailing}</div> : null;

  const segments: { kind: "text" | "code"; lang?: string; body: string }[] = [];
  const fenceRe = /```([^\r\n`]*)\r?\n([\s\S]*?)(?:```|$)|```([^\r\n`]*)$|```([^`\r\n]+?)```/g;
  let last = 0;
  for (const m of text.matchAll(fenceRe)) {
    const idx = m.index ?? 0;
    if (idx > last) segments.push({ kind: "text", body: text.slice(last, idx) });
    if (m[2] !== undefined) {
      const info = (m[1] || "").trim().split(/\s+/)[0] || "code";
      const body = m[2].replace(/\r?\n[ \t]*$/, "");
      segments.push({ kind: "code", lang: info, body });
    } else if (m[3] !== undefined) {
      const info = m[3].trim().split(/\s+/)[0] || "code";
      segments.push({ kind: "code", lang: info, body: "" });
    } else {
      segments.push({ kind: "code", lang: "code", body: m[4] ?? "" });
    }
    last = idx + m[0].length;
  }
  if (last < text.length) segments.push({ kind: "text", body: text.slice(last) });

  return (
    <div className="markdown">
      {segments.map((seg, idx) =>
        seg.kind === "code" ? (
          <div key={`code-${idx}`} className="md-pre">
            <div className="md-pre-head">
              <span className="md-lang">{seg.lang}</span>
              <CopyCodeButton code={seg.body} />
            </div>
            <pre>
              <code>{seg.body}</code>
            </pre>
          </div>
        ) : (
          <Fragment key={`txt-${idx}`}>{renderBlocks(seg.body, `b-${idx}`)}</Fragment>
        ),
      )}
      {trailing}
    </div>
  );
}
