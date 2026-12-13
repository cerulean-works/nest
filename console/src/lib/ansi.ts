/* eslint-disable no-control-regex -- escape sequences are what this file parses */
/**
 * A log's text as lines of styled spans (#381): ANSI SGR colour and weight, plus light
 * highlighting that needs no ANSI.
 *
 * The result is plain data (text and class names); the page renders it as text nodes, never as
 * markup, so nothing a program wrote can become HTML. Every escape sequence is consumed: SGR
 * (`ESC [ … m`) becomes styling, and everything else (cursor movement, OSC including OSC 8
 * links, DCS and the like, a lone ESC) is dropped. Other control characters are dropped too,
 * except tab and newline. Colours are the design system's terminal tokens (`text-ansi-red`, …), never the sequence's own
 * values, so they follow the light and dark themes; a 256-colour or truecolor request maps to the
 * nearest role. Backgrounds and reverse video are ignored, as they would put text on a colour the
 * theme has not checked.
 */

export type AnsiColor =
	'black' | 'red' | 'green' | 'yellow' | 'blue' | 'magenta' | 'cyan' | 'white';

export interface Style {
	color: AnsiColor | null;
	bright: boolean;
	bold: boolean;
	dim: boolean;
	italic: boolean;
	underline: boolean;
}

export interface Span {
	text: string;
	/** Utility classes for this span; empty for unstyled text. */
	cls: string;
}

export type LineKind = 'plain' | 'platform' | 'traceback' | 'traceback-end';

export interface Line {
	kind: LineKind;
	spans: Span[];
}

const COLORS: readonly AnsiColor[] = [
	'black',
	'red',
	'green',
	'yellow',
	'blue',
	'magenta',
	'cyan',
	'white'
];

const initial = (): Style => ({
	color: null,
	bright: false,
	bold: false,
	dim: false,
	italic: false,
	underline: false
});

/** The theme role nearest an RGB colour; a grey is a black or white, or no colour at all. */
export function nearestColor(
	r: number,
	g: number,
	b: number
): { color: AnsiColor | null; bright: boolean } {
	const max = Math.max(r, g, b);
	const min = Math.min(r, g, b);
	const chroma = max - min;
	const bright = max > 170;
	if (chroma < 40) {
		if (max < 50) return { color: 'black', bright: false };
		return { color: max > 200 ? 'white' : null, bright: false };
	}
	let hue: number;
	if (max === r) hue = ((g - b) / chroma + 6) % 6;
	else if (max === g) hue = (b - r) / chroma + 2;
	else hue = (r - g) / chroma + 4;
	hue *= 60;
	const color: AnsiColor =
		hue < 20 || hue >= 330
			? 'red'
			: hue < 70
				? 'yellow'
				: hue < 165
					? 'green'
					: hue < 200
						? 'cyan'
						: hue < 265
							? 'blue'
							: 'magenta';
	return { color, bright };
}

function xterm(n: number): { color: AnsiColor | null; bright: boolean } {
	if (n < 8) return { color: COLORS[n], bright: false };
	if (n < 16) return { color: COLORS[n - 8], bright: true };
	if (n >= 232) {
		const v = 8 + (n - 232) * 10;
		return nearestColor(v, v, v);
	}
	const i = n - 16;
	const level = (x: number) => (x === 0 ? 0 : 55 + x * 40);
	return nearestColor(level(Math.floor(i / 36)), level(Math.floor(i / 6) % 6), level(i % 6));
}

/** Applies one SGR parameter list (the numbers between `ESC [` and `m`) to a style. */
export function applySgr(style: Style, params: string): Style {
	const next = { ...style };
	const list = params === '' ? [0] : params.split(/[;:]/).map((p) => (p === '' ? 0 : Number(p)));
	for (let i = 0; i < list.length; i++) {
		const p = list[i];
		if (!Number.isFinite(p)) continue;
		if (p === 0) Object.assign(next, initial());
		else if (p === 1) next.bold = true;
		else if (p === 2) next.dim = true;
		else if (p === 3) next.italic = true;
		else if (p === 4) next.underline = true;
		else if (p === 22) {
			next.bold = false;
			next.dim = false;
		} else if (p === 23) next.italic = false;
		else if (p === 24) next.underline = false;
		else if (p >= 30 && p <= 37) Object.assign(next, { color: COLORS[p - 30], bright: false });
		else if (p >= 90 && p <= 97) Object.assign(next, { color: COLORS[p - 90], bright: true });
		else if (p === 39) Object.assign(next, { color: null, bright: false });
		else if (p === 38) {
			const mode = list[i + 1];
			if (mode === 5) {
				const n = list[i + 2];
				if (Number.isInteger(n) && n >= 0 && n <= 255) Object.assign(next, xterm(n));
				i += 2;
			} else if (mode === 2) {
				const [r, g, b] = list.slice(i + 2, i + 5);
				if ([r, g, b].every((v) => Number.isInteger(v) && v >= 0 && v <= 255))
					Object.assign(next, nearestColor(r, g, b));
				i += 4;
			} else break; // Unknown extended colour: its remaining parameters are not ours to read.
		} else if (p === 48 || p === 58) {
			// A background or underline colour: skipped with its operands.
			const mode = list[i + 1];
			i += mode === 5 ? 2 : mode === 2 ? 4 : list.length;
		}
	}
	return next;
}

// Whole class names, so Tailwind finds them. The terminal tokens are the design system's own,
// chosen for both themes; a bright colour is the same role, and black and white are the text roles
// (a black on a dark page would vanish).
const COLOR_CLASS: Record<AnsiColor, string> = {
	black: 'text-muted-foreground',
	red: 'text-ansi-red',
	green: 'text-ansi-green',
	yellow: 'text-ansi-yellow',
	blue: 'text-ansi-blue',
	magenta: 'text-ansi-magenta',
	cyan: 'text-ansi-cyan',
	white: 'text-foreground'
};

export function classesOf(style: Style): string {
	const cls: string[] = [];
	if (style.color) cls.push(COLOR_CLASS[style.color]);
	if (style.bold) cls.push('font-semibold');
	// Dim is not drawn with opacity, which takes the colour tokens below AA contrast; an uncoloured
	// dim run takes the muted text role instead.
	if (style.dim && !style.color) cls.push('text-muted-foreground');
	if (style.italic) cls.push('italic');
	if (style.underline) cls.push('underline');
	return cls.join(' ');
}

const ESC = '\x1b';
// A CSI sequence: parameter bytes, intermediate bytes, one final byte.
const CSI = /^\x1b\[([0-?]*)([ -/]*)([@-~])/;
// A string sequence's body runs to BEL or ST (`ESC \`); any other ESC cancels it (as in ECMA-48
// and the Controller's sanitiser) and starts what follows, and an unterminated one ends at its line.
const STRING_END = /\x07|\x1b\\?|\n/;
const CONTROL = /[\x00-\x08\x0b-\x1f\x7f\x80-\x9f]/g;
/**
 * Most characters an unterminated sequence may swallow, so a stray ESC cannot hide a log: past
 * this, the rest of the line shows as text.
 */
const MAX_SEQUENCE = 4096;

/**
 * Splits text into runs with the style in force for each. Escape sequences never reach the
 * runs. `text` is read once, left to right, in linear time.
 */
export function parseAnsi(text: string): { text: string; style: Style }[] {
	const runs: { text: string; style: Style }[] = [];
	let style = initial();
	let buffer = '';
	const flush = () => {
		if (buffer) runs.push({ text: buffer, style });
		buffer = '';
	};
	const clean = (s: string) => s.replace(/\r\n/g, '\n').replace(CONTROL, '');
	let at = 0;
	while (at < text.length) {
		const esc = text.indexOf(ESC, at);
		if (esc === -1) {
			buffer += clean(text.slice(at));
			break;
		}
		buffer += clean(text.slice(at, esc));
		const rest = text.slice(esc, esc + MAX_SEQUENCE);
		const kind = rest[1];
		if (kind === '[') {
			const m = CSI.exec(rest);
			if (m) {
				at = esc + m[0].length;
				if (m[3] === 'm' && m[2] === '' && !/[<=>?]/.test(m[1])) {
					const next = applySgr(style, m[1]);
					if (classesOf(next) !== classesOf(style)) flush();
					style = next;
				}
			} else {
				// Malformed or cut off: drop the introducer and what looks like its parameters.
				const junk = /^\x1b\[[0-?]*[ -/]*/.exec(rest)![0];
				at = esc + junk.length;
			}
		} else if (kind === ']' || kind === 'P' || kind === 'X' || kind === '^' || kind === '_') {
			// OSC (incl. OSC 8 hyperlinks), DCS, SOS, PM, APC.
			const end = STRING_END.exec(rest.slice(2));
			if (!end) {
				at = esc + Math.min(rest.length, MAX_SEQUENCE);
				if (text.length - esc <= MAX_SEQUENCE) at = text.length;
			} else if (end[0] === '\n' || end[0] === ESC) {
				at = esc + 2 + end.index; // The newline, or the ESC that cancelled it, stays.
			} else at = esc + 2 + end.index + end[0].length;
		} else if (kind !== undefined && kind >= ' ' && kind <= '/') {
			// nF sequence (e.g. charset selection): intermediates, then one final byte.
			const m = /^\x1b[ -/]+[0-~]?/.exec(rest)!;
			at = esc + m[0].length;
		} else if (kind !== undefined && kind >= '0' && kind <= '~') {
			at = esc + 2; // A two-character escape.
		} else {
			at = esc + 1; // A lone ESC.
		}
	}
	flush();
	return runs;
}

/** Nest's own lines in a worker log (`scripts/worker.sbatch` and the runtime's notices). */
const PLATFORM =
	/^(Nest worker job_id=|Received execution ID: |Length: \d|Shell-escaped value: |Artifact directory: |Environment ID: |Worker bundle|Runtime ID: |User Python|Environment verified|Environment is not ready|nest: |hint: )/;
const TRACEBACK = /^Traceback \(most recent call last\):\s*$/;
const LEVEL = /^(\s*(?:\[)?)(ERROR|CRITICAL|FATAL|WARNING|WARN)(\]?:?)(?=\s|$)/;

export interface Options {
	/** Emphasise tracebacks and ERROR/WARNING prefixes. */
	highlight: boolean;
	/** Mute Nest's own lines (worker log only). */
	platform: boolean;
}

const LEVEL_CLASS: Record<string, string> = {
	ERROR: 'text-ansi-red font-semibold',
	CRITICAL: 'text-ansi-red font-semibold',
	FATAL: 'text-ansi-red font-semibold',
	WARNING: 'text-ansi-yellow font-semibold',
	WARN: 'text-ansi-yellow font-semibold'
};

/** Cuts a line's spans after `n` characters. */
function splitSpans(spans: Span[], n: number): [Span[], Span[]] {
	const head: Span[] = [];
	const tail: Span[] = [];
	let left = n;
	for (const s of spans) {
		if (left >= s.text.length) {
			head.push(s);
			left -= s.text.length;
		} else if (left > 0) {
			head.push({ text: s.text.slice(0, left), cls: s.cls });
			tail.push({ text: s.text.slice(left), cls: s.cls });
			left = 0;
		} else tail.push(s);
	}
	return [head, tail];
}

const join = (a: string, b: string) => (a && b ? `${a} ${b}` : a || b);

/** A log as lines, each a list of styled spans. */
export function renderLog(text: string, options: Options): Line[] {
	// Lines first, each carrying its runs, so a style that spans lines carries over.
	const lines: Line[] = [{ kind: 'plain', spans: [] }];
	for (const run of parseAnsi(text)) {
		const cls = classesOf(run.style);
		const parts = run.text.split('\n');
		parts.forEach((part, i) => {
			if (i > 0) lines.push({ kind: 'plain', spans: [] });
			if (part) lines[lines.length - 1].spans.push({ text: part, cls });
		});
	}
	// A text that ends with a newline has no last, empty line to show.
	if (lines.length > 1 && lines[lines.length - 1].spans.length === 0) lines.pop();
	if (!options.highlight && !options.platform) return lines;

	let inTraceback = false;
	for (const line of lines) {
		const flat = line.spans.map((s) => s.text).join('');
		if (options.platform && PLATFORM.test(flat)) {
			line.kind = 'platform';
			line.spans = line.spans.map((s) => ({ ...s, cls: join(s.cls, 'text-muted-foreground') }));
			continue;
		}
		if (!options.highlight) continue;
		if (TRACEBACK.test(flat)) {
			inTraceback = true;
			line.kind = 'traceback';
			line.spans = line.spans.map((s) => ({
				...s,
				cls: join(s.cls, 'text-ansi-red font-semibold')
			}));
		} else if (inTraceback) {
			if (/^\s/.test(flat) || flat === '') {
				line.kind = 'traceback';
			} else if (/^(During handling|The above exception)/.test(flat)) {
				line.kind = 'traceback';
			} else {
				// The exception line that closes the block, or something after it.
				inTraceback = false;
				if (/^[A-Za-z_][\w.]*(?::|$)/.test(flat)) {
					line.kind = 'traceback-end';
					line.spans = line.spans.map((s) => ({
						...s,
						cls: join(s.cls, 'text-ansi-red font-semibold')
					}));
				}
			}
		} else {
			const m = LEVEL.exec(flat);
			if (m) {
				const length = m[1].length + m[2].length + m[3].length;
				const [head, tail] = splitSpans(line.spans, length);
				const level = LEVEL_CLASS[m[2]];
				line.spans = [...head.map((s) => ({ ...s, cls: join(s.cls, level) })), ...tail];
			}
		}
	}
	return lines;
}
