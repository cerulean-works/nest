import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { render } from 'vitest-browser-svelte';
import { page as appPage } from '$app/state';
import ExecutionPage from '../../../../../test-stubs/ExecutionPage.svelte';
import { holdRequests, settled, type Asked } from '../../../../../test-stubs/requests.ts';
import Page from './+page.svelte';
import type { PageProps } from './$types';

type Data = PageProps['data'];

/** Reading the page again, as a change does when it is done: a test may hold it. */
const navigation = vi.hoisted(() => ({ reload: async () => {} }));
vi.mock('$app/navigation', () => ({
	invalidate: async () => {},
	invalidateAll: () => navigation.reload(),
	goto: async () => {}
}));

const FIRST = '1'.repeat(32);
const SECOND = '2'.repeat(32);

/** A run whose three logs the caller may read. */
const detail = (eid: string, state = 'SUCCEEDED') => ({
	execution: {
		execution_id: eid,
		kind: 'execution',
		detached: true,
		state,
		stage: '',
		terminal: state !== 'RUNNING',
		slurm_job_id: 7,
		error_kind: null,
		error_message: null,
		cancel_requested: false,
		created_at: '2026-12-01T00:00:00Z',
		submitted_at: null,
		finished_at: null,
		updated_at: null,
		resources: {},
		function: null,
		python_version: null,
		owner: null,
		mine: true,
		attempt: 1,
		matched_attempt: 0,
		acknowledgement: '',
		evidence: 'registry',
		slurm_state: null,
		exit_code: null,
		exit_signal: null,
		outcome: 'returned',
		package_download: null
	},
	attempts: [
		{
			attempt: 1,
			state,
			stage: '',
			slurm_job_id: 7,
			slurm_state: null,
			error_kind: null,
			error_message: null,
			created_at: null,
			sbatch_started_at: null,
			submitted_at: null,
			finished_at: null,
			cancel_requested_at: null,
			cancel_signalled_at: null,
			nodes: [],
			environment_digest: null,
			runtime_digest: null,
			source_digest: null,
			worker_protocol: 8,
			function: null,
			python_version: null,
			resources: {},
			environment_build: {
				source: 'build',
				state: 'succeeded',
				slurm_job_id: 6,
				environment_id: 'e1',
				queued_at: null,
				started_at: null,
				finished_at: null,
				failure_reason: null
			},
			accounting: null,
			package_download: null,
			rebuild_notice: null
		}
	],
	permissions: {
		read_output: true,
		read_worker_log: true,
		cancel: state === 'RUNNING',
		build_log: true,
		platform_logs_refused: null
	},
	output: { log: 'available', separated: true, distributed: false, result: 'none' }
});

const log = (text: string) => ({
	status: 'available',
	stream: 'output',
	rank: null,
	text,
	offset: 0,
	size: text.length,
	truncated: false,
	limit: 1000,
	state: 'SUCCEEDED',
	terminal: true,
	slurm_job_id: 7
});

const opened = (eid: string, state?: string): Data =>
	({
		shell: {
			session: { user_id: 'u1', display_name: 'Ada', email: null },
			projects: [{ id: 'p1', name: 'Lab', role: 'member' }],
			invitations: 0,
			admin: true
		},
		id: 'p1',
		eid,
		detail: { ok: true, value: detail(eid, state) },
		unavailable: false
	}) as unknown as Data;

/** The log reads made, by the log each asks for. */
type Which = 'output' | 'worker' | 'build';
const ROUTE: Record<Which, string> = {
	output: '/logs?stream=output',
	worker: '/logs?stream=worker',
	build: '/build-log'
};
const TAB: Record<Which, string> = {
	output: 'Output',
	worker: 'Worker log',
	build: 'Environment build log'
};

let asked: Asked[];
const of = (which: Which) => asked.filter((a) => a.path.endsWith(ROUTE[which]));
/** The reads of the run itself. */
const runs = () => asked.filter((a) => /executions\/\d{32}$/.test(a.path));

async function open(eid: string, state?: string) {
	const view = render(Page, { data: opened(eid, state) } as PageProps);
	await settled();
	const button = (name: string) =>
		[...document.querySelectorAll('button')].filter((b) => b.textContent?.trim() === name).at(-1)!;
	return {
		view,
		text: () => view.container.textContent ?? '',
		refreshing: () => button('Refresh').disabled,
		async press(name: string) {
			button(name).click();
			await settled();
		},
		async tab(which: Which) {
			const tab = [...view.container.querySelectorAll<HTMLElement>('[role=tab]')].find(
				(t) => t.textContent?.trim() === TAB[which]
			)!;
			tab.focus();
			tab.click();
			await settled();
		}
	};
}

/** What the page copies; null when it offers nothing to copy. Once used, the button says so. */
async function copied(page: Awaited<ReturnType<typeof open>>) {
	const button = page.view.container.querySelector<HTMLButtonElement>(
		'button:is([aria-label="Copy log"], [aria-label="Copied"])'
	);
	if (!button) return null;
	const write = vi.spyOn(navigator.clipboard, 'writeText').mockResolvedValue();
	button.click();
	await settled();
	const text = write.mock.lastCall?.[0] ?? null;
	write.mockRestore();
	return text;
}

/** Cancels the run of `page`; its state is only read again when `reloaded` is called. */
async function cancelHeld(page: Awaited<ReturnType<typeof open>>) {
	let done!: () => void;
	navigation.reload = () => new Promise<void>((resolve) => (done = resolve));
	await page.press('Cancel run');
	await page.press('Cancel run');
	await asked.find((a) => a.method === 'POST')!.answer({ outcome: 'CANCELLED' });
	return async () => {
		await page.view.rerender({ data: opened(FIRST, 'CANCELLED') } as PageProps);
		done();
		await settled();
	};
}

const FAILURE = { error: 'x', reason: 'x', message: 'the older failure' };

beforeEach(() => {
	asked = holdRequests();
});
afterEach(() => {
	vi.unstubAllGlobals();
	navigation.reload = async () => {};
});

describe.each(['output', 'worker', 'build'] as const)('the %s log: an older read', (which) => {
	/** The page with a read of the log still on its way, and a newer one that a refresh began. */
	async function twice() {
		const page = await open(FIRST);
		if (which !== 'output') await page.tab(which);
		expect(of(which)).toHaveLength(1);
		await page.press('Refresh');
		await runs()[0].answer(detail(FIRST));
		expect(of(which)).toHaveLength(2);
		return page;
	}

	it('never replaces the text of a newer one', async () => {
		const page = await twice();
		await of(which)[1].answer(log('the newer text'));
		expect(page.text()).toContain('the newer text');
		await of(which)[0].answer(log('the older text'));
		expect(page.text()).toContain('the newer text');
		expect(page.text()).not.toContain('the older text');
	});

	it('shows no failure over the text of a newer one', async () => {
		const page = await twice();
		await of(which)[1].answer(log('the newer text'));
		await of(which)[0].answer({ error: 'x', reason: 'x', message: 'the older failure' }, 503);
		expect(page.text()).toContain('the newer text');
		expect(page.text()).not.toContain('the older failure');
	});

	it('does not take the failure of a newer one away', async () => {
		const page = await twice();
		await of(which)[1].answer({ error: 'x', reason: 'x', message: 'the newer failure' }, 503);
		expect(page.text()).toContain('the newer failure');
		await of(which)[0].answer(log('the older text'));
		expect(page.text()).toContain('the newer failure');
	});

	it.each(['answers', 'fails'])(
		'leaves a newer one reading, and starts no third, when it %s first',
		async (how) => {
			const page = await twice();
			if (how === 'answers') await of(which)[0].answer(log('the older text'));
			else await of(which)[0].answer({ error: 'x', reason: 'x', message: 'older failure' }, 503);
			expect(page.text()).toMatch(/Reading the (output|worker log|build log)…/);
			expect(page.text()).not.toMatch(/older (text|failure)/);
			expect(page.refreshing()).toBe(true);
			expect(of(which)).toHaveLength(2);
			await of(which)[1].answer(log('the newer text'));
			expect(page.text()).toContain('the newer text');
			// With the build log on show, the refresh reads the output after it.
			if (which === 'build') await of('output').at(-1)!.answer(log('printed'));
			expect(page.refreshing()).toBe(false);
			expect(of(which)).toHaveLength(2);
		}
	);

	it('changes nothing in the run opened after it', async () => {
		const page = await open(FIRST);
		if (which !== 'output') await page.tab(which);
		page.view.unmount();
		const next = await open(SECOND);
		if (which !== 'output') await next.tab(which);
		await of(which)[1].answer(log('of the second run'));
		await of(which)[0].answer(log('of the first run'));
		expect(next.text()).toContain('of the second run');
		expect(next.text()).not.toContain('of the first run');
	});
});

describe('reads of different logs', () => {
	const ORDERS = [
		['output', 'worker', 'build'],
		['build', 'worker', 'output']
	] as const;
	it.each(ORDERS)('do not make each other out of date (%s, %s, %s)', async (...order) => {
		const page = await open(FIRST);
		await page.tab('worker');
		await page.tab('build');
		for (const which of order) await of(which)[0].answer(log(`text of the ${which} log`));
		for (const which of ['build', 'worker', 'output'] as const) {
			await page.tab(which);
			expect(page.text()).toContain(`text of the ${which} log`);
			expect(of(which)).toHaveLength(1);
		}
	});
});

describe('a log that a refresh cleared', () => {
	/** Output on show and refreshed, with a read of the worker log still on its way. */
	async function cleared() {
		const page = await open(FIRST);
		await of('output')[0].answer(log('printed'));
		await page.tab('worker');
		await page.tab('output');
		expect(of('worker')).toHaveLength(1);
		await page.press('Refresh');
		await runs()[0].answer(detail(FIRST));
		await of('output')[1].answer(log('printed'));
		return page;
	}

	it.each(['answers', 'fails'])('stays cleared when the older read %s', async (how) => {
		const page = await cleared();
		if (how === 'answers') await of('worker')[0].answer(log('the older text'));
		else await of('worker')[0].answer({ error: 'x', reason: 'x', message: 'older failure' }, 503);
		await page.tab('worker');
		// Read again now that it is shown.
		expect(page.text()).toContain('Reading the worker log…');
		expect(of('worker')).toHaveLength(2);
		await of('worker')[1].answer(log('the newer text'));
		expect(page.text()).toContain('the newer text');
	});

	it('can be read again at once, while the older read is still on its way', async () => {
		const page = await cleared();
		await page.tab('worker');
		expect(of('worker')).toHaveLength(2);
		await of('worker')[0].answer(log('the older text'));
		expect(page.text()).toContain('Reading the worker log…');
		await of('worker')[1].answer(log('the newer text'));
		expect(page.text()).toContain('the newer text');
		expect(of('worker')).toHaveLength(2);
	});
});

describe('access lost during a refresh', () => {
	it.each(['output', 'build'] as const)(
		'clears every log, with the %s log on show, and no older read brings one back',
		async (on) => {
			const page = await open(FIRST);
			await page.tab('worker');
			await page.tab('build');
			await page.tab(on);
			await page.press('Refresh');
			const older = [...of('output'), ...of('worker'), ...of('build')];
			expect(older).toHaveLength(3);
			await runs()[0].answer({ error: 'not_found' }, 404);
			// The page still has the run it was opened with here, so the log on show is asked for anew.
			expect(of(on)).toHaveLength(2);
			for (const read of older) await read.answer(log('the older text'));
			for (const which of ['build', 'worker', 'output'] as const) {
				await page.tab(which);
				expect(page.text()).not.toContain('the older text');
				expect(of(which)).toHaveLength(2);
			}
		}
	);
});

describe('the failure of an earlier build log read', () => {
	it('is not kept when access is lost during a refresh', async () => {
		const page = await open(FIRST);
		await page.tab('build');
		await of('build')[0].answer({ error: 'x', reason: 'x', message: 'older failure' }, 503);
		expect(page.text()).toContain('older failure');
		await page.press('Refresh');
		await runs()[0].answer({ error: 'not_found' }, 404);
		expect(page.text()).not.toContain('older failure');
		expect(of('build')).toHaveLength(2);
	});
});

describe('a cancellation whose answer is lost', () => {
	it('leaves the page as it was, and the next refresh shows the new state and log', async () => {
		const page = await open(FIRST, 'RUNNING');
		await of('output')[0].answer(log('before'));
		const summary = () =>
			page.view.container.querySelector('[aria-label="Execution summary"]')!.textContent;
		// A refresh is on its way when the run is cancelled.
		await page.press('Refresh');
		await page.press('Cancel run');
		await page.press('Cancel run');
		await asked.find((a) => a.method === 'POST')!.lose();
		expect(document.body.textContent).toContain('Nest couldn’t be reached');
		expect(summary()).toContain('Running');
		expect(page.text()).toContain('before');
		await runs()[0].answer(detail(FIRST, 'RUNNING'));
		await of('output')[1].answer(log('before'));
		expect(page.refreshing()).toBe(false);
		await page.press('Refresh');
		await runs()[1].answer(detail(FIRST, 'CANCELLED'));
		await of('output')[2].answer(log('the last lines'));
		expect(summary()).toContain('Cancelled');
		expect(page.text()).toContain('the last lines');
	});
});

describe('a refresh of the run', () => {
	/** A running run that was cancelled, with a refresh from before still on its way. */
	async function cancelled() {
		const page = await open(FIRST, 'RUNNING');
		await of('output')[0].answer(log('printed'));
		await page.press('Refresh');
		await page.press('Cancel run');
		await page.press('Cancel run');
		await asked.find((a) => a.method === 'POST')!.answer({ outcome: 'CANCELLED' });
		await page.view.rerender({ data: opened(FIRST, 'CANCELLED') } as PageProps);
		await settled();
		return {
			...page,
			summary: () =>
				page.view.container.querySelector('[aria-label="Execution summary"]')!.textContent
		};
	}

	it.each(['answers', 'fails'])(
		'that began before the run was cancelled changes nothing when it %s',
		async (how) => {
			const page = await cancelled();
			expect(page.summary()).toContain('Cancelled');
			if (how === 'answers') await runs()[0].answer(detail(FIRST, 'RUNNING'));
			else await runs()[0].answer({ error: 'x', reason: 'x', message: 'older failure' }, 503);
			expect(page.summary()).toContain('Cancelled');
			expect(page.summary()).not.toContain('Running');
			expect(page.text()).not.toContain('older failure');
			// Nor does it go on to read the logs: the one read since is the cancellation's own.
			expect(of('output')).toHaveLength(2);
		}
	);

	it('that ended before the run was cancelled does not hide its new state', async () => {
		const page = await open(FIRST, 'RUNNING');
		await of('output')[0].answer(log('printed'));
		await page.press('Refresh');
		await runs()[0].answer(detail(FIRST, 'RUNNING'));
		await of('output')[1].answer(log('printed'));
		await (
			await cancelHeld(page)
		)();
		const summary = page.view.container.querySelector('[aria-label="Execution summary"]')!;
		expect(summary.textContent).toContain('Cancelled');
		expect(summary.textContent).not.toContain('Running');
	});

	it('can be made again at once after the run was cancelled', async () => {
		const page = await cancelled();
		expect(page.refreshing()).toBe(false);
		await page.press('Refresh');
		expect(runs()).toHaveLength(2);
		await runs()[0].answer(detail(FIRST, 'RUNNING'));
		expect(page.refreshing()).toBe(true);
		await runs()[1].answer(detail(FIRST, 'CANCELLED'));
		await of('output')[2].answer(log('printed'));
		expect(page.refreshing()).toBe(false);
	});

	it.each(['output', 'build'] as const)(
		'reads no log after a cancellation once the page is left with the %s log on show',
		async (which) => {
			const page = await open(FIRST, 'RUNNING');
			await of('output')[0].answer(log('printed'));
			await page.tab('build');
			await of('build')[0].answer(log('built'));
			await page.tab(which);
			await page.press('Cancel run');
			await page.press('Cancel run');
			page.view.unmount();
			await asked.find((a) => a.method === 'POST')!.answer({ outcome: 'CANCELLED' });
			expect(of('output')).toHaveLength(1);
			expect(of('build')).toHaveLength(1);
		}
	);

	it('reads no further log once the page is left', async () => {
		const page = await open(FIRST);
		await of('output')[0].answer(log('printed'));
		await page.tab('build');
		await of('build')[0].answer(log('built'));
		await page.press('Refresh');
		await runs()[0].answer(detail(FIRST));
		expect(of('build')).toHaveLength(2);
		page.view.unmount();
		await of('build')[1].answer(log('built'));
		expect(of('output')).toHaveLength(1);
	});
});

describe.each(['output', 'worker', 'build'] as const)(
	'the %s log of a run that was cancelled',
	(which) => {
		it.each(['answers', 'fails'])(
			'is read again once the page has the new state; a read from before changes nothing when it %s',
			async (how) => {
				const page = await open(FIRST, 'RUNNING');
				await of('output')[0].answer(log('before'));
				if (which !== 'output') {
					await page.tab(which);
					await of(which)[0].answer(log('before'));
				}
				// The refresh has the run, still running, and waits for its log.
				await page.press('Refresh');
				await runs()[0].answer(detail(FIRST, 'RUNNING'));
				expect(of(which)).toHaveLength(2);
				let reloaded!: () => void;
				navigation.reload = () => new Promise<void>((resolve) => (reloaded = resolve));
				await page.press('Cancel run');
				await page.press('Cancel run');
				await asked.find((a) => a.method === 'POST')!.answer({ outcome: 'CANCELLED' });
				expect(of(which)).toHaveLength(2);
				await page.view.rerender({ data: opened(FIRST, 'CANCELLED') } as PageProps);
				reloaded();
				await settled();
				expect(of(which)).toHaveLength(3);
				if (how === 'answers') await of(which)[1].answer(log('the older text'));
				else await of(which)[1].answer({ error: 'x', reason: 'x', message: 'older failure' }, 503);
				expect(page.text()).not.toMatch(/older (text|failure)/);
				await of(which)[2].answer(log('the newer text'));
				expect(page.text()).toContain('the newer text');
				expect(of(which)).toHaveLength(3);
			}
		);
	}
);

describe('the build log on show, when the run is cancelled while a refresh reads the output', () => {
	it('is read again too', async () => {
		const page = await open(FIRST, 'RUNNING');
		await of('output')[0].answer(log('printed'));
		await page.tab('build');
		await of('build')[0].answer(log('before'));
		await page.press('Refresh');
		await runs()[0].answer(detail(FIRST, 'RUNNING'));
		await of('build')[1].answer(log('before'));
		expect(of('output')).toHaveLength(2);
		await page.press('Cancel run');
		await page.press('Cancel run');
		await asked.find((a) => a.method === 'POST')!.answer({ outcome: 'CANCELLED' });
		await of('output')[1].answer(log('the older text'));
		expect(of('build')).toHaveLength(3);
		await of('build')[2].answer(log('after'));
		expect(page.text()).toContain('after');
		await of('output')[2].answer(log('the newer text'));
		await page.tab('output');
		expect(page.text()).toContain('the newer text');
	});
});

describe('a log not on show when the run is cancelled', () => {
	it.each(['worker', 'build'] as const)(
		'is read again when the %s log is next shown',
		async (which) => {
			const page = await open(FIRST, 'RUNNING');
			await of('output')[0].answer(log('printed'));
			await page.tab(which);
			await of(which)[0].answer(log('before'));
			await page.tab('output');
			await page.press('Cancel run');
			await page.press('Cancel run');
			await asked.find((a) => a.method === 'POST')!.answer({ outcome: 'CANCELLED' });
			await page.tab(which);
			expect(of(which)).toHaveLength(2);
			await of(which)[1].answer(log('after'));
			expect(page.text()).toContain('after');
		}
	);
});

describe('a read that never ends', () => {
	beforeEach(() => {
		vi.useFakeTimers({
			toFake: ['setTimeout', 'clearTimeout', 'setInterval', 'clearInterval', 'Date']
		});
	});
	afterEach(() => void vi.useRealTimers());

	/** Lets `ms` pass on the test's own clock. */
	async function pass(ms: number) {
		vi.advanceTimersByTime(ms);
		await settled();
	}

	it.each(['run', 'output', 'build'] as const)(
		'of the %s gives up, and the run is polled again',
		async (which) => {
			const page = await open(FIRST, 'RUNNING');
			await of('output')[0].answer(log('printed'));
			if (which === 'build') {
				await page.tab('build');
				await of('build')[0].answer(log('built'));
			}
			await page.press('Refresh');
			if (which !== 'run') await runs()[0].answer(detail(FIRST, 'RUNNING'));
			await pass(119_999);
			expect(page.refreshing()).toBe(true);
			expect(runs()).toHaveLength(1);
			await pass(1);
			expect(page.text()).toContain('Nest couldn’t be reached');
			// After a run or a build log that couldn't be read, the output is still read.
			if (which !== 'output') await of('output').at(-1)!.answer(log('printed'));
			expect(page.refreshing()).toBe(false);
			await pass(10_000);
			expect(runs()).toHaveLength(2);
			// Another client cancelled it meanwhile: the poll sees that.
			await runs()[1].answer(detail(FIRST, 'CANCELLED'));
			expect(page.text()).toContain('Cancelled');
		}
	);

	it('after a cancellation leaves nothing from before it, on show or to copy', async () => {
		const page = await open(FIRST, 'RUNNING');
		// The first read of the output is still on its way, with the build log on show.
		await page.tab('build');
		await of('build')[0].answer(log('built before'));
		expect(await copied(page)).toBe('built before');
		const reloaded = await cancelHeld(page);
		await reloaded();
		await of('output')[0].answer(log('printed before'));
		expect(await copied(page)).toBeNull();
		await page.tab('output');
		expect(await copied(page)).toBeNull();
		await pass(120_000);
		for (const which of ['output', 'build'] as const) {
			await page.tab(which);
			expect(of(which)).toHaveLength(2);
			expect(page.text()).toContain('Nest couldn’t be reached');
			expect(page.text()).not.toMatch(/(built|printed) before/);
			expect(await copied(page)).toBeNull();
		}
	});

	it.each(['output', 'worker', 'build'] as const)(
		'leaves the page usable when a poll reads the %s log while a cancelled run is read again',
		async (which) => {
			const page = await open(FIRST, 'RUNNING');
			await of('output')[0].answer(log('printed'));
			if (which !== 'output') {
				await page.tab(which);
				await of(which)[0].answer(log('the older text'));
			}
			const reloaded = await cancelHeld(page);
			await pass(10_000);
			await runs()[0].answer(detail(FIRST, 'RUNNING'));
			expect(of(which)).toHaveLength(2);
			await reloaded();
			expect(of(which)).toHaveLength(3);
			await of(which)[1].answer(log('the older text'));
			// With the build log on show, the poll goes on to the output.
			if (which === 'build') await of('output').at(-1)!.answer(log('printed'));
			expect(page.refreshing()).toBe(false);
			expect(page.text()).not.toContain('the older text');
			expect(await copied(page)).toBeNull();
			await of(which)[2].answer(log('the newer text'));
			expect(page.text()).toContain('the newer text');
			expect(await copied(page)).toBe('the newer text');
		}
	);
});

describe.each(['cancel', 'refresh'] as const)('another log opened during a %s', (how) => {
	/** A running run with the log of `on` on show, both logs read, and then the action begun. */
	async function begun(on: 'output' | 'build') {
		const page = await open(FIRST, 'RUNNING');
		await of('output')[0].answer(log('output before'));
		await page.tab('build');
		await of('build')[0].answer(log('build before'));
		await page.tab(on);
		if (how === 'cancel') {
			await page.press('Cancel run');
			await page.press('Cancel run');
			await asked.find((a) => a.method === 'POST')!.answer({ outcome: 'CANCELLED' });
		} else {
			await page.press('Refresh');
			await runs()[0].answer(detail(FIRST, 'RUNNING'));
		}
		return page;
	}

	it('leaves no older build log when the reader goes to the output and back', async () => {
		const page = await begun('build');
		await page.tab('output');
		// Whichever of the two is read first.
		for (let i = 1; i < asked.length; i++) {
			if (asked[i] === of('output')[1]) await asked[i].answer(log('output after'));
			if (asked[i] === of('build')[1]) await asked[i].answer(log('build after'));
		}
		expect(page.text()).toContain('output after');
		await page.tab('build');
		expect(of('build')).toHaveLength(2);
		expect(page.text()).toContain('build after');
		expect(page.text()).not.toContain('build before');
	});

	it('leaves no older output when the reader goes to the build log and back', async () => {
		const page = await begun('output');
		expect(of('output')).toHaveLength(2);
		await page.tab('build');
		// Cleared, so opening it reads it at once, beside the output.
		expect(of('build')).toHaveLength(2);
		await of('build')[1].answer(log('build after'));
		expect(page.text()).toContain('build after');
		await of('output')[1].answer(log('output after'));
		await page.tab('output');
		expect(page.text()).toContain('output after');
		expect(of('output')).toHaveLength(2);
		expect(of('build')).toHaveLength(2);
	});
});

describe('the cancel dialog', () => {
	it('closes while the log is still being read', async () => {
		const page = await open(FIRST, 'RUNNING');
		await of('output')[0].answer(log('printed'));
		await page.press('Cancel run');
		expect(document.querySelector('[role=alertdialog]')).not.toBeNull();
		await page.press('Cancel run');
		await asked.find((a) => a.method === 'POST')!.answer({ outcome: 'CANCELLED' });
		expect(of('output')).toHaveLength(2);
		await expect.poll(() => document.querySelector('[role=alertdialog]')).toBeNull();
	});
});

describe.each(['output', 'worker', 'build'] as const)(
	'the %s log on show when the run is cancelled',
	(which) => {
		it.each(['answered', 'failed', 'is still on its way'])(
			'is read again when its first read %s',
			async (how) => {
				const page = await open(FIRST, 'RUNNING');
				if (which !== 'output') await page.tab(which);
				const first = of(which)[0];
				if (how === 'answered') await first.answer(log('the older text'));
				if (how === 'failed') {
					await first.answer(FAILURE, 503);
					expect(page.text()).toContain('the older failure');
				}
				const reloaded = await cancelHeld(page);
				expect(of(which)).toHaveLength(1);
				await reloaded();
				expect(of(which)).toHaveLength(2);
				expect(page.text()).toContain('Reading');
				if (how === 'is still on its way') await first.answer(log('the older text'));
				expect(page.text()).not.toContain('the older');
				expect(await copied(page)).toBeNull();
				await of(which)[1].answer(log('the newer text'));
				expect(page.text()).toContain('the newer text');
				expect(await copied(page)).toBe('the newer text');
				expect(of(which)).toHaveLength(2);
			}
		);

		it('is not read when the page is left before the run is read again', async () => {
			const page = await open(FIRST, 'RUNNING');
			if (which !== 'output') await page.tab(which);
			await of(which)[0].answer(log('printed'));
			let done!: () => void;
			navigation.reload = () => new Promise<void>((resolve) => (done = resolve));
			await page.press('Cancel run');
			await page.press('Cancel run');
			await asked.find((a) => a.method === 'POST')!.answer({ outcome: 'CANCELLED' });
			const before = asked.length;
			page.view.unmount();
			done();
			await settled();
			expect(asked).toHaveLength(before);
		});
	}
);

describe('the text that Copy gives', () => {
	const failure = { error: 'x', reason: 'x', message: 'the newer failure' };

	it.each(['output', 'worker', 'build'] as const)(
		'is not an older %s log beside the failure of a newer read',
		async (which) => {
			const page = await open(FIRST, 'RUNNING');
			await of('output')[0].answer(log('before'));
			if (which !== 'output') {
				await page.tab(which);
				await of(which)[0].answer(log('before'));
			}
			expect(await copied(page)).toBe('before');
			await page.press('Refresh');
			await runs()[0].answer(detail(FIRST, 'RUNNING'));
			await of(which)[1].answer(failure, 503);
			expect(page.text()).toContain('the newer failure');
			expect(await copied(page)).toBeNull();
			// Another log is on show: its own failure alone decides.
			if (which !== 'output') {
				await page.tab('output');
				await of('output').at(-1)!.answer(log('output'));
				expect(await copied(page)).toBe('output');
				await page.tab(which);
				expect(await copied(page)).toBeNull();
			}
			// The next read that ends well can be copied again.
			await page.press('Refresh');
			await runs()[1].answer(detail(FIRST, 'RUNNING'));
			await of(which).at(-1)!.answer(log('after'));
			expect(await copied(page)).toBe('after');
		}
	);

	it.each([
		[
			'build',
			'a cache hit',
			(d: ReturnType<typeof detail>) =>
				Object.assign(d.attempts[0].environment_build, { source: 'cache_hit' }),
			'(cache hit)'
		],
		[
			'build',
			'no build',
			(d: ReturnType<typeof detail>) => Object.assign(d.attempts[0], { environment_build: null }),
			'No environment build recorded'
		],
		[
			'output',
			'restricted output',
			(d: ReturnType<typeof detail>) => {
				d.permissions.read_output = false;
				d.permissions.read_worker_log = false;
			},
			'Output is visible to the submitter'
		]
	] as const)(
		'is not an older %s log where the page now says: %s',
		async (which, _, turn, says) => {
			const page = await open(FIRST, 'RUNNING');
			await of('output')[0].answer(log('before'));
			if (which === 'build') {
				await page.tab(which);
				await of(which)[0].answer(log('before'));
			}
			expect(await copied(page)).toBe('before');
			await page.press('Refresh');
			const next = detail(FIRST, 'RUNNING');
			turn(next);
			await runs()[0].answer(next);
			expect(page.text()).toContain(says);
			expect(await copied(page)).toBeNull();
		}
	);

	it('is the worker log for a reader who may not read the output', async () => {
		const page = await open(FIRST, 'RUNNING');
		await of('output')[0].answer(log('printed'));
		await page.tab('worker');
		await of('worker')[0].answer(log('worked'));
		await page.press('Refresh');
		const next = detail(FIRST, 'RUNNING');
		next.permissions.read_output = false;
		await runs()[0].answer(next);
		await of('worker')[1].answer(log('worked on'));
		expect(await copied(page)).toBe('worked on');
		await page.tab('output');
		expect(page.text()).toContain('Output is visible to the submitter');
		expect(await copied(page)).toBeNull();
	});

	it('is the build log on show, also when the output could not be read', async () => {
		const page = await open(FIRST, 'RUNNING');
		await of('output')[0].answer(failure, 503);
		expect(page.text()).toContain('the newer failure');
		expect(await copied(page)).toBeNull();
		await page.tab('build');
		await of('build')[0].answer(log('built'));
		expect(await copied(page)).toBe('built');
	});
});

describe('search in the loaded log', () => {
	const E = '\x1b';

	afterEach(() => {
		document.documentElement.lang = 'en';
		document.documentElement.dataset.locales = 'en';
	});

	function ui(page: Awaited<ReturnType<typeof open>>) {
		const container = page.view.container;
		const toggle = () => container.querySelector<HTMLButtonElement>('button[aria-expanded]');
		const input = () => container.querySelector<HTMLInputElement>('input[type="search"]');
		const status = () => container.querySelector('[role=status]')?.textContent?.trim() ?? '';
		const marks = (selector = '[data-match]') => [
			...container.querySelectorAll<HTMLElement>(selector)
		];
		const search = async () => {
			toggle()!.click();
			await settled();
		};
		const type = async (text: string) => {
			const field = input()!;
			field.value = text;
			field.dispatchEvent(new Event('input', { bubbles: true }));
			await settled();
		};
		const key = async (name: string, shiftKey = false) => {
			input()!.dispatchEvent(
				new KeyboardEvent('keydown', { key: name, shiftKey, bubbles: true, cancelable: true })
			);
			await settled();
		};
		const next = async () => {
			container.querySelector<HTMLButtonElement>('button[aria-label="Next match"]')!.click();
			await settled();
		};
		return { toggle, input, status, marks, search, type, key, next };
	}

	it('searches only the loaded window: no new requests, stored query or raw markup', async () => {
		const page = await open(FIRST);
		const { toggle, input, status, marks, search, type, key, next } = ui(page);
		expect(toggle()).toBeNull();
		await of('output')[0].answer(
			log(`${E}[31mer${E}[0m${E}[32mror${E}[0m here and error again <b>bold</b>`)
		);
		await settled();
		const askedBefore = asked.length;
		const hashBefore = location.hash;
		expect(toggle()!.getAttribute('aria-expanded')).toBe('false');

		await search();
		expect(toggle()!.getAttribute('aria-expanded')).toBe('true');
		expect(document.activeElement).toBe(input());
		expect(page.text()).toContain('Only the loaded text is searched, not the full log.');
		expect(asked).toHaveLength(askedBefore);

		await type('error');
		expect(status()).toBe('1 of 2');
		const current = marks('[data-match="current"]');
		expect(current.map((el) => el.textContent).join('')).toBe('error');
		expect(current.some((el) => el.classList.contains('text-ansi-red'))).toBe(true);
		expect(current.some((el) => el.classList.contains('text-ansi-green'))).toBe(true);
		expect(page.view.container.querySelector('pre b')).toBeNull();
		expect(page.view.container.querySelector('pre')!.textContent).toContain('<b>bold</b>');

		await next();
		expect(status()).toBe('2 of 2');
		expect(marks('[data-match="current"]')[0].textContent).toBe('error');
		expect(asked).toHaveLength(askedBefore);
		expect(location.hash).toBe(hashBefore);
		const stored = [...Object.values(localStorage), ...Object.values(sessionStorage)].join('\n');
		expect(stored).not.toContain('error');

		await key('Enter');
		expect(status()).toBe('1 of 2');
		await key('Enter', true);
		expect(status()).toBe('2 of 2');
		await key('Escape');
		expect(input()).toBeNull();
		expect(toggle()!.getAttribute('aria-expanded')).toBe('false');
		expect(document.activeElement).toBe(toggle());
		expect(marks()).toHaveLength(0);
		expect(asked).toHaveLength(askedBefore);
	});

	it('recomputes on refresh and truncation, resets the current match and closes on an empty log', async () => {
		const page = await open(FIRST);
		await of('output')[0].answer(log('error one\nerror two\nerror three'));
		const { input, status, marks, search, type, next } = ui(page);
		await search();
		await type('error');
		await next();
		await next();
		expect(status()).toBe('3 of 3');

		await page.press('Refresh');
		await runs()[0].answer(detail(FIRST));
		await of('output')[1].answer({
			...log('new error\nsecond error'),
			truncated: true,
			offset: 200,
			size: 1200
		});
		expect(page.text()).toContain('Showing the last');
		expect(input()?.value).toBe('error');
		expect(status()).toBe('1 of 2');
		expect(marks('[data-match="current"]')[0].textContent).toBe('error');
		expect(page.text()).toContain('new error');
		expect(page.text()).not.toContain('error three');

		await page.press('Refresh');
		await runs()[1].answer(detail(FIRST));
		await of('output')[2].answer(log(''));
		expect(input()).toBeNull();
		expect(marks()).toHaveLength(0);
		expect(page.text()).toContain('The function printed nothing.');
	});

	it.each(['answers', 'fails'] as const)(
		'keeps its state when a late older read of the same log %s',
		async (how) => {
			// The initial read is still on its way when a refresh begins and its own read lands.
			const page = await open(FIRST);
			expect(of('output')).toHaveLength(1);
			await page.press('Refresh');
			await runs()[0].answer(detail(FIRST));
			expect(of('output')).toHaveLength(2);
			await of('output')[1].answer(log('error newer\nerror newer 2\nerror newer 3'));
			const { input, status, marks, search, type, next } = ui(page);
			await search();
			await type('error');
			expect(status()).toBe('1 of 3');
			await next();
			expect(status()).toBe('2 of 3');

			if (how === 'answers') await of('output')[0].answer(log('older error only'));
			else await of('output')[0].answer({ error: 'x', reason: 'x', message: 'older failure' }, 503);
			expect(status()).toBe('2 of 3');
			expect(input()?.value).toBe('error');
			expect(marks()).toHaveLength(3);
			expect(page.text()).not.toContain('older error');
			expect(page.text()).not.toContain('older failure');
			expect(page.text()).toContain('error newer 2');
		}
	);

	it('closes the search and clears matches on a stream or tab switch', async () => {
		const page = await open(FIRST);
		await of('output')[0].answer(log('error output\nerror output 2'));
		const { toggle, input, status, marks, search, type } = ui(page);
		await search();
		await type('error');
		expect(status()).toBe('1 of 2');

		// Worker log not read yet: the search closes at once and stays closed when it arrives.
		await page.tab('worker');
		expect(input()).toBeNull();
		expect(marks()).toHaveLength(0);
		await of('worker')[0].answer(log('error worker'));
		expect(page.text()).toContain('error worker');
		expect(input()).toBeNull();
		expect(toggle()!.getAttribute('aria-expanded')).toBe('false');

		// Back to the cached output: a fresh search starts empty.
		await page.tab('output');
		await search();
		expect(input()!.value).toBe('');
		await type('error');
		expect(status()).toBe('1 of 2');

		// Switching to the cached worker log closes it without carrying the old query over.
		await page.tab('worker');
		expect(input()).toBeNull();
		expect(marks()).toHaveLength(0);
		await search();
		expect(input()!.value).toBe('');
		expect(status()).toBe('');

		// The build tab behaves the same.
		await page.tab('build');
		expect(input()).toBeNull();
		await of('build')[0].answer(log('error build'));
		await search();
		expect(input()!.value).toBe('');
		expect(status()).toBe('');
	});

	it('renders the search in Traditional Chinese when the page language is zh-TW', async () => {
		document.documentElement.lang = 'zh-TW';
		document.documentElement.dataset.locales = 'en zh-TW';
		const page = await open(FIRST);
		await of('output')[0].answer(log('alpha error\nerror beta'));
		await settled();
		const toggle = page.view.container.querySelector<HTMLButtonElement>(
			'button[aria-label="搜尋已載入的記錄檔"]'
		)!;
		expect(toggle).not.toBeNull();
		toggle.click();
		await settled();
		const input = page.view.container.querySelector<HTMLInputElement>('input[type="search"]')!;
		expect(input.placeholder).toBe('搜尋已載入的文字');
		expect(page.text()).toContain('只搜尋已載入的文字，不會搜尋完整記錄檔。');
		expect(page.view.container.querySelector('button[aria-label="下一個相符結果"]')).not.toBeNull();
		expect(page.view.container.querySelector('button[aria-label="上一個相符結果"]')).not.toBeNull();
		expect(page.view.container.querySelector('button[aria-label="關閉搜尋"]')).not.toBeNull();
		input.value = 'error';
		input.dispatchEvent(new Event('input', { bubbles: true }));
		await settled();
		const status = () => page.view.container.querySelector('[role=status]')!.textContent?.trim();
		expect(status()).toBe('第 1 筆，共 2 筆');
		input.value = 'none';
		input.dispatchEvent(new Event('input', { bubbles: true }));
		await settled();
		expect(status()).toBe('沒有相符結果');
	});

	it('starts a fresh page on an execution switch and ignores the previous run’s late answer', async () => {
		appPage.params = { id: 'p1', eid: FIRST };
		const view = render(ExecutionPage, { data: opened(FIRST) } as { data: Data });
		await settled();
		await of('output')[0].answer(log('error first\nerror first 2'));
		await settled();
		const toggle = () => view.container.querySelector<HTMLButtonElement>('button[aria-expanded]');
		const input = () => view.container.querySelector<HTMLInputElement>('input[type="search"]');
		const status = () => view.container.querySelector('[role=status]')!.textContent?.trim();
		toggle()!.click();
		await settled();
		input()!.value = 'error';
		input()!.dispatchEvent(new Event('input', { bubbles: true }));
		await settled();
		view.container.querySelector<HTMLButtonElement>('button[aria-label="Next match"]')!.click();
		await settled();
		expect(status()).toBe('2 of 2');

		// A refresh leaves a read of the first run on its way while the page moves to another run.
		const refresh = [...view.container.querySelectorAll<HTMLButtonElement>('button')].find(
			(button) => button.textContent?.trim() === 'Refresh'
		)!;
		refresh.click();
		await settled();
		await runs()[0].answer(detail(FIRST));
		expect(of('output')).toHaveLength(2);

		appPage.params = { id: 'p1', eid: SECOND };
		await view.rerender({ data: opened(SECOND) } as { data: Data });
		await settled();
		expect(input()).toBeNull();
		expect(view.container.querySelector('[data-match]')).toBeNull();
		await of('output').at(-1)!.answer(log('second error'));
		expect(view.container.textContent).toContain('second error');

		await of('output')[1].answer(log('late first error'));
		expect(view.container.textContent).not.toContain('late first error');
		expect(view.container.textContent).toContain('second error');
		expect(input()).toBeNull();

		toggle()!.click();
		await settled();
		expect(input()!.value).toBe('');
		input()!.value = 'error';
		input()!.dispatchEvent(new Event('input', { bubbles: true }));
		await settled();
		expect(status()).toBe('1 of 1');
		appPage.params = {};
	});
});
