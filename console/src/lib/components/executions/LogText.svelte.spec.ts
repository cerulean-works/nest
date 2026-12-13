import { afterEach, describe, expect, it } from 'vitest';
import { render } from 'vitest-browser-svelte';
import '../../../routes/layout.css';
import LogText from './LogText.svelte';

const E = '\x1b';
const SAMPLE = [
	`${E}[31mred${E}[0m ${E}[32mgreen${E}[0m ${E}[33myellow${E}[0m ${E}[34mblue${E}[0m`,
	`${E}[35mmagenta${E}[0m ${E}[36mcyan${E}[0m ${E}[90mgrey${E}[0m ${E}[1;91mbold red${E}[0m`,
	`${E}[2mdim${E}[0m ${E}[38;5;208morange->red/yellow${E}[0m ${E}[2;30mdim black${E}[0m ${E}[2;37mdim white${E}[0m`,
	[30, 31, 32, 33, 34, 35, 36, 37, 90, 97].map((c) => `${E}[2;${c}mdim ${c}${E}[0m`).join(' '),
	'ERROR: failed',
	'WARNING: careful'
].join('\n');

afterEach(() => document.documentElement.classList.remove('dark'));

/** WCAG relative luminance of a computed `rgb()`/`color()` value, through a canvas. */
function rgbOf(css: string, over: string): [number, number, number] {
	const canvas = document.createElement('canvas');
	canvas.width = canvas.height = 1;
	const ctx = canvas.getContext('2d', { willReadFrequently: true })!;
	ctx.fillStyle = over;
	ctx.fillRect(0, 0, 1, 1);
	ctx.fillStyle = css;
	ctx.fillRect(0, 0, 1, 1);
	const [r, g, b] = ctx.getImageData(0, 0, 1, 1).data;
	return [r, g, b];
}
const lum = ([r, g, b]: number[]) => {
	const f = (v: number) => ((v /= 255) <= 0.03928 ? v / 12.92 : ((v + 0.055) / 1.055) ** 2.4);
	return 0.2126 * f(r) + 0.7152 * f(g) + 0.0722 * f(b);
};
const ratio = (a: number[], b: number[]) => {
	const [hi, lo] = [lum(a), lum(b)].sort((x, y) => y - x);
	return (hi + 0.05) / (lo + 0.05);
};

describe('LogText', () => {
	it('shows hostile markup as text, with the escape sequences gone', async () => {
		const raw = `${E}[31m<img src=x onerror="window.pwned=1"><b>hi</b>${E}[0m\n${E}]8;;javascript:alert(1)${E}\\link${E}]8;;${E}\\`;
		const view = render(LogText, { text: raw, name: 'Function output' });
		const pre = view.container.querySelector('pre')!;
		expect(pre.querySelector('img, b, a, script')).toBeNull();
		expect(pre.textContent).toBe('<img src=x onerror="window.pwned=1"><b>hi</b>\nlink\n');
		expect((window as unknown as { pwned?: number }).pwned).toBeUndefined();
	});

	for (const theme of ['light', 'dark'] as const) {
		it(`keeps every colour readable in the ${theme} theme (WCAG AA, 4.5:1)`, async () => {
			document.documentElement.classList.toggle('dark', theme === 'dark');
			const view = render(LogText, { text: SAMPLE, name: 'Function output' });
			const pre = view.container.querySelector('pre')!;
			const background = rgbOf(getComputedStyle(pre).backgroundColor, '#808080');
			const spans = [...pre.querySelectorAll('span span')] as HTMLElement[];
			expect(spans.length).toBeGreaterThan(8);
			const low: string[] = [];
			for (const el of spans) {
				const s = getComputedStyle(el);
				const r = ratio(rgbOf(s.color, '#808080'), background);
				if (r < 4.5) low.push(`${el.className} ${el.textContent}: ${r.toFixed(2)}`);
				// Opacity would blend the colour toward the background, below what was measured.
				expect(s.opacity).toBe('1');
			}
			expect(low).toEqual([]);
		});
	}

	it('mutes Nest lines only in a worker log with highlighting on', async () => {
		const text = 'Nest worker job_id=1 execution_id=2\nhello';
		const worker = render(LogText, { text, name: 'Worker log', platform: true });
		const lines = [...worker.container.querySelectorAll('pre > span')] as HTMLElement[];
		expect(lines[0].className).toContain('text-muted-foreground');
		expect(lines[1].className).not.toContain('text-muted-foreground');
		const output = render(LogText, { text, name: 'Function output' });
		const first = output.container.querySelector('pre > span') as HTMLElement;
		expect(first.className).not.toContain('text-muted-foreground');
	});

	it('renders a 1 MiB coloured log promptly', () => {
		const line = `${E}[32mok${E}[0m step ${'x'.repeat(40)} ${E}[31mERROR${E}[0m: y\n`;
		const text = line.repeat(Math.ceil((1024 * 1024) / line.length));
		const start = performance.now();
		const view = render(LogText, { text, name: 'Function output' });
		const elapsed = performance.now() - start;
		expect(view.container.querySelectorAll('pre > span').length).toBeGreaterThan(10_000);
		expect(elapsed).toBeLessThan(5000);
	});
});
