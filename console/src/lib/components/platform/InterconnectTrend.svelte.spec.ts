import { afterEach, describe, expect, it } from 'vitest';
import { render } from 'vitest-browser-svelte';
import '#lib/i18n.ts';
import { short, when } from '#lib/messages.ts';
import type { InterconnectResult } from '#lib/types.ts';
import TrendHarness from './TrendHarness.svelte';

const WIDE = 1000;

function page(lang: string, locales: string) {
	document.documentElement.lang = lang;
	document.documentElement.dataset.locales = locales;
}

afterEach(() => page('en', 'en'));

const r1: InterconnectResult = {
	attempt_id: 'a1',
	execution_id: 'exec-1001',
	project_id: 'proj-1',
	project_name: 'Lab Alpha',
	attempt: 1,
	status: 'PASS',
	reason_code: null,
	node_count: 2,
	recorded_at: '2026-12-08T10:00:00Z'
};
const r2: InterconnectResult = {
	attempt_id: 'a2',
	execution_id: 'exec-1002',
	project_id: 'proj-2',
	project_name: 'Lab Beta',
	attempt: 2,
	status: 'WARN',
	reason_code: 'no_active_port',
	node_count: 4,
	recorded_at: '2026-12-09T11:30:00Z'
};
const r3: InterconnectResult = {
	attempt_id: 'a3',
	execution_id: 'exec-1003',
	project_id: 'proj-1',
	project_name: 'Lab Alpha',
	attempt: 1,
	status: 'WARN',
	reason_code: null,
	node_count: 2,
	recorded_at: '2026-12-10T12:45:00Z'
};
const r4: InterconnectResult = {
	attempt_id: 'a4',
	execution_id: 'exec-1004',
	project_id: 'proj-3',
	project_name: 'Lab Gamma',
	attempt: 1,
	status: 'PASS',
	reason_code: null,
	node_count: 8,
	recorded_at: '2026-12-11T14:00:00Z'
};

// Newest first, as the API returns them.
const RESULTS = [r4, r3, r2, r1];

const headers = (root: HTMLElement) =>
	[...root.querySelectorAll('[role="columnheader"]')].map((h) => h.textContent?.trim());

const rows = (root: HTMLElement) => [
	...root.querySelectorAll<HTMLElement>('[role="rowgroup"] [role="row"]')
];

describe('InterconnectTrend', () => {
	it('shows counts, latest time, an oldest-first strip and the detailed results table', async () => {
		const view = render(TrendHarness, { width: WIDE, results: RESULTS });
		await expect.element(view.getByTestId('trend-results')).toBeVisible();
		await expect.poll(() => headers(view.container)).toHaveLength(5);
		expect(headers(view.container)).toEqual(['Status', 'Run', 'Nodes', 'Recorded', 'Reason']);

		await expect.element(view.getByTestId('trend-count-PASS')).toHaveTextContent('PASS 2');
		await expect.element(view.getByTestId('trend-count-WARN')).toHaveTextContent('WARN 2');
		expect(view.container.querySelector('[data-testid="trend-count-SKIPPED"]')).toBeNull();
		expect(
			view.container
				.querySelector('[data-testid="trend-count-WARN"] [data-tone]')
				?.getAttribute('data-tone')
		).toBe('preempting');
		expect(
			view.getByTestId('trend-count-PASS').element().getAttribute('aria-description')
		).toContain('HCAs are visible');
		await expect
			.element(view.getByTestId('trend-latest'))
			.toHaveTextContent(`Latest result ${when(r4.recorded_at)}`);

		const points = [...view.container.querySelectorAll<HTMLElement>('[data-testid="trend-point"]')];
		expect(points).toHaveLength(4);
		expect(points.map((p) => p.getAttribute('aria-label'))).toEqual([
			`PASS · Lab Alpha · ${when(r1.recorded_at)}`,
			`WARN · Lab Beta · ${when(r2.recorded_at)}`,
			`WARN · Lab Alpha · ${when(r3.recorded_at)}`,
			`PASS · Lab Gamma · ${when(r4.recorded_at)}`
		]);
		expect(points[1].getAttribute('aria-description')).toContain('Nodes: 4');
		expect(points[1].getAttribute('aria-description')).toContain('no RDMA port is active');
		expect(points[1].className).toContain('bg-state-preempting');
		expect(points[0].className).toContain('bg-state-finished');
		const strip = view.getByTestId('trend-strip').element();
		expect(strip.getAttribute('role')).toBe('list');
		expect(strip.getAttribute('aria-label')).toBe('Recent results, oldest first');

		const tableRows = rows(view.container);
		expect(tableRows).toHaveLength(4);
		expect(tableRows[0].textContent).toContain('PASS');
		expect(tableRows[0].textContent).toContain('exec-1004');
		expect(tableRows[0].textContent).toContain('Lab Gamma');
		expect(tableRows[0].textContent).toContain(short(r4.recorded_at));
		expect(tableRows[0].textContent).toContain('8');
		expect(tableRows[0].textContent).toContain('–');
		expect(tableRows[0].textContent).not.toContain('Attempt');

		expect(tableRows[1].textContent).toContain('exec-1003');
		expect(tableRows[1].textContent).toContain('Lab Alpha');
		expect(tableRows[1].textContent).toContain('2');
		expect(tableRows[1].textContent).toContain(short(r3.recorded_at));

		expect(tableRows[2].textContent).toContain('exec-1002');
		expect(tableRows[2].textContent).toContain('Lab Beta');
		expect(tableRows[2].textContent).toContain('Attempt 2');
		expect(tableRows[2].textContent).toContain('4');
		expect(tableRows[2].textContent).toContain('no RDMA port is active');
		expect(tableRows[2].textContent).toContain(short(r2.recorded_at));
		expect(
			tableRows[2].querySelector('[data-testid="trend-project-link"]')?.getAttribute('href')
		).toBe('/console#/admin/projects/proj-2');
		expect(
			tableRows[2].querySelector('[data-testid="trend-status"]')?.getAttribute('aria-description')
		).toContain('TCP sockets');
	});

	it('shows reason codes in the page language in the trend table and hints', async () => {
		page('zh-TW', 'en zh-TW');
		const view = render(TrendHarness, {
			width: WIDE,
			results: [{ ...r2, reason_code: 'no_active_port' }]
		});
		await expect.element(view.getByTestId('trend-results')).toBeVisible();
		const [row] = rows(view.container);
		expect(row.textContent).toContain('沒有作用中的 RDMA 連接埠');
		expect(row.textContent).not.toContain('no_active_port');
		expect(
			view.container.querySelector('[data-testid="trend-point"]')?.getAttribute('aria-description')
		).toContain('沒有作用中的 RDMA 連接埠');
	});

	it('shows a generic localized reason for an unknown reason instead of the stored text', async () => {
		const view = render(TrendHarness, {
			width: WIDE,
			results: [{ ...r2, reason_code: 'a_code_from_a_newer_Controller' }]
		});
		await expect.element(view.getByTestId('trend-results')).toBeVisible();
		const tableRows = rows(view.container);
		expect(tableRows[0].textContent).toContain('No recognized reason was given.');
		expect(tableRows[0].textContent).not.toContain('a_code_from_a_newer_Controller');
		expect(
			view.container.querySelector('[data-testid="trend-point"]')?.getAttribute('aria-description')
		).toContain('No recognized reason was given.');
	});

	it('shows an honest empty state when no results have been recorded', async () => {
		const view = render(TrendHarness, { width: WIDE, results: [] });
		await expect.element(view.getByTestId('trend-empty')).toBeVisible();
		await expect
			.element(view.getByTestId('trend-empty'))
			.toHaveTextContent('No interconnect preflight results recorded yet');
		await expect
			.element(view.getByTestId('trend-empty'))
			.toHaveTextContent('Results appear here after GPU runs are checked on this Platform.');
		expect(view.container.querySelector('[data-testid="trend-results"]')).toBeNull();
	});

	it('shows a section error for a read failure, including a missing route', async () => {
		const view = render(TrendHarness, { width: WIDE, results: null, error: 'HTTP 503' });
		await expect.element(view.getByTestId('trend-error')).toBeVisible();
		await expect
			.element(view.getByTestId('trend-error'))
			.toHaveTextContent('Interconnect preflight results couldn’t be read');
		await expect.element(view.getByTestId('trend-error')).toHaveTextContent('HTTP 503');
		expect(view.container.querySelector('[data-testid="trend-empty"]')).toBeNull();
	});

	it('shows a loading line while results have not arrived', async () => {
		const view = render(TrendHarness, { width: WIDE, results: null });
		await expect.element(view.getByTestId('trend-loading')).toHaveTextContent('Loading…');
	});

	it('keeps the required columns, the strip and the table inside 320, 360 and 390 px', async () => {
		for (const width of [320, 360, 390]) {
			const view = render(TrendHarness, { width, results: RESULTS });
			try {
				await expect.element(view.getByTestId('trend-results')).toBeVisible();
				await expect.poll(() => headers(view.container)).toHaveLength(3);
				expect(headers(view.container)).toEqual(['Status', 'Run', 'Nodes']);
				const frame = view.container.querySelector<HTMLElement>('[data-testid="frame"]')!;
				expect(frame.scrollWidth).toBeLessThanOrEqual(width);
				const scroller = view.container.querySelector<HTMLElement>('[data-slot="data-table"]')!;
				expect(scroller.scrollWidth).toBeLessThanOrEqual(scroller.clientWidth);
				expect(view.container.querySelectorAll('[data-testid="trend-point"]')).toHaveLength(4);
				expect(rows(view.container)).toHaveLength(4);
				expect(rows(view.container)[0].textContent).toContain('Lab Gamma');
				expect(rows(view.container)[0].textContent).toContain('8');
			} finally {
				view.unmount();
			}
		}
	});
});
