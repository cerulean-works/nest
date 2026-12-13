import { describe, expect, it } from 'vitest';
import { applySgr, nearestColor, parseAnsi, renderLog, type Line } from './ansi.ts';

const E = '\x1b';
const plain = (runs: { text: string }[]) => runs.map((r) => r.text).join('');
const flat = (lines: Line[]) => lines.map((l) => l.spans.map((s) => s.text).join('')).join('\n');
const off = { highlight: false, platform: false };
const on = { highlight: true, platform: true };

describe('parseAnsi', () => {
	it('styles by SGR and resets', () => {
		const runs = parseAnsi(`a${E}[31mred${E}[0mb${E}[1;32mbold green${E}[m`);
		expect(runs.map((r) => r.text)).toEqual(['a', 'red', 'b', 'bold green']);
		expect(runs[1].style.color).toBe('red');
		expect(runs[2].style.color).toBeNull();
		expect(runs[3].style).toMatchObject({ color: 'green', bold: true });
	});

	it('reads the 16, 256 and truecolor forms onto theme roles', () => {
		expect(parseAnsi(`${E}[91mx`)[0].style.color).toBe('red');
		expect(parseAnsi(`${E}[38;5;2mx`)[0].style.color).toBe('green');
		expect(parseAnsi(`${E}[38;5;196mx`)[0].style.color).toBe('red');
		expect(parseAnsi(`${E}[38;2;0;0;255mx`)[0].style.color).toBe('blue');
		expect(nearestColor(128, 128, 128).color).toBeNull();
	});

	it('ignores backgrounds with their operands', () => {
		const [run] = parseAnsi(`${E}[48;5;196;31mx`);
		expect(run.style.color).toBe('red');
		expect(parseAnsi(`${E}[48;2;1;2;3mx`)[0].style.color).toBeNull();
	});

	it('drops other control sequences, OSC 8 links included', () => {
		const text = `a${E}[2K${E}[1A${E}[?25lb${E}]8;;https://evil.example${E}\\link${E}]8;;${E}\\c${E}]0;title\x07d${E}(Be${E}Mf`;
		expect(plain(parseAnsi(text))).toBe('ablinkcdef');
	});

	it('drops unterminated and malformed sequences without hiding the log', () => {
		expect(plain(parseAnsi(`a${E}[31`))).toBe('a');
		expect(plain(parseAnsi(`a${E}`))).toBe('a');
		expect(plain(parseAnsi(`a${E}[`))).toBe('a');
		expect(plain(parseAnsi(`a${E}]8;;http://x\nnext line`))).toBe('a\nnext line');
		expect(plain(parseAnsi(`a${E}[3;m b ${E}[999999999999999999m c`))).toBe('a b  c');
		expect(plain(parseAnsi(`a${E}[1;2;3 mb`))).toBe('ab'); // intermediate byte: not SGR
		expect(plain(parseAnsi(`${E}[38;5;999mx${E}[38;2;1mx${E}[38mx`))).toBe('xxx');
	});

	it('bounds an unterminated string sequence: the rest of its line, at most 4096 characters', () => {
		// Ends at the line: the next line is untouched.
		expect(plain(parseAnsi(`a${E}]8;;${'x'.repeat(100)}\nnext`))).toBe('a\nnext');
		// A longer one on a single line is cut at 4096 characters; what follows shows as text, so a
		// stray ESC can never hide a log.
		const tail = 'visible tail';
		const shown = plain(parseAnsi(`a${E}]${'x'.repeat(5000)}${tail}`));
		expect(shown.startsWith('a')).toBe(true);
		expect(shown.endsWith(tail)).toBe(true);
		expect(shown.length).toBeLessThan(1000);
	});

	it('ends an OSC or DCS at any ESC, which then begins what follows', () => {
		expect(plain(parseAnsi(`a${E}]0;t${E}x after ${E}[38;5m z`))).toBe('a after  z');
		const [, run] = parseAnsi(`a${E}]0;t${E}[31m red`);
		expect(run).toMatchObject({ text: ' red', style: { color: 'red' } });
		expect(plain(parseAnsi(`a${E}P1;2|data${E}[1m b`))).toBe('a b');
	});

	it('draws dim without opacity: the colour alone, or the muted role when uncoloured', () => {
		expect(renderLog(`${E}[2mquiet`, off)[0].spans[0].cls).toBe('text-muted-foreground');
		expect(renderLog(`${E}[2;31mquiet`, off)[0].spans[0].cls).toBe('text-ansi-red');
		expect(renderLog(`${E}[2;31mquiet`, off)[0].spans[0].cls).not.toContain('opacity');
	});

	it('drops other control characters but keeps tabs and newlines', () => {
		expect(plain(parseAnsi('a\x00b\x07c\x08d\te\r\nf\rg\x7f\x9bh'))).toBe('abcd\te\nfgh');
	});

	it('keeps markup as text', () => {
		const hostile = `<img src=x onerror=alert(1)>${E}[31m<script>alert(1)</script>${E}[0m&amp;`;
		expect(plain(parseAnsi(hostile))).toBe(
			'<img src=x onerror=alert(1)><script>alert(1)</script>&amp;'
		);
	});

	it('is linear on a long run of escapes', () => {
		const start = performance.now();
		parseAnsi(`${E}[`.repeat(200_000));
		parseAnsi(`${E}]`.repeat(200_000));
		expect(performance.now() - start).toBeLessThan(2000);
	});

	it('applySgr treats an empty list as reset', () => {
		const red = applySgr(applySgr(parseAnsi('x')[0].style, '1;31'), '');
		expect(red).toMatchObject({ color: null, bold: false });
	});
});

describe('renderLog', () => {
	it('carries a style across lines and has no phantom last line', () => {
		const lines = renderLog(`${E}[31mone\ntwo${E}[0m\n`, off);
		expect(lines).toHaveLength(2);
		expect(lines[1].spans[0].cls).toContain('text-ansi-red');
		expect(flat(lines)).toBe('one\ntwo');
	});

	it('keeps every character of the visible text', () => {
		const text = 'a\n\nb  c\n';
		expect(flat(renderLog(text, on))).toBe('a\n\nb  c');
	});

	it('emphasises a traceback block and its last line', () => {
		const lines = renderLog(
			'start\nTraceback (most recent call last):\n  File "x.py", line 1\n    boom()\nValueError: no\nafter',
			on
		);
		expect(lines.map((l) => l.kind)).toEqual([
			'plain',
			'traceback',
			'traceback',
			'traceback',
			'traceback-end',
			'plain'
		]);
		expect(lines[4].spans[0].cls).toContain('text-ansi-red');
	});

	it('colours ERROR and WARNING prefixes only', () => {
		const [err, warn, none] = renderLog('ERROR: boom\n[WARNING] careful\nTERROR is not one', on);
		expect(err.spans[0]).toMatchObject({
			text: 'ERROR:',
			cls: expect.stringContaining('text-ansi-red')
		});
		expect(err.spans[1].cls).toBe('');
		expect(warn.spans[0].cls).toContain('text-ansi-yellow');
		expect(none.spans).toHaveLength(1);
		expect(none.spans[0].cls).toBe('');
	});

	it('mutes Nest platform lines, and none of this when off', () => {
		const text = 'Nest worker job_id=1 execution_id=2\nhello\nERROR: x';
		const lines = renderLog(text, on);
		expect(lines[0].kind).toBe('platform');
		expect(lines[1].kind).toBe('plain');
		const bare = renderLog(text, off);
		expect(bare.every((l) => l.kind === 'plain' && l.spans.every((s) => s.cls === ''))).toBe(true);
	});

	it('never carries markup into a class or a kind', () => {
		const lines = renderLog(`${E}[31m"><svg onload=1>`, on);
		for (const s of lines[0].spans) expect(s.cls).toMatch(/^[a-z0-9 -]*$/);
		expect(flat(lines)).toBe('"><svg onload=1>');
	});
});
