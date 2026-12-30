import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { render } from 'vitest-browser-svelte';
import type { Component } from 'svelte';
import { holdRequests, settled, type Asked } from '../../test-stubs/requests.ts';
import AdminPage from '../admin/usage/+page.svelte';
import ProjectPage from '../projects/[id]/usage/+page.svelte';
import OwnPage from './+page.svelte';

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

describe('what the totals of one’s Projects leave out', () => {
	const pending = (n: number) => ({ ...none, pending: n, total: n });
	const incomplete = { ...none, incomplete: 1, total: 1 };
	const GPU = 'In these Projects’ totals: ';
	const CPU = 'In these Projects’ CPU-hours totals: ';
	const RECORD = '1 attempt isn’t counted: 1 without a complete Slurm record.';
	const WAITING = '3 attempts aren’t counted: 3 waiting for Slurm accounting.';

	it.each([
		['nothing', [none, none], [none, none], []],
		['attempts of the CPU-hours only', [none, none], [none, incomplete], [CPU + RECORD]],
		[
			'the same attempts of both, said once',
			[pending(1), pending(2)],
			[pending(1), pending(2)],
			[GPU + WAITING]
		],
		[
			'different attempts of each',
			[pending(1), pending(2)],
			[none, incomplete],
			[GPU + WAITING, CPU + RECORD]
		]
	])('names %s', async (_, gpu, cpu, said) => {
		const projects = gpu.map((uncounted, i) => ({
			id: `p${i}`,
			name: `Lab ${i}`,
			role: 'member',
			own: figures(0),
			total: { ...figures(0), uncounted, cpu_uncounted: cpu[i] }
		}));
		const usage = { ...PAGES.own.answer(1), projects };
		const view = render(OwnPage as unknown as Component<{ data: object }>, {
			data: { shell: SHELL, ...PAGES.own.data(usage) }
		});
		await settled();
		const lines = [...view.container.querySelectorAll('p')].map((p) => p.textContent!.trim());
		expect(lines.filter((l) => l.startsWith('In these'))).toEqual(said);
	});
});
