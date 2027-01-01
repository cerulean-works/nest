import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { render } from 'vitest-browser-svelte';
import type { Component } from 'svelte';
import { holdRequests, settled, type Asked } from '../../test-stubs/requests.ts';
import AdminPage from '../admin/usage/+page.svelte';
import ProjectPage from '../projects/[id]/usage/+page.svelte';
import OwnPage from './+page.svelte';
import { sumUncounted, type OwnUsage } from '#lib/usage.ts';
import { ownUsageCsv } from './usage-csv.ts';

const none = { running: 0, pending: 0, unavailable: 0, incomplete: 0, total: 0 };
const figures = (gpu_hours: number) => ({
	gpu_hours,
	gpu_seconds: gpu_hours * 3600,
	attempts: 1,
	uncounted: none,
	breakdown: [],
	cpu_hours: 0,
	cpu_seconds: 0,
	cpu_attempts: 0,
	cpu_uncounted: none,
	cpu_breakdown: []
});
const span = { from: '2026-12-01T00:00:00Z', to: '2026-12-31T00:00:00Z' };

/** Each usage page: the figures it reads with `gpu` GPU-hours, and what its load gives it. */
const PAGES: Record<
	string,
	{ page: unknown; path: string; answer: (gpu: number) => object; data: (usage: object) => object }
> = {
	own: {
		page: OwnPage,
		path: '/api/usage',
		answer: (gpu) => ({ ...span, own: figures(gpu), elsewhere: figures(0), projects: [] }),
		data: (usage) => ({ usage, loadError: null })
	},
	Project: {
		page: ProjectPage,
		path: '/api/projects/p1/usage',
		answer: (gpu) => ({
			...span,
			project: { id: 'p1', name: 'Lab' },
			role: 'member',
			support: false,
			total: figures(gpu),
			own: figures(0)
		}),
		data: (usage) => ({ id: 'p1', usage: { ok: true, value: usage } })
	},
	Admin: {
		page: AdminPage,
		path: '/api/admin/usage',
		answer: (gpu) => ({ ...span, total: figures(gpu), projects: [], users: [], pairs: [] }),
		data: (usage) => ({ usage })
	}
};
const SHELL = {
	session: { user_id: 'u1', display_name: 'Ada', email: null },
	projects: [{ id: 'p1', name: 'Lab', role: 'member' }],
	invitations: 0,
	admin: true
};
const FAILURE = { error: 'x', reason: 'x', message: 'x' };
const OLD = 'These figures are for the range shown before.';
const FAILED = 'These figures couldn’t be read for that range.';

let asked: Asked[];
beforeEach(() => {
	asked = holdRequests();
});
afterEach(() => void vi.unstubAllGlobals());

describe.each(Object.keys(PAGES))('the %s usage page, another range picked', (name) => {
	const { page, path, answer, data } = PAGES[name];

	/** The page with the figures of its load, 111, and the read of this month on its way. */
	async function picked() {
		const view = render(page as Component<{ data: object }>, {
			data: { shell: SHELL, ...data(answer(111)) }
		});
		await settled();
		const button = (label: string) =>
			[...view.container.querySelectorAll<HTMLElement>('button, [role=radio]')].find(
				(b) => b.textContent?.trim() === label
			);
		const press = async (label: string) => {
			button(label)!.click();
			await settled();
		};
		expect(view.container.textContent).toContain('111');
		expect(view.container.textContent).not.toContain(OLD);
		await press('This month');
		expect(asked).toHaveLength(1);
		expect(asked[0].path).toMatch(new RegExp(`^${path}\\?from=\\d{4}-\\d\\d-01$`));
		return {
			press,
			/** The figures, and what the page says about them. */
			shows: (hours: number, says: { old: boolean; failed: boolean }) => {
				const text = view.container.textContent!;
				expect([111, 222, 333].filter((n) => text.includes(String(n)))).toEqual([hours]);
				expect({
					old: text.includes(OLD),
					failed: text.includes(FAILED),
					again: button('Try again') !== undefined
				}).toEqual({ ...says, again: says.failed });
			}
		};
	}

	it('says that the figures are older ones until the read is done', async () => {
		const { shows } = await picked();
		shows(111, { old: true, failed: false });
		await asked[0].answer(answer(222) as Record<string, unknown>);
		shows(222, { old: false, failed: false });
	});

	it('says so too when the read failed, and reads it again when asked', async () => {
		const { press, shows } = await picked();
		await asked[0].answer(FAILURE, 503);
		shows(111, { old: true, failed: true });
		await press('Try again');
		expect(asked).toHaveLength(2);
		expect(asked[1].path).toBe(asked[0].path);
		shows(111, { old: true, failed: false });
		await asked[1].lose();
		shows(111, { old: true, failed: true });
		await press('Try again');
		await asked[2].answer(answer(222) as Record<string, unknown>);
		shows(222, { old: false, failed: false });
		expect(asked).toHaveLength(3);
	});

	it.each(['answers', 'fails'])('changes nothing when an older try %s late', async (how) => {
		const { press, shows } = await picked();
		// Away and back: the first read of this month is still on its way when the second fails.
		await press('Last 30 days');
		shows(111, { old: false, failed: false });
		await press('This month');
		await asked[1].answer(FAILURE, 503);
		await press('Try again');
		const late = () =>
			how === 'answers'
				? asked[0].answer(answer(333) as Record<string, unknown>)
				: asked[0].answer(FAILURE, 503);
		await late();
		shows(111, { old: true, failed: false });
		await asked[2].answer(answer(222) as Record<string, unknown>);
		shows(222, { old: false, failed: false });
	});
});

describe('what the figures leave out', () => {
	const pending = (n: number) => ({ ...none, pending: n, total: n });
	const incomplete = { ...none, incomplete: 1, total: 1 };
	const RECORD = {
		en: '1 attempt isn’t counted: 1 without a complete Slurm record.',
		'zh-TW': '有 1 次嘗試未計入，其中 1 次沒有完整的 Slurm 紀錄。'
	};
	const WAITING = {
		en: '3 attempts aren’t counted: 3 waiting for Slurm accounting.',
		'zh-TW': '有 3 次嘗試未計入，其中 3 次在等待 Slurm 資源使用紀錄。'
	};
	/** How a notice names the figure it is about: the page's own figures, and the Projects' totals. */
	const FACTS = {
		en: { both: '', gpu: 'For the GPU-hours: ', cpu: 'For the CPU-hours: ' },
		'zh-TW': { both: '', gpu: '就 GPU 小時而言：', cpu: '就 CPU 小時而言：' }
	};
	const TOTALS = {
		en: {
			both: 'In these Projects’ totals: ',
			gpu: 'In these Projects’ GPU-hours totals: ',
			cpu: 'In these Projects’ CPU-hours totals: '
		},
		'zh-TW': {
			both: '在這些專案的總計中，',
			gpu: '在這些專案的 GPU 小時總計中，',
			cpu: '在這些專案的 CPU 小時總計中，'
		}
	};
	type Said = ['both' | 'gpu' | 'cpu', typeof RECORD][];
	/** What two figures leave out of the GPU-hours and of the CPU-hours, and what is said of it. */
	const CASES: [string, (typeof none)[], (typeof none)[], Said][] = [
		['nothing', [none, none], [none, none], []],
		['attempts of the GPU-hours only', [none, incomplete], [none, none], [['gpu', RECORD]]],
		['attempts of the CPU-hours only', [none, none], [none, incomplete], [['cpu', RECORD]]],
		[
			'the same attempts of both, said once',
			[pending(1), pending(2)],
			[pending(1), pending(2)],
			[['both', WAITING]]
		],
		[
			'different attempts of each',
			[pending(1), pending(2)],
			[none, incomplete],
			[
				['gpu', WAITING],
				['cpu', RECORD]
			]
		],
		[
			'incomplete attempts of each, which may not be the same',
			[none, incomplete],
			[incomplete, none],
			[
				['gpu', RECORD],
				['cpu', RECORD]
			]
		]
	];
	afterEach(() => {
		document.documentElement.lang = 'en';
		delete document.documentElement.dataset.locales;
	});

	/** The page's sentences that say something is left out, in `lang`. */
	async function left(lang: 'en' | 'zh-TW', page: unknown, data: object) {
		document.documentElement.dataset.locales = 'en zh-TW';
		document.documentElement.lang = lang;
		const { container } = await render(page as Component<{ data: object }>, {
			data: { shell: SHELL, ...data }
		});
		await settled();
		// The innermost elements only: a notice and the box around it have the same text.
		return [...container.querySelectorAll('*')]
			.filter(
				(e) => !e.children.length && /(isn|aren)’t counted: |次嘗試未計入/.test(e.textContent!)
			)
			.map((e) => e.textContent!.trim());
	}
	const expected = (
		said: Said,
		names: Record<'both' | 'gpu' | 'cpu', string>,
		lang: 'en' | 'zh-TW'
	) => said.map(([which, text]) => names[which] + text[lang]);

	describe.each(['en', 'zh-TW'] as const)('in %s', (lang) => {
		describe.each(Object.keys(PAGES))('on the %s usage page', (name) => {
			it.each(CASES)('is %s', async (_, gpu, cpu, said) => {
				const usage = PAGES[name].answer(1) as Record<string, object>;
				const whole = {
					...figures(1),
					uncounted: sumUncounted(gpu),
					cpu_uncounted: sumUncounted(cpu)
				};
				usage[name === 'own' ? 'own' : 'total'] = whole;
				expect(await left(lang, PAGES[name].page, PAGES[name].data(usage))).toEqual(
					expected(said, FACTS[lang], lang)
				);
			});
		});

		it.each(CASES)('is, in the totals of one’s Projects, %s', async (_, gpu, cpu, said) => {
			const projects = gpu.map((uncounted, i) => ({
				id: `p${i}`,
				name: `Lab ${i}`,
				role: 'member',
				own: figures(0),
				total: { ...figures(0), uncounted, cpu_uncounted: cpu[i] }
			}));
			const usage = { ...PAGES.own.answer(1), projects };
			expect(await left(lang, OwnPage, PAGES.own.data(usage))).toEqual(
				expected(said, TOTALS[lang], lang)
			);
		});
	});
});

describe('the personal usage page’s CSV export', () => {
	const span = { from: '2026-12-01T00:00:00Z', to: '2026-12-31T00:00:00Z' };
	const monthSpan = { from: '2027-01-01T00:00:00+00:00', to: '2027-01-02T00:00:00+00:00' };
	const customSpan = { from: '2026-11-05T01:02:03+00:00', to: '2026-11-12T01:02:03+00:00' };
	const empty = () => ({ ...figures(0), attempts: 0 });
	const answerFor = (gpu: number, range = span): OwnUsage => ({
		...range,
		own: { ...figures(gpu), gpu_hours: gpu, gpu_seconds: Math.round(gpu * 3600) },
		elsewhere: empty(),
		projects: []
	});
	const richUsage: OwnUsage = {
		...span,
		own: { ...figures(111), gpu_hours: 111, gpu_seconds: 399_600, attempts: 2 },
		elsewhere: empty(),
		projects: [
			{
				id: 'p1',
				name: 'Lab, "One"',
				role: 'owner',
				own: { ...figures(4.5), gpu_hours: 4.5, gpu_seconds: 16_200, attempts: 1 },
				total: {
					...figures(999),
					gpu_hours: 999,
					gpu_seconds: 3_596_400,
					attempts: 9,
					breakdown: [
						{
							platform: { id: 'secret-id', slug: 'secret-platform', name: 'Secret Platform' },
							gpu_type: 'secret-gpu',
							gpu_hours: 777,
							gpu_seconds: 2_797_200,
							attempts: 7
						}
					]
				}
			}
		]
	};

	const COPY = {
		en: {
			exportLabel: 'Export CSV',
			custom: 'Custom',
			notBilling: 'These figures are for information only and are not a billing statement.',
			unavailable: 'Available once the figures for the range picked have loaded.',
			incomplete:
				'These figures are for the range shown before. Choose both dates, with the end on or after the start, to read and export the range picked.'
		},
		'zh-TW': {
			exportLabel: '匯出 CSV',
			custom: '自訂',
			notBilling: '這些數字僅供參考，不是帳單，也不是收費依據。',
			unavailable: '所選期間的數字載入完成後即可匯出。',
			incomplete:
				'這些數字是先前期間的資料。請選好開始與結束日期（結束日期不得早於開始日期），才能讀取並匯出所選期間。'
		}
	} as const;
	const FAILED_READ = 'These figures couldn’t be read for that range. Try again.' as const;

	let blobs: Blob[];
	let downloads: { filename: string; href: string | null }[];
	let revoked: string[];
	let created: number;

	beforeEach(() => {
		blobs = [];
		downloads = [];
		revoked = [];
		created = 0;
		vi.spyOn(URL, 'createObjectURL').mockImplementation((value) => {
			blobs.push(value as Blob);
			return `blob:test-${++created}`;
		});
		vi.spyOn(URL, 'revokeObjectURL').mockImplementation((url) => {
			revoked.push(String(url));
		});
		vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(function (
			this: HTMLAnchorElement
		) {
			downloads.push({ filename: this.download, href: this.getAttribute('href') });
		});
	});
	afterEach(() => {
		vi.restoreAllMocks();
		document.documentElement.lang = 'en';
		delete document.documentElement.dataset.locales;
	});

	async function mount(usage: OwnUsage | null, loadError: string | null = null) {
		const view = render(OwnPage as Component<{ data: object }>, {
			data: { shell: SHELL, failed: false, usage, loadError }
		});
		await settled();
		return view;
	}
	function control(container: HTMLElement, label: string): HTMLElement {
		const found = [...container.querySelectorAll<HTMLElement>('button, [role=radio]')].find(
			(element) => element.textContent?.trim() === label
		);
		expect(found).toBeDefined();
		return found!;
	}
	function exportButton(container: HTMLElement, label = 'Export CSV'): HTMLButtonElement {
		const found = [...container.querySelectorAll('button')].find(
			(button) => button.textContent?.trim() === label
		);
		expect(found).toBeDefined();
		return found as HTMLButtonElement;
	}
	async function press(container: HTMLElement, label: string) {
		control(container, label).click();
		await settled();
	}
	/** A click sent straight to the element, past the browser's own disabled-button rule. */
	async function insistClick(button: HTMLButtonElement) {
		button.dispatchEvent(new MouseEvent('click', { bubbles: true }));
		await settled();
	}
	async function download(button: HTMLButtonElement) {
		button.click();
		await settled();
		return blobs.at(-1)!.text();
	}

	it('downloads the current answer’s own figures, without asking Nest again', async () => {
		const view = await mount(richUsage);
		const button = exportButton(view.container);
		expect(button.disabled).toBe(false);
		expect(button.getAttribute('aria-description')).toBeNull();
		// The page shows the Project's total beside the caller's own figures.
		expect(view.container.textContent).toContain('999');
		expect(view.container.textContent).toContain('Lab, "One"');

		const text = await download(button);
		expect(asked).toHaveLength(0);
		expect(blobs).toHaveLength(1);
		expect(blobs[0].type).toBe('text/csv;charset=utf-8');
		expect(text).toBe(ownUsageCsv(richUsage));
		expect(text).toContain('"Lab, ""One"""');
		expect(text).not.toContain('999');
		expect(text).not.toContain('secret-platform');
		expect(text).not.toContain('secret-gpu');
		expect(downloads).toEqual([
			{ filename: 'nest-usage-own-2026-12-01-2026-12-31.csv', href: 'blob:test-1' }
		]);
		await new Promise((resolve) => setTimeout(resolve, 0));
		expect(revoked).toEqual(['blob:test-1']);
	});

	it('is disabled while another range is read, and exports only its own answer', async () => {
		const view = await mount(answerFor(111, span));
		const button = exportButton(view.container);
		await press(view.container, 'This month');
		expect(asked).toHaveLength(1);
		expect(button.disabled).toBe(true);
		expect(button.getAttribute('aria-description')).toBe(COPY.en.unavailable);
		expect(view.container.textContent).toContain(OLD);
		await insistClick(button);
		expect(blobs).toEqual([]);
		expect(downloads).toEqual([]);

		const monthUsage = answerFor(222, monthSpan);
		await asked[0].answer(monthUsage as unknown as Record<string, unknown>);
		expect(button.disabled).toBe(false);
		expect(button.getAttribute('aria-description')).toBeNull();
		const text = await download(button);
		expect(text).toBe(ownUsageCsv(monthUsage));
		expect(text).toContain(monthSpan.from);
		expect(text).not.toContain(span.from);
		expect(asked).toHaveLength(1);
	});

	it('is disabled after a failed read and exports only the answer of a retry', async () => {
		const view = await mount(answerFor(111, span));
		const button = exportButton(view.container);
		await press(view.container, 'This month');
		expect(asked).toHaveLength(1);
		await asked[0].answer(FAILURE, 503);
		expect(button.disabled).toBe(true);
		expect(button.getAttribute('aria-description')).toBe(COPY.en.unavailable);
		expect(view.container.textContent).toContain(FAILED_READ);
		await insistClick(button);
		expect(blobs).toEqual([]);

		await press(view.container, 'Try again');
		expect(asked).toHaveLength(2);
		expect(asked[1].path).toBe(asked[0].path);
		expect(button.disabled).toBe(true);
		await insistClick(button);
		expect(blobs).toEqual([]);

		const retried = answerFor(333, monthSpan);
		await asked[1].answer(retried as unknown as Record<string, unknown>);
		expect(button.disabled).toBe(false);
		const text = await download(button);
		expect(text).toBe(ownUsageCsv(retried));
		expect(text).not.toContain(span.from);
		expect(asked).toHaveLength(2);
	});

	it('never exports a stale earlier range when the range shown is picked back', async () => {
		const view = await mount(answerFor(111, span));
		const button = exportButton(view.container);
		await press(view.container, 'This month');
		expect(asked).toHaveLength(1);
		const monthUsage = answerFor(222, monthSpan);
		await asked[0].answer(monthUsage as unknown as Record<string, unknown>);
		expect(button.disabled).toBe(false);

		// Custom dates start a read of their own; until it answers the old answer is shown and
		// cannot be exported.
		await press(view.container, 'Custom');
		expect(asked).toHaveLength(2);
		expect(asked[1].path).toMatch(/^\/api\/usage\?from=\d{4}-\d{2}-\d{2}&to=\d{4}-\d{2}-\d{2}$/);
		expect(button.disabled).toBe(true);
		await insistClick(button);
		expect(blobs).toEqual([]);

		// Back to This month, whose answer is already shown: no new read, export is current.
		await press(view.container, 'This month');
		expect(asked).toHaveLength(2);
		expect(button.disabled).toBe(false);
		expect(await download(button)).toBe(ownUsageCsv(monthUsage));

		// The custom read answers late: it is for another range and changes nothing.
		await asked[1].answer(answerFor(333, customSpan) as unknown as Record<string, unknown>);
		expect(button.disabled).toBe(false);
		expect(view.container.textContent).not.toContain('333');
		expect(await download(button)).toBe(ownUsageCsv(monthUsage));
		expect(asked).toHaveLength(2);
	});

	it('disables export for incomplete custom dates and explains why', async () => {
		const view = await mount(answerFor(111, span));
		const button = exportButton(view.container);
		await press(view.container, 'Custom');
		expect(asked).toHaveLength(1);
		expect(button.disabled).toBe(true);
		const dates = [...view.container.querySelectorAll<HTMLInputElement>('input[type=date]')];
		expect(dates).toHaveLength(2);
		const start = dates[0].value;
		expect(start).not.toBe('');
		expect(dates[1].value).not.toBe('');

		dates[0].value = '';
		dates[0].dispatchEvent(new Event('input', { bubbles: true }));
		await settled();
		expect(button.disabled).toBe(true);
		expect(view.container.textContent).toContain(COPY.en.incomplete);
		expect(button.getAttribute('aria-description')).toBe(COPY.en.unavailable);
		expect(asked).toHaveLength(1);
		await insistClick(button);
		expect(blobs).toEqual([]);

		// Dates in order again: the previous pending read is dropped and the range is read anew.
		dates[0].value = start;
		dates[0].dispatchEvent(new Event('input', { bubbles: true }));
		await settled();
		expect(view.container.textContent).not.toContain(COPY.en.incomplete);
		expect(asked).toHaveLength(2);
		expect(button.disabled).toBe(true);
		await insistClick(button);
		expect(blobs).toEqual([]);

		const customUsage = answerFor(444, customSpan);
		await asked[1].answer(customUsage as unknown as Record<string, unknown>);
		expect(button.disabled).toBe(false);
		expect(await download(button)).toBe(ownUsageCsv(customUsage));
	});

	it('exports an empty range as a single total row of zeros', async () => {
		const emptyUsage: OwnUsage = { ...span, own: empty(), elsewhere: empty(), projects: [] };
		const view = await mount(emptyUsage);
		const button = exportButton(view.container);
		expect(button.disabled).toBe(false);
		const text = await download(button);
		expect(text).toBe(ownUsageCsv(emptyUsage));
		const rows = text.split('\r\n');
		expect(rows).toHaveLength(3);
		expect(rows[1]).toMatch(/^[^,]+,[^,]+,total,,,,,,0,0,0,0,0,0,0,0,0,0,0,0,0,0$/);
	});

	it('stays disabled, with an explanation, when the load failed and no figures are shown', async () => {
		const loadError = 'Nest sent a usage answer this Console can’t read.';
		const view = await mount(null, loadError);
		const button = exportButton(view.container);
		expect(button.disabled).toBe(true);
		expect(button.getAttribute('aria-description')).toBe(COPY.en.unavailable);
		expect(view.container.textContent).toContain(loadError);
		expect(asked).toHaveLength(0);
		await insistClick(button);
		expect(blobs).toEqual([]);
		expect(downloads).toEqual([]);
	});

	it.each(['en', 'zh-TW'] as const)('writes its labels and explanations in %s', async (lang) => {
		document.documentElement.dataset.locales = 'en zh-TW';
		document.documentElement.lang = lang;
		const copy = COPY[lang];
		const view = await mount(answerFor(111, span));
		const button = exportButton(view.container, copy.exportLabel);
		expect(button.disabled).toBe(false);
		expect(view.container.textContent).toContain(copy.notBilling);

		await press(view.container, copy.custom);
		expect(button.disabled).toBe(true);
		expect(button.getAttribute('aria-description')).toBe(copy.unavailable);
		await insistClick(button);
		expect(blobs).toEqual([]);

		const dates = [...view.container.querySelectorAll<HTMLInputElement>('input[type=date]')];
		dates[0].value = '';
		dates[0].dispatchEvent(new Event('input', { bubbles: true }));
		await settled();
		expect(button.disabled).toBe(true);
		expect(view.container.textContent).toContain(copy.incomplete);
		expect(button.getAttribute('aria-description')).toBe(copy.unavailable);
		await insistClick(button);
		expect(blobs).toEqual([]);
	});
});
