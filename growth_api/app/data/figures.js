/**
 * The pictures in an article: what one may contain, and how it is drawn.
 *
 * A figure travels as data and is drawn here, so no image file is taken from outside and the numbers
 * in a chart can be checked against the text. The build writes each one as an SVG file
 * (`blogBuild.config.mjs`), which is what a search engine indexes and a reader can save.
 *
 *   { id, kind, title, alt, caption, rows, unit?, x?, end?, source? }
 *
 *   bars      rows [{label, value}], one amount each, zero or more
 *   line      x [labels], rows [{label, values}], one to three series
 *   flow      rows [{label, text?}], steps from top to bottom
 *   decision  rows [{label, text}], a question and what to do when the answer is no; `end` when all are yes
 *
 * A CHART WITHOUT A SOURCE SAYS "EXAMPLE FIGURES" IN THE PICTURE ITSELF, because a picture is shared
 * without the text around it. `source` has to be the publisher of one of the article's sources.
 *
 * NO IMPORTS. Growth OS carries a copy of this file, so that an approver sees the same picture.
 */

export const FIGURE_KINDS = ['bars', 'line', 'flow', 'decision'];
export const MAX_FIGURES = 6;

// eslint-disable-next-line no-control-regex -- matching control characters is the point
const UNSAFE = /[<>\\\u0000-\u001f\u007f-\u009f\u200b-\u200f\u2028-\u202e\u2060-\u2069\ufeff]/;

/** One line of plain text within the limits. Shared with `schema.js`. */
export const isLine = (value, low, high) => typeof value === 'string' && value.trim() === value
  && value.length >= low && value.length <= high && !UNSAFE.test(value);
export const isRecord = (value) => value !== null && typeof value === 'object' && !Array.isArray(value);

const isAmount = (v) => typeof v === 'number' && Number.isFinite(v) && Math.abs(v) <= 1e12;
const isRows = (rows, low, high, keys, check) => Array.isArray(rows) && rows.length >= low
  && rows.length <= high && rows.every((row) => isRecord(row)
    && Object.keys(row).every((key) => keys.includes(key)) && check(row))
  && new Set(rows.map((row) => row.label)).size === rows.length;

const KINDS = {
  bars: {
    keys: ['unit', 'source'],
    rows: (f) => isRows(f.rows, 2, 8, ['label', 'value'],
      (r) => isLine(r.label, 1, 50) && isAmount(r.value) && r.value >= 0)
      && f.rows.some((r) => r.value > 0),
  },
  line: {
    keys: ['unit', 'source', 'x'],
    rows: (f) => Array.isArray(f.x) && f.x.length >= 2 && f.x.length <= 24
      && f.x.every((label) => isLine(label, 1, 14))
      && isRows(f.rows, 1, 3, ['label', 'values'], (r) => isLine(r.label, 1, 40)
        && Array.isArray(r.values) && r.values.length === f.x.length && r.values.every(isAmount)),
  },
  flow: {
    keys: [],
    rows: (f) => isRows(f.rows, 3, 7, ['label', 'text'],
      (r) => isLine(r.label, 1, 60) && (!('text' in r) || isLine(r.text, 1, 140))),
  },
  decision: {
    keys: ['end'],
    rows: (f) => isLine(f.end, 1, 90) && isRows(f.rows, 2, 5, ['label', 'text'],
      (r) => isLine(r.label, 1, 90) && isLine(r.text, 1, 90)),
  },
};

/** Everything wrong with an article's figures. `sources` are the article's own. */
export function figureProblems(figures, sources) {
  if (!Array.isArray(figures) || figures.length < 1 || figures.length > MAX_FIGURES) {
    return [`figures must be a list of 1 to ${MAX_FIGURES}`];
  }
  const publishers = (Array.isArray(sources) ? sources : []).map((source) => source?.publisher);
  const ids = figures.map((figure) => figure?.id);
  return [...(new Set(ids).size < ids.length ? ['two figures have the same id'] : []),
    ...figures.flatMap((figure, i) => {
      const where = `figure ${i + 1}`;
      if (!isRecord(figure)) return [`${where} is not an object`];
      const kind = FIGURE_KINDS.includes(figure.kind) ? KINDS[figure.kind] : null;
      if (kind === null) return [`${where} has an unknown kind`];
      const checks = {
        id: (v) => typeof v === 'string' && v.length <= 40 && /^[a-z0-9]+(?:-[a-z0-9]+)*$/.test(v),
        kind: () => true,
        title: (v) => isLine(v, 5, 90),
        alt: (v) => isLine(v, 20, 300),
        caption: (v) => isLine(v, 10, 240),
        rows: () => kind.rows(figure),
      };
      const extra = {
        unit: (v) => isLine(v, 1, 12), source: (v) => publishers.includes(v), x: () => true, end: () => true,
      };
      return [
        ...Object.entries(checks).filter(([key, check]) => !Object.hasOwn(figure, key) || !check(figure[key]))
          .map(([key]) => `${where} has an invalid '${key}'`),
        ...Object.keys(figure).filter((key) => !Object.hasOwn(checks, key)
          && !(kind.keys.includes(key) && extra[key](figure[key])))
          .map((key) => `${where} has an invalid '${key}'`),
      ];
    })];
}

// ---------------------------------------------------------------------------------------------
// drawing
// ---------------------------------------------------------------------------------------------

/** Narrow, so that the words are still readable when a phone shows it at two thirds of this. */
const W = 520;
const PAD = 22;
const INK = '#191919';
const QUIET = '#595959';
const GRID = '#e4e4e4';
/** Checked for colour-blind readers, in this order. Every series is also named beside its line. */
const SERIES = ['#257de0', '#f47230', '#00b894'];
const FONT = "font-family=\"Inter, system-ui, -apple-system, 'Segoe UI', Roboto, Arial, sans-serif\"";

const safe = (text) => String(text).replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
  .replace(/"/g, '&quot;');
const r1 = (n) => Math.round(n * 10) / 10;

/** A width estimate, on the generous side: the font is the reader's own. */
const widthOf = (text, size, bold = false) => [...text].reduce((sum, c) => sum
  + (/[ilj.,:;'|!() ]/.test(c) ? 0.31 : /[mwMW@%]/.test(c) ? 0.9 : /[A-Z0-9$₹€£]/.test(c) ? 0.66 : 0.56), 0)
  * size * (bold ? 1.05 : 1);

function wrap(text, width, size, bold) {
  const lines = [''];
  for (const word of text.split(' ')) {
    const line = lines[lines.length - 1];
    const next = line === '' ? word : `${line} ${word}`;
    if (line !== '' && widthOf(next, size, bold) > width) lines.push(word);
    else lines[lines.length - 1] = next;
  }
  return lines;
}

const text = (x, y, value, { size = 18, fill = INK, bold = false, anchor = 'start' } = {}) => `<text x="${r1(x)}" y="${r1(y)}" font-size="${size}" fill="${fill}"${bold ? ' font-weight="600"' : ''}${anchor === 'start' ? '' : ` text-anchor="${anchor}"`}>${safe(value)}</text>`;
const lines = (x, y, list, gap, style) => list.map((line, i) => text(x, y + i * gap, line, style)).join('');

export function amount(value, unit = '') {
  const digits = Math.abs(value) >= 1000 ? 0 : 2;
  const number = Math.abs(value).toLocaleString('en-US', { maximumFractionDigits: digits });
  const sign = value < 0 ? '\u2212' : '';
  if (/^[$₹€£]$/.test(unit)) return `${sign}${unit}${number}`;
  return `${sign}${number}${unit === '' || unit === '%' ? unit : ` ${unit}`}`;
}

function bars(figure, top) {
  const most = Math.max(...figure.rows.map((row) => row.value));
  const width = W - PAD * 2;
  let y = top;
  const out = figure.rows.map((row) => {
    const value = amount(row.value, figure.unit);
    const label = wrap(row.label, width - widthOf(value, 18, true) - 24, 18);
    y += 20;
    const words = lines(PAD, y, label, 23)
      + text(W - PAD, y, value, { bold: true, anchor: 'end' });
    y += (label.length - 1) * 23 + 10;
    const long = Math.max(row.value > 0 ? 3 : 0, (row.value / most) * width);
    const bar = `<rect x="${PAD}" y="${y}" width="${width}" height="16" rx="4" fill="#f0f2f5"/>`
      + `<path d="M${PAD} ${y}h${r1(Math.max(0, long - 4))}q4 0 4 4v8q0 4 -4 4h-${r1(Math.max(0, long - 4))}z" fill="${long > 0 ? SERIES[0] : 'none'}"/>`;
    y += 16 + 18;
    return words + bar;
  }).join('');
  return { out, bottom: y - 6 };
}

/** About four round steps that cover the values. */
function scale(low, high) {
  const span = high - low || Math.abs(high) || 1;
  const rough = span / 4;
  const power = 10 ** Math.floor(Math.log10(rough));
  const step = [1, 2, 2.5, 5, 10].find((n) => n * power >= rough) * power;
  const from = Math.floor(low / step) * step;
  const ticks = [];
  for (let i = 0; i < 8; i += 1) {
    const tick = Number((from + i * step).toPrecision(12));
    ticks.push(tick);
    if (tick >= high && ticks.length > 1) break;
  }
  return ticks;
}

function line(figure, top) {
  const values = figure.rows.flatMap((row) => row.values);
  const ticks = scale(Math.min(...values), Math.max(...values));
  const low = ticks[0];
  const high = ticks[ticks.length - 1];
  const names = ticks.map((tick) => amount(tick, figure.unit));
  const left = PAD + Math.max(...names.map((name) => widthOf(name, 16))) + 12;
  let y = top;
  const legend = figure.rows.map((row, i) => {
    y += 24;
    return `<path d="M${PAD} ${y - 6}h22" stroke="${SERIES[i]}" stroke-width="4" stroke-linecap="round"/>${text(PAD + 32, y, row.label)}`;
  }).join('');
  const head = y + 26;
  const height = 240;
  const foot = head + height;
  const right = W - PAD - 10;
  const px = (i) => left + (i / (figure.x.length - 1)) * (right - left);
  const py = (v) => foot - ((v - low) / (high - low)) * height;
  const grid = ticks.map((tick, i) => `<path d="M${r1(left)} ${r1(py(tick))}H${right}" stroke="${tick === 0 ? '#a8a8a8' : GRID}"/>`
    + text(left - 10, py(tick) + 6, names[i], { size: 16, fill: QUIET, anchor: 'end' })).join('');
  // As many labels as fit, always with the first and the last.
  const room = Math.max(...figure.x.map((label) => widthOf(label, 16))) + 18;
  const last = figure.x.length - 1;
  const every = Math.max(1, Math.ceil(last / Math.max(1, Math.floor((right - left) / room))));
  const axis = figure.x.map((label, i) => ((i % every === 0 && (last - i >= every || i === last)) || i === last
    ? text(Math.min(px(i), W - PAD - widthOf(label, 16) / 2 + 8), foot + 28, label, { size: 16, fill: QUIET, anchor: 'middle' }) : '')).join('');
  const series = figure.rows.map((row, i) => {
    const points = row.values.map((v, n) => `${r1(px(n))} ${r1(py(v))}`);
    return `<path d="M${points.join('L')}" fill="none" stroke="${SERIES[i]}" stroke-width="3" stroke-linejoin="round" stroke-linecap="round"/>`
      + `<circle cx="${r1(px(last))}" cy="${r1(py(row.values[last]))}" r="6" fill="${SERIES[i]}" stroke="#fff" stroke-width="2"/>`;
  }).join('');
  return { out: legend + grid + series + axis, bottom: foot + 38 };
}

const arrow = (x, y, long) => `<path d="M${x} ${y}v${long - 8}m-6 -1l6 8l6 -8" fill="none" stroke="${QUIET}" stroke-width="2"/>`;

function flow(figure, top) {
  let y = top + 6;
  const out = figure.rows.map((row, i) => {
    const title = wrap(row.label, W - PAD * 2 - 84, 19, true);
    const words = row.text ? wrap(row.text, W - PAD * 2 - 84, 17) : [];
    const height = 30 + title.length * 25 + words.length * 23;
    const box = `<rect x="${PAD}" y="${y}" width="${W - PAD * 2}" height="${height}" rx="8" fill="#f5f8fd" stroke="#c9dcf6"/>`
      + `<circle cx="${PAD + 34}" cy="${y + 33}" r="16" fill="${SERIES[0]}"/>`
      + text(PAD + 34, y + 39, String(i + 1), { size: 17, fill: '#fff', bold: true, anchor: 'middle' })
      + lines(PAD + 66, y + 40 - 1, title, 25, { size: 19, bold: true })
      + lines(PAD + 66, y + 39 + title.length * 25 - 1, words, 23, { size: 17, fill: QUIET });
    y += height;
    const next = i < figure.rows.length - 1 ? arrow(W / 2, y + 3, 26) : '';
    y += 32;
    return box + next;
  }).join('');
  return { out, bottom: y - 22 };
}

function decision(figure, top) {
  const wide = 250;
  const side = PAD + wide + 56;
  let y = top + 6;
  const out = figure.rows.map((row) => {
    const question = wrap(row.label, wide - 36, 18, true);
    const answer = wrap(row.text, W - PAD - side - 28, 17);
    const height = Math.max(question.length * 24, answer.length * 23) + 30;
    const middle = y + height / 2;
    const box = `<rect x="${PAD}" y="${y}" width="${wide}" height="${height}" rx="8" fill="#f5f8fd" stroke="#c9dcf6"/>`
      + lines(PAD + 18, middle - (question.length * 24) / 2 + 18, question, 24, { bold: true })
      + `<path d="M${PAD + wide + 4} ${middle}h46m-8 -6l8 6l-8 6" fill="none" stroke="${QUIET}" stroke-width="2"/>`
      + text(PAD + wide + 26, middle - 10, 'No', { size: 16, fill: QUIET, bold: true, anchor: 'middle' })
      + `<rect x="${side}" y="${y}" width="${W - PAD - side}" height="${height}" rx="8" fill="#fff" stroke="#c4c4c4"/>`
      + lines(side + 14, middle - (answer.length * 23) / 2 + 17, answer, 23, { size: 17 });
    y += height;
    const next = arrow(PAD + 60, y + 3, 30) + text(PAD + 76, y + 24, 'Yes', { size: 16, fill: QUIET, bold: true });
    y += 36;
    return box + next;
  }).join('');
  const end = wrap(figure.end, W - PAD * 2 - 36, 18, true);
  const height = end.length * 24 + 28;
  return {
    out: `${out}<rect x="${PAD}" y="${y}" width="${W - PAD * 2}" height="${height}" rx="8" fill="${INK}"/>`
      + lines(PAD + 18, y + 32, end, 24, { fill: '#fff', bold: true }),
    bottom: y + height + 8,
  };
}

const DRAW = { bars, line, flow, decision };

/** @returns {{svg: string, width: number, height: number}} the picture of a valid figure */
export function drawFigure(figure) {
  const title = wrap(figure.title, W - PAD * 2, 22, true);
  let y = 44 + (title.length - 1) * 29;
  const head = lines(PAD, 44, title, 29, { size: 22, bold: true });
  const numbers = figure.kind === 'bars' || figure.kind === 'line';
  const note = !numbers ? '' : figure.source ? `Source: ${figure.source}` : 'Example figures';
  y += 22;
  const { out, bottom } = DRAW[figure.kind](figure, y);
  const height = Math.ceil(bottom + 42);
  const foot = (note ? text(PAD, height - 18, note, { size: 15, fill: QUIET }) : '')
    + text(W - PAD, height - 18, 'vyomquant.in', { size: 15, fill: QUIET, anchor: 'end' });
  return {
    width: W,
    height,
    svg: `<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 ${W} ${height}" width="${W}" height="${height}" role="img" ${FONT}>`
      + `<title>${safe(figure.title)}</title><rect width="${W}" height="${height}" fill="#fff"/>${head}${out}${foot}</svg>`,
  };
}
