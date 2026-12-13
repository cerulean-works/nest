import { describe, expect, it } from 'vitest';
import { render } from 'vitest-browser-svelte';
import Harness from './ResourcesHarness.svelte';

const ROWS = [
	{ id: 'cpu-only', resources: { cpu: 4, partition: 'dev' } },
	{
		id: 'gpu-long',
		resources: { cpu: 4, gpu: 1, partition: 'a-very-long-partition-name-for-gpu-nodes' }
	},
	{ id: 'gpu-typed', resources: { cpu: 8, gpu: 2, gpu_type: 'A100', nodes: 2, partition: 'gpu' } }
];

// The pane's width: window 1280 / 1440 / 1920 with the sidebar open (~256 px) and hidden; the
// Page adds its own 20 px of padding a side. 375 and 511 are phones.
const WIDTHS = [
	[1280 - 256, 'open 1280'],
	[1280, 'closed 1280'],
	[1440 - 256, 'open 1440'],
	[1440, 'closed 1440'],
	[1920 - 256, 'open 1920'],
	[1920, 'closed 1920'],
	[511, '511'],
	[375, '375']
] as const;

describe('Resources cell', () => {
	for (const [width, name] of WIDTHS) {
		it(`stays on one line, with no overflow, at ${name} (${width}px)`, async () => {
			const view = render(Harness, { width, rows: ROWS });
			await expect
				.poll(() => view.container.querySelectorAll('[data-testid=frame]').length)
				.toBe(1);
			const frame = view.container.querySelector<HTMLElement>('[data-testid=frame]')!;
			const scroller = frame.querySelector<HTMLElement>('[data-slot=data-table]')!;
			// Nothing wider than its box reaches the page.
			expect(frame.scrollWidth).toBeLessThanOrEqual(width);
			const cells = [...frame.querySelectorAll<HTMLElement>('[data-testid=resources]')];
			if (width < 920) {
				expect(cells).toHaveLength(0);
				return;
			}
			expect(cells).toHaveLength(ROWS.length);
			// Past 1440 the table is no longer capped at 984 px (the old 1024 px column).
			const table = frame.querySelector<HTMLElement>('[role=table]')!;
			if (width >= 1440 - 256 + 1) {
				expect(table.getBoundingClientRect().width).toBeGreaterThan(984);
			}
			// The table uses the room it has: no wider than the frame, and with no scrolling
			// inside it once there is room for every column.
			expect(scroller.scrollWidth).toBeLessThanOrEqual(scroller.clientWidth);
			for (const cell of cells) {
				const line = parseFloat(getComputedStyle(cell).lineHeight);
				expect(cell.getBoundingClientRect().height).toBeLessThanOrEqual(line + 1);
				expect(cell.getClientRects()).toHaveLength(1);
			}
			// A typical GPU shape shows in full once the window is 1440 px or wider.
			if (width >= 1440 - 256) {
				for (const cell of [cells[0], cells[2]])
					expect(cell.scrollWidth).toBeLessThanOrEqual(cell.clientWidth);
			}
			// A long partition is cut, not wrapped, and its full text stays in the DOM.
			const long = cells[1];
			expect(long.textContent).toContain('a-very-long-partition-name-for-gpu-nodes');
			expect(long.textContent).toContain('4 CPU · 1 GPU');
		});
	}

	it('fills a wide page column', async () => {
		const view = render(Harness, { width: 1640, rows: ROWS });
		await expect.poll(() => view.container.querySelectorAll('[data-testid=frame]').length).toBe(1);
		const grid = view.container.querySelector<HTMLElement>('[role=table]')!;
		expect(grid.getBoundingClientRect().width).toBeGreaterThanOrEqual(1599);
	});
});
