/**
 * Desktop agent console — selected-agent output pane, quick-key buttons,
 * and input composer. Reads selection from AppState; sends via CamApi.
 *
 * Composer is a textarea:
 *   - Enter (no modifier)  → send
 *   - Shift+Enter          → newline
 *   - IME composition      → never send, even on Enter
 *
 * Output modes (CAM-DESK-OUT-010..022):
 *   - "rich":  default; same captured text as plain, rendered into a sibling
 *              pane by a safe ANSI + shallow block renderer below.
 *   - "plain": ANSI-stripped text, same path mobile/PWA uses.
 * The two panes hold independent hashes so a plain hash can never
 * suppress a rich response (and vice versa). On any rich-render error
 * we fall back to plain so input/key sending stays intact.
 */

import { attachTerminalTrap } from '../shared/terminal-trap.js?v=0.68.1';
import { bumpUserActivity } from './shell.js?v=0.65.1';
import { mountExtView } from '../shared/ext-view-host.js?v=0.68.1';
import { installExtBridge } from '../shared/ext-bridge.js';
import { openExtensionView, applyExtChrome } from './extensions-mode.js?v=0.68.3';

function escapeHtml(s) {
  const d = document.createElement('div');
  d.textContent = String(s == null ? '' : s);
  return d.innerHTML;
}

function timeSince(dateStr) {
  if (!dateStr) return '';
  const s = Math.floor((Date.now() - new Date(dateStr).getTime()) / 1000);
  if (s < 0) return '';
  if (s < 60) return `${s}s`;
  if (s < 3600) return `${Math.floor(s / 60)}m ${s % 60}s`;
  if (s < 86400) return `${Math.floor(s / 3600)}h ${Math.floor((s % 3600) / 60)}m`;
  return `${Math.floor(s / 86400)}d`;
}

function agentDisplayStatus(agent) {
  const status = String(agent?.status || 'unknown').toLowerCase();
  const state = String(agent?.state || '').toLowerCase();
  if (status === 'alive' && (state === 'running' || state === 'idle')) return state;
  return status;
}

function isActiveStatus(s) {
  return ['running', 'starting', 'pending', 'alive', 'idle']
    .includes(String(s || '').toLowerCase());
}

/* ────────── ANSI SGR → HTML renderer (CAM-DESK-OUT-014) ──────────
 * Supports the supported set listed in the requirement:
 *   - reset (0)
 *   - bold (1) / dim (2) / italic (3) / underline (4) /
 *     inverse (7) / strike (9) and their "off" counterparts
 *   - 8-color fg (30..37) + bright fg (90..97) + default fg (39)
 *   - 8-color bg (40..47) + bright bg (100..107) + default bg (49)
 *   - 256-color   (38;5;N / 48;5;N)
 *   - truecolor   (38;2;R;G;B / 48;2;R;G;B)
 * Anything else (cursor moves, clears, OSC, …) is dropped safely.
 * Output is fully HTML-escaped before any tags are added.
 */
const ANSI_PALETTE_BASE = [
  'var(--ansi-black)', 'var(--ansi-red)', 'var(--ansi-green)', 'var(--ansi-yellow)',
  'var(--ansi-blue)', 'var(--ansi-magenta)', 'var(--ansi-cyan)', 'var(--ansi-white)',
];
const ANSI_PALETTE_BRIGHT = [
  'var(--ansi-bright-black)', 'var(--ansi-bright-red)', 'var(--ansi-bright-green)', 'var(--ansi-bright-yellow)',
  'var(--ansi-bright-blue)', 'var(--ansi-bright-magenta)', 'var(--ansi-bright-cyan)', 'var(--ansi-bright-white)',
];

function ansiColor8(idx) {
  return ANSI_PALETTE_BASE[idx] || null;
}
function ansiColor8Bright(idx) {
  return ANSI_PALETTE_BRIGHT[idx] || null;
}
function ansi256(n) {
  if (n < 0 || n > 255) return null;
  if (n < 8)   return ANSI_PALETTE_BASE[n];
  if (n < 16)  return ANSI_PALETTE_BRIGHT[n - 8];
  if (n < 232) {
    n -= 16;
    const r = Math.floor(n / 36),
          g = Math.floor((n % 36) / 6),
          b = n % 6;
    const step = (v) => v === 0 ? 0 : 55 + 40 * v;
    return `rgb(${step(r)},${step(g)},${step(b)})`;
  }
  const v = 8 + (n - 232) * 10;
  return `rgb(${v},${v},${v})`;
}
function ansiTrueColor(r, g, b) {
  if ([r, g, b].some(v => v == null || v < 0 || v > 255)) return null;
  return `rgb(${r},${g},${b})`;
}

function defaultStyle() {
  return {
    fg: null, bg: null,
    bold: false, dim: false, italic: false,
    underline: false, inverse: false, strike: false,
  };
}

function applySgr(style, params) {
  // Walk params left-to-right; treat empty list as "reset" (CSI m).
  if (params.length === 0) params = [0];
  for (let i = 0; i < params.length; i++) {
    const n = params[i];
    if (n === 0) { Object.assign(style, defaultStyle()); continue; }
    if (n === 1) { style.bold = true; continue; }
    if (n === 2) { style.dim = true; continue; }
    if (n === 3) { style.italic = true; continue; }
    if (n === 4) { style.underline = true; continue; }
    if (n === 7) { style.inverse = true; continue; }
    if (n === 9) { style.strike = true; continue; }
    if (n === 22) { style.bold = false; style.dim = false; continue; }
    if (n === 23) { style.italic = false; continue; }
    if (n === 24) { style.underline = false; continue; }
    if (n === 27) { style.inverse = false; continue; }
    if (n === 29) { style.strike = false; continue; }
    if (n >= 30 && n <= 37) { style.fg = ansiColor8(n - 30); continue; }
    if (n === 38) {
      // 256 or truecolor extended fg
      const kind = params[i + 1];
      if (kind === 5) { style.fg = ansi256(params[i + 2]); i += 2; continue; }
      if (kind === 2) {
        style.fg = ansiTrueColor(params[i + 2], params[i + 3], params[i + 4]);
        i += 4; continue;
      }
      // unknown extended — skip the kind byte to avoid misparsing the next param
      i += 1; continue;
    }
    if (n === 39) { style.fg = null; continue; }
    if (n >= 40 && n <= 47) { style.bg = ansiColor8(n - 40); continue; }
    if (n === 48) {
      const kind = params[i + 1];
      if (kind === 5) { style.bg = ansi256(params[i + 2]); i += 2; continue; }
      if (kind === 2) {
        style.bg = ansiTrueColor(params[i + 2], params[i + 3], params[i + 4]);
        i += 4; continue;
      }
      i += 1; continue;
    }
    if (n === 49) { style.bg = null; continue; }
    if (n >= 90 && n <= 97) { style.fg = ansiColor8Bright(n - 90); continue; }
    if (n >= 100 && n <= 107) { style.bg = ansiColor8Bright(n - 100); continue; }
    // Anything else: ignored.
  }
}

function styleToAttrs(style) {
  const classes = [];
  const styles = [];
  if (style.bold) classes.push('ansi-bold');
  if (style.dim) classes.push('ansi-dim');
  if (style.italic) classes.push('ansi-italic');
  if (style.underline) classes.push('ansi-underline');
  if (style.strike) classes.push('ansi-strike');
  if (style.inverse) classes.push('ansi-inverse');
  if (style.fg) styles.push(`color:${style.fg}`);
  if (style.bg) styles.push(`background:${style.bg}`);
  const cls = classes.length ? ` class="${classes.join(' ')}"` : '';
  const sty = styles.length ? ` style="${styles.join(';')}"` : '';
  return cls + sty;
}

function isStyleNeutral(style) {
  return !style.fg && !style.bg && !style.bold && !style.dim &&
    !style.italic && !style.underline && !style.strike && !style.inverse;
}

export function ansiToHtml(input) {
  if (input == null) return '';
  const text = String(input);
  let html = '';
  let buf = '';
  const style = defaultStyle();
  let spanOpen = false;
  const flush = () => {
    if (!buf) return;
    const safe = escapeHtml(buf);
    if (isStyleNeutral(style)) {
      html += safe;
    } else {
      html += `<span${styleToAttrs(style)}>${safe}</span>`;
    }
    buf = '';
    spanOpen = false;
  };
  for (let i = 0; i < text.length; i++) {
    const ch = text.charCodeAt(i);
    if (ch !== 0x1b) { buf += text[i]; continue; }
    // ESC seen. Recognize CSI ( ESC [ ... <final byte> ) and skip OSC ( ESC ] ... BEL/ST ).
    const next = text[i + 1];
    if (next === '[') {
      // CSI: parse params until a byte in 0x40..0x7e
      let j = i + 2;
      let params = '';
      while (j < text.length) {
        const c = text.charCodeAt(j);
        if (c >= 0x40 && c <= 0x7e) break;
        params += text[j]; j++;
      }
      const finalByte = text[j];
      if (finalByte === 'm') {
        // SGR
        flush();
        const nums = params.length
          ? params.split(';').map(p => p === '' ? 0 : parseInt(p, 10) || 0)
          : [];
        applySgr(style, nums);
      }
      // else: cursor moves / clears — ignore, but consume the sequence
      i = j;
      continue;
    }
    if (next === ']') {
      // OSC: skip up to BEL (0x07) or ST (ESC \\)
      let j = i + 2;
      while (j < text.length) {
        const c = text.charCodeAt(j);
        if (c === 0x07) { break; }
        if (c === 0x1b && text[j + 1] === '\\') { j += 1; break; }
        j++;
      }
      i = j;
      continue;
    }
    // Unrecognized ESC sequence — drop the ESC and continue (best effort).
  }
  flush();
  return html;
}


function normalizeOutput(input) {
  return String(input == null ? '' : input).replace(/\r\n?/g, '\n');
}

function stripAnsi(input) {
  const text = String(input == null ? '' : input);
  let out = '';
  for (let i = 0; i < text.length; i++) {
    if (text.charCodeAt(i) !== 0x1b) { out += text[i]; continue; }
    const next = text[i + 1];
    if (next === '[') {
      let j = i + 2;
      while (j < text.length) {
        const c = text.charCodeAt(j);
        if (c >= 0x40 && c <= 0x7e) break;
        j++;
      }
      i = j;
      continue;
    }
    if (next === ']') {
      let j = i + 2;
      while (j < text.length) {
        const c = text.charCodeAt(j);
        if (c === 0x07) break;
        if (c === 0x1b && text[j + 1] === '\\') { j += 1; break; }
        j++;
      }
      i = j;
      continue;
    }
  }
  return out;
}

function escapeAttr(s) {
  return escapeHtml(s).replace(/"/g, '&quot;');
}

function hasAnsi(s) {
  return String(s || '').includes('\x1b');
}

function richLineRecords(input) {
  return normalizeOutput(input).split('\n').map(raw => ({ raw, plain: stripAnsi(raw) }));
}

function renderMarkedSafeText(safe) {
  return safe
    .replace(/\*\*([^*][\s\S]*?[^*])\*\*/g, '<strong class="rich-strong">$1</strong>')
    .replace(/(^|[\s(])\*([^*\s][^*\n]{0,120}?[^*\s])\*(?=([\s).,!?;:]|$))/g,
      '$1<em class="rich-em">$2</em>');
}

function renderPlainInline(raw) {
  const text = String(raw == null ? '' : raw);
  const codeParts = text.split(/(`[^`]*`)/g);
  return codeParts.map(part => {
    if (part.length >= 2 && part.startsWith('`') && part.endsWith('`')) {
      return `<code class="rich-inline-code">${escapeHtml(part.slice(1, -1))}</code>`;
    }
    let html = '';
    let last = 0;
    const urlRe = /https?:\/\/[^\s<>")'\]]+/g;
    let m;
    while ((m = urlRe.exec(part))) {
      html += renderMarkedSafeText(escapeHtml(part.slice(last, m.index)));
      const href = m[0];
      html += `<a class="rich-link" href="${escapeAttr(href)}" target="_blank" rel="noreferrer">${escapeHtml(href)}</a>`;
      last = m.index + href.length;
    }
    html += renderMarkedSafeText(escapeHtml(part.slice(last)));
    return html;
  }).join('');
}

function renderRichInline(raw) {
  return hasAnsi(raw) ? ansiToHtml(raw) : renderPlainInline(raw);
}

function renderRichFallback(input) {
  return normalizeOutput(input).split('\n')
    .map(line => `<div class="rich-line">${escapeHtml(line)}</div>`)
    .join('');
}

function splitTableCells(line) {
  const t = stripAnsi(line).trim();
  if (!t.includes('|')) return null;
  const body = t.replace(/^\|/, '').replace(/\|$/, '');
  const cells = body.split('|').map(c => c.trim());
  return cells.length >= 2 ? cells : null;
}

function isTableSeparator(cells) {
  return Array.isArray(cells) && cells.length >= 2 &&
    cells.every(c => /^:?-{3,}:?$/.test(c));
}

function renderTable(lines, start) {
  const head = splitTableCells(lines[start].raw);
  const sep = splitTableCells(lines[start + 1]?.raw || '');
  if (!head || !isTableSeparator(sep) || head.length !== sep.length) return null;
  let i = start + 2;
  const rows = [];
  while (i < lines.length) {
    const cells = splitTableCells(lines[i].raw);
    if (!cells || cells.length < 2) break;
    rows.push(cells);
    i++;
  }
  const th = head.map(c => `<th>${enrichInline(c)}</th>`).join('');
  const body = rows.map(row =>
    '<tr>' + row.map(c => `<td>${enrichInline(c)}</td>`).join('') + '</tr>'
  ).join('');
  return {
    next: i,
    html: `<div class="rich-table-wrap"><table class="rich-table"><thead><tr>${th}</tr></thead><tbody>${body}</tbody></table></div>`,
  };
}

function renderList(lines, start) {
  const items = [];
  let i = start;
  const re = /^(\s*)([-*+]|\d+[.])\s+(\[[ xX]\]\s+)?(.+)$/;
  while (i < lines.length) {
    const m = lines[i].plain.match(re);
    if (!m) break;
    const depth = Math.min(4, Math.floor((m[1] || '').replace(/\t/g, '  ').length / 2));
    const checked = m[3] ? /x/i.test(m[3]) : null;
    const marker = checked == null
      ? escapeHtml(m[2])
      : `<span class="rich-check ${checked ? 'checked' : ''}">${checked ? '☑' : '☐'}</span>`;
    items.push(`<div class="rich-list-item" style="--depth:${depth}"><span class="rich-list-marker">${marker}</span><span>${enrichInline(m[4])}</span></div>`);
    i++;
  }
  return { next: i, html: `<div class="rich-list">${items.join('')}</div>` };
}

function renderQuote(lines, start) {
  const parts = [];
  let i = start;
  while (i < lines.length) {
    const m = lines[i].plain.match(/^\s*>\s?(.*)$/);
    if (!m) break;
    parts.push(`<div class="rich-quote-line">${enrichInline(m[1])}</div>`);
    i++;
  }
  return { next: i, html: `<blockquote class="rich-quote">${parts.join('')}</blockquote>` };
}

function isIndentedCodeLine(plain) {
  if (!/^ {4,}\S/.test(plain)) return false;
  const body = plain.replace(/^ {4}/, '');
  const trimmed = body.trim();
  if (!trimmed) return false;
  // Path-only / attachment lines and indented prose should not create
  // scrollable code panels. Require a cheap code-ish signal.
  if (/^[~/]|^\.\.?\//.test(trimmed)) return false;
  return /^(?:const|let|var|function|return|if|else|for|while|switch|case|class|import|export|async|await|try|catch|finally|def|elif|except|raise|with|from|pass|local|export|source|set\s|cd\s|echo\s|printf\s|#|\/\/|;|@@|\+|-|\$)\b/.test(trimmed) ||
    /[{}()[\];=]/.test(trimmed) ||
    /^[A-Za-z_][A-Za-z0-9_.-]*\s*\(/.test(trimmed);
}

function renderIndentedCode(lines, start) {
  const parts = [];
  let i = start;
  while (i < lines.length && isIndentedCodeLine(lines[i].plain)) {
    parts.push(lines[i].plain.replace(/^ {4}/, ''));
    i++;
  }
  return { next: i, html: `<pre class="rich-code"><code>${highlightCodeBlock(parts.join('\n'), '')}</code></pre>` };
}

function renderFencedCode(lines, start) {
  const m = lines[start].plain.match(/^\s*(```|~~~)\s*([A-Za-z0-9_.+-]*)\s*$/);
  if (!m) return null;
  const fence = m[1];
  const lang = m[2] || '';
  const parts = [];
  let i = start + 1;
  while (i < lines.length) {
    if (lines[i].plain.trim() === fence) {
      i++;
      break;
    }
    parts.push(lines[i].raw);
    i++;
  }
  const label = lang ? `<div class="rich-code-lang">${escapeHtml(lang)}</div>` : '';
  const langCls = lang ? ` rich-code-${escapeAttr(lang.toLowerCase())}` : '';
  return {
    next: i,
    html: `<div class="rich-code-block${langCls}">${label}<pre class="rich-code"><code>${highlightCodeBlock(parts.join('\n'), lang)}</code></pre></div>`,
  };
}

/* ────────── Rich v1: small, bounded syntax / status helpers ──────────
 *
 * All of these are linear per line, capped to LINE_HL_MAX chars, and
 * never reach across line boundaries. None of them allocates more
 * than one combined regex per line scan. Output is always
 * HTML-escaped at the token boundary, so the caller can splice
 * unsanitized line text in safely.
 */

const LINE_HL_MAX = 500;

// Compact keyword sets. Intersection is fine — first hit wins per token.
// Kept small on purpose so the per-line tokenizer stays cheap.
const RICH_CODE_KW = new Set([
  // JS / TS
  'const', 'let', 'var', 'function', 'return', 'if', 'else', 'for',
  'while', 'do', 'switch', 'case', 'break', 'continue', 'class',
  'extends', 'new', 'this', 'super', 'async', 'await', 'try', 'catch',
  'finally', 'throw', 'import', 'export', 'from', 'default', 'typeof',
  'instanceof', 'of', 'in', 'delete', 'void', 'yield', 'null',
  'undefined', 'true', 'false',
  // Python
  'def', 'elif', 'except', 'raise', 'as', 'with', 'lambda', 'pass',
  'global', 'nonlocal', 'True', 'False', 'None', 'and', 'or', 'not',
  'is',
  // Shell / POSIX
  'then', 'fi', 'esac', 'done', 'until', 'export', 'source', 'local',
  'readonly',
]);

function highlightCodeLine(line) {
  // Strip ANSI for classification only; render text comes from the
  // ANSI-free representation so escapes don't bleed into the DOM.
  const ansiFree = stripAnsi(line);
  if (ansiFree.length > LINE_HL_MAX) return escapeHtml(ansiFree);

  // Diff prefixes first — unambiguous and skipped tokens later.
  if (/^@@.*@@/.test(ansiFree)) {
    return `<span class="rich-code-diff-hunk">${escapeHtml(ansiFree)}</span>`;
  }
  if (/^\+\+\+\s/.test(ansiFree) || /^---\s/.test(ansiFree)) {
    return `<span class="rich-code-diff-meta">${escapeHtml(ansiFree)}</span>`;
  }
  if (/^\+/.test(ansiFree)) {
    return `<span class="rich-code-diff-add">${escapeHtml(ansiFree)}</span>`;
  }
  if (/^-/.test(ansiFree) && !/^---/.test(ansiFree)) {
    return `<span class="rich-code-diff-del">${escapeHtml(ansiFree)}</span>`;
  }

  // Shebang lines stay plain text so `#!/bin/sh` doesn't get
  // misclassified as a comment.
  if (/^\s*#!/.test(ansiFree)) return escapeHtml(ansiFree);

  // Whole-line comments. Treat // / # / -- / ; at line start as
  // comments (catches the easy case before the per-token sweep).
  {
    const cm = ansiFree.match(/^(\s*)(\/\/|#|--|;)(.*)$/);
    if (cm) {
      return `${escapeHtml(cm[1])}` +
             `<span class="rich-code-comment">${escapeHtml(cm[2] + cm[3])}</span>`;
    }
  }

  // Per-token sweep. The combined regex matches in order:
  //   1. a triple-quote string ", ', or `;
  //   2. an inline comment `//` or `#` (not `#!`) that starts at
  //      input start or after whitespace and runs to EOL;
  //   3. an identifier (word);
  //   4. a run of whitespace;
  //   5. any other non-letter/non-string chunk.
  // Each alternative consumes ≥ 1 character so total work stays
  // linear. URLs like `https://example.com` keep their `//` because
  // the lookbehind requires whitespace or input-start before the
  // comment marker.
  const re = /("(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|`(?:\\.|[^`\\])*`|(?<=^|\s)(?:\/\/|#(?!!))[^\n]*|\b[A-Za-z_][A-Za-z0-9_]*\b|\s+|[^\s"'`A-Za-z_]+)/g;
  let out = '';
  let m;
  while ((m = re.exec(ansiFree))) {
    const tok = m[0];
    const c0 = tok.charCodeAt(0);
    // 34 " | 39 ' | 96 `
    if (c0 === 34 || c0 === 39 || c0 === 96) {
      out += `<span class="rich-code-string">${escapeHtml(tok)}</span>`;
    } else if (tok.startsWith('//') || (tok.startsWith('#') && !tok.startsWith('#!'))) {
      out += `<span class="rich-code-comment">${escapeHtml(tok)}</span>`;
    } else if (/^[A-Za-z_][A-Za-z0-9_]*$/.test(tok) && RICH_CODE_KW.has(tok)) {
      out += `<span class="rich-code-kw">${escapeHtml(tok)}</span>`;
    } else {
      out += escapeHtml(tok);
    }
  }
  return out;
}

function highlightCodeBlock(text, _lang) {
  return String(text).split('\n').map(highlightCodeLine).join('\n');
}

/* Shell-command segment tokenizer (no remote shell invocation; we're
 * just colouring the captured text). Splits on whitespace + quotes,
 * classifies the first non-env token as the command name, KEY=val
 * as env, --flag/-x as flags, paths heuristically, everything else
 * stays inline. */
function isPathLikeToken(tok) {
  const plain = String(tok || '').replace(/^['"]/, '').replace(/['"]$/, '');
  return /^[~/]/.test(plain) || /^\.\.?\//.test(plain) ||
    /\//.test(plain) || /\.[A-Za-z0-9]{1,8}$/.test(plain);
}

function highlightShellCommand(text) {
  const src = String(text || '');
  if (src.length > LINE_HL_MAX) return renderPlainInline(src);

  const tokens = [];
  const re = /(\s+|"[^"]*"|'[^']*'|\S+)/g;
  let m;
  while ((m = re.exec(src))) tokens.push(m[0]);

  const nonSpace = tokens.filter(t => !/^\s+$/.test(t));
  const pathOnly = nonSpace.length > 0 && nonSpace.every(t =>
    /^[A-Za-z_][A-Za-z0-9_]*=/.test(t.replace(/^['"]/, '').replace(/['"]$/, '')) ||
    isPathLikeToken(t)
  );

  let out = '';
  let nameAssigned = false;
  for (const tok of tokens) {
    if (/^\s+$/.test(tok)) { out += escapeHtml(tok); continue; }
    const plain = tok.replace(/^['"]/, '').replace(/['"]$/, '');

    // KEY=val env assignment — only legal before the command name.
    if (!nameAssigned && /^[A-Za-z_][A-Za-z0-9_]*=/.test(plain)) {
      const eq = plain.indexOf('=');
      out += `<span class="rich-cmd-env">${escapeHtml(plain.slice(0, eq))}</span>=` +
             `<span class="rich-cmd-env-val">${escapeHtml(plain.slice(eq + 1))}</span>`;
      continue;
    }
    // Prompt lines that only contain file/attachment paths are not
    // commands; keep them warm-highlighted as paths instead of making
    // the first path look like an executable name.
    if (pathOnly && isPathLikeToken(tok)) {
      out += `<span class="rich-cmd-path">${escapeHtml(tok)}</span>`;
      continue;
    }
    if (!nameAssigned) {
      nameAssigned = true;
      out += `<span class="rich-cmd-name">${escapeHtml(tok)}</span>`;
      continue;
    }
    // Long form / short form flags. Optional =value attached.
    if (/^--?[A-Za-z0-9_][\w-]*(=.*)?$/.test(plain)) {
      const eq = plain.indexOf('=');
      if (eq < 0) {
        out += `<span class="rich-cmd-flag">${escapeHtml(tok)}</span>`;
      } else {
        out += `<span class="rich-cmd-flag">${escapeHtml(plain.slice(0, eq))}</span>=` +
               `<span class="rich-cmd-flag-val">${escapeHtml(plain.slice(eq + 1))}</span>`;
      }
      continue;
    }
    if (isPathLikeToken(tok)) {
      out += `<span class="rich-cmd-path">${escapeHtml(tok)}</span>`;
      continue;
    }
    out += escapeHtml(tok);
  }
  return out;
}

/* Status/keyword recognizer. Matches at line start so PASS embedded
 * in prose isn't flagged. Returns the badge keyword and the colour
 * class, or null. Bounded — one regex test. */
const RICH_STATUS_RE = /^(\s*)(PASS|FAIL|ERROR|WARN(?:ING)?|STATUS|IMPLEMENTATION|IMPLEMENTATION_SUMMARY|FILES_CHANGED|TESTS|SMOKE|BUILD|INSTALL|BLOCKERS|REQ_STATUS|MOBILE_COMPAT|NOTES|REVIEW_STATUS)(:|\b)/;
const RICH_STATUS_CLS = {
  PASS: 'pass',  FAIL: 'fail',  ERROR: 'error',
  WARN: 'warn',  WARNING: 'warn',
};
function richStatusMatch(plain) {
  const m = plain.match(RICH_STATUS_RE);
  if (m) {
    const kw = m[2].toUpperCase();
    return { kw: m[2], cls: RICH_STATUS_CLS[kw] || 'info', indent: m[1], punct: m[3] };
  }
  // Exit code lines: `exit code 0`, `Exit Code: 137`, `exit status 1`.
  const exit = plain.match(/^(\s*)(exit\s+code|exit\s+status|Exit\s+Code)\s*[:=]?\s*(-?\d+)\b/);
  if (exit) {
    const n = Number(exit[3]);
    return { kw: 'EXIT ' + exit[3], cls: n === 0 ? 'pass' : 'fail', indent: exit[1], punct: '' };
  }
  // HTTP status lines: `HTTP/1.1 404 Not Found`, `HTTP/2 200 OK`.
  const http = plain.match(/^(\s*)HTTP\/[\d.]+\s+(\d{3})\b/);
  if (http) {
    const n = Number(http[2]);
    const cls = n >= 500 ? 'error' : n >= 400 ? 'fail' : n >= 300 ? 'warn' : 'info';
    return { kw: 'HTTP ' + http[2], cls, indent: http[1], punct: '' };
  }
  return null;
}

/* Low-signal recognizer for noisy build/install/dep lines. We dim
 * but never hide — the user can still copy them out. Linear, single
 * regex test per line. */
const RICH_LOW_SIGNAL_RE = /^\s*(?:npm\s+(?:WARN|notice|info|http|verb)|electron-builder\s|app-builder\s|node_modules[\\/]|\(node:\d+\)\s+(?:Deprecation|\[DEP)|gyp\s+(?:info|verb|http)|⠹|⠼|⠧|\[#+\s*\d+\/\d+\])/i;
function isRichLowSignal(plain) {
  return RICH_LOW_SIGNAL_RE.test(plain);
}

/* ─────────── Rich v2: agent event / progress detector ───────────
 *
 * Matches a small, opinionated set of TUI-style verb prefixes
 * (Claude Code / Codex style: "Cooked for 10s", "Working ...",
 * "Reading foo", "Edited bar", etc.). Bullet-glyph prefixes
 * (✦ ✻ ★ ⏺ • etc.) are tolerated optionally. Bounded to a single
 * regex test per line. Returns `{ glyph, verb, tail }` or `null`.
 */
const RICH_EVENT_VERBS = (
  'Brewed|Cooked|Cooking|Crafted|Crafting|Crunched|Crunching|Smooshed|Smooshing|' +
  'Working|Running|Ran|Searching|Searched|Read|Reading|Editing|Edited|' +
  'Writing|Wrote|Asked|Asking|Listed|Listing|Updated|Updating|Created|' +
  'Creating|Deleted|Deleting|Removed|Removing|Fetched|Fetching|' +
  'Loaded|Loading|Saved|Saving|Sent|Sending|Received|Receiving|' +
  'Compiled|Compiling|Installed|Installing|Tool call|Tool result|' +
  'Approved|Denied|Skipped|Skipping'
);
const RICH_EVENT_RE = new RegExp(
  '^(\\s*)' +
  '(?:([\\u2600-\\u26FF\\u2700-\\u27BF\\u2B00-\\u2BFF\\u2730-\\u273F\\u2780-\\u27BF\\u25A0-\\u25FF\\u23F0-\\u23FF]|[\\u2022\\u25CF\\u25E6\\u2043\\u2219\\u2218\\u26AB\\u26AA\\u23F8\\u23F9])\\s+)?' +
  '(' + RICH_EVENT_VERBS + ')(\\b.*)?$'
);
function richEventMatch(plain) {
  if (plain.length > LINE_HL_MAX) return null;
  const m = plain.match(RICH_EVENT_RE);
  if (!m) return null;
  return { indent: m[1] || '', glyph: m[2] || '', verb: m[3], tail: m[4] || '' };
}

/* ─────────── Rich v2: inline token tokenizer (prose pass) ───────────
 *
 * One bounded pass over plain text. Identifies: URLs, file:line[:col]
 * references, filesystem paths (Unix / relative / Windows / UNC),
 * quoted strings, duration / percent / bytes / count / exit-code /
 * port metrics, important keywords (TODO/FIXME/BLOCKER/SECURITY/
 * IMPORTANT), and #tags. ANSI is preserved by the caller
 * (`renderRichInline` keeps that pre-pass).
 *
 * Conservatism: all token alts are anchored so we don't fire on
 * prose that merely contains the substring (mid-word PASS, etc.).
 * Each alternative consumes ≥ 1 char and the global regex is
 * stepped linearly per line, so total work is O(line length).
 */
const INLINE_RE = new RegExp(
  [
    // 1. URL (full token; includes path/query)
    '(?<url>https?:\\/\\/[^\\s<>")\']+)',
    // 2. File reference with :line[:col]. Path prefix must look
    //    path-ish (slash, dot-slash, tilde, drive, UNC) so prose
    //    like "foo:42" doesn't match.
    '(?<fileref>(?:[~/]|\\.{1,2}\\/|[A-Za-z]:[\\\\/]|\\\\\\\\)[^\\s"\'<>():]*:\\d+(?::\\d+)?)',
    // 3. Filesystem path (no :line). UNC \\host\share\..., Windows
    //    C:\foo\bar (only when at least one separator follows),
    //    Unix /foo/bar, ~/.config/foo, ./rel, ../rel.
    '(?<path>\\\\\\\\[A-Za-z0-9._-]+(?:[\\\\/][^\\s"\'<>()]+)+|' +
    '[A-Za-z]:[\\\\/](?:[^\\s"\'<>()\\\\/]+[\\\\/])*[^\\s"\'<>()\\\\/]*|' +
    '~\\/[^\\s"\'<>()]+|' +
    '\\.{1,2}\\/[^\\s"\'<>()]+|' +
    '\\/[A-Za-z0-9._][^\\s"\'<>()]*)',
    // 4. Quoted string. Bounded length so we don't span paragraphs.
    '(?<quoted>"[^"\\n]{0,200}"|\'[^\'\\n]{0,200}\')',
    // 5. Metrics — duration, percent, bytes, plain count.
    '(?<metric>\\b\\d+(?:\\.\\d+)?(?:ms|s|m|h|d)\\b|' +
    '\\b\\d+(?:\\.\\d+)?%(?!\\w)|' +
    '\\b\\d+(?:\\.\\d+)?\\s?(?:[KMG]B|[KMG]iB|kB|MB|GB|TB|bytes?)\\b|' +
    '\\b(?:exit\\s+code|exit\\s+status|port)\\s+\\d+\\b|' +
    '\\b\\d{1,3}(?:,\\d{3})+(?:\\.\\d+)?\\b)',
    // 6. Important keywords (whole-word, all-caps).
    '(?<kwattn>\\b(?:IMPORTANT|TODO|FIXME|BLOCKER|BLOCKERS|SECURITY|DEPRECATED)\\b)',
    // 7. Tag — `#word` preceded by start-of-string or whitespace.
    //    The `(?<=^|\\s)` lookbehind keeps URLs (`https://...#frag`)
    //    and pre-word `#` (shebang, fragment) from misfiring.
    '(?<tag>(?<=^|\\s)#[A-Za-z][\\w-]{0,40})',
  ].join('|'),
  'g'
);

function classifyInlineToken(m) {
  const g = m.groups || {};
  if (g.url)      return { cls: 'rich-link',     href: g.url };
  if (g.fileref)  return { cls: 'rich-fileref' };
  if (g.path)     return { cls: 'rich-fs-path' };
  if (g.quoted)   return { cls: 'rich-quoted' };
  if (g.metric)   return { cls: 'rich-metric' };
  if (g.kwattn)   return { cls: 'rich-kw-attn' };
  if (g.tag)      return { cls: 'rich-tag' };
  return null;
}

/* Tokenize one prose segment (already free of backticks). The
 * `*bold*` and italic shorthand still runs over the inter-token
 * gaps via `renderMarkedSafeText`. Capped at LINE_HL_MAX to avoid
 * pathological lines locking the renderer. */
function enrichProseSegment(text) {
  const src = String(text == null ? '' : text);
  if (src.length > LINE_HL_MAX) return renderMarkedSafeText(escapeHtml(src));
  let out = '';
  let last = 0;
  // Reset lastIndex defensively — INLINE_RE is module-scope shared.
  INLINE_RE.lastIndex = 0;
  let m;
  while ((m = INLINE_RE.exec(src)) !== null) {
    if (m.index === INLINE_RE.lastIndex) { INLINE_RE.lastIndex++; continue; }
    // Some alts include a leading whitespace (the #tag lookbehind
    // case is handled by lookbehind in the source regex, so this
    // is mostly the bytes-metric `\b\d+ KB` form). Emit the gap
    // verbatim then the classified token.
    const gap = src.slice(last, m.index);
    if (gap) out += renderMarkedSafeText(escapeHtml(gap));
    const cls = classifyInlineToken(m);
    const raw = m[0];
    if (cls && cls.cls === 'rich-link') {
      out += `<a class="rich-link" href="${escapeAttr(cls.href)}" target="_blank" rel="noreferrer">${escapeHtml(raw)}</a>`;
    } else if (cls) {
      out += `<span class="${cls.cls}">${escapeHtml(raw)}</span>`;
    } else {
      out += renderMarkedSafeText(escapeHtml(raw));
    }
    last = m.index + raw.length;
  }
  if (last < src.length) {
    out += renderMarkedSafeText(escapeHtml(src.slice(last)));
  }
  return out;
}

/* v2 prose-inline pass: backticks first (existing v0 behaviour),
 * then `enrichProseSegment` for non-code parts. Replaces the v0
 * `renderPlainInline` for prose / list / quote / status-tail
 * contexts. ANSI lines bypass this path via `renderRichInline`. */
function enrichInline(raw) {
  const text = String(raw == null ? '' : raw);
  if (hasAnsi(text)) return ansiToHtml(text);
  const codeParts = text.split(/(`[^`]*`)/g);
  return codeParts.map(part => {
    if (part.length >= 2 && part.startsWith('`') && part.endsWith('`')) {
      return `<code class="rich-inline-code">${escapeHtml(part.slice(1, -1))}</code>`;
    }
    return enrichProseSegment(part);
  }).join('');
}

export function renderRichOutput(input) {
  try {
    const lines = richLineRecords(input);
    const out = [];
    // v2 subblock state: every time we emit a `.rich-shell` line we
    // mark the following non-block prose lines as command output so
    // they read as muted stdout instead of bright prose. Any block
    // detector that fires resets the flag.
    let inCmdOutput = false;
    for (let i = 0; i < lines.length;) {
      const line = lines[i];
      const plain = line.plain;
      const trimmed = plain.trim();

      const fenced = renderFencedCode(lines, i);
      if (fenced) { inCmdOutput = false; out.push(fenced.html); i = fenced.next; continue; }

      const table = i + 1 < lines.length ? renderTable(lines, i) : null;
      if (table) { inCmdOutput = false; out.push(table.html); i = table.next; continue; }

      if (!trimmed) {
        inCmdOutput = false;
        out.push('<div class="rich-line rich-empty"></div>'); i++; continue;
      }

      if (/^(?:-{3,}|={3,}|\*{3,}|_{3,}|─{3,}|═{3,})$/.test(trimmed)) {
        inCmdOutput = false;
        const cls = trimmed.length > 24 ? 'rich-terminal-rule' : 'rich-divider';
        out.push(`<div class="${cls}" aria-hidden="true"></div>`); i++; continue;
      }

      const shell = plain.match(/^\s*(\$|❯|PS>|cmd>)\s+(.+)$/i) ||
        plain.match(/^\s*(>)\s+((?:npm|npx|node|git|cd|ls|cat|echo|ssh|cam|camc|python|python3|pip|uv|make|pytest|docker|kubectl|powershell|cmd)\b.*)$/i);
      if (shell) {
        inCmdOutput = true;
        out.push(
          `<div class="rich-shell">` +
            `<span class="rich-shell-prompt">${escapeHtml(shell[1])}</span>` +
            `<span class="rich-shell-command">${highlightShellCommand(shell[2])}</span>` +
          `</div>`
        );
        i++; continue;
      }

      if (/^\s*>\s?/.test(plain)) {
        inCmdOutput = false;
        const quote = renderQuote(lines, i);
        out.push(quote.html); i = quote.next; continue;
      }

      if (/^\s*([-*+]|\d+[.])\s+/.test(plain)) {
        inCmdOutput = false;
        const list = renderList(lines, i);
        out.push(list.html); i = list.next; continue;
      }

      const heading = plain.match(/^(#{1,3})\s+(.+)$/);
      if (heading) {
        inCmdOutput = false;
        out.push(`<div class="rich-heading rich-heading-${heading[1].length}">${enrichInline(heading[2])}</div>`);
        i++; continue;
      }

      // v2 agent event / progress: bullet glyph (optional) + verb +
      // tail. Verb gets its own span so CSS can give it accent.
      const event = richEventMatch(plain);
      if (event) {
        inCmdOutput = false;
        const indent  = escapeHtml(event.indent);
        const glyph   = event.glyph ? `<span class="rich-event-glyph">${escapeHtml(event.glyph)}</span>` : '';
        const verb    = `<span class="rich-event-verb">${escapeHtml(event.verb)}</span>`;
        const tail    = event.tail ? enrichInline(event.tail) : '';
        out.push(
          `<div class="rich-line rich-event">` + indent + glyph + verb + tail + `</div>`
        );
        i++; continue;
      }

      if (isIndentedCodeLine(plain)) {
        inCmdOutput = false;
        const code = renderIndentedCode(lines, i);
        out.push(code.html); i = code.next; continue;
      }

      // Status / PASS / FAIL / exit code / HTTP. The badge takes the
      // leading keyword and the rest of the line passes through the
      // ordinary inline renderer so URLs/code/bold still work.
      const status = richStatusMatch(plain);
      if (status) {
        inCmdOutput = false;
        const indent = escapeHtml(status.indent);
        const punct = status.punct === ':' ? ':' : '';
        const consumed = status.indent.length + status.kw.length + (status.punct === ':' ? 1 : 0);
        const rest = line.raw.slice(consumed);
        out.push(
          `<div class="rich-line rich-status rich-status-${status.cls}">` +
            indent +
            `<span class="rich-status-badge rich-status-badge-${status.cls}">${escapeHtml(status.kw.toUpperCase())}</span>` +
            (punct ? `<span class="rich-status-punct">${punct}</span>` : '') +
            enrichInline(rest) +
          `</div>`
        );
        i++; continue;
      }

      // Low-signal lines (npm/electron-builder progress, dep warns).
      // Dim only; never hide. Inline classifier still runs so URLs /
      // `code` / paths inside the dim line stay scannable.
      if (isRichLowSignal(plain)) {
        inCmdOutput = false;
        out.push(`<div class="rich-line rich-dim">${enrichInline(line.raw)}</div>`);
        i++; continue;
      }

      // v2 default prose. If we're still inside a command's output
      // window (set when the previous block was a shell line and
      // never cleared by a block detector), tag the line as
      // .rich-cmd-output so CSS can mute it. Otherwise it's a
      // normal prose line.
      const proseCls = inCmdOutput ? 'rich-line rich-cmd-output' : 'rich-line';
      out.push(`<div class="${proseCls}">${enrichInline(line.raw)}</div>`);
      i++;
    }
    return out.join('');
  } catch (err) {
    console.warn('rich output render failed:', err);
    return renderRichFallback(input);
  }
}


/* ────────────────────────────────────────────────────────────────── */

const OUTPUT_MODE_KEY = 'cam_desktop_output_mode'; // 'plain' | 'rich' | 'terminal' | 'browse'
const OUTPUT_MODE_DEFAULT_KEY = 'cam_desktop_output_mode_default_v2';
const OUTPUT_MODE_DEFAULT = 'terminal';
export const OUTPUT_HISTORY_INITIAL_LINES = 200;
export const OUTPUT_HISTORY_STEPS = [200, 1000, 2000, 4000, 8000];
const TERMINAL_AGENT_STATUSES = new Set(['completed', 'failed', 'timeout', 'killed']);
const TERMINAL_MIN_NOTIFY_COLS = 2;
const TERMINAL_MIN_NOTIFY_WIDTH = 120;
// Hard renderer-side deadline for one bridge.open attempt. The main-side
// budget is bounded (probe + connect x2 + 15s channel open), but a dead
// endpoint chains several of those; without this, a hung open latches
// termOpening / terminalRefreshPending forever and locks the UI.
const ATTACH_WATCHDOG_MS = 45000;

/* ─────────── Browse v1: language detection + highlighter ───────────
 *
 * Lightweight per-language tokenizer for the Workspace Browse
 * preview pane. No CDN, no dependency. Each language config is a
 * small object with keyword set + comment/string syntax flags;
 * `browseHighlight()` runs ONE bounded sweep per line and emits
 * HTML-escaped tokens wrapped in `.tok-*` spans. Lines longer than
 * BROWSE_HL_LINE_MAX or files larger than BROWSE_HL_FILE_MAX fall
 * back to plain `escapeHtml(text)` so a runaway minified blob can
 * never lock the renderer.
 *
 * Selectability: the highlighter only adds `<span>` wrappers
 * around already-escaped text; the `<pre>` containing the result
 * stays a normal text container and supports Ctrl+C selection.
 */

const BROWSE_HL_FILE_MAX = 2 * 1024 * 1024;   // 2 MiB
const BROWSE_HL_LINE_MAX = 800;

function _browseEscapeHtml(s) {
  return String(s == null ? '' : s)
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;');
}

export function browseLanguageFromName(name) {
  const lower = String(name || '').toLowerCase();
  const dot = lower.lastIndexOf('.');
  const ext = dot >= 0 ? lower.slice(dot) : '';
  const base = dot >= 0 ? lower.slice(0, dot) : lower;
  switch (ext) {
    case '.py':                                       return 'python';
    case '.pyi':                                      return 'python';
    case '.js': case '.mjs': case '.cjs':             return 'js';
    case '.ts':                                       return 'ts';
    case '.tsx':                                      return 'tsx';
    case '.jsx':                                      return 'jsx';
    case '.c': case '.h':                             return 'c';
    case '.cpp': case '.cc': case '.cxx':
    case '.hpp': case '.hxx':                         return 'cpp';
    case '.java':                                     return 'java';
    case '.sh': case '.bash': case '.zsh':            return 'shell';
    case '.json':                                     return 'json';
    case '.css':                                      return 'css';
    case '.html': case '.htm':                        return 'html';
    case '.xml': case '.svg':                         return 'xml';
    case '.md': case '.markdown':                     return 'md';
    case '.v':                                        return 'verilog';
    case '.sv': case '.svh':                          return 'verilog';
    case '.yaml': case '.yml':                        return 'yaml';
    case '.toml':                                     return 'toml';
    default:
      // Filename hints (no extension).
      if (base === 'dockerfile') return 'shell';
      if (base === 'makefile')   return 'shell';
      return 'plain';
  }
}

const _BR_KW_C = ['auto','break','case','char','const','continue','default','do','double','else','enum','extern','float','for','goto','if','inline','int','long','register','restrict','return','short','signed','sizeof','static','struct','switch','typedef','union','unsigned','void','volatile','while','_Bool','_Complex','_Imaginary'];
const _BR_KW_CPP = _BR_KW_C.concat(['bool','catch','class','constexpr','delete','dynamic_cast','explicit','export','false','friend','mutable','namespace','new','noexcept','nullptr','operator','override','private','protected','public','reinterpret_cast','static_cast','template','this','throw','true','try','typeid','typename','using','virtual','wchar_t']);
const _BR_KW_JAVA = ['abstract','assert','boolean','break','byte','case','catch','char','class','const','continue','default','do','double','else','enum','extends','false','final','finally','float','for','goto','if','implements','import','instanceof','int','interface','long','native','new','null','package','private','protected','public','return','short','static','strictfp','super','switch','synchronized','this','throw','throws','transient','true','try','void','volatile','while','var','yield','record','sealed','permits'];
const _BR_KW_JS = ['async','await','break','case','catch','class','const','continue','debugger','default','delete','do','else','export','extends','false','finally','for','from','function','if','import','in','instanceof','let','new','null','of','return','static','super','switch','this','throw','true','try','typeof','undefined','var','void','while','with','yield'];
const _BR_KW_TS = _BR_KW_JS.concat(['abstract','any','as','boolean','declare','enum','implements','interface','is','keyof','module','namespace','never','number','object','private','protected','public','readonly','satisfies','string','symbol','type','unknown']);
const _BR_KW_PY = ['False','None','True','and','as','assert','async','await','break','class','continue','def','del','elif','else','except','finally','for','from','global','if','import','in','is','lambda','match','case','nonlocal','not','or','pass','raise','return','try','while','with','yield'];
const _BR_KW_SH = ['if','then','else','elif','fi','for','do','done','while','until','case','esac','in','function','return','exit','break','continue','export','source','local','readonly','select','time','let','declare','typeset','unset','shift','trap','set','test','eval','printf','echo'];
const _BR_KW_VERILOG = ['always','always_comb','always_ff','always_latch','assign','begin','case','casex','casez','default','defparam','disable','do','else','end','endcase','endfunction','endgenerate','endinterface','endmodule','endpackage','endpackage','endprogram','endproperty','endsequence','endspecify','endtask','enum','event','export','extern','final','for','forever','fork','function','generate','genvar','if','ifnone','iff','import','initial','inout','input','interface','join','join_any','join_none','localparam','logic','module','negedge','output','package','packed','parameter','posedge','program','property','pulldown','pullup','realtime','ref','reg','repeat','return','sequence','signed','specify','specparam','static','struct','supply0','supply1','task','tri','tri0','tri1','triand','trior','typedef','union','unique','unique0','unsigned','use','var','vectored','virtual','wait','wand','while','wire','wor','xnor','xor','byte','shortint','int','longint','bit','logic','reg','real','shortreal','time','realtime'];
const _BR_KW_YAML = ['true','false','null','yes','no','on','off'];

const BROWSE_LANG_CONFIG = {
  python: {
    keywords:        new Set(_BR_KW_PY),
    lineCommentRe:   /(?<=^|\s)#[^\n]*/.source,
    stringRes: [
      '"""(?:\\\\.|[^"\\\\]|"(?!""))*"""',     // triple double
      "'''(?:\\\\.|[^'\\\\]|'(?!''))*'''",       // triple single
      '"(?:\\\\.|[^"\\\\\\n])*"',
      "'(?:\\\\.|[^'\\\\\\n])*'",
    ],
  },
  js:  { keywords: new Set(_BR_KW_JS),  lineCommentRe: '\\/\\/[^\\n]*', stringRes: ['`(?:\\\\.|[^`\\\\])*`', '"(?:\\\\.|[^"\\\\\\n])*"', "'(?:\\\\.|[^'\\\\\\n])*'"] },
  ts:  { keywords: new Set(_BR_KW_TS),  lineCommentRe: '\\/\\/[^\\n]*', stringRes: ['`(?:\\\\.|[^`\\\\])*`', '"(?:\\\\.|[^"\\\\\\n])*"', "'(?:\\\\.|[^'\\\\\\n])*'"] },
  jsx: { keywords: new Set(_BR_KW_JS),  lineCommentRe: '\\/\\/[^\\n]*', stringRes: ['`(?:\\\\.|[^`\\\\])*`', '"(?:\\\\.|[^"\\\\\\n])*"', "'(?:\\\\.|[^'\\\\\\n])*'"] },
  tsx: { keywords: new Set(_BR_KW_TS),  lineCommentRe: '\\/\\/[^\\n]*', stringRes: ['`(?:\\\\.|[^`\\\\])*`', '"(?:\\\\.|[^"\\\\\\n])*"', "'(?:\\\\.|[^'\\\\\\n])*'"] },
  c:   { keywords: new Set(_BR_KW_C),   lineCommentRe: '\\/\\/[^\\n]*', stringRes: ['"(?:\\\\.|[^"\\\\\\n])*"', "'(?:\\\\.|[^'\\\\\\n])*'"] },
  cpp: { keywords: new Set(_BR_KW_CPP), lineCommentRe: '\\/\\/[^\\n]*', stringRes: ['R"\\((?:[^)]|\\)(?!"))*\\)"', '"(?:\\\\.|[^"\\\\\\n])*"', "'(?:\\\\.|[^'\\\\\\n])*'"] },
  java:{ keywords: new Set(_BR_KW_JAVA),lineCommentRe: '\\/\\/[^\\n]*', stringRes: ['"(?:\\\\.|[^"\\\\\\n])*"', "'(?:\\\\.|[^'\\\\\\n])*'"] },
  shell: {
    keywords:        new Set(_BR_KW_SH),
    lineCommentRe:   '(?<=^|\\s)#[^\\n]*',
    stringRes: ['"(?:\\\\.|[^"\\\\])*"', "'[^'\\n]*'", '`[^`\\n]*`'],
  },
  json: { keywords: new Set(['true','false','null']),
          lineCommentRe: null,
          stringRes: ['"(?:\\\\.|[^"\\\\\\n])*"'] },
  css:  { keywords: new Set(['important','from','to']),
          lineCommentRe: null,
          stringRes: ['"(?:\\\\.|[^"\\\\\\n])*"', "'(?:\\\\.|[^'\\\\\\n])*'"] },
  yaml: { keywords: new Set(_BR_KW_YAML),
          lineCommentRe: '(?<=^|\\s)#[^\\n]*',
          stringRes: ['"(?:\\\\.|[^"\\\\\\n])*"', "'(?:\\\\.|[^'\\\\\\n])*'"] },
  toml: { keywords: new Set(['true','false']),
          lineCommentRe: '(?<=^|\\s)#[^\\n]*',
          stringRes: ['"""(?:\\\\.|[^"\\\\])*"""', "'''[^']*'''", '"(?:\\\\.|[^"\\\\\\n])*"', "'[^'\\n]*'"] },
  verilog: { keywords: new Set(_BR_KW_VERILOG),
             lineCommentRe: '\\/\\/[^\\n]*',
             stringRes: ['"(?:\\\\.|[^"\\\\\\n])*"'] },
};

// Pre-compile a per-language combined regex with named groups so the
// per-line scan stays a single linear pass. Reused across calls.
const _BROWSE_LANG_RE = {};
function _browseLangRegex(lang) {
  if (_BROWSE_LANG_RE[lang]) return _BROWSE_LANG_RE[lang];
  const cfg = BROWSE_LANG_CONFIG[lang];
  if (!cfg) return null;
  const parts = [];
  if (cfg.lineCommentRe) parts.push(`(?<cmt>${cfg.lineCommentRe})`);
  if (cfg.stringRes && cfg.stringRes.length) {
    parts.push(`(?<str>${cfg.stringRes.join('|')})`);
  }
  // Number literal — int / float / hex / octal / bin.
  parts.push('(?<num>\\b(?:0[xX][0-9a-fA-F_]+|0[bB][01_]+|0[oO]?[0-7_]+|[0-9][0-9_]*(?:\\.[0-9_]+)?(?:[eE][+-]?[0-9_]+)?)\\b)');
  // Identifier — emit so we can keyword-test it. Underscore + letters
  // + digits. (We pass it through verbatim if not a keyword.)
  parts.push('(?<id>[A-Za-z_$][\\w$]*)');
  // Any other single char.
  parts.push('(?<other>.)');
  const re = new RegExp(parts.join('|'), 'g');
  _BROWSE_LANG_RE[lang] = re;
  return re;
}

function _browseHighlightLineGeneric(line, lang) {
  if (line.length === 0) return '';
  if (line.length > BROWSE_HL_LINE_MAX) return _browseEscapeHtml(line);
  const re = _browseLangRegex(lang);
  if (!re) return _browseEscapeHtml(line);
  const cfg = BROWSE_LANG_CONFIG[lang];
  // Reset lastIndex; the per-line regex is shared module-wide so a
  // previous bail-out could leave it non-zero.
  re.lastIndex = 0;
  let out = '';
  let m;
  // Iterating with exec rather than matchAll lets us bail out cleanly
  // if we ever see a zero-length match (shouldn't happen — `other`
  // always consumes one char).
  while ((m = re.exec(line))) {
    if (m.index === re.lastIndex) { re.lastIndex++; continue; }
    const g = m.groups || {};
    const raw = m[0];
    if (g.cmt) {
      out += `<span class="tok-comment">${_browseEscapeHtml(raw)}</span>`;
    } else if (g.str) {
      out += `<span class="tok-string">${_browseEscapeHtml(raw)}</span>`;
    } else if (g.num) {
      out += `<span class="tok-number">${_browseEscapeHtml(raw)}</span>`;
    } else if (g.id) {
      if (cfg.keywords.has(raw)) {
        out += `<span class="tok-keyword">${_browseEscapeHtml(raw)}</span>`;
      } else {
        // Function-call heuristic: identifier immediately followed by '('.
        // Cheap lookahead via the regex's lastIndex.
        const next = line.charCodeAt(re.lastIndex);
        if (next === 40 /* '(' */) {
          out += `<span class="tok-fn">${_browseEscapeHtml(raw)}</span>`;
        } else {
          out += _browseEscapeHtml(raw);
        }
      }
    } else {
      out += _browseEscapeHtml(raw);
    }
  }
  return out;
}

// HTML / XML highlighter — different shape (tags vs identifiers).
// Single-line approximation: we treat each line independently, so a
// multi-line attribute span gets escaped without highlighting. Good
// enough for browse preview.
function _browseHighlightLineHtml(line) {
  if (line.length > BROWSE_HL_LINE_MAX) return _browseEscapeHtml(line);
  // Match: comment, tag (with attrs), or text. The regex is a single
  // scan so we don't backtrack across tags.
  const TAG_RE = /(<!--[\s\S]*?-->)|(<\/?[A-Za-z][\w:-]*)((?:\s+[A-Za-z_:][\w:.-]*(?:\s*=\s*(?:"[^"]*"|'[^']*'|[^\s'">]+))?)*)\s*(\/?>)|([^<]+)/g;
  let out = '';
  let m;
  while ((m = TAG_RE.exec(line))) {
    if (m[1]) {
      out += `<span class="tok-comment">${_browseEscapeHtml(m[1])}</span>`;
    } else if (m[2]) {
      const head = m[2];               // "<tag" or "</tag"
      const attrsRaw = m[3] || '';
      const close = m[4] || '';
      out += `<span class="tok-tag">${_browseEscapeHtml(head)}</span>`;
      // Attributes: cheap split on `\s+` keeping the attr=value chunks.
      const attrRe = /\s+([A-Za-z_:][\w:.-]*)(\s*=\s*(?:"[^"]*"|'[^']*'|[^\s'">]+))?/g;
      let am;
      while ((am = attrRe.exec(attrsRaw))) {
        out += _browseEscapeHtml(am[0].slice(0, am[0].indexOf(am[1])));
        out += `<span class="tok-attr">${_browseEscapeHtml(am[1])}</span>`;
        if (am[2]) {
          const eqAndVal = am[2];
          const eq = eqAndVal.indexOf('=');
          out += _browseEscapeHtml(eqAndVal.slice(0, eq + 1));
          const val = eqAndVal.slice(eq + 1).trim();
          const lead = eqAndVal.slice(eq + 1, eqAndVal.length - val.length);
          out += _browseEscapeHtml(lead);
          out += `<span class="tok-string">${_browseEscapeHtml(val)}</span>`;
        }
      }
      out += `<span class="tok-tag">${_browseEscapeHtml(close)}</span>`;
    } else if (m[5]) {
      out += _browseEscapeHtml(m[5]);
    }
  }
  return out;
}

export function browseHighlight(text, lang) {
  const src = String(text == null ? '' : text);
  if (!src) return '';
  if (lang === 'plain' || !BROWSE_LANG_CONFIG[lang] && lang !== 'html' && lang !== 'xml') {
    return _browseEscapeHtml(src);
  }
  if (src.length > BROWSE_HL_FILE_MAX) return _browseEscapeHtml(src);
  const lines = src.split('\n');
  const lineFn = (lang === 'html' || lang === 'xml')
    ? _browseHighlightLineHtml
    : (line) => _browseHighlightLineGeneric(line, lang);
  return lines.map(lineFn).join('\n');
}

/* ─────────── Browse v1: local markdown preview ───────────
 *
 * Tiny, safe-by-default markdown → HTML renderer. No raw HTML
 * passthrough, no script tags, no inline `on*` attributes, no
 * unescaped attribute values. Headings, hr, fenced code, inline
 * code, bold/italic, links, lists, blockquote, paragraphs. The
 * fenced code block also passes through `browseHighlight()` when
 * the fence carries a known language label.
 */

function _mdInline(text) {
  let s = _browseEscapeHtml(text);
  // Inline code first so emphasis inside it doesn't trip the patterns.
  s = s.replace(/`([^`\n]+)`/g, (_, body) => `<code class="md-code">${body}</code>`);
  // Bold (**), italic (*), bold (__), italic (_), strike (~~).
  s = s.replace(/\*\*([^*][\s\S]*?[^*])\*\*/g, '<strong>$1</strong>');
  s = s.replace(/__([^_][\s\S]*?[^_])__/g, '<strong>$1</strong>');
  s = s.replace(/(^|\W)\*([^*\n][^*\n]*?)\*(?=\W|$)/g, '$1<em>$2</em>');
  s = s.replace(/(^|\W)_([^_\n][^_\n]*?)_(?=\W|$)/g, '$1<em>$2</em>');
  s = s.replace(/~~([^~\n][\s\S]*?[^~])~~/g, '<del>$1</del>');
  // Links: [text](target). We only accept http/https/mailto or
  // relative targets. Anything else is rendered as inert text.
  s = s.replace(/\[([^\]\n]+)\]\(([^)\s]+)\)/g,
    (_, label, href) => {
      const safeHref = String(href)
        .replace(/&amp;/g, '&').replace(/&lt;/g, '<').replace(/&gt;/g, '>')
        .replace(/[<>"\s]/g, '');
      const hasProtocol = /^[A-Za-z][A-Za-z0-9+.-]*:/i.test(safeHref);
      const allowed = /^https?:\/\//i.test(safeHref) || /^mailto:/i.test(safeHref) ||
        (!hasProtocol && /^(\.{0,2}\/|[A-Za-z0-9_.-]+(?:\/|$))/i.test(safeHref));
      if (!allowed) return `<span class="md-link-inert">${label}</span>`;
      const isExternal = /^https?:\/\//i.test(safeHref);
      const target = isExternal ? ' target="_blank" rel="noreferrer noopener"' : '';
      return `<a href="${_browseEscapeHtml(safeHref)}" class="md-link"${target}>${label}</a>`;
    });
  return s;
}

/** Split a YAML front-matter block off the document (same mini-parser
 *  as the file-browser preview: key/value rows, arrays flattened). */
function _browseSplitFrontMatter(md) {
  const m = /^---\r?\n([\s\S]*?)\r?\n---\r?\n?/.exec(String(md || ''));
  if (!m) return { metaRows: [], body: String(md || '') };
  const rows = [];
  let cur = null;
  for (const line of m[1].split(/\r?\n/)) {
    const kv = /^([A-Za-z0-9_.-]+):\s*(.*)$/.exec(line);
    if (kv) { cur = { k: kv[1], v: kv[2].trim() }; rows.push(cur); continue; }
    const item = /^\s+-\s+(.*)$/.exec(line);
    if (item && cur) { cur.v += (cur.v ? ', ' : '') + item[1].trim(); continue; }
    if (cur) cur.v += ' ' + line.trim();
  }
  return { metaRows: rows, body: String(md || '').slice(m[0].length) };
}

export function browseMarkdownToHtml(src) {
  // Vendored marked + DOMPurify (loaded in desktop.html): real GFM
  // tables, front matter as a metadata table. The previous hand-rolled
  // line parser had no table/front-matter support — pipe tables showed
  // as raw text. Fallback to an escaped pre if the vendor scripts are
  // somehow absent, so the viewer never breaks.
  if (typeof marked === 'undefined' || typeof DOMPurify === 'undefined') {
    return `<pre class="md-pre"><code class="md-codeblock">${_browseEscapeHtml(src)}</code></pre>`;
  }
  const { metaRows, body } = _browseSplitFrontMatter(src);
  const metaHtml = metaRows.length
    ? '<table class="md-meta"><tbody>' + metaRows.map(r =>
        `<tr><th>${_browseEscapeHtml(r.k)}</th><td>${_browseEscapeHtml(r.v)}</td></tr>`).join('') + '</tbody></table>'
    : '';
  return metaHtml + DOMPurify.sanitize(marked.parse(body));
}

export function nextOutputHistoryState(lines = OUTPUT_HISTORY_INITIAL_LINES, full = false) {
  if (full) {
    return { lines: Number(lines) || OUTPUT_HISTORY_STEPS[OUTPUT_HISTORY_STEPS.length - 1], full: true };
  }
  const current = Number(lines) || OUTPUT_HISTORY_INITIAL_LINES;
  const next = OUTPUT_HISTORY_STEPS.find(n => n > current);
  if (next) return { lines: next, full: false };
  return { lines: current, full: true };
}

export function mountAgentConsole({ api, state, showToast, setMode }) {
  const titleEl = document.getElementById('agent-header-title');
  const metaEl = document.getElementById('agent-header-meta');
  const outputEl = document.getElementById('agent-output');
  const outputRichEl = document.getElementById('agent-output-rich');
  const terminalEl = document.getElementById('agent-terminal');
  const browseEl                  = document.getElementById('agent-browse');
  const browseBreadcrumbEl        = document.getElementById('agent-browse-breadcrumb');
  const browseEntriesEl           = document.getElementById('agent-browse-entries');
  const browseStatusEl            = document.getElementById('agent-browse-status');
  const browsePreviewNameEl       = document.getElementById('agent-browse-preview-name');
  const browsePreviewSizeEl       = document.getElementById('agent-browse-preview-size');
  const browsePreviewBodyEl       = document.getElementById('agent-browse-preview-body');
  const browsePreviewMdEl         = document.getElementById('agent-browse-preview-md');
  const browseMdToggleEl          = document.getElementById('agent-browse-preview-mode-toggle');
  const browseDownloadBtn         = document.getElementById('agent-browse-download');
  const extBtn                    = document.getElementById('agent-ext-btn');
  const extMenu                   = document.getElementById('agent-ext-menu');

  // The bridge listener must live before ANY extension view opens —
  // not only when the Extensions page mounted. Without it, a view
  // opened straight from the agent page (Ext▾) posts bridge calls into
  // the void and the view hangs at "loading…" (idempotent install).
  installExtBridge(api);

  // Per-agent extensions: the Ext▾ menu lists extensions whose manifest
  // declares mounts: [agent] OR whose platform attribute show_in_agent_menu
  // is set to true in Extensions → Settings. Native ones open their built-in
  // page (wrapped in the uniform chrome); view ones go to the unified
  // dedicated extension page (Extensions mode) with Back returning here.
  function openAgentExtension(ext) {
    const a = selectedAgent && selectedAgent();
    if (!a) return;
    if (ext.native) {
      applyExtChrome({ nativeName: ext.native, ext, returnTo: 'agents', setMode });
      if (typeof setMode === 'function') setMode(ext.native);
      return;
    }
    if (typeof setMode === 'function') setMode('extensions');
    openExtensionView(ext, {
      bindContext: { agentId: a.id, contextName: a.context_name || '' },
      returnTo:    'agents',
    });
  }
  if (extBtn && extMenu) {
    extBtn.addEventListener('click', async (e) => {
      e.stopPropagation();
      if (!extMenu.hidden) { extMenu.hidden = true; return; }
      let exts = [];
      try {
        const r = await api.listExtensions();
        const all = ((r && r.extensions) || []).filter(x => x.enabled !== false && (x.hasView || x.native));
        // Honor the show_in_agent_menu platform attribute (default false).
        const withCfg = await Promise.all(all.map(async (x) => {
          if ((x.mounts || []).includes('agent')) return { x, show: true };
          try {
            const cr = await api.extConfigGet(x.name);
            return { x, show: !!(cr && cr.config && cr.config.show_in_agent_menu) };
          } catch (_) {
            return { x, show: false };
          }
        }));
        exts = withCfg.filter(({ show }) => show).map(({ x }) => x);
      } catch (_) {}
      extMenu.innerHTML = exts.length
        ? exts.map((x, i) => `<button type="button" class="agent-ext-item" data-i="${i}">${escapeHtml(x.title || x.name)}</button>`).join('')
        : '<div class="agent-ext-empty">No agent extensions (mounts: agent)</div>';
      extMenu.querySelectorAll('.agent-ext-item').forEach(btn => {
        btn.addEventListener('click', () => {
          const x = exts[Number(btn.dataset.i)];
          extMenu.hidden = true;
          if (x) openAgentExtension(x);
        });
      });
      extMenu.hidden = false;
      const closer = (ev) => {
        if (!extMenu.contains(ev.target) && ev.target !== extBtn) {
          extMenu.hidden = true;
          document.removeEventListener('click', closer);
        }
      };
      setTimeout(() => document.addEventListener('click', closer), 0);
    });
  }
  const browseMdToggleBtns        = browseMdToggleEl
    ? browseMdToggleEl.querySelectorAll('.agent-browse-md-btn')
    : [];
  const inputEl = document.getElementById('composer-input');
  const sendBtn = document.getElementById('composer-send');
  const composer = document.getElementById('agent-composer');
  const quickKeyBtns = composer.querySelectorAll('.btn-quick');
  const expandKeysBtn = document.getElementById('expand-keys');
  const extraKeysEl = document.getElementById('extra-keys');
  const modeBtns = document.querySelectorAll('.output-mode-btn[data-mode]');
  const attachBtn = document.getElementById('composer-attach');
  const fileInput = document.getElementById('composer-file-input');
  const uploadStatusEl = document.getElementById('composer-upload-status');
  let pollTimer = null;
  let outputLoadingLabel = '';
  let fetchStatusLabel = '';
  let outputHashPlain = null;
  let outputHashRich = null;
  let inflightOutput = false;
  let inflightHistory = false;
  let pendingHistoryLoad = false;
  let pendingOutputRefresh = false;
  let currentAgentId = null;
  const composerDrafts = new Map();
  let autoScroll = true;
  let composing = false; // IME composition state
  let outputHistoryLines = OUTPUT_HISTORY_INITIAL_LINES;
  let outputHistoryFull = false;
  let historyEndChecked = false;
  let historyStatusText = '';
  let historyStatusKind = 'info';
  let historyStatusTimer = null;
  const TERMINAL_CACHE_LIMIT = 6;
  const terminalSessions = new Map(); // agentId -> { term, fit, container, sessionId, opening, lastUsed, hasConnected }
  let term = null;
  let termFit = null;
  let termSessionId = null;
  let termAgentId = null;
  let termOpening = false;
  let termUnsubData = null;
  let termUnsubStatus = null;
  let terminalTabsToggleWired = false;
  let termResizeObserver = null;
  let termThemeObserver = null;
  let terminalAttachBtn = null;
  let terminalAttachHint = null;
  let terminalAttachStatus = null;
  let terminalAttachStatusTimer = null;
  let terminalAttachStatusOwner = null;   // agentId owning a persistent (ttl=0) status
  // Unexpected-drop auto-reconnect: transport drops get the full backoff
  // ladder (flaps are usually transient); remote exits get two quick
  // attempts only (a dead agent/tmux won't heal by retrying). After
  // exhaustion the UI falls back to the keystroke prompt, as before.
  const AUTO_RECONNECT_DELAYS_TRANSPORT = [0, 2000, 5000, 12000, 30000];
  const AUTO_RECONNECT_DELAYS_EXIT = [0, 3000];
  const TRANSIENT_ATTACH_ERRORS = new Set(['exec_timeout', 'exec_failed', 'connect_timeout', 'connect_lost', 'watchdog_timeout']);
  // Background retry after the foreground ladder exhausts: a quick
  // first attempt so the state never looks frozen, then a slow loop
  // until success or the entry is closed. A failure budget resets only
  // after the channel SUSTAINS >10s, so "connected but instantly
  // dropped" can never re-arm the ladder into an infinite loop.
  const AUTO_RECONNECT_BG_FIRST_MS = 10000;
  const AUTO_RECONNECT_BG_INTERVAL_MS = 30000;
  const RECONNECT_SUSTAIN_MS = 10000;
  let terminalActionBar = null;
  let terminalHistoryBtn = null;
  let terminalBottomBtn = null;
  let terminalRefreshBtn = null;
  let terminalTabsEl = null;
  let terminalRefreshPending = false;
  let terminalAttachmentPending = false;
  let terminalTmuxRefreshPending = false;
  let filePickMode = 'composer';
  // Workspace Browser (CAM-DESK-FILE-010..017) state. browseAgentId
  // tracks which agent we last loaded; switching agents resets the
  // path back to root. browseInflight is a guard against double
  // requests while the user clicks around. browseLastFile preserves
  // the active preview so a re-render after a list refresh keeps it.
  let browseAgentId   = null;
  let browsePath      = '';
  let browseEntries   = null;
  let browseRoot      = '';
  let browseInflight  = false;
  let browseLastFile  = null;     // { path, name }
  // Browse v1 preview state. `browseLastContent` is the most recent
  // file body (for the Raw/Preview toggle on markdown — never
  // refetched). `browseLastLang` is the language detected from the
  // file name. `browseMdMode` is 'preview' or 'raw'.
  let browseLastContent = null;
  let browseLastLang    = 'plain';
  const BROWSE_MD_MODE_KEY = 'cam_desktop_browse_md_mode';
  function readBrowseMdMode() {
    try {
      const v = localStorage.getItem(BROWSE_MD_MODE_KEY);
      return v === 'raw' ? 'raw' : 'preview';
    } catch { return 'preview'; }
  }
  let browseMdMode = readBrowseMdMode();

  function readOutputMode() {
    try {
      // One-time migration: existing installs often persisted Rich as the
      // prior default. Move them to Terminal once; after that, preserve
      // whatever mode the user explicitly chooses.
      if (localStorage.getItem(OUTPUT_MODE_DEFAULT_KEY) !== 'terminal') {
        localStorage.setItem(OUTPUT_MODE_DEFAULT_KEY, 'terminal');
        localStorage.setItem(OUTPUT_MODE_KEY, OUTPUT_MODE_DEFAULT);
        return OUTPUT_MODE_DEFAULT;
      }
      const v = localStorage.getItem(OUTPUT_MODE_KEY);
      return (v === 'plain' || v === 'rich' || v === 'terminal' || v === 'browse') ? v : OUTPUT_MODE_DEFAULT;
    } catch { return OUTPUT_MODE_DEFAULT; }
  }
  let outputMode = readOutputMode();

  function activePane() {
    if (outputMode === 'terminal') return terminalEl || outputEl;
    if (outputMode === 'browse')   return browseEl   || outputEl;
    return outputMode === 'rich' ? outputRichEl : outputEl;
  }

  function resetOutputHistory() {
    outputHistoryLines = OUTPUT_HISTORY_INITIAL_LINES;
    outputHistoryFull = false;
    historyEndChecked = false;
    inflightHistory = false;
    pendingHistoryLoad = false;
    historyStatusText = '';
    historyStatusKind = 'info';
    if (historyStatusTimer) {
      clearTimeout(historyStatusTimer);
      historyStatusTimer = null;
    }
  }

  function noteHistoryForText(text, full = false) {
    const lineCount = text ? String(text).split('\n').length : 0;
    const requested = Math.max(outputHistoryLines, OUTPUT_HISTORY_INITIAL_LINES);
    const covering = OUTPUT_HISTORY_STEPS.find(n => n >= Math.max(lineCount, requested)) ||
      OUTPUT_HISTORY_STEPS[OUTPUT_HISTORY_STEPS.length - 1];
    outputHistoryLines = Math.max(outputHistoryLines, covering);
    if (full) outputHistoryFull = true;
  }

  function outputLineCount(text) {
    if (typeof text !== 'string' || !text) return 0;
    return text.split('\n').length;
  }

  function setHistoryStatus(text, kind = 'info', ttl = 2400) {
    historyStatusText = text || '';
    historyStatusKind = kind || 'info';
    if (historyStatusTimer) {
      clearTimeout(historyStatusTimer);
      historyStatusTimer = null;
    }
    if (historyStatusText && ttl > 0) {
      historyStatusTimer = setTimeout(() => {
        historyStatusText = '';
        historyStatusTimer = null;
        updateHistoryControls();
      }, ttl);
    }
    updateHistoryControls();
  }

  function isTerminalAgent(agent) {
    return TERMINAL_AGENT_STATUSES.has(agent?.status);
  }

  function selectedAgent() {
    const id = state.get('selectedAgentId');
    if (!id) return null;
    return (state.get('agents') || []).find(a => a.id === id) || null;
  }

  function bumpAndRefreshUserActivity(agentId) {
    bumpUserActivity(agentId);
    try { state.set('agents', [...(state.get('agents') || [])]); } catch { /* noop */ }
  }

  function isRelayRequestTimeout(err) {
    return String(err?.message || err || "").toLowerCase().includes("relay request timeout");
  }

  function refreshOutputAfterSend() {
    if (outputMode !== 'plain' && outputMode !== 'rich') return;
    startFetchStatusTimer('Fetching');
    if (inflightOutput || inflightHistory) {
      pendingOutputRefresh = true;
      return;
    }
    void loadOutput({ viaPoll: false });
  }

  function clearOutputLoadingTimer() {
    outputLoadingLabel = '';
  }

  function clearFetchStatusTimer() {
    fetchStatusLabel = '';
    if (sendStatusPill) {
      sendStatusPill.textContent = '';
      sendStatusPill.hidden = true;
    }
  }

  function startFetchStatusTimer(label = 'Fetching') {
    if (fetchStatusLabel === label) return;
    fetchStatusLabel = label;
    if (sendStatusPill) {
      sendStatusPill.textContent = `${label}...`;
      sendStatusPill.hidden = false;
    }
  }

  function startOutputLoadingTimer(label = 'Loading') {
    if (outputLoadingLabel === label) return;
    outputLoadingLabel = label;
    renderPlaceholder(`${label}...`);
  }

  function saveComposerDraft(agentId = currentAgentId) {
    if (!agentId || !inputEl) return;
    const value = inputEl.value || '';
    if (value) composerDrafts.set(agentId, value);
    else composerDrafts.delete(agentId);
  }

  function restoreComposerDraft(agentId = currentAgentId) {
    if (!inputEl) return;
    inputEl.value = agentId ? (composerDrafts.get(agentId) || '') : '';
  }

  function isAgentsMode() {
    return (state.get('mode') || 'agents') === 'agents';
  }

  function renderPlaceholder(text) {
    const pane = activePane();
    pane.textContent = text;
    pane.classList.add('placeholder');
  }

  function isConnected() {
    return (state.get('connectionMode') || 'disconnected') !== 'disconnected';
  }

  function isDirectConnection() {
    return (state.get('connectionMode') || 'disconnected') === 'direct';
  }

  function canUseTerminalMode() {
    return isDirectConnection() && !!termBridge();
  }

  function setEnabled(enabled) {
    inputEl.disabled = !enabled;
    sendBtn.disabled = !enabled;
    quickKeyBtns.forEach(b => { b.disabled = !enabled; });
    // CAM-DESK-INP-014: attach is enabled only when a running agent is
    // selected AND the app is connected.
    if (attachBtn) attachBtn.disabled = !(enabled && isConnected());
  }

  function renderHeader(agent) {
    if (!agent) {
      titleEl.textContent = 'No agent selected';
      metaEl.textContent = '';
      return;
    }
    const name = agent.task_name || agent.id?.slice(0, 8) || '';
    const displayStatus = agentDisplayStatus(agent);
    titleEl.innerHTML =
      `<span>${escapeHtml(name)}</span>` +
      `<span class="badge badge-${escapeHtml(displayStatus)}">${escapeHtml(displayStatus)}</span>`;
    const parts = [];
    if (agent.tool) parts.push(agent.tool);
    if (agent.context_name) parts.push(agent.context_name);
    if (agent.machine_host) parts.push(agent.machine_host.split('.')[0]);
    if (agent.started_at) parts.push(timeSince(agent.started_at));
    if (agent.exit_reason) parts.push(agent.exit_reason);
    metaEl.textContent = parts.join(' · ');
  }

  function syncModeToggle() {
    const terminalAllowed = canUseTerminalMode();
    // CAM-DESK-TERM-DEFAULT: terminal is ALWAYS the default mode. Never
    // auto-flip to rich when terminal isn't allowed — the terminal pane
    // shows in every connection state (empty/hint when not attachable).
    // Rich/plain/browse are manual "assistant" modes the user must pick.
    modeBtns.forEach(b => {
      const active = b.dataset.mode === outputMode;
      b.setAttribute('aria-pressed', active ? 'true' : 'false');
      if (b.dataset.mode === 'terminal') {
        b.disabled = !terminalAllowed;
        b.title = terminalAllowed
          ? 'Attach to the selected agent over Direct SSH'
          : 'Terminal mode is the default — connect a Direct endpoint to attach';
      }
    });
    if (outputMode === 'terminal') {
      outputEl.setAttribute('hidden', '');
      outputRichEl.setAttribute('hidden', '');
      if (terminalEl) terminalEl.removeAttribute('hidden');
      if (browseEl)   browseEl.setAttribute('hidden', '');
      if (composer) composer.hidden = true;
      scheduleTerminalFit();
    } else if (outputMode === 'rich') {
      outputEl.setAttribute('hidden', '');
      outputRichEl.removeAttribute('hidden');
      if (terminalEl) terminalEl.setAttribute('hidden', '');
      if (browseEl)   browseEl.setAttribute('hidden', '');
      if (composer) composer.hidden = false;
    } else if (outputMode === 'browse') {
      outputEl.setAttribute('hidden', '');
      outputRichEl.setAttribute('hidden', '');
      if (terminalEl) terminalEl.setAttribute('hidden', '');
      if (browseEl)   browseEl.removeAttribute('hidden');
      // Browse is read-only — the composer/quick-keys don't apply.
      // Keep them hidden so the user isn't tempted to send input
      // into a file-preview pane.
      if (composer) composer.hidden = true;
    } else {
      outputRichEl.setAttribute('hidden', '');
      if (terminalEl) terminalEl.setAttribute('hidden', '');
      if (browseEl)   browseEl.setAttribute('hidden', '');
      outputEl.removeAttribute('hidden');
      if (composer) composer.hidden = false;
    }
    updateTerminalAttachControls();
  }

  function termBridge() {
    return window.CamBridge && window.CamBridge.term ? window.CamBridge.term : null;
  }

  function sendTerminalKeys(ent, data) {
    if (!ent || !ent.sessionId || !data) return false;
    const bridge = termBridge();
    if (!bridge || typeof bridge.input !== 'function') return false;
    try {
      bridge.input({ sessionId: ent.sessionId, data });
      return true;
    } catch (_) {
      return false;
    }
  }

  async function enterTerminalCopyMode(ent) {
    if (!ent || ent.copyModeActive || !ent.sessionId) return false;
    if (!sendTerminalKeys(ent, '\x02[')) return false; // C-b [ → tmux copy mode
    ent.copyModeActive = true;
    ent.needsBottom = false;
    ent.forceBottomUntil = 0;
    updateTerminalTmuxControls();
    await new Promise((r) => setTimeout(r, 80));
    if (!ent.copyModeActive) return true;
    sendTerminalKeys(ent, '\x1b[5~'); // initial page up
    return true;
  }

  function exitTerminalCopyMode(ent) {
    if (!ent || !ent.copyModeActive) return false;
    sendTerminalKeys(ent, 'q'); // tmux copy-mode default exit
    ent.copyModeActive = false;
    updateTerminalTmuxControls();
    return true;
  }

  /** One renderer evidence line into main's userData/cam-desktop.log. */
  function alog(msg) {
    try {
      if (window.CamBridge && typeof window.CamBridge.diagLog === 'function') {
        window.CamBridge.diagLog(`[attach] ${msg}`);
      }
    } catch (_) {}
  }

  function attachmentBridge() {
    return window.CamBridge && window.CamBridge.files
      ? window.CamBridge.files
      : null;
  }

  async function pasteTerminalClipboardText(entry) {
    const bridge = attachmentBridge();
    if (!bridge || typeof bridge.readClipboardText !== 'function') {
      setTerminalAttachStatus('Clipboard paste is unavailable in this build.', 'error');
      return;
    }
    try {
      const r = await bridge.readClipboardText();
      if (r && r.ok) {
        const text = typeof r.text === 'string' ? r.text : '';
        if (text) {
          if (entry && entry.term && typeof entry.term.paste === 'function') entry.term.paste(text);
          return;
        }
      }
      if (!bridge.readClipboardAttachments) {
        setTerminalAttachStatus('Clipboard has no text. Use Attach for files/images.', 'info');
        return;
      }
      setTerminalAttachStatus('Reading clipboard attachment...', 'info');
      const picked = await bridge.readClipboardAttachments();
      if (!picked || !picked.ok || !picked.files || !picked.files.length) {
        const msg = picked && (picked.detail || picked.error) || 'clipboard has no text/file/image';
        setTerminalAttachStatus(`Paste ignored: ${msg}`, 'info');
        return;
      }
      for (let i = 0; i < picked.files.length; i++) {
        const f = picked.files[i];
        const progressText = picked.files.length > 1
          ? `Uploading clipboard file ${i + 1}/${picked.files.length}: ${f.filename}...`
          : `Uploading clipboard file: ${f.filename}...`;
        // eslint-disable-next-line no-await-in-loop
        await uploadBase64AndSend(f.filename, f.data, { progressText, delivery: 'terminal' });
      }
    } catch (e) {
      const msg = e && e.message || String(e);
      setTerminalAttachStatus(`Paste failed: ${msg}`, 'error');
    }
  }

  function writeTerminalStatus(text) {
    if (!term) return;
    term.write(`\r\n\x1b[2m${String(text || '')}\x1b[0m\r\n`);
  }

  function cssVar(name, fallback) {
    try {
      const v = getComputedStyle(document.body).getPropertyValue(name).trim();
      return v || fallback;
    } catch { return fallback; }
  }

  function terminalFontSizeFromCss() {
    const raw = cssVar('--output-font-size', '13px');
    const n = Number.parseFloat(String(raw).replace('px', ''));
    if (!Number.isFinite(n)) return 13;
    return Math.max(10, Math.min(22, n));
  }

  function terminalThemeFromCss() {
    return {
      background: cssVar('--terminal-bg', '#0d1117'),
      foreground: cssVar('--terminal-fg', '#e6edf3'),
      cursor: cssVar('--ansi-bright-blue', '#79c0ff'),
      cursorAccent: cssVar('--terminal-bg', '#0d1117'),
      selectionBackground: cssVar('--terminal-selection-bg', '#1f6feb66'),
      black: cssVar('--ansi-black', '#484f58'),
      red: cssVar('--ansi-red', '#ff7b72'),
      green: cssVar('--ansi-green', '#7ee787'),
      yellow: cssVar('--ansi-yellow', '#d29922'),
      blue: cssVar('--ansi-blue', '#79c0ff'),
      magenta: cssVar('--ansi-magenta', '#d2a8ff'),
      cyan: cssVar('--ansi-cyan', '#76e3ea'),
      white: cssVar('--ansi-white', '#c9d1d9'),
      brightBlack: cssVar('--ansi-bright-black', '#6e7681'),
      brightRed: cssVar('--ansi-bright-red', '#ffa198'),
      brightGreen: cssVar('--ansi-bright-green', '#56d364'),
      brightYellow: cssVar('--ansi-bright-yellow', '#e3b341'),
      brightBlue: cssVar('--ansi-bright-blue', '#a5d6ff'),
      brightMagenta: cssVar('--ansi-bright-magenta', '#e2c5ff'),
      brightCyan: cssVar('--ansi-bright-cyan', '#b3f0ff'),
      brightWhite: cssVar('--ansi-bright-white', '#ffffff'),
    };
  }

  function syncActiveTerminalEntry(agentId) {
    const ent = agentId ? terminalSessions.get(agentId) : null;
    // The status chrome is shared; a persistent status posted by another
    // agent's (possibly hung) attach must not shadow the selected one.
    if (terminalAttachStatusOwner && terminalAttachStatusOwner !== agentId
        && terminalAttachStatus && !terminalAttachStatus.hidden) {
      setTerminalAttachStatus('');
    }
    term = ent ? ent.term : null;
    termFit = ent ? ent.fit : null;
    termSessionId = ent ? ent.sessionId : null;
    termAgentId = ent ? ent.agentId : null;
    termOpening = ent ? !!ent.opening : false;
    // The chrome is shared, while tmux window metadata belongs to each cached
    // terminal. Restore the selected entry synchronously before the next
    // remote refresh so switching back never leaves an empty/stale tab strip.
    renderTerminalTabs(ent);
    updateTerminalAttachControls();
    updateTerminalTmuxControls();
    return ent || null;
  }

  function terminalEntryBySession(sessionId) {
    for (const ent of terminalSessions.values()) {
      if (ent && ent.sessionId === sessionId) return ent;
    }
    return null;
  }

  function applyTerminalAppearance() {
    const theme = terminalThemeFromCss();
    const fontSize = terminalFontSizeFromCss();
    if (terminalEl) {
      terminalEl.style.background = theme.background;
      terminalEl.style.setProperty('--terminal-chrome-bottom-inset', `${Math.round(fontSize * 2.3)}px`);
    }
    for (const ent of terminalSessions.values()) {
      if (!ent.term) continue;
      ent.term.options.theme = theme;
      ent.term.options.fontSize = fontSize;
    }
  }

  function ensureTerminalThemeObserver() {
    if (termThemeObserver || !window.MutationObserver || !document.body) return;
    termThemeObserver = new MutationObserver(() => {
      applyTerminalAppearance();
      scheduleTerminalFit();
    });
    termThemeObserver.observe(document.body, {
      attributes: true,
      attributeFilter: ['data-theme', 'style'],
    });
  }

  function terminalMeasuredCellSize(ent) {
    const fontSize = terminalFontSizeFromCss();
    try {
      const cell = ent && ent.term && ent.term._core
        && ent.term._core._renderService
        && ent.term._core._renderService.dimensions
        && ent.term._core._renderService.dimensions.css
        && ent.term._core._renderService.dimensions.css.cell;
      if (cell && cell.width > 0 && cell.height > 0) {
        return { width: cell.width, height: cell.height };
      }
    } catch (_) {}
    return { width: Math.max(6, fontSize * 0.62), height: Math.max(12, fontSize * 1.35) };
  }

  function recoverTinyTerminalSize(ent, rect) {
    if (!ent || !ent.term || !rect || rect.width < TERMINAL_MIN_NOTIFY_WIDTH) return;
    const proposed = ent.fit?.proposeDimensions?.();
    const cell = terminalMeasuredCellSize(ent);
    // FitAddon accounts for xterm padding and its scrollbar. Never inflate a
    // short/narrow visible pane to an assumed desktop size.
    const desiredCols = Math.max(2, Math.min(500, Math.floor(proposed?.cols || rect.width / cell.width)));
    const desiredRows = Math.max(2, Math.min(500, Math.floor(proposed?.rows || rect.height / cell.height)));
    if (ent.term.cols === desiredCols && ent.term.rows === desiredRows) return;
    try { ent.term.resize(desiredCols, desiredRows); } catch (_) {}
    try { ent.term.refresh && ent.term.refresh(0, Math.max(0, desiredRows - 1)); } catch (_) {}
  }
  function fitTerminalAndNotify(ent = syncActiveTerminalEntry(termAgentId)) {
    if (!ent || !ent.term) return false;
    const rect = ent.container && ent.container.getBoundingClientRect
      ? ent.container.getBoundingClientRect()
      : { width: 0, height: 0 };
    if (rect.width < TERMINAL_MIN_NOTIFY_WIDTH || rect.height < 40) return false;
    try { ent.fit && ent.fit.fit(); } catch (_) {}
    recoverTinyTerminalSize(ent, rect);
    const cols = Number(ent.term.cols) || 0;
    const rows = Number(ent.term.rows) || 0;
    // Guard against hidden/half-laid-out panes reporting tiny dimensions
    // during agent switches. Propagating that to ssh2 setWindow shrinks
    // the remote tmux client to ~10 columns. Wait for the delayed fit pass
    // instead of poisoning the server-side PTY size.
    if (cols < TERMINAL_MIN_NOTIFY_COLS || rows < 2) {
      return false;
    }
    // Skip the resize notify when the fitted size is unchanged. Every
    // setWindow makes tmux resize + redraw the whole pane, and on a
    // high-latency link that redraw burst is what made cached tab
    // switches feel slow — a same-size switch must not touch the network.
    const changed = cols !== ent.lastCols || rows !== ent.lastRows || ent._resizeDeferred;
    ent.lastCols = cols;
    ent.lastRows = rows;
    if (changed && ent.sessionId) {
      notifyTerminalResizeDebounced(ent);
    }
    return true;
  }

  /** Debounced PTY resize notify. Layout settles in bursts (scrollbar
   *  appearing, font loading, mode switch), and every intermediate size
   *  makes tmux redraw the whole pane — for local script-PTY channels
   *  each one is a full detach/reattach. Only the size that stayed
   *  stable for 150ms is sent, so a burst collapses to one redraw. */
  function notifyTerminalResizeDebounced(ent) {
    if (ent._resizeNotifyTimer) clearTimeout(ent._resizeNotifyTimer);
    const sessionId = ent.sessionId;
    ent._resizeNotifyTimer = setTimeout(() => {
      ent._resizeNotifyTimer = null;
      const bridge = termBridge();
      if (!sessionId || ent.sessionId !== sessionId) return;
      if (!terminalEntryCanAutoResize(ent)) {
        ent._resizeDeferred = true; // retry when this pane becomes visible
        return;
      }
      if (bridge) {
        bridge.resize({ sessionId, cols: ent.lastCols, rows: ent.lastRows });
        ent._resizeDeferred = false;
        // Live TUI frames are hard-lined (alt-screen strip), so the old
        // scrollback keeps rows wrapped at the previous width forever —
        // rebuild it from a -J capture at the NEW size once tmux settles.
        scheduleScrollbackRebuild(ent);
      }
    }, 150);
  }

  function terminalScrollToBottom(ent) {
    if (!ent || !ent.term) return;
    try { ent.term.scrollToBottom(); } catch (_) {}
    ent.needsBottom = false;
  }

  function terminalShouldForceBottom(ent) {
    if (!ent) return false;
    return ent.needsBottom || (ent.forceBottomUntil && Date.now() < ent.forceBottomUntil);
  }

  // Preserve scrollback position: follow new output only when this terminal
  // was already at the bottom before the write.
  function terminalIsAtBottom(ent) {
    if (!ent || !ent.term) return false;
    try {
      const buf = ent.term.buffer && ent.term.buffer.active;
      if (!buf || buf.viewportY == null || buf.baseY == null) return true;
      return buf.viewportY >= buf.baseY;
    } catch (_) { return true; }
  }

  function terminalEntryCanAutoResize(ent) {
    if (!ent || !ent.container) return false;
    if (outputMode !== 'terminal') return false;
    if (ent.agentId !== termAgentId) return false;
    if (ent.container.classList.contains('parked')) return false;
    if (ent.container.style.visibility === 'hidden') return false;
    return true;
  }

  function scheduleTerminalFit(opts = {}) {
    if (outputMode !== 'terminal') return;
    const ent = syncActiveTerminalEntry(termAgentId || selectedAgent()?.id);
    if (!ent || !ent.term) return;
    const keepBottom = !!(opts && opts.keepBottom);
    const raf = window.requestAnimationFrame || ((fn) => window.setTimeout(fn, 0));
    const pass = () => {
      // A delayed fit belongs only to the visible selected pane. Once the
      // user switches again, do not let an old hidden pane mutate its local
      // xterm geometry or send a stale SSH resize.
      if (!terminalEntryCanAutoResize(ent)) return;
      const follow = keepBottom && (terminalShouldForceBottom(ent) || terminalIsAtBottom(ent));
      const fitted = fitTerminalAndNotify(ent);
      if (follow && fitted) terminalScrollToBottom(ent);
    };
    raf(() => {
      pass();
      raf(pass);
      window.setTimeout(pass, 80);
      window.setTimeout(pass, 220);
      // Late pass for slow layouts: when the first four fire before the
      // pane settles (heavy CSS transitions), every guarded pass misses
      // and the local xterm keeps stale geometry until some unrelated
      // reflow — which looks exactly like the "~10 cols" shrink.
      window.setTimeout(pass, 700);
    });
  }

  function hideTerminalEntries() {
    // Tabby-style parking: park panes off-viewport instead of
    // display:none, so a switch costs zero reflow and the xterm grid
    // (and its ResizeObserver) never sees a hidden box.
    for (const ent of terminalSessions.values()) {
      if (ent.container) ent.container.classList.add('parked');
    }
  }

  function showTerminalEntry(agentId, opts = {}) {
    const ent = syncActiveTerminalEntry(agentId);
    hideTerminalEntries();
    // A real agent pane is showing — clear the not-attachable hint.
    if (terminalEl) {
      const hint = terminalEl.querySelector('.terminal-hint');
      if (hint) hint.remove();
    }
    if (ent) {
      ent.lastUsed = Date.now();
      if (opts.keepBottom !== false) {
        ent.needsBottom = true;
        ent.forceBottomUntil = Date.now() + 1200;
        terminalScrollToBottom(ent);
      }
      if (ent.container) {
        ent.container.classList.remove('parked');
        ent.container.style.visibility = '';
      }
      // Cached tmux metadata draws immediately; the short pooled-control
      // refresh reconciles window names/active state afterwards.
      if (ent.sessionId) void refreshTerminalTmuxControls();
      scheduleTerminalFit({ keepBottom: opts.keepBottom !== false });
      try { ent.term && ent.term.focus(); } catch (_) {}
    }
    return ent;
  }

  function prepareThenShowTerminalEntry(agentId, delay = 80) {
    const ent = syncActiveTerminalEntry(agentId);
    hideTerminalEntries();
    if (!ent || !ent.container) return ent || null;
    // xterm-fit needs a laid-out element. Use visibility:hidden instead of
    // hidden/display:none so the browser computes the real width but the user
    // does not see the stale narrow buffer before resize completes.
    ent.container.classList.remove('parked');
    ent.container.style.visibility = 'hidden';
    fitTerminalAndNotify(ent);
    scheduleTerminalFit({ keepBottom: true });
    window.setTimeout(() => {
      if (outputMode === 'terminal' && selectedAgent()?.id === agentId) {
        showTerminalEntry(agentId, { keepBottom: true });
      }
    }, delay);
    return ent;
  }

  function createTerminalEntry(agent) {
    if (!terminalEl || !agent) return null;
    const existing = terminalSessions.get(agent.id);
    if (existing) return existing;
    const TermCtor = window.Terminal;
    if (!TermCtor) {
      terminalEl.textContent = 'Terminal renderer is unavailable: xterm.js was not loaded.';
      return null;
    }
    const container = document.createElement('div');
    container.className = 'agent-terminal-pane';
    container.dataset.agentId = agent.id;
    terminalEl.appendChild(container);
    const entry = {
      agentId: agent.id,
      container,
      term: new TermCtor({
        cursorBlink: true,
        convertEol: false,
        scrollback: 20000,
        fontFamily: 'ui-monospace, SFMono-Regular, Menlo, Consolas, monospace',
        fontSize: terminalFontSizeFromCss(),
        theme: terminalThemeFromCss(),
      }),
      fit: null,
      sessionId: null,
      // Tabby-style session lifecycle: 'idle' | 'connecting' | 'live' |
      // 'dead' | 'reconnecting'. 'dead' + reconnectOffered drives the
      // in-place "press any key to reconnect" flow.
      sessionState: 'idle',
      reconnectOffered: false,
      opening: false,
      lastUsed: Date.now(),
      hasConnected: false,
      needsBottom: true,
      forceBottomUntil: 0,
      copyModeActive: false,
      sawLiveData: false,
      tmuxReady: false,
      tmuxWindows: [],
      tmuxControlRevision: 0,
      tmuxDiagnosticVisible: false,
      _trap: null,
      _scrollDisposable: null,
    };
    const FitCtor = window.FitAddon && window.FitAddon.FitAddon;
    if (FitCtor) {
      entry.fit = new FitCtor();
      entry.term.loadAddon(entry.fit);
    }
    entry.term.open(container);
    // All input interception (paging keys, copy/paste, wheel, right-
    // click) lives in ONE trap layer — see shared/terminal-trap.js.
    entry._trap = attachTerminalTrap(entry, {
      container,
      writeClipboardText: (text) => {
        const bridge = attachmentBridge();
        if (bridge && typeof bridge.writeClipboardText === 'function') void bridge.writeClipboardText(text);
      },
      onPaste: () => pasteTerminalClipboardText(entry),
      onViewportChange: () => { if (termAgentId === entry.agentId) updateTerminalTmuxControls(); },
      onStatus: (text, kind) => setTerminalAttachStatus(text, kind || 'info', 2500, entry.agentId),
      onSendKeys: (data) => sendTerminalKeys(entry, data),
    });
    entry._scrollDisposable = entry.term.onScroll(() => {
      if (!terminalIsAtBottom(entry)) {
        entry.needsBottom = false;
        entry.forceBottomUntil = 0;
      }
      if (termAgentId === entry.agentId) updateTerminalTmuxControls();
    });
    entry.term.onData((data) => {
      // In-place reconnect (Tabby ConnectableTerminalTab): an unexpected
      // drop leaves the pane + scrollback intact and offers reconnect on
      // the next keystroke instead of forcing a manual re-attach click.
      if (entry.sessionState === 'dead' && entry.reconnectOffered) {
        void reconnectTerminalEntry(entry);
        return;
      }
      const bridge = termBridge();
      if (!bridge || !entry.sessionId) return;
      bridge.input({ sessionId: entry.sessionId, data });
    });
    entry.term.onResize(({ cols, rows }) => {
      const bridge = termBridge();
      if (!bridge || !entry.sessionId) return;
      if (!terminalEntryCanAutoResize(entry)) return;
      if ((Number(cols) || 0) < TERMINAL_MIN_NOTIFY_COLS || (Number(rows) || 0) < 2) return;
      entry.lastCols = cols;
      entry.lastRows = rows;
      // FitAddon emits onResize synchronously. Share the fitter's debounce
      // instead of sending an immediate resize plus a second delayed repaint.
      notifyTerminalResizeDebounced(entry);
    });
    terminalSessions.set(agent.id, entry);
    applyTerminalAppearance();
    ensureTerminalThemeObserver();
    return entry;
  }

  function ensureTerminal(agent = selectedAgent()) {
    if (!terminalEl || !agent) return false;
    if (!window.Terminal) {
      terminalEl.textContent = 'Terminal renderer is unavailable: xterm.js was not loaded.';
      return false;
    }
    ensureTerminalTabsToggleWiring();
    const ent = createTerminalEntry(agent);
    if (!termResizeObserver) {
      if (window.ResizeObserver) {
        termResizeObserver = new ResizeObserver(() => scheduleTerminalFit());
        termResizeObserver.observe(terminalEl);
      } else {
        window.addEventListener('resize', scheduleTerminalFit);
        termResizeObserver = { disconnect() { window.removeEventListener('resize', scheduleTerminalFit); } };
      }
    }
    return !!ent;
  }

  // Agent TUIs (claude, kimi) live in the alternate screen and tmux
  // forwards smcup/rmcup on attach — but xterm's alt buffer has no
  // scrollback, which silently kills PageUp/wheel/History browsing.
  // Strip the alt-screen mode switches from the live stream so everything
  // stays in the normal buffer with its 20000-line scrollback. The filter
  // is stateful: a sequence split across chunks is held back until it
  // completes or proves innocent.
  const TERMINAL_ALT_SCREEN_RE = /\x1b\[\?(?:47|1047|1048|1049)[hl]/g;
  const TERMINAL_ALT_SCREEN_PREFIXES = new Set();
  for (const mode of ['47', '1047', '1048', '1049']) {
    for (const toggle of ['h', 'l']) {
      const seq = `\x1b[?${mode}${toggle}`;
      for (let i = 1; i < seq.length; i++) TERMINAL_ALT_SCREEN_PREFIXES.add(seq.slice(0, i));
    }
  }

  function sanitizeTerminalStream(ent, chunk) {
    let data = (ent._altScreenTail || '') + chunk;
    ent._altScreenTail = '';
    for (let len = Math.min(data.length, 7); len >= 1; len--) {
      const tail = data.slice(data.length - len);
      if (TERMINAL_ALT_SCREEN_PREFIXES.has(tail)) {
        ent._altScreenTail = tail;
        data = data.slice(0, data.length - len);
        break;
      }
    }
    return data.replace(TERMINAL_ALT_SCREEN_RE, '');
  }

  function setupTerminalEvents() {
    const bridge = termBridge();
    if (!bridge || termUnsubData || termUnsubStatus) return;
    termUnsubData = bridge.onData((msg) => {
      if (!msg) return;
      const ent = terminalEntryBySession(msg.sessionId);
      if (!ent || !ent.term) return;
      // A scrollback rebuild is rewriting the buffer: hold live bytes so
      // they can never interleave with the rewritten history block (same
      // rule as the attach replay); flushed in order when it finishes.
      if (ent._rebuildHold) { ent._rebuildBuf.push(String(msg.data || '')); return; }
      ent.sawLiveData = true;
      const shouldFollow = terminalShouldForceBottom(ent) || terminalIsAtBottom(ent);
      ent.term.write(sanitizeTerminalStream(ent, String(msg.data || '')), () => {
        // xterm writes asynchronously: the user may have entered history,
        // or this channel may have closed, since this write was queued.
        if (ent.sessionId === msg.sessionId && shouldFollow
            && (terminalShouldForceBottom(ent) || terminalIsAtBottom(ent))) terminalScrollToBottom(ent);
      });
    });
    termUnsubStatus = bridge.onStatus((msg) => {
      if (!msg) return;
      const ent = terminalEntryBySession(msg.sessionId);
      if (!ent) return;
      if (msg.kind === 'closed') {
        const suffix = msg.error ? `: ${msg.error}` : (msg.code != null ? ` (exit ${msg.code})` : '');
        ent.sessionId = null;
        ent.opening = false;
        if (msg.code === 0 && !msg.error && !msg.signal) {
          // Clean exit (agent/session finished): no reconnect offer.
          ent.sessionState = 'idle';
          ent.reconnectOffered = false;
          ent.manualDetached = true;
          if (ent._autoReconnectTimer) { clearTimeout(ent._autoReconnectTimer); ent._autoReconnectTimer = null; }
          if (ent._bgRetryTimer) { clearTimeout(ent._bgRetryTimer); ent._bgRetryTimer = null; }
          if (ent._retryKeyHandler) { document.removeEventListener('keydown', ent._retryKeyHandler, true); ent._retryKeyHandler = null; }
          try { ent.term.write(`\r\n\x1b[2mterminal detached${suffix}\x1b[0m\r\n`); } catch (_) {}
          setTerminalAttachStatus('Terminal detached — click here or Refresh to reconnect', 'info', 0, ent.agentId);
        } else {
          // Unexpected drop (connection loss, channel error): keep the
          // pane + scrollback, auto-reconnect with bounded backoff, and
          // fall back to the keystroke offer when attempts run out.
          ent.sessionState = 'dead';
          ent.reconnectOffered = true;
          alog(`terminal dropped ${ent.agentId} (${suffix || 'no-code'}); scheduling auto-reconnect`);
          try {
            ent.term.write(`\r\n\x1b[2mterminal disconnected${suffix} — reconnecting automatically, press any key to retry now\x1b[0m\r\n`);
          } catch (_) {}
          // "Press any key" must work even when the terminal pane is not
          // focused — xterm's onData only fires when it is. A one-shot
          // document-level listener covers the unfocused case; it is
          // removed as soon as a reconnect starts.
          armRetryKeyHandler(ent);
          _scheduleAutoReconnect(ent, msg);
        }
        if (termAgentId === ent.agentId) syncActiveTerminalEntry(ent.agentId);
      }
    });
  }

  /** In-place reconnect for a dead terminal entry: reset stale terminal
   *  modes (mouse tracking / bracketed paste could still be on from a
   *  crashed full-screen app), then open a fresh channel for the same
   *  agent into the same xterm — scrollback survives. `opts.auto`
   *  suppresses per-attempt term noise (the scheduler reports progress
   *  in the status line instead). */
  async function reconnectTerminalEntry(ent, opts = {}) {
    if (!ent || ent.sessionState === 'reconnecting' || !ent.term) return;
    if (opts.auto && (ent.sessionState !== 'dead' || ent.manualDetached)) return;
    if (!opts.auto) ent.manualDetached = false;
    // A manual attempt (keystroke / status-pill click) cancels any
    // pending scheduled attempt, ladder or background loop.
    if (ent._autoReconnectTimer) { clearTimeout(ent._autoReconnectTimer); ent._autoReconnectTimer = null; }
    if (ent._bgRetryTimer) { clearTimeout(ent._bgRetryTimer); ent._bgRetryTimer = null; }
    if (ent._retryKeyHandler) { try { document.removeEventListener('keydown', ent._retryKeyHandler, true); } catch (_) {} ent._retryKeyHandler = null; }
    ent.sessionState = 'reconnecting';
    ent.reconnectOffered = false;
    alog(`reconnect attempt ${ent.agentId}${opts.auto ? ' (auto)' : ' (manual)'}`);
    const bridge = termBridge();
    if (!bridge) { ent.sessionState = 'dead'; ent.reconnectOffered = true; return; }
    try {
      ent._altScreenTail = '';
      ent.term.write('\x1b[?1000l\x1b[?1002l\x1b[?1003l\x1b[?1006l\x1b[?2004l');
      ent.term.write('\r\n\x1b[2mreconnecting…\x1b[0m\r\n');
      const cols = Math.max(TERMINAL_MIN_NOTIFY_COLS, Number(ent.term.cols) || 80);
      const rows = Math.max(2, Number(ent.term.rows) || 24);
      // Same watchdog as the full attach path: without it a hung
      // bridge.open latches sessionState at 'reconnecting' forever —
      // keystrokes are ignored (dead-only), the ladder no-ops on the
      // same guard, and only an app restart clears it.
      const openP = bridge.open({ agentId: ent.agentId, cols, rows });
      let timedOut = false;
      const res = await Promise.race([
        openP,
        new Promise((resolve) => setTimeout(() => {
          timedOut = true;
          resolve({ ok: false, error: 'watchdog_timeout', detail: 'attach timed out — retrying in the background, click the status pill or press any key to retry now' });
        }, ATTACH_WATCHDOG_MS)),
      ]);
      if (timedOut) {
        void openP.then((late) => {
          if (late && late.ok && late.sessionId) {
            try { bridge.close({ sessionId: late.sessionId }); } catch (_) {}
          }
        }).catch(() => {});
      }
      if (res && res.ok) {
        ent.sessionId = res.sessionId;
        ent.sessionState = 'live';
        ent.lastUsed = Date.now();
        ent._liveSince = Date.now();
        // Reset the failure budget only after the channel SUSTAINS —
        // a connect that dies within seconds must keep counting, or a
        // flapping link loops forever on reset-on-each-partial-success.
        window.setTimeout(() => {
          if (terminalSessions.get(ent.agentId) === ent && ent.sessionState === 'live') {
            ent._autoReconnectAttempt = 0;
          }
        }, RECONNECT_SUSTAIN_MS);
        if (ent._bgRetryTimer) { clearTimeout(ent._bgRetryTimer); ent._bgRetryTimer = null; }
        ent._bgRetryCount = 0;
        if (typeof bridge.ready === 'function') {
          try { bridge.ready({ sessionId: ent.sessionId }); } catch (_) {}
        }
        setTerminalAttachStatus('Terminal re-attached.', 'ok');
        if (termAgentId === ent.agentId) syncActiveTerminalEntry(ent.agentId);
      } else {
        ent.sessionState = 'dead';
        ent.reconnectOffered = true;
        armRetryKeyHandler(ent);
        if (!opts.auto) ent.term.write(`\r\n\x1b[31mReconnect failed: ${res && (res.detail || res.error) || 'unknown'}\x1b[0m\x1b[2m — press any key to retry\x1b[0m\r\n`);
      }
    } catch (e) {
      ent.sessionState = 'dead';
      ent.reconnectOffered = true;
      armRetryKeyHandler(ent);
      try { if (!opts.auto) ent.term.write(`\r\n\x1b[31mReconnect failed: ${e && e.message || e}\x1b[0m\x1b[2m — press any key to retry\x1b[0m\r\n`); } catch (_) {}
    }
  }

  /** One-shot document-level "press any key to retry": xterm's onData
   *  only fires when the pane is focused, so the offer must also be
   *  armed at document level. Removed as soon as a reconnect starts. */
  function armRetryKeyHandler(ent) {
    if (ent._retryKeyHandler) {
      try { document.removeEventListener('keydown', ent._retryKeyHandler, true); } catch (_) {}
    }
    ent._retryKeyHandler = () => {
      document.removeEventListener('keydown', ent._retryKeyHandler, true);
      ent._retryKeyHandler = null;
      if (terminalSessions.get(ent.agentId) === ent && ent.sessionState === 'dead') {
        void reconnectTerminalEntry(ent);
      }
    };
    document.addEventListener('keydown', ent._retryKeyHandler, true);
  }

  /** Bounded auto-reconnect after an unexpected drop. Transport drops
   *  (flapping links) get the full backoff ladder; remote exits get two
   *  quick attempts. When the ladder exhausts, control hands to
   *  _startBackgroundRetry instead of stopping at an invisible
   *  "press any key" state. A keystroke or status-pill click between
   *  attempts triggers an immediate manual attempt and cancels the
   *  schedule. */
  function _scheduleAutoReconnect(ent, msg) {
    if (ent.sessionState !== 'dead') return;
    const transportDrop = !!(msg && (msg.error || msg.code == null));
    const delays = transportDrop ? AUTO_RECONNECT_DELAYS_TRANSPORT : AUTO_RECONNECT_DELAYS_EXIT;
    const attempt = ent._autoReconnectAttempt || 0;
    if (attempt >= delays.length) {
      _startBackgroundRetry(ent);
      return;
    }
    ent._autoReconnectAttempt = attempt + 1;
    setTerminalAttachStatus(`Connection lost — reconnecting (${attempt + 1}/${delays.length})…`, 'info', 0, ent.agentId);
    ent._autoReconnectTimer = setTimeout(async () => {
      ent._autoReconnectTimer = null;
      if (terminalSessions.get(ent.agentId) !== ent || ent.sessionState !== 'dead') return;
      await reconnectTerminalEntry(ent, { auto: true });
      if (ent.sessionState !== 'live' && terminalSessions.get(ent.agentId) === ent) {
        _scheduleAutoReconnect(ent, msg);
      }
    }, delays[attempt]);
  }

  /** Slow background retry loop after the foreground ladder exhausts.
   *  First attempt soon (10s) so the state never looks frozen, then
   *  every 30s until success or the entry is closed/replaced. The
   *  status pill says what happened and what happens next, and is
   *  clickable for an immediate retry. */
  function _startBackgroundRetry(ent) {
    if (ent._bgRetryTimer || ent.sessionState !== 'dead') return;
    const schedule = (delay) => {
      ent._bgRetryTimer = setTimeout(async () => {
        ent._bgRetryTimer = null;
        if (terminalSessions.get(ent.agentId) !== ent || ent.sessionState !== 'dead') return;
        ent._bgRetryCount = (ent._bgRetryCount || 0) + 1;
        setTerminalAttachStatus(`Connection lost · background retry #${ent._bgRetryCount} · click to retry now`, 'info', 0, ent.agentId);
        await reconnectTerminalEntry(ent, { auto: true });
        if (ent.sessionState === 'dead' && terminalSessions.get(ent.agentId) === ent) {
          schedule(AUTO_RECONNECT_BG_INTERVAL_MS);
        }
      }, delay);
    };
    setTerminalAttachStatus('Connection lost · auto background retry in 10s · click to retry now', 'info', 0, ent.agentId);
    try {
      ent.term.write(`\r\n\x1b[2mconnection lost — auto retry in the background, press any key to retry now\x1b[0m\r\n`);
    } catch (_) {}
    schedule(AUTO_RECONNECT_BG_FIRST_MS);
  }

  async function closeTerminalSession(agentId = termAgentId) {
    const ent = agentId ? terminalSessions.get(agentId) : null;
    if (!ent) return;
    const bridge = termBridge();
    const sid = ent.sessionId;
    ent.copyModeActive = false;
    terminalSessions.delete(agentId);
    try { ent._scrollDisposable && ent._scrollDisposable.dispose(); } catch (_) {}
    if (ent._trap) {
      try { ent._trap.detach(); } catch (_) {}
      ent._trap = null;
    }
    if (ent.container) {
      try { ent.container.remove(); } catch (_) {}
    }
    try { ent.term && ent.term.dispose(); } catch (_) {}
    ent.sessionId = null;
    ent.opening = false;
    if (ent._autoReconnectTimer) { try { clearTimeout(ent._autoReconnectTimer); } catch (_) {} ent._autoReconnectTimer = null; }
    if (ent._bgRetryTimer) { try { clearTimeout(ent._bgRetryTimer); } catch (_) {} ent._bgRetryTimer = null; }
    if (bridge && sid) {
      try { await bridge.close({ sessionId: sid }); } catch (_) {}
    }
    if (termAgentId === agentId) syncActiveTerminalEntry(null);
    updateTerminalAttachControls();
  }

  async function detachTerminalSession(agentId) {
    const ent = agentId ? terminalSessions.get(agentId) : null;
    if (!ent || !ent.sessionId) return;
    const bridge = termBridge();
    const sid = ent.sessionId;
    ent.sessionId = null;
    ent.opening = false;
    ent.sessionState = 'idle';
    ent.manualDetached = true;
    if (ent._autoReconnectTimer) { try { clearTimeout(ent._autoReconnectTimer); } catch (_) {} ent._autoReconnectTimer = null; }
    if (ent._bgRetryTimer) { try { clearTimeout(ent._bgRetryTimer); } catch (_) {} ent._bgRetryTimer = null; }
    if (bridge && sid) {
      try { await bridge.close({ sessionId: sid }); } catch (_) {}
    }
    if (termAgentId === agentId) syncActiveTerminalEntry(agentId);
    updateTerminalAttachControls();
  }

  async function detachInactiveTerminalSessions(activeAgentId) {
    const ids = [...terminalSessions.keys()].filter(id => id !== activeAgentId);
    for (const id of ids) {
      // eslint-disable-next-line no-await-in-loop
      await detachTerminalSession(id);
    }
  }

  async function closeAllTerminalSessions() {
    const ids = [...terminalSessions.keys()];
    for (const id of ids) {
      // eslint-disable-next-line no-await-in-loop
      await closeTerminalSession(id);
    }
  }

  async function evictTerminalCacheIfNeeded(activeAgentId) {
    const live = [...terminalSessions.values()].filter(ent => ent.agentId !== activeAgentId);
    live.sort((a, b) => (a.lastUsed || 0) - (b.lastUsed || 0));
    while (terminalSessions.size > TERMINAL_CACHE_LIMIT && live.length) {
      const ent = live.shift();
      // eslint-disable-next-line no-await-in-loop
      await closeTerminalSession(ent.agentId);
    }
  }

  /** Wait until the entry's pane is actually laid out (wide enough to
   *  fit), so the open size is the screen's real size instead of the
   *  xterm 80x24 construction default. Covers the mode/panel transition
   *  window where the container is still hidden. */
  async function waitForTerminalLayout(ent, timeoutMs = 600) {
    const t0 = Date.now();
    for (;;) {
      const rect = ent.container && ent.container.getBoundingClientRect
        ? ent.container.getBoundingClientRect() : { width: 0, height: 0 };
      if (rect.width >= TERMINAL_MIN_NOTIFY_WIDTH && rect.height >= 40) return true;
      if (Date.now() - t0 > timeoutMs) return false;
      await new Promise(r => setTimeout(r, 40));
    }
  }

  /* Native-terminal history replay (replaces the tmux copy-mode
   * browser): a FRESH attach fetches the pane's own history (ansi,
   * bounded lines) IN PARALLEL with the channel open — on slow links
   * the capture round trip is the long pole — then the ready-gate is
   * held (historyHoldMs → main) until the block is written, so history
   * lands strictly before the first live repaint. Best-effort: a fetch
   * that misses the budget is skipped with a status note (never a
   * stuck attach), and any live byte that slipped past the gate
   * cancels the write (never interleave). Reconnects/cached sessions
   * keep the surviving buffer untouched. */
  const TERMINAL_HISTORY_REPLAY_LINES = 1200;
  // Hold budget for the replay (2026-10-13: 12s → 6s): the fetch runs in
  // parallel with the channel open, so on a cold attach it usually lands
  // for free; the cap only bounds the worst-case "Loading history…"
  // stare on degraded links before live bytes are released.
  const TERMINAL_HISTORY_HOLD_MS = 6000;

  function startTerminalHistoryFetch(ent, agent) {
    const fetch = {
      promise: api.agentFullOutput(agent.id, 0, 'ansi', TERMINAL_HISTORY_REPLAY_LINES),
      startedAt: Date.now(),
    };
    fetch.promise.catch(() => {}); // settleTerminalHistory owns the outcome
    ent._historyFetch = fetch;
  }

  async function settleTerminalHistory(ent, agent) {
    const fetch = ent && ent._historyFetch;
    if (ent) ent._historyFetch = null;
    if (!ent || !fetch) return;
    const budgetLeft = TERMINAL_HISTORY_HOLD_MS - (Date.now() - fetch.startedAt);
    if (budgetLeft <= 250) {
      setTerminalAttachStatus('Terminal attached (history skipped: slow link).', 'info', 4000, agent.id);
      return;
    }
    setTerminalAttachStatus('Loading history…', 'info', 0, agent.id);
    let res = null;
    let timedOut = false;
    try {
      res = await Promise.race([
        fetch.promise,
        new Promise((resolve) => setTimeout(() => { timedOut = true; resolve(null); }, budgetLeft)),
      ]);
    } catch (_) { res = null; }
    if (timedOut || !res || typeof res.output !== 'string' || !res.output) {
      if (timedOut) setTerminalAttachStatus('Terminal attached (history skipped: slow link).', 'info', 4000, agent.id);
      return;
    }
    if (ent.sawLiveData) return; // gate flushed early — never interleave
    try {
      await new Promise((resolve) => { try { ent.term.write(res.output, resolve); } catch (_) { resolve(); } });
    } catch (_) { /* history replay is best-effort */ }
  }

  /* Resize-settle scrollback rebuild: live TUI frames enter the normal
   * buffer hard-lined (no wrap flag — the alt-screen strip keeps them out
   * of the alternate buffer), so after a width change the scrollback
   * holds rows wrapped at the OLD width: shrink hard-wraps them again
   * and grow never rejoins. The capture is -J logical lines, so rewriting
   * it at the NEW width re-wraps everything with proper flags and the
   * scrollback reflows cleanly from then on. Fires only after a debounced
   * resize notify actually sent the new size upstream. */
  // main.cjs re-asserts the size tmux-side on an 800ms debounce; capture
  // after that repaint has landed so the screen rows come at the new width.
  const TERMINAL_REBUILD_DELAY_MS = 1100;

  function scheduleScrollbackRebuild(ent) {
    if (!ent || !ent.sessionId) return;
    if (ent._rebuildTimer) clearTimeout(ent._rebuildTimer);
    ent._rebuildTimer = setTimeout(() => {
      ent._rebuildTimer = null;
      void rebuildScrollbackAfterResize(ent);
    }, TERMINAL_REBUILD_DELAY_MS);
  }

  async function rebuildScrollbackAfterResize(ent) {
    if (!ent || !ent.term || !ent.sessionId) return;
    // The attach replay owns the gate until it settles; reconnecting and
    // dead panes have their own restore paths; copy-mode browsing is
    // tmux-side — all of them skip the rebuild.
    if (ent.opening || ent._historyFetch) return;
    if (ent.sessionState === 'reconnecting' || ent.sessionState === 'dead') return;
    if (ent.manualDetached || ent.copyModeActive) return;
    const cols = ent.term.cols, rows = ent.term.rows;
    const startedAt = Date.now();
    let res = null;
    try {
      res = await Promise.race([
        api.agentFullOutput(ent.agentId, 0, 'ansi', TERMINAL_HISTORY_REPLAY_LINES),
        new Promise((resolve) => setTimeout(() => resolve(null), TERMINAL_HISTORY_HOLD_MS)),
      ]);
    } catch (_) { res = null; }
    // Slow link / capture failure: keep the current buffer untouched —
    // the rebuild must never blank the pane.
    if (!res || typeof res.output !== 'string' || !res.output) return;
    // A newer resize changed the grid while the capture was in flight —
    // that notify schedules its own rebuild; don't write stale-width text.
    if (!ent.sessionId) return;
    if (ent.term.cols !== cols || ent.term.rows !== rows) return;
    ent._rebuildBuf = [];
    ent._rebuildHold = true;
    try {
      try { ent.term.clear(); } catch (_) {}
      await new Promise((resolve) => { try { ent.term.write(res.output, resolve); } catch (_) { resolve(); } });
    } finally {
      const held = ent._rebuildBuf || [];
      ent._rebuildBuf = null;
      ent._rebuildHold = false;
      for (const chunk of held) {
        ent.sawLiveData = true;
        try { ent.term.write(sanitizeTerminalStream(ent, chunk)); } catch (_) {}
      }
      terminalScrollToBottom(ent);
    }
    alog(`scrollback rebuilt ${ent.agentId} ${ent.term.cols}x${ent.term.rows} after resize (${Math.round(Date.now() - startedAt)}ms)`);
    setTerminalAttachStatus(`Scrollback rebuilt for ${ent.term.cols}x${ent.term.rows}`, 'info', 2500, ent.agentId);
  }

  async function openTerminalForSelected(opts = {}) {    const force = !!(opts && opts.force);
    const agent = selectedAgent();
    if (!agent) {
      syncActiveTerminalEntry(null);
      return;
    }
    const bridge = termBridge();
    if (!bridge) {
      if (terminalEl) terminalEl.textContent = 'Terminal bridge is unavailable.';
      return;
    }
    if (!ensureTerminal(agent)) return;
    setupTerminalEvents();
    let ent = terminalSessions.get(agent.id);
    if (!ent) return;
    if (ent.manualDetached && !force) {
      showTerminalEntry(agent.id, { keepBottom: false });
      setTerminalAttachStatus('Terminal detached — click here or Refresh to reconnect', 'info', 0, agent.id);
      return { ok: false, error: 'terminal_detached' };
    }
    // Keep recently used terminal channels live for near-instant switching.
    // Each agent owns a separate tmux session, so hidden attached clients do
    // not constrain the visible agent's pane size. Cache eviction below closes
    // the least recently used sessions once the live limit is exceeded.
    if (force) {
      await closeTerminalSession(agent.id);
      if (!ensureTerminal(agent)) return;
      ent = terminalSessions.get(agent.id);
    }
    if (!force && (ent.opening || ent.sessionId)) {
      /* Cached session: switch visibility immediately but retain the proven
       * multi-pass fit protection. No reconnect, clear, or hidden delay. */
      showTerminalEntry(agent.id, { keepBottom: false });
      return;
    }
    prepareThenShowTerminalEntry(agent.id, 120);
    ent.opening = true;
    ent.sessionState = 'connecting';
    ent._altScreenTail = '';
    syncActiveTerminalEntry(agent.id);
    if (!ent.hasConnected) ent.term.clear();
    // Fresh pane: start the history fetch in PARALLEL with the channel
    // open — on slow links the capture round trip is the long pole, and
    // the gate hold passed to open() buys it its budget.
    const wantsHistory = !ent.hasConnected;
    if (wantsHistory) {
      ent.sawLiveData = false;
      startTerminalHistoryFetch(ent, agent);
    }
    setTerminalAttachStatus(
      force ? 'Re-attaching terminal...' : `Connecting terminal to ${agent.task_name || agent.id}...`, 'info', 0, agent.id
    );
    try {
      // Wait for the pane to be laid out before measuring. During a
      // mode/panel transition the container can still be hidden at this
      // point (rect.width ~ 0), and opening from the xterm 80x24 default
      // then produces the "small window at first attach" bug the user
      // sees until a manual refresh. Once laid out, fit() and open at
      // the screen's real size. (Bug 2, 2026-07-18.)
      await waitForTerminalLayout(ent);
      fitTerminalAndNotify(ent);
      const openCols = Math.max(TERMINAL_MIN_NOTIFY_COLS, Number(ent.term.cols) || 80);
      const openRows = Math.max(2, Number(ent.term.rows) || 24);
      ent.lastCols = openCols;
      ent.lastRows = openRows;
      // bridge.open has no IPC-level deadline of its own — race it
      // against ATTACH_WATCHDOG_MS so a wedged pool / dead endpoint
      // cannot latch opening/refresh state forever. A late success is
      // closed below (see watchdog-close + the stale-entry guard).
      const openWithWatchdog = async () => {
        alog(`open start ${agent.id} ${openCols}x${openRows}${force ? ' (force)' : ''}`);
        const p = bridge.open({ agentId: agent.id, cols: openCols, rows: openRows, historyHoldMs: wantsHistory ? TERMINAL_HISTORY_HOLD_MS : 0 });
        let timedOut = false;
        const r = await Promise.race([
          p,
          new Promise((resolve) => setTimeout(() => {
            timedOut = true;
            resolve({ ok: false, error: 'watchdog_timeout', detail: 'attach timed out — click the status bar or Refresh to retry' });
          }, ATTACH_WATCHDOG_MS)),
        ]);
        if (timedOut) {
          alog(`watchdog timeout ${agent.id} after ${ATTACH_WATCHDOG_MS}ms`);
          // The abandoned attempt may still open a channel later — close
          // it so it cannot linger as a zombie tmux client.
          void p.then((late) => {
            if (late && late.ok && late.sessionId) {
              try { bridge.close({ sessionId: late.sessionId }); } catch (_) {}
            }
          }).catch(() => {});
        }
        return r;
      };
      let res = await openWithWatchdog();
      // One automatic retry on transient failures (wedged pool entry,
      // half-dead socket). The transport now drops suspect pool entries
      // on open failure/timeout, so the retry rides a fresh connection.
      if ((!res || !res.ok) && !opts._retried && TRANSIENT_ATTACH_ERRORS.has(res && res.error)) {
        await new Promise((r) => setTimeout(r, 1500));
        if (terminalSessions.get(agent.id) === ent && !ent.sessionId) {
          res = await openWithWatchdog();
        }
      }
      if (res && res.ok && terminalSessions.get(agent.id) !== ent) {
        // Superseded by a newer attempt while this open was in flight
        // (Refresh clicked during opening) — close the channel we just
        // opened instead of leaving a zombie client behind.
        try { bridge.close({ sessionId: res.sessionId }); } catch (_) {}
        return { ok: false, error: 'stale_open', detail: 'attach superseded by a newer attempt' };
      }
      if (!res || !res.ok) {
        alog(`open failed ${agent.id}: ${(res && (res.error || res.detail)) || 'unknown'}`);
        ent.term.write(`\r\n\x1b[31mTerminal attach failed: ${res && (res.detail || res.error) || 'unknown'}\x1b[0m\r\n`);
        ent.sessionId = null;
        ent.sessionState = 'idle';
        ent._historyFetch = null;
        return res || { ok: false, error: 'attach_failed', detail: 'Terminal attach failed.' };
      }
      alog(`open ok ${agent.id} sid=${res.sessionId}${res.reused ? ' (reused)' : ''}`);
      ent.sessionId = res.sessionId;
      ent.opening = false;
      ent.sessionState = 'live';
      ent.lastUsed = Date.now();
      const freshAttach = !ent.hasConnected && !res.reused;
      ent.hasConnected = true;
      ent._autoReconnectAttempt = 0;
      // Fresh attach: settle the history fetch (started in parallel
      // with the open) BEFORE the ready-gate releases the first live
      // repaint, so the two never interleave.
      if (freshAttach) await settleTerminalHistory(ent, agent);
      // Ready-gate (Tabby initialDataBuffer): main buffered the first
      // pane repaint until the xterm was opened and fitted. It was — the
      // open size came from the fit above — so release the buffer now.
      if (typeof bridge.ready === 'function') {
        try { bridge.ready({ sessionId: ent.sessionId }); } catch (_) {}
      }
      setTerminalAttachStatus(res.reused ? 'Terminal session ready.' : 'Terminal attached.', 'ok');
      void refreshTerminalTmuxControls();
      window.setTimeout(() => { void refreshTerminalTmuxControls(); }, 400);
      window.setTimeout(() => { void refreshTerminalTmuxControls(); }, 1200);
      if (outputMode === 'terminal' && selectedAgent()?.id === agent.id) {
        showTerminalEntry(agent.id, { keepBottom: true });
        scheduleTerminalFit({ keepBottom: true });
        ent.term.focus();
      }
      await evictTerminalCacheIfNeeded(agent.id);
      return res;
    } catch (e) {
      ent.term.write(`\r\n\x1b[31mTerminal attach failed: ${e && e.message || e}\x1b[0m\r\n`);
      ent.sessionId = null;
      return { ok: false, error: 'attach_failed', detail: e && e.message || String(e) };
    } finally {
      ent.opening = false;
      if (termAgentId === ent.agentId || selectedAgent()?.id === ent.agentId) syncActiveTerminalEntry(ent.agentId);
      updateTerminalAttachControls();
    }
  }

  function renderCachedOutput(cachedText) {
    if (!cachedText) return false;
    if (outputMode === 'rich') {
      outputRichEl.classList.remove('placeholder');
      outputRichEl.innerHTML = renderRichOutput(cachedText);
      if (autoScroll) outputRichEl.scrollTop = outputRichEl.scrollHeight;
      return true;
    }
    outputEl.textContent = cachedText;
    outputEl.classList.remove('placeholder');
    if (autoScroll) outputEl.scrollTop = outputEl.scrollHeight;
    return true;
  }

  // Output-mode switcher (plain/rich/terminal/browse). MUST NOT be named
  // `setMode`: mountAgentConsole receives the app-level page-mode setter
  // as the `setMode` parameter, and a same-named function declaration
  // would hoist and shadow it — silently breaking every page navigation
  // from this module (this bug killed the Ext▾ menu for weeks).
  function setOutputMode(next) {
    if (next !== 'plain' && next !== 'rich' && next !== 'terminal' && next !== 'browse') next = OUTPUT_MODE_DEFAULT;
    // CAM-DESK-TERM-DEFAULT: terminal is always selectable. When not
    // attachable (no Direct bridge), we still switch to the terminal
    // pane and show a "connect to attach" hint instead of bailing.
    const terminalAllowed = canUseTerminalMode();
    if (next === 'terminal' && !terminalAllowed) {
      if (next === outputMode) {
        syncModeToggle();
        return;
      }
      outputMode = 'terminal';
      try { localStorage.setItem(OUTPUT_MODE_KEY, outputMode); } catch {}
      syncModeToggle(); // hides plain/rich/browse, shows terminalEl
      stopPolling();
      setEnabled(false);
      hideTerminalEntries(); // hide stale agent panes; show the hint below
      if (terminalEl) {
        // Keep any existing agent xterm containers (hidden above) but
        // surface a one-line hint directly in the terminal host element.
        const existingHint = terminalEl.querySelector('.terminal-hint');
        if (!existingHint) {
          const hint = document.createElement('div');
          hint.className = 'terminal-hint';
          hint.style.padding = '12px 16px';
          hint.style.color = 'var(--muted, #888)';
          hint.textContent = 'Terminal mode is the default — connect a Direct endpoint to attach.';
          terminalEl.appendChild(hint);
        }
      }
      showToast('Terminal mode is the default. Connect a Direct endpoint to attach.', 'info', 3500);
      return;
    }
    if (next === outputMode) {
      if (next === 'terminal') {
        stopPolling();
        setEnabled(false);
        void openTerminalForSelected();
      }
      if (next === 'browse') {
        // Re-clicking Browse refreshes the current directory.
        void browseLoadCurrent();
      }
      return;
    }
    const prevMode = outputMode;
    outputMode = next;
    try { localStorage.setItem(OUTPUT_MODE_KEY, outputMode); } catch {}
    syncModeToggle();
    if (outputMode === 'terminal') {
      stopPolling();
      setEnabled(false);
      void openTerminalForSelected();
      updateHistoryControls();
      return;
    }
    if (outputMode === 'browse') {
      // Browse is presentation-only — pause polling for the captured
      // output stream while the user is in this pane. Keep the agent
      // selected so a return to Plain/Rich resumes seamlessly.
      stopPolling();
      setEnabled(false);
      void browseLoadCurrent();
      updateHistoryControls();
      return;
    }
    // CAM-DESK-OUT-022: Plain and Rich share the same captured text.
    // A mode switch must render from cache immediately and NOT trigger
    // a fresh fetch (the bytes are the same; only the local renderer
    // changes). Only when the cache is empty (first-time mode switch
    // before any poll completed) do we kick a single load.
    outputHashRich = null;
    if (currentAgentId) {
      const cached = state.getOutput(currentAgentId);
      if (cached?.text) {
        renderCachedOutput(cached.text);
      } else {
        startOutputLoadingTimer('Loading');
        void loadOutput({ viaPoll: false });
      }
      const agent = selectedAgent();
      setEnabled(!!agent && isActiveStatus(agent.status) && isAgentsMode());
      startPolling(agent);
      updateHistoryControls();
    }
  }

  modeBtns.forEach(b => {
    b.addEventListener('click', () => setOutputMode(b.dataset.mode));
  });

  function selectAgent(agentId) {
    if (agentId === currentAgentId) return;
    clearOutputLoadingTimer();
    clearFetchStatusTimer();
    saveComposerDraft(currentAgentId);
    currentAgentId = agentId;
    restoreComposerDraft(agentId);
    pendingOutputRefresh = false;
    outputHashPlain = null;
    outputHashRich = null;
    autoScroll = true;
    inflightOutput = false;
    resetOutputHistory();

    const agent = selectedAgent();
    renderHeader(agent);

    if (!agent) {
      if (outputMode === 'terminal') {
        syncModeToggle();
        for (const ent of terminalSessions.values()) {
          if (ent.container) ent.container.classList.add('parked');
        }
        syncActiveTerminalEntry(null);
        setEnabled(false);
        stopPolling();
        updateHistoryControls();
        return;
      }
      // Browse owns its own pane DOM. The shared `renderPlaceholder`
      // path would call `activePane().textContent = …` which, when
      // `outputMode === 'browse'`, points at `#agent-browse` and
      // wipes the breadcrumb / entries / preview children. Handle
      // the no-agent state explicitly for browse: reset internal
      // state and write the empty-state into the entries list,
      // not into the pane root. CAM-DESK-FILE-010..017 fix.
      if (outputMode === 'browse') {
        syncModeToggle();
        browseResetForAgent(null);
        if (browseEntriesEl) {
          browseEntriesEl.innerHTML =
            '<div class="empty-state">Select an agent on the left to browse its workspace.</div>';
        }
        if (browseBreadcrumbEl) browseBreadcrumbEl.innerHTML = '';
        if (browsePreviewNameEl) browsePreviewNameEl.textContent = 'No file selected';
        if (browsePreviewSizeEl) browsePreviewSizeEl.textContent = '';
        if (browsePreviewBodyEl) browsePreviewBodyEl.textContent = '';
        browseSetStatus('');
        setEnabled(false);
        stopPolling();
        updateHistoryControls();
        return;
      }
      renderPlaceholder('Select an agent on the left to view output.');
      setEnabled(false);
      stopPolling();
      return;
    }

    if (outputMode === 'terminal') {
      syncModeToggle();
      setEnabled(false);
      stopPolling();
      void openTerminalForSelected();
      updateHistoryControls();
      return;
    }

    // Browse mode owns its own pane (`#agent-browse`) and must not
    // be touched by the Plain/Rich `renderPlaceholder` /
    // `loadOutput` / `startPolling` path — those would wipe the
    // browse DOM via `activePane()` and start the live capture
    // poll behind the user's back. CAM-DESK-FILE-010..017 fix.
    if (outputMode === 'browse') {
      syncModeToggle();
      setEnabled(false);
      stopPolling();
      if (browseAgentId !== agent.id) browseResetForAgent(agent.id);
      void browseLoadCurrent();
      updateHistoryControls();
      return;
    }

    const cached = state.getOutput(agent.id);
    if (cached?.text && renderCachedOutput(cached.text)) {
      if (outputMode === 'plain') outputHashPlain = cached.hash || null;
    } else {
      startOutputLoadingTimer('Loading');
    }

    setEnabled(isActiveStatus(agent.status) && isAgentsMode());
    void loadOutput({ viaPoll: false });
    startPolling(agent);
    updateHistoryControls();
  }

  function refreshHeader() {
    const agent = selectedAgent();
    renderHeader(agent);
    if (agent) setEnabled(isActiveStatus(agent.status) && isAgentsMode());
  }

  async function loadOutput(opts = {}) {
    if (outputMode === 'terminal' || outputMode === 'browse') return;
    const agent = selectedAgent();
    if (!agent) return;
    if (inflightOutput || inflightHistory) {
      if (opts.forceQueued || opts.viaPoll === true) pendingOutputRefresh = true;
      return;
    }
    // Polling should keep the captured text fresh even when the user has
    // scrolled away from the bottom. `applyOutput` already preserves focus by
    // only auto-scrolling when `autoScroll` is true; suppressing the fetch here
    // made Relay sessions look frozen after the pane drifted off the tail.
    inflightOutput = true;
    const fetchMode = outputMode;
    try {
      // Live refresh must stay cheap. Even after the user manually loaded the
      // full scrollback, polling `/fulloutput` every second can serialize a
      // large tmux buffer and make Direct mode look frozen. More+/history is
      // the only path that should ask for fulloutput; the live poll always
      // refreshes the bounded tail and lets `applyOutput` preserve the current
      // viewport when the user is reading older content.
      const hash = fetchMode === 'rich' ? outputHashRich : outputHashPlain;
      const data = await api.agentOutput(agent.id, outputHistoryLines, hash);
      if (data?.hash) {
        if (fetchMode === 'rich') outputHashRich = data.hash;
        else outputHashPlain = data.hash;
      }
      clearFetchStatusTimer();
      setUploadStatus('');
      // Do not mark history full from the bounded tail response. Some
      // backends report returned-line counts conservatively, and More+
      // should be the explicit full-buffer check.
      if (!data?.unchanged && typeof data?.output === 'string') {
        applyOutput(agent.id, data.output, fetchMode, { full: outputHistoryFull });
      } else if (
        activePane().textContent.startsWith('Loading') ||
        activePane().textContent.startsWith('Waiting for output') ||
        activePane().textContent.startsWith('Waiting for relay output') ||
        (activePane().classList.contains('placeholder') && !activePane().textContent)
      ) {
        startOutputLoadingTimer('Waiting for output');
      }
    } catch (e) {
      if (api.mode !== 'disconnected') console.warn('agentOutput failed:', e);
      const relayTimeout = isRelayRequestTimeout(e);
      const fetchFailed = String(e?.message || e || '').toLowerCase().includes('failed to fetch');
      if (activePane().textContent.startsWith('Loading') ||
          activePane().textContent.startsWith('Waiting for output') ||
          activePane().textContent.startsWith('Waiting for relay output')) {
        if (relayTimeout || fetchFailed) {
          startOutputLoadingTimer(api.mode === 'relay' ? 'Waiting for relay output' : 'Waiting for output');
          setUploadStatus(fetchFailed ? 'Output refresh failed; retrying...' : '');
        } else {
          clearOutputLoadingTimer();
          clearFetchStatusTimer();
          setUploadStatus('');
          const msg = e?.message || String(e);
          renderPlaceholder(`Output unavailable: ${msg}`);
        }
      }
      // If we already have rendered output, never replace it with a transient
      // Relay timeout. The next poll will retry; the current pane should stay
      // readable instead of flickering to an error.
    } finally {
      inflightOutput = false;
      if (pendingOutputRefresh && !inflightHistory) {
        pendingOutputRefresh = false;
        window.setTimeout(() => { void loadOutput({ viaPoll: false }); }, 0);
      }
      if (pendingHistoryLoad && !inflightHistory) {
        window.setTimeout(() => { void loadMoreOutputHistory('pending'); }, 0);
      }
    }
  }

  async function loadMoreOutputHistory(trigger = 'manual') {
    const agent = selectedAgent();
    if (!agent || inflightHistory || (outputHistoryFull && historyEndChecked)) return;
    if (inflightOutput) {
      pendingHistoryLoad = true;
      setHistoryStatus('Loading more...', 'loading', 0);
      updateHistoryControls();
      return;
    }
    pendingHistoryLoad = false;

    const previousFull = outputHistoryFull;
    const previousEndChecked = historyEndChecked;
    const pane = activePane();
    const previousHeight = pane.scrollHeight;
    const previousTop = pane.scrollTop;
    const beforeText = state.getOutput(agent.id)?.text || '';
    const beforeLines = outputLineCount(beforeText);
    const nextHistory = nextOutputHistoryState(outputHistoryLines, false);
    const requestLines = nextHistory.lines;
    const useFullOutput = nextHistory.full && requestLines === outputHistoryLines;
    outputHashPlain = null;
    outputHashRich = null;
    inflightHistory = true;
    autoScroll = false;
    setHistoryStatus('Loading more...', 'loading', 0);
    updateHistoryControls();

    const fetchMode = outputMode;
    try {
      // Manual load-more grows the tail window first: 200 -> 1000 -> 2000
      // -> 4000 -> 8000. Only after exhausting that ladder do we fall back
      // to fulloutput as a final end-of-buffer check.
      const data = useFullOutput
        ? await api.agentFullOutput(agent.id, 0)
        : await api.agentOutput(agent.id, requestLines, null);
      if (agent.id !== currentAgentId) {
        pendingHistoryLoad = false;
        return;
      }
      if (data?.hash) {
        if (fetchMode === 'rich') outputHashRich = data.hash;
        else outputHashPlain = data.hash;
      }
      if (typeof data?.output === 'string') {
        const afterLines = outputLineCount(data.output);
        const returnedLines = Number.isFinite(Number(data.lines)) ? Number(data.lines) : afterLines;
        outputHistoryLines = Math.max(outputHistoryLines, requestLines);
        outputHistoryFull = useFullOutput || returnedLines < requestLines;
        historyEndChecked = outputHistoryFull;
        applyOutput(agent.id, data.output, fetchMode, {
          full: outputHistoryFull,
          preservePane: pane,
          previousHeight,
          previousTop,
        });
        if (afterLines > beforeLines) {
          setHistoryStatus('More content loaded', 'success', 2400);
        } else if (outputHistoryFull) {
          setHistoryStatus('No more content', 'done', 0);
        } else {
          setHistoryStatus('No new lines', 'done', 2400);
        }
      } else {
        setHistoryStatus('Load failed', 'error', 3000);
      }
    } catch (e) {
      outputHistoryFull = previousFull;
      historyEndChecked = previousEndChecked;
      setHistoryStatus('Load failed', 'error', 3000);
      if (api.mode !== 'disconnected') console.warn(`loadMoreOutputHistory(${trigger}) failed:`, e);
    } finally {
      inflightHistory = false;
      updateHistoryControls();
    }
  }

  function applyOutput(agentId, text, fetchMode, opts = {}) {
    if (agentId !== currentAgentId) return;
    // Mode may have flipped while a fetch was in flight — only render
    // when the fetched format matches the active mode.
    if (fetchMode && fetchMode !== outputMode) return;

    noteHistoryForText(text, Boolean(opts.full));
    const preservePane = opts.preservePane || null;
    const previousHeight = Number(opts.previousHeight) || 0;
    const previousTop = Number(opts.previousTop) || 0;
    const cacheHash = fetchMode === 'rich' ? outputHashRich : outputHashPlain;
    state.setOutput(agentId, text, cacheHash);

    if (outputMode === 'rich') {
      let html;
      try {
        html = renderRichOutput(text);
      } catch (e) {
        console.warn('ansi render failed, falling back to plain:', e);
        outputMode = 'plain';
        try { localStorage.setItem(OUTPUT_MODE_KEY, 'plain'); } catch {}
        syncModeToggle();
        outputEl.textContent = text;
        outputEl.classList.remove('placeholder');
        showToast('Rich render failed; switched to plain.', 'warning', 5000);
        if (autoScroll) outputEl.scrollTop = outputEl.scrollHeight;
        return;
      }
      outputRichEl.classList.remove('placeholder');
      outputRichEl.innerHTML = html;
      if (preservePane === outputRichEl) {
        outputRichEl.scrollTop = Math.max(0, outputRichEl.scrollHeight - previousHeight + previousTop);
      } else if (autoScroll) {
        outputRichEl.scrollTop = outputRichEl.scrollHeight;
      }
    } else {
      outputEl.classList.remove('placeholder');
      outputEl.textContent = text;
      if (preservePane === outputEl) {
        outputEl.scrollTop = Math.max(0, outputEl.scrollHeight - previousHeight + previousTop);
      } else if (autoScroll) {
        outputEl.scrollTop = outputEl.scrollHeight;
      }
    }
    clearOutputLoadingTimer();
    clearFetchStatusTimer();
    setUploadStatus('');
    updateHistoryControls();
  }

  function startPolling(agent) {
    stopPolling({ clearLoading: false });
    if (!agent || !isActiveStatus(agent.status)) return;
    pollTimer = setInterval(() => { void loadOutput({ viaPoll: true }); }, 1000);
  }

  function stopPolling(opts = {}) {
    if (pollTimer) {
      clearInterval(pollTimer);
      pollTimer = null;
    }
    if (opts.clearLoading !== false) {
      clearOutputLoadingTimer();
      clearFetchStatusTimer();
    }
  }

  // CAM-DESK-OUT-022: history expansion is MANUAL. Scroll only updates
  // the autoScroll flag (so polling can pause) and the top-edge More+
  // affordance; wheel + PageUp do NOT auto-fetch older history.
  const onScroll = (pane) => {
    const atBottom = pane.scrollHeight - pane.scrollTop - pane.clientHeight < 30;
    autoScroll = atBottom;
    updateHistoryControls();
  };
  outputEl.addEventListener('scroll', () => onScroll(outputEl));
  outputRichEl.addEventListener('scroll', () => onScroll(outputRichEl));

  /* ── Floating output controls (CAM-DESK-OUT-022) ──
   * Built dynamically so this slice doesn't touch desktop.html. Hosts:
   *   .output-more-history   — top-right; manual full-history trigger
   *                            and same-slot status indicator
   *   .output-jump-bottom    — bottom-right; appears when user is
   *                            away from bottom; resumes auto-follow.
   * All controls live inside .agent-output-wrap (position:relative)
   * so they float over the active pane without altering layout.
   */
  const outputWrap = outputEl.closest('.agent-output-wrap');
  let moreHistoryBtn = null;
  let jumpBottomBtn = null;
  let sendStatusPill = null;
  if (outputWrap) {
    const controls = document.createElement('div');
    controls.className = 'output-float-controls';
    controls.innerHTML = ''
      + '<button type="button" class="output-more-history" hidden '
      +   'aria-live="polite" '
      +   'title="Fetch more content from the tmux buffer">More +</button>'
      + '<button type="button" class="output-jump-bottom" hidden '
      +   'title="Jump to bottom and resume auto-follow">'
      +   '<span aria-hidden="true">&#x2913;</span>'
      +   '<span class="sr-only">Jump to bottom</span>'
      + '</button>'
      + '<div class="output-send-status" hidden aria-live="polite"></div>';
    outputWrap.appendChild(controls);
    moreHistoryBtn = controls.querySelector('.output-more-history');
    jumpBottomBtn = controls.querySelector('.output-jump-bottom');
    sendStatusPill = controls.querySelector('.output-send-status');

    if (moreHistoryBtn) {
      moreHistoryBtn.addEventListener('click', () => {
        if (moreHistoryBtn.disabled) return;
        void loadMoreOutputHistory('manual');
      });
    }
    if (jumpBottomBtn) {
      jumpBottomBtn.addEventListener('click', () => {
        const pane = activePane();
        if (pane) pane.scrollTop = pane.scrollHeight;
        autoScroll = true;
        updateHistoryControls();
        // Trigger one fresh refresh now that we've returned to the
        // live tail (viaPoll=false ensures it isn't suppressed).
        void loadOutput({ viaPoll: false });
      });
    }
  }

  if (terminalEl) {
    const chrome = document.createElement('div');
    chrome.className = 'terminal-tmux-chrome';
    chrome.innerHTML = ''
      + '<div class="terminal-tmux-tabs" role="tablist" aria-label="tmux windows"></div>'
      + '<div class="terminal-action-bar" hidden>'
      +   '<button type="button" class="terminal-attach-icon" title="Attach a file or image" aria-label="Attach a file or image">📎</button>'
      +   '<button type="button" class="terminal-history-btn" title="Browse tmux history (copy mode)" aria-label="History"><span aria-hidden="true">↑</span><span class="sr-only">History</span></button>'
      +   '<button type="button" class="terminal-bottom-btn" title="Return to live output" aria-label="To bottom"><span aria-hidden="true">↓</span><span class="sr-only">To bottom</span></button>'
      +   '<button type="button" class="terminal-refresh-btn" disabled title="Re-attach terminal" aria-label="Refresh terminal"><span aria-hidden="true">⟳</span><span class="sr-only">Refresh terminal</span></button>'
      + '</div>'
      + '<div class="terminal-attach-status" hidden aria-live="polite"></div>';
    terminalEl.appendChild(chrome);
    terminalTabsEl = chrome.querySelector('.terminal-tmux-tabs');
    terminalActionBar = chrome.querySelector('.terminal-action-bar');
    terminalHistoryBtn = chrome.querySelector('.terminal-history-btn');
    terminalBottomBtn = chrome.querySelector('.terminal-bottom-btn');
    terminalRefreshBtn = chrome.querySelector('.terminal-refresh-btn');
    terminalAttachBtn = chrome.querySelector('.terminal-attach-icon');
    terminalAttachStatus = chrome.querySelector('.terminal-attach-status');
    if (terminalAttachStatus) {
      // The status pill is the visible retry affordance: while an entry
      // is dead it shows what happened and what happens next, and a
      // click retries immediately (no hidden "press any key" gate).
      terminalAttachStatus.style.cursor = 'pointer';
      terminalAttachStatus.addEventListener('click', () => {
        const ent = termAgentId ? terminalSessions.get(termAgentId) : null;
        if (!ent || (ent.sessionState !== 'dead' && !ent.manualDetached)) return;
        void reconnectTerminalEntry(ent);
      });
    }

    terminalAttachBtn.addEventListener('click', () => {
      if (!terminalAttachBtn.disabled) void pickAndUploadTerminalAttachment();
    });
    terminalHistoryBtn.addEventListener('click', () => {
      const ent = terminalSessions.get(termAgentId);
      if (!ent || terminalHistoryBtn.disabled) return;
      // Entering history cancels any pending startup forced-follow —
      // otherwise the next output chunk yanks the viewport back down.
      ent.needsBottom = false;
      ent.forceBottomUntil = 0;
      // History browses the REMOTE tmux history: first click enters copy
      // mode, further clicks page up — not just the local xterm buffer.
      if (!ent.copyModeActive) {
        void enterTerminalCopyMode(ent);
      } else {
        sendTerminalKeys(ent, '\x1b[5~'); // PPage
      }
      try { ent.term.focus(); } catch (_) {}
    });
    terminalBottomBtn.addEventListener('click', () => {
      const ent = terminalSessions.get(termAgentId);
      if (!ent || terminalBottomBtn.disabled) return;
      if (ent.copyModeActive) exitTerminalCopyMode(ent);
      terminalScrollToBottom(ent);
      updateTerminalTmuxControls();
      try { ent.term.focus(); } catch (_) {}
    });
    terminalRefreshBtn.addEventListener('click', async () => {
      if (terminalRefreshPending || terminalRefreshBtn.disabled) return;
      const agentId = selectedAgent()?.id;
      if (!agentId) return;
      terminalRefreshPending = true;
      updateTerminalAttachControls();
      setTerminalAttachStatus('Re-attaching terminal...', 'info', 0, agentId);
      try {
        const result = await openTerminalForSelected({ force: true });
        if (selectedAgent()?.id !== agentId) return;
        const replacement = terminalSessions.get(agentId);
        if (!result?.ok || !replacement?.sessionId) {
          setTerminalAttachStatus(
            result?.detail || result?.error || 'Terminal re-attach failed.', 'error', 0
          );
          return;
        }
        setTerminalAttachStatus('Terminal re-attached.', 'ok');
        try { replacement.term.focus(); } catch (_) {}
      } catch (e) {
        if (selectedAgent()?.id === agentId) {
          setTerminalAttachStatus(e?.message || 'Terminal re-attach failed.', 'error', 0);
        }
      } finally {
        terminalRefreshPending = false;
        updateTerminalAttachControls();
      }
    });
    terminalTabsEl.addEventListener('click', async (ev) => {
      const button = ev.target && ev.target.closest('button[data-window-index],button[data-action]');
      if (!button || button.disabled) return;
      const ent = terminalSessions.get(termAgentId);
      const bridge = termBridge();
      if (!ent || !bridge || !ent.sessionId) return;
      const isCreate = button.dataset.action === 'create';
      const index = isCreate ? -1 : Number(button.dataset.windowIndex);
      // Optimistic highlight: the switch itself is key-bytes on the live
      // stream (ms), so light the tab now and reconcile with the next
      // listWindows result instead of blocking the UI on execs.
      if (!isCreate && Array.isArray(ent.tmuxWindows)) {
        ent.tmuxWindows = ent.tmuxWindows.map((w) => ({ ...w, active: w.index === index }));
        renderTerminalTabs(ent);
      }
      const result = isCreate
        ? await bridge.createWindow({ sessionId: ent.sessionId })
        : await bridge.selectWindow({ sessionId: ent.sessionId, index });
      if (!result?.ok) { setTerminalAttachStatus(result?.detail || 'tmux window action failed.', 'error'); return; }
      ent.tmuxReady = true;
      if (result.via === 'pty') {
        // Key-byte path: server switched already; refresh state shortly
        // (single listWindows in the background) to realign names/active.
        window.setTimeout(() => { void refreshTerminalTmuxControls(); }, 300);
      } else {
        ent.tmuxWindows = result.windows || [];
        renderTerminalTabs(ent);
      }
      updateTerminalTmuxControls();
      try { ent.term.focus(); } catch (_) {}
    });
    // Tab strip is fully event-driven: refresh on attach, on returning
    // to the terminal page (showTerminalEntry), on strip actions (the
    // 300ms reconcile after a pty switch/create), and on the Settings
    // toggle. No periodic listWindows polling at all — a window created
    // out-of-band (manual C-b c in the terminal) simply appears at the
    // next of those events.

  }

  function renderTerminalTabs(ent) {
    if (!terminalTabsEl) return;
    terminalTabsEl.textContent = '';
    // Terminal tabs (the tmux window strip) are an experimental
    // enhancement, OFF by default and configured per agent in the
    // agent's own Settings → Attributes. The terminal itself, History
    // and To Bottom never depend on this flag.
    if (!terminalTabsEnabled(ent && ent.agentId)) { terminalTabsEl.hidden = true; return; }
    if (!ent?.tmuxReady) {
      // Transient degraded hint only while retries are in flight —
      // once they are exhausted the strip hides entirely (tmuxHintState
      // 'hidden'). A missing window-controls feature is never a
      // persistent warning; only operation-blocking failures surface.
      // Guard: ent may be null (no terminal entry selected yet).
      if (ent && ent.tmuxHintState !== 'hidden') {
        const hint = document.createElement('span');
        hint.className = 'terminal-tmux-hint';
        hint.textContent = 'window controls unavailable';
        terminalTabsEl.appendChild(hint);
      }
      return;
    }
    for (const windowInfo of ent.tmuxWindows || []) {
      const button = document.createElement('button');
      button.type = 'button';
      button.className = 'terminal-tmux-tab' + (windowInfo.active ? ' is-active' : '');
      button.dataset.windowIndex = String(windowInfo.index);
      button.textContent = `${windowInfo.index}: ${windowInfo.name || 'window'}`;
      button.title = button.textContent;
      terminalTabsEl.appendChild(button);
    }
    const create = document.createElement('button');
    create.type = 'button';
    create.className = 'terminal-tmux-tab terminal-tmux-new';
    create.dataset.action = 'create';
    create.textContent = '+';
    create.title = 'New tmux window';
    terminalTabsEl.appendChild(create);
  }

  function updateTerminalTmuxControls() {
    const ent = termAgentId ? terminalSessions.get(termAgentId) : null;
    const terminalVisible = outputMode === 'terminal' && isAgentsMode();
    const terminalConnected = terminalVisible && !!ent?.sessionId;
    const tmuxVisible = terminalConnected && !!ent?.tmuxReady;
    const actionsBlocked = terminalRefreshPending;
    // Strip shows when connected and either ready or in transient-hint
    // state; once retries are exhausted (tmuxHintState 'hidden') it
    // hides entirely and stays quiet.
    if (terminalTabsEl) {
      terminalTabsEl.hidden = !terminalTabsEnabled(termAgentId) || !terminalConnected || (ent && ent.tmuxHintState === 'hidden' && !ent.tmuxReady);
    }
    if (terminalActionBar) terminalActionBar.hidden = !terminalVisible;
    if (terminalHistoryBtn) {
      terminalHistoryBtn.disabled = actionsBlocked || !terminalConnected;
      const active = !!ent?.copyModeActive;
      terminalHistoryBtn.classList.toggle('is-active', active);
      terminalHistoryBtn.title = active
        ? 'Page up — ↓ exits copy mode'
        : 'Browse tmux history (copy mode)';
    }
    if (terminalBottomBtn) {
      terminalBottomBtn.disabled = actionsBlocked || !terminalConnected
        || (!ent?.copyModeActive && terminalIsAtBottom(ent));
    }
    if (terminalRefreshBtn) {
      // Refresh is the escape hatch for a stuck attach — it must stay
      // clickable while opening; the force path abandons the in-flight
      // attempt (stale-entry guard closes any late channel).
      terminalRefreshBtn.disabled = actionsBlocked || !terminalVisible || !selectedAgent()
        || !canUseTerminalMode();
      terminalRefreshBtn.classList.toggle('is-refreshing', terminalRefreshPending);
    }
  }

  // Terminal tabs (the tmux window strip) are an experimental
  // enhancement, ON by default since the switch/create path rides the
  // attach stream. The fallback contract is silence: missing tmux
  // metadata, no discoverable tmux binary, or any control failure
  // hides the strip (tmuxHintState 'hidden') and the terminal keeps
  // working exactly as if the feature were off. The per-agent toggle
  // in agent Settings → Attributes is the explicit opt-out ('0').
  function terminalTabsEnabled(agentId) {
    if (!agentId) return false;
    try { return localStorage.getItem(`cam_terminal_tabs_enabled:${agentId}`) !== '0'; } catch (_) { return true; }
  }

  /** Re-render the strip when the per-agent Attributes toggle flips. */
  function ensureTerminalTabsToggleWiring() {
    if (terminalTabsToggleWired) return;
    terminalTabsToggleWired = true;
    window.addEventListener('cam:terminal-tabs-changed', () => {
      const ent = termAgentId ? terminalSessions.get(termAgentId) : null;
      renderTerminalTabs(ent);
      updateTerminalTmuxControls();
      if (terminalTabsEnabled(termAgentId)) void refreshTerminalTmuxControls();
    });
  }

  async function refreshTerminalTmuxControls() {
    const ent = termAgentId ? terminalSessions.get(termAgentId) : null;
    const bridge = termBridge();
    // tmuxHintState 'hidden' means the strip is disabled for this agent
    // (failed or feature-flagged off) — stay quiet on the NETWORK too,
    // not just the UI: no more listWindows execs until a reattach
    // creates a fresh entry.
    if (!terminalTabsEnabled(termAgentId) || !ent || !bridge || !ent.sessionId || terminalTmuxRefreshPending || ent.tmuxHintState === 'hidden') {
      updateTerminalTmuxControls();
      return;
    }
    const sessionId = ent.sessionId;
    const tmuxControlRevision = ent.tmuxControlRevision;
    terminalTmuxRefreshPending = true;
    try {
      const result = await bridge.listWindows({ sessionId });
      if (terminalSessions.get(termAgentId) !== ent || ent.sessionId !== sessionId) return;
      if (ent.tmuxControlRevision !== tmuxControlRevision) return;
      if (!result?.ok) {
        // Quiet degradation: window controls are an enhancement, not an
        // error condition. Any control failure (list-windows /
        // list-clients / display-message) disables the strip for this
        // agent until a reattach creates a fresh entry — one transient
        // (<3s) note, no persistent warning, no more polling, and the
        // terminal keeps working normally.
        ent.tmuxReady = false;
        ent.tmuxDiagnosticVisible = false;
        ent.tmuxRetryCount = 0;
        ent.tmuxHintState = 'hidden';
        setTerminalAttachStatus('window controls unavailable', 'info', 2800, ent.agentId);
        renderTerminalTabs(ent);
        updateTerminalTmuxControls();
        return;
      }
      ent.tmuxReady = true;
      ent.tmuxRetryCount = 0;
      ent.tmuxHintState = '';
      ent.tmuxWindows = result.windows || [];
      if (ent.tmuxDiagnosticVisible) {
        ent.tmuxDiagnosticVisible = false;
        setTerminalAttachStatus('', 'info', 0);
      }
      renderTerminalTabs(ent);
      updateTerminalTmuxControls();
    } finally {
      terminalTmuxRefreshPending = false;
    }
  }

  function paneIsAtBottom(pane) {
    if (!pane) return true;
    return pane.scrollHeight - pane.scrollTop - pane.clientHeight < 30;
  }

  function paneIsAtTop(pane) {
    if (!pane) return false;
    return pane.scrollTop <= 30;
  }

  function setTerminalAttachStatus(text, kind = 'info', ttl = 4000, ownerId = null) {
    if (terminalAttachStatusTimer) {
      clearTimeout(terminalAttachStatusTimer);
      terminalAttachStatusTimer = null;
    }
    if (!terminalAttachStatus) return;
    // A persistent (ttl=0) status belongs to the agent whose attach flow
    // posted it; anything else clears ownership so switching agents never
    // shows a stale/hung message from another agent's attach.
    terminalAttachStatusOwner = (text && ttl === 0) ? ownerId : null;
    terminalAttachStatus.textContent = text || '';
    terminalAttachStatus.title = text || '';
    terminalAttachStatus.classList.remove('is-error', 'is-ok', 'is-info');
    if (text) {
      terminalAttachStatus.classList.add(kind === 'error' ? 'is-error' : (kind === 'ok' ? 'is-ok' : 'is-info'));
      terminalAttachStatus.hidden = false;
      if (terminalAttachHint) terminalAttachHint.hidden = true;
      if (ttl > 0) {
        terminalAttachStatusTimer = setTimeout(() => {
          terminalAttachStatus.textContent = '';
          terminalAttachStatus.title = '';
          terminalAttachStatus.hidden = true;
          terminalAttachStatusTimer = null;
          updateTerminalAttachControls();
        }, ttl);
      }
    } else {
      terminalAttachStatus.hidden = true;
      updateTerminalAttachControls();
    }
  }

  function updateTerminalAttachControls() {
    const terminalVisible = outputMode === 'terminal' && isAgentsMode();
    const show = terminalVisible && !!selectedAgent() && canUseTerminalMode();
    const actionsBlocked = terminalRefreshPending;
    if (terminalActionBar) terminalActionBar.hidden = !terminalVisible;
    if (terminalAttachBtn) {
      terminalAttachBtn.disabled = actionsBlocked || terminalAttachmentPending
        || !show || !isConnected() || termOpening || !termSessionId;
    }
    if (terminalAttachHint) {
      const statusVisible = terminalAttachStatus && !terminalAttachStatus.hidden;
      terminalAttachHint.hidden = !show || statusVisible;
    }
    if (!show && terminalAttachStatus) {
      terminalAttachStatus.hidden = true;
      terminalAttachStatus.textContent = '';
    }
    updateTerminalTmuxControls();
  }

  function updateHistoryControls() {
    // Browse is a workspace file pane, not a tmux capture stream —
    // the history affordances (More+, Loading…, No more, Jump to
    // bottom) don't apply there. Treat it the same way Terminal is
    // treated. (CAM-DESK-FILE-018.)
    if (outputMode === 'terminal' || outputMode === 'browse') {
      if (moreHistoryBtn) moreHistoryBtn.hidden = true;
      if (jumpBottomBtn) jumpBottomBtn.hidden = true;
      updateTerminalAttachControls();
      return;
    }
    updateTerminalAttachControls();
    const agent = selectedAgent();
    const pane = activePane();
    const atTop = paneIsAtTop(pane);
    const busy = inflightHistory || pendingHistoryLoad;
    // More+: present only at the top edge. It doubles as the same-slot
    // status indicator so the top-right affordance never jumps between
    // separate button and status-pill locations.
    if (moreHistoryBtn) {
      let text = 'More +';
      let kind = 'ready';
      let disabled = false;
      if (busy) {
        text = 'Loading...';
        kind = 'loading';
        disabled = true;
      } else if (historyStatusText) {
        text = historyStatusText;
        kind = historyStatusKind;
        disabled = true;
      } else if (outputHistoryFull && historyEndChecked) {
        text = 'No more content';
        kind = 'done';
        disabled = true;
      }
      const visible = !!agent && atTop && (!outputHistoryFull || historyEndChecked || busy || !!historyStatusText);
      moreHistoryBtn.hidden = !visible;
      moreHistoryBtn.disabled = !visible || disabled;
      moreHistoryBtn.textContent = text;
      moreHistoryBtn.dataset.kind = kind;
    }
    // Jump-to-bottom: only when user is away from bottom.
    if (jumpBottomBtn) {
      const showJump = !!agent && !paneIsAtBottom(pane);
      jumpBottomBtn.hidden = !showJump;
    }
  }

  /* ── Composer (textarea, IME-safe) ── */

  async function doSend() {
    const agent = selectedAgent();
    if (!agent || !isAgentsMode()) return;
    const text = inputEl.value;
    if (!text) return;
    inputEl.value = '';
    sendBtn.disabled = true;
    try {
      startFetchStatusTimer('Sending');
      saveComposerDraft(agent.id);
      await api.sendInput(agent.id, text, true);
      composerDrafts.delete(agent.id);
      bumpAndRefreshUserActivity(agent.id);
      refreshOutputAfterSend();
    } catch (e) {
      if (isRelayRequestTimeout(e)) {
        // Relay send acknowledgements can time out after the source already
        // wrote to tmux. Treat this as ack-unknown and keep polling instead
        // of showing a false send-failed alarm or restoring stale text.
        composerDrafts.delete(agent.id);
        bumpAndRefreshUserActivity(agent.id);
        refreshOutputAfterSend();
        return;
      }
      inputEl.value = text;
      saveComposerDraft(agent.id);
      clearFetchStatusTimer();
      setUploadStatus('');
      showToast(`Send failed: ${e.message}`, 'error', 5000);
    } finally {
      sendBtn.disabled = false;
      inputEl.focus();
    }
  }

  sendBtn.addEventListener('click', () => { doSend(); });

  inputEl.addEventListener('compositionstart', () => { composing = true; });
  inputEl.addEventListener('compositionend', () => { composing = false; });
  inputEl.addEventListener('input', () => { saveComposerDraft(currentAgentId); });

  inputEl.addEventListener('keydown', (e) => {
    if (e.key !== 'Enter') return;
    // IME-safe: do not send during composition.
    if (composing || e.isComposing || e.keyCode === 229) return;
    // Shift+Enter inserts a newline (textarea default — let it through).
    if (e.shiftKey) return;
    // Plain Enter sends.
    e.preventDefault();
    doSend();
  });

  /* ── Composer attachment (CAM-DESK-INP-010..015) ── */
  function setUploadStatus(text, cls = '') {
    if (!uploadStatusEl) return;
    uploadStatusEl.textContent = text || '';
    uploadStatusEl.classList.remove('is-error', 'is-ok');
    if (cls) uploadStatusEl.classList.add(cls);
    if (text) uploadStatusEl.removeAttribute('hidden');
    else uploadStatusEl.setAttribute('hidden', '');
  }

  function fileToBase64(file) {
    return new Promise((resolve, reject) => {
      const reader = new FileReader();
      reader.onload = () => {
        const result = reader.result || '';
        const idx = String(result).indexOf(',');
        resolve(idx >= 0 ? String(result).slice(idx + 1) : '');
      };
      reader.onerror = () => reject(new Error('Failed to read file'));
      reader.readAsDataURL(file);
    });
  }

  // Map a paste-event MIME type to a friendly extension for clipboard
  // items that have no filename (most commonly a screenshot from the
  // OS shortcut — Chromium / WebKit deliver such items as a File with
  // an empty `.name`). Anything we don't know about falls back to
  // 'bin' so the upload still goes through.
  const MIME_EXT = {
    'image/png':'png', 'image/jpeg':'jpg', 'image/jpg':'jpg',
    'image/gif':'gif', 'image/webp':'webp', 'image/svg+xml':'svg',
    'image/bmp':'bmp',
    'application/pdf':'pdf',
    'text/plain':'txt', 'text/markdown':'md', 'text/csv':'csv',
    'application/json':'json',
  };
  function generatePastedFilename(mime, index = 0) {
    const ext = MIME_EXT[String(mime || '').toLowerCase()] || 'bin';
    // ISO → YYYYMMDD-HHMMSS (UTC), e.g. 20260602-113045
    const ts = new Date().toISOString()
      .replace(/[-:]/g, '')
      .replace(/\..*/, '')
      .replace('T', '-');
    const suffix = index > 0 ? `-${index + 1}` : '';
    return `pasted-image-${ts}${suffix}.${ext}`;
  }

  function attachmentReference(path) {
    return ` [attached: ${String(path || '').trim()}] `;
  }

  const UPLOAD_RAW_MAX_BYTES = 18 * 1024 * 1024;

  function uploadFormatBytes(bytes) {
    const n = Number(bytes) || 0;
    if (n < 1024) return `${n} B`;
    if (n < 1024 * 1024) return `${(n / 1024).toFixed(1)} KB`;
    return `${(n / (1024 * 1024)).toFixed(1)} MB`;
  }

  function base64RawBytes(b64) {
    const s = String(b64 || '');
    if (!s) return 0;
    const pad = s.endsWith('==') ? 2 : (s.endsWith('=') ? 1 : 0);
    return Math.max(0, Math.floor((s.length * 3) / 4) - pad);
  }

  async function uploadBase64AndSend(filename, b64, { progressText, delivery = 'composer' } = {}) {
    const agent = selectedAgent();
    const terminalDelivery = delivery === 'terminal';
    const setStatus = terminalDelivery ? setTerminalAttachStatus : setUploadStatus;
    if (!agent || !filename || !b64) return { ok: false, error: 'missing_attachment' };
    if (!isAgentsMode() || !isConnected()) {
      setStatus('Cannot upload: agent not active or disconnected.', terminalDelivery ? 'error' : 'is-error');
      return { ok: false, error: 'not_active' };
    }
    if (terminalDelivery && (!termBridge() || !termSessionId)) {
      setStatus('Cannot attach: terminal is not connected yet.', 'error');
      return { ok: false, error: 'terminal_not_connected' };
    }
    const rawBytes = base64RawBytes(b64);
    if (rawBytes > UPLOAD_RAW_MAX_BYTES) {
      const msg = `Upload skipped: ${filename} is ${uploadFormatBytes(rawBytes)}; max ${uploadFormatBytes(UPLOAD_RAW_MAX_BYTES)}.`;
      setStatus(msg, terminalDelivery ? 'error' : 'is-error');
      return { ok: false, error: 'too_large', detail: msg };
    }
    if (attachBtn) attachBtn.disabled = true;
    if (terminalAttachBtn) terminalAttachBtn.disabled = true;
    setStatus(progressText || `Uploading ${filename}...`);
    try {
      // CAM-DESK-INP-015: only the user-chosen filename + base64 bytes
      // leave the browser. We never serialize a local filesystem path.
      const resp = await api.uploadFile(agent.id, filename, b64);
      bumpAndRefreshUserActivity(agent.id);
      const path = resp && resp.path;
      const ref = path ? attachmentReference(path) : '';
      if (path && terminalDelivery) {
        const bridge = termBridge();
        await bridge.input({ sessionId: termSessionId, data: ref });
        setStatus(`Attached ${filename} -> ${path}`, 'ok');
        if (term) term.focus();
      } else if (path) {
        // CAM-DESK-INP-012: send the returned workspace path wrapped in
        // a lightweight attachment marker. The spaces prevent it from
        // sticking to adjacent user text, and send_enter=false lets the
        // agent/user decide how to use it.
        startFetchStatusTimer('Sending');
        try {
          await api.sendInput(agent.id, ref, false);
          setStatus(`Sent ${filename} -> ${path}`, 'is-ok');
        } catch (err) {
          if (!isRelayRequestTimeout(err)) throw err;
          bumpAndRefreshUserActivity(agent.id);
          setStatus(`Uploaded ${filename}; send acknowledgement timed out, checking output.`, 'is-ok');
        }
        refreshOutputAfterSend();
      } else {
        setStatus(`Uploaded ${filename} (no path returned)`, terminalDelivery ? 'ok' : 'is-ok');
      }
      if (!terminalDelivery) {
        setTimeout(() => {
          if (uploadStatusEl && uploadStatusEl.classList.contains('is-ok')) {
            setUploadStatus('');
          }
        }, 4000);
      }
      return { ok: true, path };
    } catch (err) {
      const msg = err?.message || String(err);
      setStatus(`Upload failed: ${msg}`, terminalDelivery ? 'error' : 'is-error');
      showToast(`Upload failed: ${msg}`, 'error', 5000);
      return { ok: false, error: msg };
    } finally {
      const agentNow = selectedAgent();
      if (attachBtn) {
        attachBtn.disabled = !(agentNow && isActiveStatus(agentNow.status)
          && isAgentsMode() && isConnected());
      }
      updateTerminalAttachControls();
    }
  }

  // Single-file upload helper used by both the paperclip click path and
  // the paste-to-attach path. Returns a promise that resolves whether
  // the upload succeeded or failed — the caller (sequential loop for
  // paste) does not need to branch. Status text and toasts are updated
  // here; typed composer text is never touched (CAM-DESK-INP-013).
  async function uploadFileAndSend(file, { displayName, progressText, delivery = 'composer' } = {}) {
    if (!file) return { ok: false, error: 'no_file' };
    const filename = displayName || file.name || generatePastedFilename(file.type);
    const b64 = await fileToBase64(file);
    return uploadBase64AndSend(filename, b64, { progressText, delivery });
  }

  async function pickAndUploadNativeAttachment(delivery = 'composer') {
    const terminalDelivery = delivery === 'terminal';
    const bridge = attachmentBridge();
    if (!bridge) return { ok: false, error: 'bridge_unavailable' };
    if (terminalDelivery && (!termBridge() || !termSessionId)) {
      setTerminalAttachStatus('Cannot attach: terminal is not connected yet.', 'error');
      return { ok: false, error: 'terminal_not_connected' };
    }
    terminalAttachmentPending = terminalDelivery;
    if (attachBtn) attachBtn.disabled = true;
    if (terminalAttachBtn) terminalAttachBtn.disabled = true;
    const setStatus = terminalDelivery ? setTerminalAttachStatus : setUploadStatus;
    setStatus('Choosing file...', terminalDelivery ? 'info' : '');
    try {
      const picked = await bridge.pickAttachment();
      if (!picked || picked.canceled) {
        setStatus('');
        return { ok: false, canceled: true };
      }
      if (!picked.ok) {
        const msg = picked.error === 'too_large'
          ? `File too large: ${Math.ceil((picked.size || 0) / 1024 / 1024)} MB`
          : (picked.detail || picked.error || 'pick failed');
        setStatus(`Attach failed: ${msg}`, terminalDelivery ? 'error' : 'is-error');
        return { ok: false, error: msg };
      }
      return uploadBase64AndSend(picked.filename, picked.data, { delivery });
    } catch (err) {
      const msg = err && err.message || String(err);
      setStatus(`Attach failed: ${msg}`, terminalDelivery ? 'error' : 'is-error');
      return { ok: false, error: msg };
    } finally {
      terminalAttachmentPending = false;
      updateTerminalAttachControls();
    }
  }

  async function pickAndUploadTerminalAttachment() {
    const r = await pickAndUploadNativeAttachment('terminal');
    if (r && r.error === 'bridge_unavailable') {
      setTerminalAttachStatus('Attach is unavailable in this build.', 'error');
    }
  }

  if (attachBtn && fileInput) {
    attachBtn.addEventListener('click', () => {
      const agent = selectedAgent();
      if (!agent || attachBtn.disabled) return;
      const bridge = attachmentBridge();
      if (bridge) {
        void pickAndUploadNativeAttachment('composer');
        return;
      }
      filePickMode = 'composer';
      fileInput.click();
    });
    fileInput.addEventListener('change', async () => {
      const file = fileInput.files && fileInput.files[0];
      const mode = filePickMode;
      filePickMode = 'composer';
      fileInput.value = '';   // allow re-picking the same file
      if (!file) return;
      await uploadFileAndSend(file, { delivery: mode === 'terminal' ? 'terminal' : 'composer' });
    });
  }


  function clipboardTextFromEvent(e) {
    const cd = e && (e.clipboardData || window.clipboardData);
    if (!cd || !cd.getData) return '';
    try { return cd.getData('text/plain') || ''; }
    catch (_) { return ''; }
  }

  function clipboardFilesFromEvent(e) {
    const cd = e.clipboardData || window.clipboardData;
    if (!cd) return [];
    const files = [];
    if (cd.items && cd.items.length) {
      for (let i = 0; i < cd.items.length; i++) {
        const item = cd.items[i];
        if (item && item.kind === 'file') {
          const f = item.getAsFile && item.getAsFile();
          if (f) files.push(f);
        }
      }
    }
    if (!files.length && cd.files && cd.files.length) {
      for (let i = 0; i < cd.files.length; i++) {
        if (cd.files[i]) files.push(cd.files[i]);
      }
    }
    return files;
  }

  async function uploadClipboardFiles(files, delivery) {
    for (let i = 0; i < files.length; i++) {
      const file = files[i];
      const name = file.name || generatePastedFilename(file.type, i);
      const progressText = files.length > 1
        ? `Uploading pasted file ${i + 1}/${files.length}: ${name}...`
        : '';
      // eslint-disable-next-line no-await-in-loop
      await uploadFileAndSend(file, { displayName: name, progressText, delivery });
    }
  }

  // CAM-DESK-INP-016: paste-to-attach. When the user pastes content
  // that contains image/file items (e.g. a screenshot from the OS
  // shortcut, or a file copied in the host file manager), upload each
  // file through the same paperclip path and send the returned
  // workspace path. Ordinary text paste is left untouched — we only
  // intercept when at least one file item is present. Typed text in
  // the composer is preserved across the upload (we never mutate
  // inputEl.value here).
  if (inputEl) {
    inputEl.addEventListener('paste', async (e) => {
      if (clipboardTextFromEvent(e)) return; // text paste always wins
      const files = clipboardFilesFromEvent(e);
      if (!files.length) return;   // no file/image → default behavior
      // Suppress default paste so the browser does not try to insert a
      // blob URL string into the textarea.
      e.preventDefault();
      const agent = selectedAgent();
      if (!agent || (attachBtn && attachBtn.disabled)) {
        setUploadStatus('Cannot upload pasted content: agent not active or disconnected.', 'is-error');
        return;
      }
      // Sequential to keep status text legible and avoid hammering the
      // upload endpoint. Each call independently updates status; the
      // last successful one stays on screen until the auto-clear.
      await uploadClipboardFiles(files, 'composer');
    });
  }


  /* ── Quick keys ── */
  if (expandKeysBtn && extraKeysEl) {
    expandKeysBtn.addEventListener('click', () => {
      if (expandKeysBtn.disabled) return;
      const hidden = extraKeysEl.classList.toggle('hidden');
      expandKeysBtn.textContent = hidden ? '...' : 'x';
      expandKeysBtn.setAttribute('aria-expanded', hidden ? 'false' : 'true');
    });
  }

  function restoreQuickBtn(btn, agent) {
    btn.disabled = !(agent && isActiveStatus(agent.status) && isAgentsMode());
  }

  composer.querySelectorAll('.btn-quick[data-input]').forEach(btn => {
    btn.addEventListener('click', async () => {
      const agent = selectedAgent();
      if (!agent || !isAgentsMode() || btn.disabled) return;
      const text = btn.dataset.input || '';
      btn.disabled = true;
      try {
        startFetchStatusTimer('Sending');
        await api.sendInput(agent.id, text, false);
        bumpAndRefreshUserActivity(agent.id);
        refreshOutputAfterSend();
      } catch (e) {
        if (isRelayRequestTimeout(e)) {
          bumpAndRefreshUserActivity(agent.id);
          refreshOutputAfterSend();
          return;
        }
        clearFetchStatusTimer();
        setUploadStatus('');
        showToast(`Input failed: ${e.message}`, 'error', 5000);
      } finally {
        restoreQuickBtn(btn, selectedAgent() || agent);
      }
    });
  });

  composer.querySelectorAll('.btn-quick[data-key]').forEach(btn => {
    btn.addEventListener('click', async () => {
      const agent = selectedAgent();
      if (!agent || !isAgentsMode() || btn.disabled) return;
      const key = btn.dataset.key;
      btn.disabled = true;
      try {
        startFetchStatusTimer('Sending');
        await api.sendKey(agent.id, key);
        bumpAndRefreshUserActivity(agent.id);
        refreshOutputAfterSend();
      } catch (e) {
        if (isRelayRequestTimeout(e)) {
          bumpAndRefreshUserActivity(agent.id);
          refreshOutputAfterSend();
          return;
        }
        clearFetchStatusTimer();
        setUploadStatus('');
        showToast(`Key failed: ${e.message}`, 'error', 5000);
      } finally {
        restoreQuickBtn(btn, selectedAgent() || agent);
      }
    });
  });

  window.addEventListener('beforeunload', () => {
    if (termUnsubData) { try { termUnsubData(); } catch (_) {} termUnsubData = null; }
    if (termUnsubStatus) { try { termUnsubStatus(); } catch (_) {} termUnsubStatus = null; }
    if (termResizeObserver) { try { termResizeObserver.disconnect(); } catch (_) {} termResizeObserver = null; }
    if (termThemeObserver) { try { termThemeObserver.disconnect(); } catch (_) {} termThemeObserver = null; }
    void closeAllTerminalSessions();
  });

  /* ── Reactivity ── */
  syncModeToggle();
  let prevSelected = state.get('selectedAgentId');
  let prevAgents = state.get('agents');
  let prevMode = state.get('mode');
  let prevConn = state.get('connectionMode');
  state.subscribe(() => {
    const sel = state.get('selectedAgentId');
    const agents = state.get('agents');
    const mode = state.get('mode');
    const conn = state.get('connectionMode');
    if (mode !== prevMode) {
      prevMode = mode;
      if (mode !== 'agents') {
        stopPolling();
        setEnabled(false);
        if (outputMode === 'terminal') {
          // Keep recent terminal sessions live while the user visits other
          // Desktop pages; switching back should behave like tab restore.
          syncActiveTerminalEntry(null);
        }
      } else {
        const agent = selectedAgent();
        if (agent) {
          if (outputMode === 'terminal') {
            stopPolling();
            setEnabled(false);
            void openTerminalForSelected();
          } else if (outputMode === 'browse') {
            // Browse pane re-shows when the user returns to Agents
            // mode. Don't start the live output poll — Browse is a
            // read-only file pane, not a capture stream. Refresh
            // the current directory in case the workspace changed
            // while the user was elsewhere.
            stopPolling();
            setEnabled(false);
            void browseLoadCurrent();
          } else {
            startPolling(agent);
            setEnabled(isActiveStatus(agent.status));
          }
        }
      }
      }
    if (sel !== prevSelected) {
      prevSelected = sel;
      selectAgent(sel);
      } else if (agents !== prevAgents) {
      prevAgents = agents;
      refreshHeader();
      const agent = selectedAgent();
      if (agent && isAgentsMode()) {
        if (outputMode === 'terminal') {
          stopPolling();
          setEnabled(false);
        } else if (outputMode === 'browse') {
          // Same idea as the mode-change branch: an agents-list
          // refresh (status flip, new agent appearing, etc.) must
          // not start the output poll while Browse owns the pane.
          // Re-render the header but leave the browse pane alone
          // — the user's path/preview should survive a list tick.
          stopPolling();
          setEnabled(false);
        } else if (isActiveStatus(agent.status)) {
          if (!pollTimer) startPolling(agent);
        } else {
          stopPolling();
        }
      }
    }
    if (conn !== prevConn) {
      prevConn = conn;
      syncModeToggle();
      // CAM-DESK-TERM-DEFAULT: terminal stays the default across
      // connection flips; do NOT auto-fall-back to plain when not
      // attachable. The terminal pane shows (empty/hint) regardless.
      // Connection flip can re-enable/disable the attach button and
      // the Direct-only Terminal tab. Browse is read-only and stays
      // composer-disabled regardless of connection state.
      const agent = selectedAgent();
      if (agent && isAgentsMode()) {
        const composerActive = outputMode !== 'terminal' && outputMode !== 'browse';
        setEnabled(isActiveStatus(agent.status) && composerActive);
      }
    }
  });

  /* ─────────── Workspace Browse (CAM-DESK-FILE-010..017) ───────────
   *
   * Two-pane workspace browser inside the agent output area.
   * Left: breadcrumb + entries list. Right: file preview.
   * Read-only: no upload, no delete, no rename, no shell.
   * All state lives in mountAgentConsole scope so it survives
   * mode switches.
   */

  function browseFormatSize(bytes) {
    if (!Number.isFinite(bytes) || bytes < 0) return '';
    if (bytes < 1024) return `${bytes} B`;
    if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
    if (bytes < 1024 * 1024 * 1024) return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
    return `${(bytes / (1024 * 1024 * 1024)).toFixed(2)} GB`;
  }

  function browseSetStatus(text, kind = 'info') {
    if (!browseStatusEl) return;
    browseStatusEl.textContent = text || '';
    browseStatusEl.classList.remove('is-error', 'is-ok', 'is-info');
    if (text) browseStatusEl.classList.add(kind === 'error' ? 'is-error' : (kind === 'ok' ? 'is-ok' : 'is-info'));
  }

  function browseResetForAgent(agentId) {
    browseAgentId     = agentId;
    browsePath        = '';
    browseEntries     = null;
    browseRoot        = '';
    browseLastFile    = null;
    browseLastContent = null;
    browseLastLang    = 'plain';
    if (browsePreviewNameEl) browsePreviewNameEl.textContent = 'No file selected';
    if (browsePreviewSizeEl) browsePreviewSizeEl.textContent = '';
    if (browsePreviewBodyEl) {
      browsePreviewBodyEl.innerHTML = '';
      browsePreviewBodyEl.removeAttribute('hidden');
      delete browsePreviewBodyEl.dataset.lang;
    }
    if (browsePreviewMdEl) {
      browsePreviewMdEl.innerHTML = '';
      browsePreviewMdEl.setAttribute('hidden', '');
    }
    browseShowMdToggle(false);
    if (browseBreadcrumbEl)  browseBreadcrumbEl.innerHTML = '';
    if (browseEntriesEl)     browseEntriesEl.innerHTML = '';
    browseSetStatus('');
  }

  function browseRenderBreadcrumb() {
    if (!browseBreadcrumbEl) return;
    const parts = browsePath ? browsePath.split('/').filter(Boolean) : [];
    const rootLabel = browseRoot
      ? (browseRoot.split('/').filter(Boolean).pop() || '/')
      : 'workspace';
    let html = `<button type="button" class="agent-browse-crumb" data-path="">${escapeHtml(rootLabel)}</button>`;
    let acc = '';
    for (const part of parts) {
      acc = acc ? `${acc}/${part}` : part;
      html += `<span class="agent-browse-crumb-sep">/</span>` +
              `<button type="button" class="agent-browse-crumb" data-path="${escapeAttr(acc)}">${escapeHtml(part)}</button>`;
    }
    browseBreadcrumbEl.innerHTML = html;
    browseBreadcrumbEl.querySelectorAll('.agent-browse-crumb').forEach(btn => {
      btn.addEventListener('click', () => {
        if (browseInflight) return;
        browsePath = btn.dataset.path || '';
        void browseLoadCurrent();
      });
    });
  }

  function browseRenderEntries() {
    if (!browseEntriesEl) return;
    if (!Array.isArray(browseEntries) || browseEntries.length === 0) {
      browseEntriesEl.innerHTML = '<div class="empty-state">Empty directory.</div>';
      return;
    }
    // Defensive re-sort (server already returns dirs-first by name).
    const list = browseEntries.slice().sort((a, b) => {
      if (a.type !== b.type) return a.type === 'dir' ? -1 : 1;
      return String(a.name || '').localeCompare(String(b.name || ''));
    });
    const html = list.map(e => {
      const icon = e.type === 'dir'
        ? '<span class="agent-browse-icon agent-browse-icon-dir">&#128193;</span>'
        : '<span class="agent-browse-icon agent-browse-icon-file">&#128196;</span>';
      const size = e.type === 'file' ? browseFormatSize(e.size) : '';
      return `
        <div class="agent-browse-row" data-name="${escapeAttr(e.name)}" data-type="${escapeAttr(e.type)}">
          ${icon}
          <span class="agent-browse-name">${escapeHtml(e.name)}</span>
          <span class="agent-browse-size">${escapeHtml(size)}</span>
        </div>`;
    }).join('');
    browseEntriesEl.innerHTML = html;
  }

  async function browseLoadCurrent() {
    if (!browseEntriesEl) return;
    const agent = selectedAgent();
    if (!agent) {
      browseResetForAgent(null);
      browseEntriesEl.innerHTML = '<div class="empty-state">No agent selected.</div>';
      return;
    }
    if (browseAgentId !== agent.id) browseResetForAgent(agent.id);

    if (browseInflight) return;
    browseInflight = true;
    browseSetStatus('Loading…');
    browseEntriesEl.classList.add('is-loading');
    try {
      const data = await api.agentListWorkspaceFiles(agent.id, browsePath || '');
      // Discard if the user switched agents during the request.
      if (selectedAgent()?.id !== agent.id || outputMode !== 'browse') return;
      browseRoot    = data && data.root ? String(data.root) : browseRoot;
      browseEntries = Array.isArray(data && data.entries) ? data.entries : [];
      browseRenderBreadcrumb();
      browseRenderEntries();
      browseSetStatus('');
    } catch (err) {
      const msg = (err && err.message) || String(err || 'load failed');
      browseEntriesEl.innerHTML = `<div class="empty-state is-error">${escapeHtml('Browse error: ' + msg)}</div>`;
      browseSetStatus(msg, 'error');
    } finally {
      browseInflight = false;
      browseEntriesEl.classList.remove('is-loading');
    }
  }

  function browseShowMdToggle(show) {
    if (!browseMdToggleEl) return;
    if (show) browseMdToggleEl.removeAttribute('hidden');
    else browseMdToggleEl.setAttribute('hidden', '');
    browseMdToggleBtns.forEach(b => {
      const active = b.dataset.mdMode === browseMdMode;
      b.setAttribute('aria-pressed', active ? 'true' : 'false');
    });
  }

  function browseRenderPreview() {
    if (browseLastContent == null) return;
    const isMd = browseLastLang === 'md';
    if (isMd && browseMdMode === 'preview') {
      // Local markdown render — see `browseMarkdownToHtml`. The
      // helper escapes all raw content; the only HTML in the output
      // is from the renderer's own templates (h*, p, ul, ol, li,
      // blockquote, pre/code, a). `innerHTML` is safe here.
      if (browsePreviewMdEl) browsePreviewMdEl.innerHTML = browseMarkdownToHtml(browseLastContent);
      if (browsePreviewBodyEl) browsePreviewBodyEl.setAttribute('hidden', '');
      if (browsePreviewMdEl)   browsePreviewMdEl.removeAttribute('hidden');
      return;
    }
    if (browsePreviewMdEl)   browsePreviewMdEl.setAttribute('hidden', '');
    if (browsePreviewBodyEl) browsePreviewBodyEl.removeAttribute('hidden');
    if (!browsePreviewBodyEl) return;
    // Use the per-language highlighter for source files. For
    // languages we don't know we fall back to plain escaped text.
    // The output goes into <pre><code> via innerHTML — every token
    // span is built from escaped text.
    if (browseLastLang === 'plain' || browseLastLang === 'md' /* raw */) {
      browsePreviewBodyEl.textContent = browseLastContent;
      browsePreviewBodyEl.dataset.lang = browseLastLang;
      return;
    }
    const html = browseHighlight(browseLastContent, browseLastLang);
    browsePreviewBodyEl.innerHTML = `<code class="agent-browse-code lang-${escapeAttr(browseLastLang)}">${html}</code>`;
    browsePreviewBodyEl.dataset.lang = browseLastLang;
  }

  // Download the currently-previewed file to disk (any file type).
  // Text comes back as utf-8 (encode here), binary as base64 — the
  // saveFile IPC writes raw bytes either way.
  if (browseDownloadBtn) {
    browseDownloadBtn.addEventListener('click', async () => {
      const agent = selectedAgent();
      const f = browseLastFile;
      if (!agent || !f) return;
      const files = (typeof window !== 'undefined' && window.CamBridge && window.CamBridge.files) || null;
      if (!files || typeof files.saveFile !== 'function') {
        browseSetStatus('Download requires the Desktop file dialog', 'error');
        return;
      }
      browseDownloadBtn.disabled = true;
      browseSetStatus(`Downloading ${f.name}…`);
      try {
        const data = await api.agentReadWorkspaceFile(agent.id, f.path);
        const b64 = data && data.binary
          ? String(data.content || '')
          : (() => { const b = new TextEncoder().encode(String((data && data.content) || '')); let s = ''; for (const x of b) s += String.fromCharCode(x); return btoa(s); })();
        const r = await files.saveFile({ title: 'Download file', defaultName: f.name, contentBase64: b64 });
        if (r && r.ok) {
          browseSetStatus(`Downloaded ${f.name} (${browseFormatSize(r.bytes || 0)}) → ${r.path}`, 'ok');
          showToast(`Downloaded ${f.name}`, 'success');
        } else if (r && r.error && !r.canceled) {
          browseSetStatus(`Download failed: ${r.detail || r.error}`, 'error');
        } else {
          browseSetStatus('');
        }
      } catch (e) {
        browseSetStatus(`Download failed: ${(e && e.message) || e}`, 'error');
      } finally {
        browseDownloadBtn.disabled = false;
      }
    });
  }

  async function browseOpenFile(name) {
    const agent = selectedAgent();
    if (!agent) return;
    const full = browsePath ? `${browsePath}/${name}` : name;
    browseLastFile    = { path: full, name };
    browseLastContent = null;
    browseLastLang    = browseLanguageFromName(name);
    if (browseDownloadBtn) browseDownloadBtn.hidden = false;
    if (browsePreviewNameEl) browsePreviewNameEl.textContent = name;
    if (browsePreviewSizeEl) browsePreviewSizeEl.textContent = '';
    if (browsePreviewBodyEl) {
      browsePreviewBodyEl.innerHTML = '';
      browsePreviewBodyEl.textContent = 'Loading…';
      browsePreviewBodyEl.removeAttribute('hidden');
    }
    if (browsePreviewMdEl) {
      browsePreviewMdEl.innerHTML = '';
      browsePreviewMdEl.setAttribute('hidden', '');
    }
    browseShowMdToggle(false);
    browseSetStatus('');
    try {
      const data = await api.agentReadWorkspaceFile(agent.id, full);
      if (!browseLastFile || browseLastFile.path !== full || selectedAgent()?.id !== agent.id) return;
      const size = Number.isFinite(data && data.size) ? data.size : 0;
      if (browsePreviewSizeEl) browsePreviewSizeEl.textContent = browseFormatSize(size);
      if (data && data.binary) {
        browseLastContent = null;
        if (browsePreviewBodyEl) {
          browsePreviewBodyEl.innerHTML = '';
          browsePreviewBodyEl.textContent =
            `[binary file, ${browseFormatSize(size)}]\n(preview hidden — use Download to save it)`;
        }
        return;
      }
      browseLastContent = (data && typeof data.content === 'string') ? data.content : '';
      browseShowMdToggle(browseLastLang === 'md');
      browseRenderPreview();
    } catch (err) {
      const msg = (err && err.message) || String(err || 'read failed');
      browseLastContent = null;
      if (browsePreviewBodyEl) {
        browsePreviewBodyEl.innerHTML = '';
        browsePreviewBodyEl.textContent = `Read error: ${msg}`;
      }
      browseSetStatus(msg, 'error');
    }
  }

  if (browseEntriesEl) {
    browseEntriesEl.addEventListener('click', (e) => {
      if (browseInflight) return;
      const row = e.target.closest && e.target.closest('.agent-browse-row');
      if (!row) return;
      const name = row.dataset.name;
      const type = row.dataset.type;
      if (!name) return;
      if (type === 'dir') {
        browsePath = browsePath ? `${browsePath}/${name}` : name;
        void browseLoadCurrent();
      } else {
        void browseOpenFile(name);
      }
    });
  }

  // Markdown Raw / Preview toggle. Re-renders from the cached
  // `browseLastContent` — does NOT re-fetch the file. Persists the
  // user's preference across loads.
  browseMdToggleBtns.forEach(btn => {
    btn.addEventListener('click', () => {
      const mode = btn.dataset.mdMode === 'raw' ? 'raw' : 'preview';
      if (mode === browseMdMode) return;
      browseMdMode = mode;
      try { localStorage.setItem(BROWSE_MD_MODE_KEY, mode); } catch {}
      browseShowMdToggle(browseLastLang === 'md');
      if (browseLastContent != null) browseRenderPreview();
    });
  });

  selectAgent(state.get('selectedAgentId') || null);
}
