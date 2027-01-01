/**
 * Literal, case-insensitive search over a rendered log's visible text (#608).
 *
 * Search runs on the text the reader sees, after ANSI escape sequences are consumed, so a match
 * can cross styled spans and never matches hidden escape bytes. Each match is a range within one
 * line, and a search keeps at most `MAX_MATCHES` of them, so typing in a large loaded log never
 * builds an unbounded result, highlight tree, or per-keystroke scan of anything but that text.
 */
import type { Line } from './ansi.ts';

/** Most matches one search keeps; past it the search stops and reports `limited`. */
export const MAX_MATCHES = 500;

export interface LogMatch {
	/** Index of the line in the rendered log. */
	line: number;
	/** Start offset in the line's visible text (UTF-16 code units). */
	start: number;
	/** End offset, exclusive. */
	end: number;
}

export interface SearchResult {
	matches: LogMatch[];
	/** The log holds more matches than the search kept. */
	limited: boolean;
}

export interface LogIndex {
	/** Each line's visible text: its spans' text joined. */
	text: readonly string[];
	/** `text` folded to lower case without changing any length, for indexed matching. */
	folded: readonly string[];
}

/** Whether a piece is outside any match, an ordinary match, or the match the reader is on. */
export type MatchHit = 0 | 1 | 2;

export interface HitSpan {
	text: string;
	cls: string;
	hit: MatchHit;
}

export const EMPTY_SEARCH: SearchResult = { matches: [], limited: false };

/**
 * Lower-cases `text` per code point without changing its length: a code point whose lower-case
 * form differs in length (such as U+0130) is kept as is, so match offsets always address the
 * original text.
 */
function fold(text: string): string {
	let out = '';
	for (const ch of text) {
		const lower = ch.toLowerCase();
		out += lower.length === ch.length ? lower : ch;
	}
	return out;
}

/** Precomputes the visible and folded text of each line once per rendered log. */
export function indexLog(lines: readonly Line[]): LogIndex {
	const text = lines.map((line) => line.spans.map((span) => span.text).join(''));
	return { text, folded: text.map(fold) };
}

/**
 * Finds literal occurrences of `query` in the indexed text, line by line, in order. Matching is
 * case-insensitive; regular-expression and HTML metacharacters have no special meaning. The scan
 * stops after `limit` matches and says whether the log holds more.
 */
export function searchLog(index: LogIndex, query: string, limit = MAX_MATCHES): SearchResult {
	const needle = fold(query);
	if (!needle) return { matches: [], limited: false };
	const matches: LogMatch[] = [];
	for (let line = 0; line < index.folded.length; line++) {
		const hay = index.folded[line];
		let at = 0;
		for (;;) {
			const start = hay.indexOf(needle, at);
			if (start === -1) break;
			if (matches.length >= limit) return { matches, limited: true };
			matches.push({ line, start, end: start + needle.length });
			at = start + needle.length;
		}
	}
	return { matches, limited: false };
}

/** Moves `current` by `delta` among `total` matches, wrapping around both ends. */
export function stepMatch(current: number, total: number, delta: 1 | -1): number {
	if (total <= 0) return 0;
	const at = Math.min(Math.max(current, 0), total - 1);
	return (at + delta + total) % total;
}

/** Splits one line at the boundaries `matches[from..to]`, keeping each source span's class. */
function markLine(
	line: Line,
	matches: readonly LogMatch[],
	from: number,
	to: number,
	current: number
): HitSpan[] {
	const spans: HitSpan[] = [];
	// The first match in this line that may still meet the current span: earlier matches end at
	// or before `offset` after it advances past them.
	let first = from;
	let offset = 0;
	for (const span of line.spans) {
		const spanEnd = offset + span.text.length;
		if (!span.text.length) continue;
		while (first < to && matches[first].end <= offset) first++;
		let cursor = offset;
		let match = first;
		while (match < to && matches[match].start < spanEnd) {
			const m = matches[match];
			const start = Math.max(m.start, cursor);
			const end = Math.min(m.end, spanEnd);
			if (end <= start) {
				match++;
				continue;
			}
			if (start > cursor)
				spans.push({
					text: span.text.slice(cursor - offset, start - offset),
					cls: span.cls,
					hit: 0
				});
			spans.push({
				text: span.text.slice(start - offset, end - offset),
				cls: span.cls,
				hit: match === current ? 2 : 1
			});
			cursor = end;
			if (m.end <= spanEnd) match++;
			else break;
		}
		if (cursor < spanEnd) {
			spans.push({ text: span.text.slice(cursor - offset), cls: span.cls, hit: 0 });
		}
		offset = spanEnd;
	}
	return spans;
}

/**
 * The spans of each line that holds matches, split at the match boundaries and tagged with
 * whether the piece is another match or the current one. Lines without matches are left out, so
 * highlighting touches only the bounded set of matched lines; `cls` of every original span is
 * kept, which preserves ANSI colouring.
 */
export function markLog(
	lines: readonly Line[],
	result: SearchResult,
	current: number
): Map<number, HitSpan[]> {
	const marked = new Map<number, HitSpan[]>();
	const matches = result.matches;
	let next = 0;
	while (next < matches.length) {
		const lineIndex = matches[next].line;
		let end = next + 1;
		while (end < matches.length && matches[end].line === lineIndex) end++;
		const line = lines[lineIndex];
		if (line) marked.set(lineIndex, markLine(line, matches, next, end, current));
		next = end;
	}
	return marked;
}
