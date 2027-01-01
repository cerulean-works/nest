import { afterEach, describe, expect, it, vi } from 'vitest';
import { render } from 'vitest-browser-svelte';
import '../../../routes/layout.css';
import { settled } from '../../../test-stubs/requests.ts';
import '#lib/i18n.ts';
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

afterEach(() => {
	document.documentElement.classList.remove('dark');
	document.documentElement.lang = 'en';
	document.documentElement.dataset.locales = 'en';
});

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

function page(lang: string, locales: string) {
	document.documentElement.lang = lang;
	document.documentElement.dataset.locales = locales;
}

function openSearch(
	text: string,
	extra: {
		platform?: boolean;
		source?: string;
		searchOpen?: boolean;
		onsearchclose?: () => void;
	} = {}
) {
	return render(LogText, {
		text,
		name: 'Function output',
		searchable: true,
		searchOpen: true,
		source: 'output',
		...extra
	});
}

function type(input: HTMLInputElement, value: string) {
	input.value = value;
	input.dispatchEvent(new Event('input', { bubbles: true }));
}

async function key(input: HTMLElement, key: string, shiftKey = false) {
	const event = new KeyboardEvent('keydown', { key, shiftKey, bubbles: true, cancelable: true });
	input.dispatchEvent(event);
	await settled();
	return event;
}

describe('LogText search', () => {
	function parts(view: ReturnType<typeof openSearch>) {
		const input = view.container.querySelector<HTMLInputElement>('input[type=search]')!;
		const pre = view.container.querySelector('pre')!;
		const status = () => view.container.querySelector('[role=status]')!.textContent?.trim();
		const marks = (selector = '[data-match]') => [...pre.querySelectorAll<HTMLElement>(selector)];
		const currentLine = () => {
			const current = pre.querySelector<HTMLElement>('[data-match="current"]');
			return current?.closest('pre > span')?.textContent ?? null;
		};
		return { input, pre, status, marks, currentLine };
	}

	it('matches literal text across ANSI spans and keeps the original colour classes', async () => {
		const raw = `${E}[31mer${E}[0m${E}[32mror${E}[0m and ${E}[33mERROR${E}[0m\nclean`;
		const view = openSearch(raw);
		await settled();
		const { input, pre, status, marks } = parts(view);
		type(input, 'error');
		await settled();

		expect(status()).toBe('1 of 2');
		expect(pre.textContent).toBe('error and ERROR\nclean\n');
		const current = marks('[data-match="current"]');
		const others = marks('[data-match="match"]');
		expect(current.map((el) => el.textContent).join('')).toBe('error');
		expect(current[0].classList.contains('text-ansi-red')).toBe(true);
		expect(current[1].classList.contains('text-ansi-green')).toBe(true);
		for (const el of current) {
			expect(el.classList.contains('underline')).toBe(true);
			expect(el.classList.contains('outline')).toBe(true);
		}
		expect(others).toHaveLength(1);
		expect(others[0].textContent).toBe('ERROR');
		expect(others[0].classList.contains('text-ansi-yellow')).toBe(true);
		expect(others[0].classList.contains('underline')).toBe(true);
		expect(others[0].classList.contains('outline')).toBe(false);
		// Highlighting adds no background or opacity that could lower contrast.
		for (const el of marks()) {
			expect(getComputedStyle(el).backgroundColor).toBe('rgba(0, 0, 0, 0)');
			expect(getComputedStyle(el).opacity).toBe('1');
		}
	});

	it('keeps the muted worker lines and their colouring while highlighting matches', async () => {
		const view = openSearch(`Nest worker job_id=1 error\n${E}[31mred error${E}[0m`, {
			platform: true
		});
		await settled();
		const { input, marks } = parts(view);
		type(input, 'error');
		await settled();
		const lines = [...view.container.querySelectorAll<HTMLElement>('pre > span')];
		expect(lines[0].className).toContain('text-muted-foreground');
		expect(lines[0].querySelector('[data-match="current"]')?.textContent).toBe('error');
		expect(lines[1].querySelector<HTMLElement>('[data-match="match"]')).not.toBeNull();
		expect(marks('[data-match="match"]')[0].classList.contains('text-ansi-red')).toBe(true);
	});

	it('keeps hostile markup and the query as text, never as markup', async () => {
		const raw = `${E}[31m<img src=x onerror="window.pwned=1">error</span>${E}[0m\nplain`;
		const view = openSearch(raw);
		await settled();
		const { input, pre, status, marks } = parts(view);
		type(input, '<img src=x onerror="window.pwned=1">');
		await settled();

		expect(status()).toBe('1 of 1');
		expect(pre.querySelector('img, script')).toBeNull();
		expect(view.container.querySelector('img, script')).toBeNull();
		expect(pre.textContent).toBe('<img src=x onerror="window.pwned=1">error</span>\nplain\n');
		const current = marks('[data-match="current"]');
		expect(current).toHaveLength(1);
		expect(current[0].textContent).toBe('<img src=x onerror="window.pwned=1">');
		expect(current[0].classList.contains('text-ansi-red')).toBe(true);
		expect((window as unknown as { pwned?: number }).pwned).toBeUndefined();

		type(input, '"><script>window.pwned=2</script>');
		await settled();
		expect(status()).toBe('No matches');
		expect(pre.querySelector('script')).toBeNull();
		expect(input.value).toBe('"><script>window.pwned=2</script>');
		expect((window as unknown as { pwned?: number }).pwned).toBeUndefined();
	});

	it('navigates with buttons, Enter and Shift+Enter, wrapping at both ends', async () => {
		const view = openSearch('one error\ntwo error\nthree error\n');
		await settled();
		const { input, status, currentLine } = parts(view);
		expect(status()).toBe('');
		type(input, 'error');
		await settled();
		expect(status()).toBe('1 of 3');
		expect(currentLine()).toBe('one error');

		const next = view.container.querySelector<HTMLButtonElement>(
			'button[aria-label="Next match"]'
		)!;
		const previous = view.container.querySelector<HTMLButtonElement>(
			'button[aria-label="Previous match"]'
		)!;
		next.click();
		await settled();
		expect(status()).toBe('2 of 3');
		expect(currentLine()).toBe('two error');

		await key(input, 'Enter');
		expect(status()).toBe('3 of 3');
		expect(currentLine()).toBe('three error');
		await key(input, 'Enter');
		expect(status()).toBe('1 of 3');
		expect(currentLine()).toBe('one error');
		await key(input, 'Enter', true);
		expect(status()).toBe('3 of 3');
		expect(currentLine()).toBe('three error');

		previous.click();
		await settled();
		expect(status()).toBe('2 of 3');
		expect(currentLine()).toBe('two error');
	});

	it('shows a no-match state, disables navigation and clears old highlights', async () => {
		const view = openSearch('alpha error\nbeta error');
		await settled();
		const { input, status, marks, pre } = parts(view);
		const next = view.container.querySelector<HTMLButtonElement>(
			'button[aria-label="Next match"]'
		)!;
		const previous = view.container.querySelector<HTMLButtonElement>(
			'button[aria-label="Previous match"]'
		)!;
		expect(next.disabled).toBe(true);
		expect(previous.disabled).toBe(true);
		type(input, 'error');
		await settled();
		expect(status()).toBe('1 of 2');
		expect(next.disabled).toBe(false);
		expect(previous.disabled).toBe(false);

		type(input, 'no such text');
		await settled();
		expect(status()).toBe('No matches');
		expect(next.disabled).toBe(true);
		expect(previous.disabled).toBe(true);
		expect(marks()).toHaveLength(0);
		expect(pre.textContent).toBe('alpha error\nbeta error\n');

		type(input, 'error');
		await settled();
		expect(status()).toBe('1 of 2');
		expect(marks()).toHaveLength(2);
	});

	it('states that only the loaded text is searched and exposes focus, labels and close', async () => {
		const closed = vi.fn();
		const view = openSearch('some text', { onsearchclose: closed });
		await settled();
		const { input } = parts(view);
		const region = view.container.querySelector('[role=search]')!;
		expect(region.getAttribute('aria-label')).toBe('Search loaded log');
		expect(input.getAttribute('aria-label')).toBe('Search loaded log');
		expect(input.placeholder).toBe('Search loaded text');
		const scope = view.container.querySelector<HTMLElement>(
			`#${input.getAttribute('aria-describedby')}`
		)!;
		expect(scope.textContent?.trim()).toBe('Only the loaded text is searched, not the full log.');
		expect(document.activeElement).toBe(input);
		expect(view.container.querySelector('[role=status]')?.getAttribute('aria-live')).toBe('polite');

		const escape = await key(input, 'Escape');
		expect(escape.defaultPrevented).toBe(true);
		expect(closed).toHaveBeenCalledTimes(1);

		const close = view.container.querySelector<HTMLButtonElement>(
			'button[aria-label="Close search"]'
		)!;
		close.click();
		await settled();
		expect(closed).toHaveBeenCalledTimes(2);
		// Escape also closes when focus is on a control inside the search bar.
		const viaButton = new KeyboardEvent('keydown', {
			key: 'Escape',
			bubbles: true,
			cancelable: true
		});
		close.dispatchEvent(viaButton);
		await settled();
		expect(viaButton.defaultPrevented).toBe(true);
		expect(closed).toHaveBeenCalledTimes(3);
	});

	it('caps matches, reports the cap and still navigates within the shown matches', async () => {
		const text = Array.from({ length: 520 }, (_, i) => `line ${i} match`).join('\n');
		const view = openSearch(text, { source: 'large' });
		await settled();
		const { input, status, marks } = parts(view);
		type(input, 'match');
		await settled();
		expect(status()).toBe('1 of 500+');
		expect(marks()).toHaveLength(500);
		expect(view.container.textContent).toContain(
			'Showing the first 500 matches. Type more to narrow them.'
		);
		const next = view.container.querySelector<HTMLButtonElement>(
			'button[aria-label="Next match"]'
		)!;
		next.click();
		await settled();
		expect(status()).toBe('2 of 500+');
	});

	it('does not leave stale current or highlights on changed, truncated or new log text', async () => {
		const view = openSearch('error one\nerror two\nerror three');
		await settled();
		const { input, status, currentLine, marks } = parts(view);
		type(input, 'error');
		await settled();
		await key(input, 'Enter');
		await key(input, 'Enter');
		expect(status()).toBe('3 of 3');
		expect(currentLine()).toBe('error three');

		const rerender = async (text: string) => {
			await view.rerender({
				text,
				name: 'Function output',
				searchable: true,
				searchOpen: true,
				source: 'output'
			});
			await settled();
		};

		// New content with the same number of matches starts at the first one, not the old third.
		await rerender('fresh error\nother error\nthird error');
		expect(status()).toBe('1 of 3');
		expect(currentLine()).toBe('fresh error');
		expect(input.value).toBe('error');

		// Truncation to one match.
		await rerender('only error');
		expect(status()).toBe('1 of 1');
		expect(currentLine()).toBe('only error');

		// New content with no match.
		await rerender('nothing to find');
		expect(status()).toBe('No matches');
		expect(marks()).toHaveLength(0);

		// Matches return: still starts at the first, and the query was kept.
		await rerender('back error\nagain error');
		expect(status()).toBe('1 of 2');
		expect(currentLine()).toBe('back error');
	});

	it('clears the query and selection on a source switch, and does not restore them on return', async () => {
		const view = openSearch('error output\nerror again');
		await settled();
		const { input, status, marks } = parts(view);
		type(input, 'error');
		await settled();
		await key(input, 'Enter');
		expect(status()).toBe('2 of 2');

		const rerender = async (source: string, text: string, platform = false) => {
			await view.rerender({
				text,
				name: source === 'worker' ? 'Worker log' : 'Function output',
				searchable: true,
				searchOpen: true,
				source,
				platform
			});
			await settled();
		};

		await rerender('worker', 'error worker', true);
		expect(parts(view).input.value).toBe('');
		expect(status()).toBe('');
		expect(marks()).toHaveLength(0);

		await rerender('output', 'error output\nerror again');
		expect(parts(view).input.value).toBe('');
		expect(status()).toBe('');
		expect(marks()).toHaveLength(0);
	});

	it('removes the search and markers when closed and starts fresh when reopened', async () => {
		const view = openSearch('error one\nerror two');
		await settled();
		const { input, status, marks, pre } = parts(view);
		type(input, 'error');
		await settled();
		expect(marks()).toHaveLength(2);

		await view.rerender({
			text: 'error one\nerror two',
			name: 'Function output',
			searchable: true,
			searchOpen: false,
			source: 'output'
		});
		await settled();
		expect(view.container.querySelector('[role=search]')).toBeNull();
		expect(marks()).toHaveLength(0);
		expect(pre.textContent).toBe('error one\nerror two\n');

		await view.rerender({
			text: 'error one\nerror two',
			name: 'Function output',
			searchable: true,
			searchOpen: true,
			source: 'output'
		});
		await settled();
		expect(parts(view).input.value).toBe('');
		expect(status()).toBe('');
		expect(document.activeElement).toBe(parts(view).input);
	});

	it('brings the current match into the log scroll box without scrolling the page', async () => {
		const lines = Array.from({ length: 180 }, (_, i) =>
			i === 5 || i === 170 ? `line ${i} needle` : `line ${i} filler`
		).join('\n');
		const view = openSearch(lines, { source: 'scroll' });
		await settled();
		const { input, pre, status } = parts(view);
		type(input, 'needle');
		await settled();
		expect(status()).toBe('1 of 2');
		const before = pre.scrollTop;
		const next = view.container.querySelector<HTMLButtonElement>(
			'button[aria-label="Next match"]'
		)!;
		next.click();
		await settled();
		expect(status()).toBe('2 of 2');
		expect(pre.scrollTop).toBeGreaterThan(before);
		const box = pre.getBoundingClientRect();
		const at = pre.querySelector<HTMLElement>('[data-match="current"]')!.getBoundingClientRect();
		expect(at.top).toBeGreaterThanOrEqual(box.top);
		expect(at.bottom).toBeLessThanOrEqual(box.bottom);
	});

	for (const theme of ['light', 'dark'] as const) {
		it(`keeps highlighted matches readable in the ${theme} theme (WCAG AA, 4.5:1)`, async () => {
			document.documentElement.classList.toggle('dark', theme === 'dark');
			const raw = [
				[30, 31, 32, 33, 34, 35, 36, 37, 90, 97].map((c) => `${E}[${c}merror${E}[0m`).join(' '),
				`${E}[2;31mdim error${E}[0m ${E}[38;5;208morange error${E}[0m ${E}[45merror${E}[0m`
			].join('\n');
			const view = openSearch(raw);
			await settled();
			const { input, pre, marks } = parts(view);
			type(input, 'error');
			await settled();
			expect(marks()).toHaveLength(13);
			const background = rgbOf(getComputedStyle(pre).backgroundColor, '#808080');
			for (const el of marks()) {
				const s = getComputedStyle(el);
				expect(s.opacity).toBe('1');
				// No background tint over the log's background, only text decoration and outline.
				expect(s.backgroundColor).toBe('rgba(0, 0, 0, 0)');
				const r = ratio(rgbOf(s.color, '#808080'), background);
				expect(r, `${el.className} ${el.textContent}`).toBeGreaterThanOrEqual(4.5);
			}
		});
	}

	it('caps markers and stays responsive on a large loaded log', async () => {
		const line = `${E}[32mok${E}[0m step ${'x'.repeat(40)} ${E}[31mERROR${E}[0m: y\n`;
		const raw = line.repeat(Math.ceil((1024 * 1024) / line.length));
		const start = performance.now();
		const view = openSearch(raw, { source: 'large-1m' });
		await settled();
		const { input, status, marks } = parts(view);
		type(input, 'ERROR');
		await settled();
		const elapsed = performance.now() - start;
		expect(status()).toBe('1 of 500+');
		expect(marks()).toHaveLength(500);
		expect(view.container.textContent).toContain('Showing the first 500 matches.');
		expect(elapsed).toBeLessThan(5000);
	});

	it('renders the search in Traditional Chinese when the page language is zh-TW', async () => {
		page('zh-TW', 'en zh-TW');
		const view = openSearch('沒有相符 error\nsecond error');
		await settled();
		const { input, status } = parts(view);
		expect(input.placeholder).toBe('搜尋已載入的文字');
		expect(input.getAttribute('aria-label')).toBe('搜尋已載入的記錄檔');
		expect(view.container.querySelector('[role=search]')?.getAttribute('aria-label')).toBe(
			'搜尋已載入的記錄檔'
		);
		expect(
			view.container
				.querySelector<HTMLElement>(`#${input.getAttribute('aria-describedby')}`)
				?.textContent?.trim()
		).toBe('只搜尋已載入的文字，不會搜尋完整記錄檔。');
		expect(view.container.querySelector('button[aria-label="下一個相符結果"]')).not.toBeNull();
		expect(view.container.querySelector('button[aria-label="上一個相符結果"]')).not.toBeNull();
		expect(view.container.querySelector('button[aria-label="關閉搜尋"]')).not.toBeNull();

		type(input, 'error');
		await settled();
		expect(status()).toBe('第 1 筆，共 2 筆');
		type(input, 'absent');
		await settled();
		expect(status()).toBe('沒有相符結果');

		const capped = openSearch(Array.from({ length: 510 }, () => 'x').join('\n'), {
			source: 'zh-large'
		});
		await settled();
		const large = parts(capped);
		type(large.input, 'x');
		await settled();
		expect(large.status()).toBe('第 1 筆，共 500+ 筆');
		expect(capped.container.textContent).toContain(
			'只顯示前 500 筆相符結果。輸入更多文字可縮小範圍。'
		);
	});
});
