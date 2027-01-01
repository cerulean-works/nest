import { describe, expect, it } from 'vitest';
import { renderLog, type Line } from './ansi.ts';
import {
	EMPTY_SEARCH,
	indexLog,
	MAX_MATCHES,
	markLog,
	searchLog,
	stepMatch
} from './log-search.ts';

const E = '\x1b';
const linesOf = (text: string) => renderLog(text, { highlight: true, platform: false });
const visible = (lines: readonly Line[]) =>
	lines.map((line) => line.spans.map((span) => span.text).join(''));

describe('searchLog', () => {
	it('finds nothing for an empty query and every match for a literal one', () => {
		const index = indexLog(linesOf('alpha beta alpha\ngamma'));
		expect(searchLog(index, '')).toEqual(EMPTY_SEARCH);
		expect(searchLog(index, 'alpha')).toEqual({
			matches: [
				{ line: 0, start: 0, end: 5 },
				{ line: 0, start: 11, end: 16 }
			],
			limited: false
		});
	});

	it('treats query text literally: metacharacters, HTML and spaces match only themselves', () => {
		const index = indexLog(
			linesOf('<img src=x> a.b a*b [a] (x) $1 ^a$ a\\b\nplain a?b  two  spaces')
		);
		expect(searchLog(index, '<img src=x>').matches).toEqual([{ line: 0, start: 0, end: 11 }]);
		expect(searchLog(index, 'a.b').matches).toEqual([{ line: 0, start: 12, end: 15 }]);
		expect(searchLog(index, '.*').matches).toEqual([]);
		expect(searchLog(index, 'a*b').matches).toEqual([{ line: 0, start: 16, end: 19 }]);
		expect(searchLog(index, '[a]').matches).toEqual([{ line: 0, start: 20, end: 23 }]);
		expect(searchLog(index, '(x)').matches).toEqual([{ line: 0, start: 24, end: 27 }]);
		expect(searchLog(index, '$1').matches).toEqual([{ line: 0, start: 28, end: 30 }]);
		expect(searchLog(index, '^a$').matches).toEqual([{ line: 0, start: 31, end: 34 }]);
		expect(searchLog(index, 'a?b').matches).toEqual([{ line: 1, start: 6, end: 9 }]);
		expect(searchLog(index, 'two  spaces').matches).toEqual([{ line: 1, start: 11, end: 22 }]);
		expect(searchLog(index, ' ').matches.length).toBeGreaterThan(3);
	});

	it('matches case-insensitively while keeping offsets in the original text', () => {
		const text = 'ERROR error Érrör Straße';
		const index = indexLog(linesOf(text));
		const upper = searchLog(index, 'ERROR');
		expect(upper.matches.map((m) => text.slice(m.start, m.end))).toEqual(['ERROR', 'error']);
		const accented = searchLog(index, 'érrör');
		expect(accented.matches).toHaveLength(1);
		expect(text.slice(accented.matches[0].start, accented.matches[0].end)).toBe('Érrör');
		// A code point whose lower case is longer is left whole, so offsets stay valid.
		const dotted = 'İstanbul istanbul';
		const dottedIndex = indexLog(linesOf(dotted));
		const found = searchLog(dottedIndex, 'istanbul');
		expect(found.matches.map((m) => dotted.slice(m.start, m.end))).toEqual(['istanbul']);
		expect(searchLog(dottedIndex, 'i̇stanbul').matches).toEqual([]);
	});

	it('never matches across a line break, and does not overlap matches', () => {
		const index = indexLog(linesOf('end\nstart\nababab'));
		expect(searchLog(index, 'end\nstart').matches).toEqual([]);
		expect(searchLog(index, 'endstart').matches).toEqual([]);
		expect(searchLog(index, 'aba').matches).toEqual([{ line: 2, start: 0, end: 3 }]);
		expect(searchLog(index, 'ab').matches).toEqual([
			{ line: 2, start: 0, end: 2 },
			{ line: 2, start: 2, end: 4 },
			{ line: 2, start: 4, end: 6 }
		]);
	});

	it('sees text across ANSI spans, never the escape bytes themselves', () => {
		const raw = `${E}[31mer${E}[0m${E}[32mror${E}[0m`;
		const index = indexLog(linesOf(raw));
		expect(index.text).toEqual(['error']);
		expect(searchLog(index, 'error').matches).toEqual([{ line: 0, start: 0, end: 5 }]);
		expect(searchLog(index, '[31m').matches).toEqual([]);
		expect(searchLog(index, '31').matches).toEqual([]);
	});

	it('caps matches and reports when the log holds more', () => {
		const index = indexLog(linesOf('x'.repeat(20)));
		const limited = searchLog(index, 'x', 5);
		expect(limited.matches).toHaveLength(5);
		expect(limited.limited).toBe(true);
		const exact = searchLog(index, 'x', 20);
		expect(exact.matches).toHaveLength(20);
		expect(exact.limited).toBe(false);
		const plenty = indexLog(linesOf('x'.repeat(MAX_MATCHES + 10)));
		const capped = searchLog(plenty, 'x');
		expect(capped.matches).toHaveLength(MAX_MATCHES);
		expect(capped.limited).toBe(true);
	});
});

describe('stepMatch', () => {
	it('wraps forward and backward and stays put with no matches', () => {
		expect(stepMatch(0, 3, 1)).toBe(1);
		expect(stepMatch(2, 3, 1)).toBe(0);
		expect(stepMatch(0, 3, -1)).toBe(2);
		expect(stepMatch(1, 3, -1)).toBe(0);
		expect(stepMatch(0, 1, 1)).toBe(0);
		expect(stepMatch(0, 0, 1)).toBe(0);
		expect(stepMatch(0, 0, -1)).toBe(0);
	});
});

describe('markLog', () => {
	it('splits only matched lines at match boundaries and keeps every span class', () => {
		const raw = [
			`${E}[31mred error${E}[0m plain`,
			'unmatched line stays out',
			`pre ${E}[32mgreen${E}[0m ${E}[1;34mbold error${E}[0m`
		].join('\n');
		const lines = linesOf(raw);
		const found = searchLog(indexLog(lines), 'error');
		const marked = markLog(lines, found, 1);
		expect([...marked.keys()]).toEqual([0, 2]);

		const first = marked.get(0)!;
		expect(first.map((s) => s.text).join('')).toBe(visible([lines[0]])[0]);
		expect(first).toEqual([
			{ text: 'red ', cls: 'text-ansi-red', hit: 0 },
			{ text: 'error', cls: 'text-ansi-red', hit: 1 },
			{ text: ' plain', cls: '', hit: 0 }
		]);
		const second = marked.get(2)!;
		expect(second.map((s) => s.text).join('')).toBe(visible([lines[2]])[0]);
		expect(second).toEqual([
			{ text: 'pre ', cls: '', hit: 0 },
			{ text: 'green', cls: 'text-ansi-green', hit: 0 },
			{ text: ' ', cls: '', hit: 0 },
			{ text: 'bold ', cls: 'text-ansi-blue font-semibold', hit: 0 },
			{ text: 'error', cls: 'text-ansi-blue font-semibold', hit: 2 }
		]);
	});

	it('marks a match that crosses ANSI span boundaries with each piece keeping its colour', () => {
		const lines = linesOf(`${E}[31mer${E}[0m${E}[32mro${E}[0mr ${E}[33mERROR${E}[0m`);
		const found = searchLog(indexLog(lines), 'error');
		const marked = markLog(lines, found, 0)!;
		expect(marked.get(0)).toEqual([
			{ text: 'er', cls: 'text-ansi-red', hit: 2 },
			{ text: 'ro', cls: 'text-ansi-green', hit: 2 },
			{ text: 'r', cls: '', hit: 2 },
			{ text: ' ', cls: '', hit: 0 },
			{ text: 'ERROR', cls: 'text-ansi-yellow', hit: 1 }
		]);
	});

	it('handles adjacent matches and several matches across the same spans', () => {
		const lines = linesOf(`${E}[35maa${E}[0mbb${E}[36maa${E}[0m`);
		const found = searchLog(indexLog(lines), 'a');
		const current = markLog(lines, found, 1).get(0)!;
		expect(current).toEqual([
			{ text: 'a', cls: 'text-ansi-magenta', hit: 1 },
			{ text: 'a', cls: 'text-ansi-magenta', hit: 2 },
			{ text: 'bb', cls: '', hit: 0 },
			{ text: 'a', cls: 'text-ansi-cyan', hit: 1 },
			{ text: 'a', cls: 'text-ansi-cyan', hit: 1 }
		]);
		// The pieces always put the line back together exactly.
		expect(current.map((s) => s.text).join('')).toBe(visible([lines[0]])[0]);
	});

	it('marks nothing with no matches and keeps ANSI colouring intact', () => {
		const lines = linesOf(`${E}[31mred${E}[0m`);
		expect(markLog(lines, searchLog(indexLog(lines), 'blue'), 0).size).toBe(0);
		const marked = markLog(lines, searchLog(indexLog(lines), 'red'), 0).get(0)!;
		expect(marked.every((s) => s.cls === 'text-ansi-red')).toBe(true);
		expect(lines[0].spans[0]).toEqual({ text: 'red', cls: 'text-ansi-red' });
	});
});

describe('large loaded logs', () => {
	it('bounds search work and highlighted lines on a large log', () => {
		const line = `${E}[32mok${E}[0m step ${'x'.repeat(40)} ${E}[31mERROR${E}[0m: needle\n`;
		const raw = line.repeat(Math.ceil((1024 * 1024) / line.length));
		const lines = renderLog(raw, { highlight: true, platform: false });
		expect(lines.length).toBeGreaterThan(10_000);
		const start = performance.now();
		const index = indexLog(lines);
		const found = searchLog(index, 'needle');
		const marked = markLog(lines, found, 0);
		const elapsed = performance.now() - start;
		expect(found.matches).toHaveLength(MAX_MATCHES);
		expect(found.limited).toBe(true);
		expect(marked.size).toBe(MAX_MATCHES);
		expect(elapsed).toBeLessThan(1000);
		// A query with no match scans the same bounded text without building highlights.
		const none = searchLog(index, 'absent-from-this-log');
		expect(none).toEqual(EMPTY_SEARCH);
		expect(markLog(lines, none, 0).size).toBe(0);
	});

	it('does the work per keystroke over the indexed text, not the whole history', () => {
		const lines = renderLog('needle hay\n'.repeat(20_000), { highlight: true, platform: false });
		const index = indexLog(lines);
		const start = performance.now();
		for (const query of ['n', 'ne', 'nee', 'need', 'needl', 'needle', 'needle ', 'needle h']) {
			const found = searchLog(index, query);
			expect(found.matches.length).toBeLessThanOrEqual(MAX_MATCHES);
		}
		expect(performance.now() - start).toBeLessThan(1000);
	});
});
