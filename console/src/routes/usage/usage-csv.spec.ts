import { describe, expect, it } from 'vitest';
import { OWN_USAGE_CSV_COLUMNS, ownUsageCsv, ownUsageCsvFilename } from './usage-csv.ts';
import type { BreakdownRow, CpuBreakdownRow, Figures, OwnUsage, Uncounted } from '#lib/usage.ts';

const none: Uncounted = { running: 0, pending: 0, unavailable: 0, incomplete: 0, total: 0 };

const platform = (slug: string, name = slug) => ({ id: `id-${slug}`, slug, name });

function figures(partial: Partial<Figures> = {}): Figures {
	return {
		gpu_hours: 0,
		gpu_seconds: 0,
		attempts: 0,
		uncounted: none,
		breakdown: [],
		cpu_hours: 0,
		cpu_seconds: 0,
		cpu_attempts: 0,
		cpu_uncounted: none,
		cpu_breakdown: [],
		...partial
	};
}

const SPAN = { from: '2026-12-01T00:00:00+00:00', to: '2027-01-01T00:00:00+00:00' };

/** A Project's total, which the personal export must never read. */
function poisonedTotal(): Figures {
	return figures({
		gpu_hours: 999.999,
		gpu_seconds: 3_599_996,
		attempts: 888,
		uncounted: { running: 11, pending: 12, unavailable: 13, incomplete: 14, total: 50 },
		breakdown: [
			{
				platform: platform('secret-platform', 'Secret Platform'),
				gpu_type: 'secret-gpu',
				gpu_hours: 777.777,
				gpu_seconds: 2_799_997,
				attempts: 666
			}
		],
		cpu_hours: 555.555,
		cpu_seconds: 1_999_998,
		cpu_attempts: 444,
		cpu_uncounted: { running: 21, pending: 22, unavailable: 23, incomplete: 24, total: 90 },
		cpu_breakdown: [
			{
				platform: platform('secret-cpu-platform', 'Secret CPU Platform'),
				cpu_hours: 333.333,
				cpu_seconds: 1_199_999,
				attempts: 222
			}
		]
	});
}

/** Own usage whose breakdowns, Projects and left-Project figures all add up to its total row. */
function ownUsage(overrides: Partial<OwnUsage> = {}): OwnUsage {
	const breakdown: BreakdownRow[] = [
		{
			platform: platform('alpha', 'Alpha'),
			gpu_type: 'h100',
			gpu_hours: 5.25,
			gpu_seconds: 18_900,
			attempts: 3
		},
		{
			platform: null,
			gpu_type: null,
			gpu_hours: 2.25,
			gpu_seconds: 8_100,
			attempts: 1
		}
	];
	const cpuBreakdown: CpuBreakdownRow[] = [
		{ platform: platform('alpha', 'Alpha'), cpu_hours: 10, cpu_seconds: 36_000, attempts: 4 },
		{ platform: null, cpu_hours: 2.5, cpu_seconds: 9_000, attempts: 1 }
	];
	const own = figures({
		gpu_hours: 7.5,
		gpu_seconds: 27_000,
		attempts: 4,
		uncounted: { running: 1, pending: 2, unavailable: 0, incomplete: 1, total: 4 },
		breakdown,
		cpu_hours: 12.5,
		cpu_seconds: 45_000,
		cpu_attempts: 5,
		cpu_uncounted: { running: 0, pending: 1, unavailable: 0, incomplete: 0, total: 1 },
		cpu_breakdown: cpuBreakdown
	});
	return {
		...SPAN,
		own,
		elsewhere: figures({
			gpu_hours: 3,
			gpu_seconds: 10_800,
			attempts: 2,
			uncounted: { running: 1, pending: 1, unavailable: 0, incomplete: 1, total: 3 },
			cpu_hours: 2.5,
			cpu_seconds: 9_000,
			cpu_attempts: 2
		}),
		projects: [
			{
				id: 'p1',
				name: 'Lab One',
				role: 'owner',
				own: figures({
					gpu_hours: 4.5,
					gpu_seconds: 16_200,
					attempts: 2,
					uncounted: { running: 0, pending: 1, unavailable: 0, incomplete: 0, total: 1 },
					cpu_hours: 10,
					cpu_seconds: 36_000,
					cpu_attempts: 3,
					cpu_uncounted: { running: 0, pending: 1, unavailable: 0, incomplete: 0, total: 1 }
				}),
				total: poisonedTotal()
			},
			{
				id: 'p2',
				name: 'Empty Lab',
				role: 'member',
				own: figures(),
				total: poisonedTotal()
			}
		],
		...overrides
	};
}

/** Parses RFC 4180 CSV, checking the CRLF line endings and that quotes balance. */
function parseCsv(text: string): string[][] {
	expect(text.endsWith('\r\n')).toBe(true);
	const rows: string[][] = [];
	let row: string[] = [];
	let value = '';
	let quoted = false;
	for (let i = 0; i < text.length; i++) {
		const ch = text[i];
		if (quoted) {
			if (ch === '"') {
				if (text[i + 1] === '"') {
					value += '"';
					i++;
				} else {
					quoted = false;
				}
			} else {
				value += ch;
			}
		} else if (ch === '"') {
			quoted = true;
		} else if (ch === ',') {
			row.push(value);
			value = '';
		} else if (ch === '\r' && text[i + 1] === '\n') {
			row.push(value);
			rows.push(row);
			row = [];
			value = '';
			i++;
		} else if (ch === '\r' || ch === '\n') {
			throw new Error('lone line break in CSV');
		} else {
			value += ch;
		}
	}
	expect(quoted).toBe(false);
	expect(row).toEqual([]);
	expect(value).toBe('');
	return rows;
}

type CsvRow = Record<string, string>;

/** The CSV as records, checking the header and that every row has every column. */
function records(usage: OwnUsage): { text: string; rows: CsvRow[] } {
	const text = ownUsageCsv(usage);
	const [header, ...cells] = parseCsv(text);
	expect(header).toEqual([...OWN_USAGE_CSV_COLUMNS]);
	for (const row of cells) expect(row).toHaveLength(header.length);
	return {
		text,
		rows: cells.map(
			(row) => Object.fromEntries(header.map((column, i) => [column, row[i]])) as CsvRow
		)
	};
}

const number = (value: string): number => {
	expect(value).not.toBe('');
	return Number(value);
};

const sum = (rows: CsvRow[], field: string): number =>
	rows.reduce((total, row) => total + number(row[field]), 0);

describe('the personal usage CSV', () => {
	it('has the documented columns in their stable order', () => {
		expect([...OWN_USAGE_CSV_COLUMNS]).toEqual([
			'from',
			'to',
			'row_kind',
			'breakdown_by',
			'project_id',
			'project',
			'platform',
			'gpu_type',
			'gpu_hours',
			'gpu_seconds',
			'attempts',
			'uncounted_running',
			'uncounted_pending',
			'uncounted_unavailable',
			'uncounted_incomplete',
			'cpu_hours',
			'cpu_seconds',
			'cpu_attempts',
			'cpu_uncounted_running',
			'cpu_uncounted_pending',
			'cpu_uncounted_unavailable',
			'cpu_uncounted_incomplete'
		]);
	});

	it('writes one total row, then the breakdown rows, each marked so none double counts', () => {
		const { rows } = records(ownUsage());
		expect(rows.map((row) => [row.row_kind, row.breakdown_by])).toEqual([
			['total', ''],
			['breakdown', 'platform_gpu_type'],
			['breakdown', 'platform_gpu_type'],
			['breakdown', 'platform'],
			['breakdown', 'platform'],
			['breakdown', 'project'],
			['breakdown', 'project'],
			['breakdown', 'left_projects']
		]);
		expect(rows.filter((row) => row.row_kind === 'total')).toHaveLength(1);
		expect(rows[0]).toMatchObject({
			project_id: '',
			project: '',
			platform: '',
			gpu_type: '',
			gpu_hours: '7.5',
			gpu_seconds: '27000',
			attempts: '4',
			cpu_hours: '12.5',
			cpu_seconds: '45000',
			cpu_attempts: '5'
		});
		// Every breakdown row is marked as one, so no reader can take it for another total.
		expect(rows.slice(1).every((row) => row.row_kind === 'breakdown')).toBe(true);
	});

	it('sums its breakdown rows to the total row only within each breakdown', () => {
		const { rows } = records(ownUsage());
		const [total, ...breakdown] = rows;
		const gpu = breakdown.filter((row) => row.breakdown_by === 'platform_gpu_type');
		const cpu = breakdown.filter((row) => row.breakdown_by === 'platform');
		const byScope = breakdown.filter((row) =>
			['project', 'left_projects'].includes(row.breakdown_by)
		);

		expect(sum(gpu, 'gpu_hours')).toBe(number(total.gpu_hours));
		expect(sum(gpu, 'gpu_seconds')).toBe(number(total.gpu_seconds));
		expect(sum(cpu, 'cpu_hours')).toBe(number(total.cpu_hours));
		expect(sum(cpu, 'cpu_seconds')).toBe(number(total.cpu_seconds));

		for (const field of [
			'gpu_hours',
			'gpu_seconds',
			'attempts',
			'cpu_hours',
			'cpu_seconds',
			'cpu_attempts',
			'uncounted_running',
			'uncounted_pending',
			'uncounted_unavailable',
			'uncounted_incomplete',
			'cpu_uncounted_running',
			'cpu_uncounted_pending',
			'cpu_uncounted_unavailable',
			'cpu_uncounted_incomplete'
		]) {
			expect(sum(byScope, field)).toBe(number(total[field]));
		}
		// Summing the total row with every row that holds GPU-hours would double count; each
		// breakdown adds up on its own, and the total row stands alone.
		const allGpu = rows
			.filter((row) => row.gpu_hours !== '')
			.reduce((n, row) => n + number(row.gpu_hours), 0);
		expect(allGpu).toBeGreaterThan(number(total.gpu_hours));
	});

	it('holds only the caller’s own figures, never a Project total or anyone’s identity', () => {
		const { text, rows } = records(ownUsage());
		for (const forbidden of [
			'999.999',
			'3599996',
			'888',
			'777.777',
			'2799997',
			'666',
			'555.555',
			'1999998',
			'444',
			'333.333',
			'1199999',
			'222',
			'secret-platform',
			'secret-gpu',
			'Secret Platform',
			'secret-cpu-platform',
			'Secret CPU Platform'
		]) {
			expect(text).not.toContain(forbidden);
		}
		expect(text).not.toContain('owner');
		expect(text).not.toContain('member');
		for (const column of ['email', 'user_id', 'name', 'owner_kind']) {
			expect(OWN_USAGE_CSV_COLUMNS).not.toContain(column);
		}
		const project = rows.find((row) => row.project_id === 'p1');
		expect(project).toMatchObject({
			row_kind: 'breakdown',
			breakdown_by: 'project',
			project: 'Lab One',
			gpu_hours: '4.5',
			gpu_seconds: '16200',
			attempts: '2',
			cpu_hours: '10',
			cpu_seconds: '36000',
			cpu_attempts: '3'
		});
	});

	it('leaves cells that do not apply or are absent empty, and writes measured zeros as 0', () => {
		const { rows } = records(ownUsage());
		const [, gpu, gpuUnknown, cpu, cpuUnknown, lab, empty, left] = rows;

		// A GPU breakdown row has no CPU or left-out figures at all, which is not 0.
		expect(gpu).toMatchObject({
			project_id: '',
			project: '',
			platform: 'alpha',
			gpu_type: 'h100',
			gpu_hours: '5.25',
			gpu_seconds: '18900',
			attempts: '3',
			uncounted_running: '',
			uncounted_pending: '',
			uncounted_unavailable: '',
			uncounted_incomplete: '',
			cpu_hours: '',
			cpu_seconds: '',
			cpu_attempts: '',
			cpu_uncounted_running: '',
			cpu_uncounted_pending: '',
			cpu_uncounted_unavailable: '',
			cpu_uncounted_incomplete: ''
		});
		// A null Platform or GPU type in the answer is empty, not 0 and not a made-up name.
		expect(gpuUnknown).toMatchObject({
			platform: '',
			gpu_type: '',
			gpu_hours: '2.25',
			gpu_seconds: '8100',
			attempts: '1'
		});
		expect(cpu).toMatchObject({
			project_id: '',
			project: '',
			platform: 'alpha',
			gpu_type: '',
			gpu_hours: '',
			gpu_seconds: '',
			attempts: '',
			cpu_hours: '10',
			cpu_seconds: '36000',
			cpu_attempts: '4',
			uncounted_running: '',
			cpu_uncounted_running: ''
		});
		expect(cpuUnknown).toMatchObject({
			platform: '',
			gpu_type: '',
			cpu_hours: '2.5',
			cpu_seconds: '9000',
			cpu_attempts: '1'
		});
		// Current Projects carry their own figures, and a Project with no usage still carries 0.
		expect(lab).toMatchObject({
			project_id: 'p1',
			project: 'Lab One',
			platform: '',
			gpu_type: '',
			uncounted_pending: '1',
			uncounted_running: '0',
			uncounted_unavailable: '0',
			uncounted_incomplete: '0',
			cpu_uncounted_pending: '1'
		});
		expect(empty).toMatchObject({
			project_id: 'p2',
			project: 'Empty Lab',
			platform: '',
			gpu_type: '',
			gpu_hours: '0',
			gpu_seconds: '0',
			attempts: '0',
			uncounted_running: '0',
			uncounted_pending: '0',
			uncounted_unavailable: '0',
			uncounted_incomplete: '0',
			cpu_hours: '0',
			cpu_seconds: '0',
			cpu_attempts: '0',
			cpu_uncounted_running: '0',
			cpu_uncounted_pending: '0',
			cpu_uncounted_unavailable: '0',
			cpu_uncounted_incomplete: '0'
		});
		// Left Projects are an aggregate: no single Project to name.
		expect(left).toMatchObject({
			breakdown_by: 'left_projects',
			project_id: '',
			project: '',
			platform: '',
			gpu_type: '',
			gpu_hours: '3',
			uncounted_running: '1',
			cpu_hours: '2.5',
			cpu_uncounted_pending: '0'
		});
	});

	it('writes an empty range as a single total row of zeros, with no breakdown rows', () => {
		const usage: OwnUsage = {
			...SPAN,
			own: figures(),
			elsewhere: figures(),
			projects: []
		};
		const { text, rows } = records(usage);
		expect(rows).toHaveLength(1);
		expect(rows[0]).toEqual({
			from: SPAN.from,
			to: SPAN.to,
			row_kind: 'total',
			breakdown_by: '',
			project_id: '',
			project: '',
			platform: '',
			gpu_type: '',
			gpu_hours: '0',
			gpu_seconds: '0',
			attempts: '0',
			uncounted_running: '0',
			uncounted_pending: '0',
			uncounted_unavailable: '0',
			uncounted_incomplete: '0',
			cpu_hours: '0',
			cpu_seconds: '0',
			cpu_attempts: '0',
			cpu_uncounted_running: '0',
			cpu_uncounted_pending: '0',
			cpu_uncounted_unavailable: '0',
			cpu_uncounted_incomplete: '0'
		});
		expect(parseCsv(text)).toHaveLength(2);
	});

	it('keeps a left_projects row only when there is something to report there', () => {
		const base = ownUsage();
		const noneLeft = records({ ...base, elsewhere: figures() });
		expect(noneLeft.rows.some((row) => row.breakdown_by === 'left_projects')).toBe(false);

		const unsettledOnly = records({
			...base,
			elsewhere: figures({
				uncounted: { running: 0, pending: 2, unavailable: 0, incomplete: 0, total: 2 }
			})
		});
		const row = unsettledOnly.rows.find((entry) => entry.breakdown_by === 'left_projects');
		expect(row).toMatchObject({
			gpu_hours: '0',
			gpu_seconds: '0',
			attempts: '0',
			uncounted_pending: '2',
			cpu_hours: '0',
			cpu_uncounted_pending: '0'
		});
	});

	it('carries the answer’s UTC interval on every row, and names the file by its UTC days', () => {
		const month = ownUsage();
		const custom = ownUsage({
			from: '2026-11-05T00:00:00+00:00',
			to: '2026-11-12T00:00:00+00:00'
		});
		for (const usage of [month, custom]) {
			const { rows } = records(usage);
			expect(rows.every((row) => row.from === usage.from && row.to === usage.to)).toBe(true);
		}
		expect(ownUsageCsv(month)).not.toContain(custom.from);
		expect(ownUsageCsvFilename(month)).toBe('nest-usage-own-2026-12-01-2027-01-01.csv');
		expect(ownUsageCsvFilename(custom)).toBe('nest-usage-own-2026-11-05-2026-11-12.csv');
		// The filename uses the UTC day even when the answer carries an offset.
		expect(
			ownUsageCsvFilename({
				from: '2026-12-31T23:30:00-01:00',
				to: '2027-02-01T00:30:00+02:00'
			})
		).toBe('nest-usage-own-2027-01-01-2027-01-31.csv');
	});

	it('quotes commas and quotes, removes control characters, and keeps CRLF line endings', () => {
		const usage = ownUsage({
			projects: [
				{
					id: 'p1',
					name: 'Lab, "Alpha"\nNorth\tSide\u0000',
					role: 'member',
					own: figures({ gpu_hours: 0.001, gpu_seconds: 3, attempts: 1 }),
					total: poisonedTotal()
				}
			],
			own: figures({
				gpu_hours: 0.001,
				gpu_seconds: 3,
				attempts: 1,
				breakdown: [
					{
						platform: platform('pl,atform', 'Pl,atform'),
						gpu_type: 'h100 "x"',
						gpu_hours: 0.001,
						gpu_seconds: 3,
						attempts: 1
					}
				],
				cpu_hours: 0.001,
				cpu_seconds: 3,
				cpu_attempts: 1,
				cpu_breakdown: []
			}),
			elsewhere: figures()
		});
		const { text, rows } = records(usage);
		expect(rows[1]).toMatchObject({ platform: 'pl,atform', gpu_type: 'h100 "x"' });
		expect(rows[2]).toMatchObject({
			project_id: 'p1',
			project: 'Lab, "Alpha"NorthSide'
		});
		expect(text).toContain('"pl,atform"');
		expect(text).toContain('"h100 ""x"""');
		expect(text).toContain('"Lab, ""Alpha""NorthSide"');
		expect(text).not.toContain('\u0000');
		// Numbers and empty cells stay unquoted; line endings are CRLF throughout.
		expect(text).toContain(',0.001,3,1,0,0,0,0,0.001,3,1,');
		expect(text.replaceAll('\r\n', '')).not.toMatch(/[\r\n]/);
		expect(text.split('\r\n').at(-1)).toBe('');
	});

	it('protects every text cell from formula injection, including hidden leading characters', () => {
		const vectors: [string, string][] = [
			['=1+1', "'=1+1"],
			['+SUM(A1)', "'+SUM(A1)"],
			['-2+3', "'-2+3"],
			['@SUM(1,2)', "'@SUM(1,2)"],
			['\uff1d1', "'\uff1d1"],
			['\uff0b1', "'\uff0b1"],
			['\uff0d1', "'\uff0d1"],
			['\uff201', "'\uff201"],
			['\ufe661', "'\ufe661"],
			['\ufe621', "'\ufe621"],
			['\ufe631', "'\ufe631"],
			['\ufe6b1', "'\ufe6b1"],
			['\u22121', "'\u22121"],
			[' =1', "' =1"],
			['\u00a0=1', "'\u00a0=1"],
			['\u3000=1', "'\u3000=1"],
			['\t=1', "'=1"],
			['\r=1', "'=1"],
			['\n=1', "'=1"],
			['\u0000\u0007=1', "'=1"],
			['\u200b=1', "'\u200b=1"],
			['\ufeff=1', "'\ufeff=1"],
			['\u200e=1', "'\u200e=1"],
			['\tabc', "'abc"],
			['\rabc', "'abc"],
			['\nabc', "'abc"],
			[' abc', ' abc'],
			['x=1', 'x=1'],
			['ok\n=1', 'ok=1']
		];
		for (const [input, expected] of vectors) {
			const usage = ownUsage({
				projects: [
					{
						id: 'p1',
						name: input,
						role: 'member',
						own: figures(),
						total: poisonedTotal()
					}
				],
				own: figures({
					breakdown: [
						{
							platform: platform(input, 'Platform'),
							gpu_type: input,
							gpu_hours: 0,
							gpu_seconds: 0,
							attempts: 0
						}
					],
					cpu_breakdown: []
				}),
				elsewhere: figures()
			});
			const { rows } = records(usage);
			expect(rows[1].platform, input).toBe(expected);
			expect(rows[1].gpu_type, input).toBe(expected);
			expect(rows[2].project, input).toBe(expected);
		}
		// A formula-like value that is a real number is still written as a number.
		const numeric = records(
			ownUsage({
				own: figures({
					gpu_hours: 0,
					gpu_seconds: 0,
					attempts: 0,
					breakdown: [],
					cpu_breakdown: []
				}),
				elsewhere: figures()
			})
		);
		expect(numeric.rows[0].gpu_hours).toBe('0');
		expect(numeric.rows[0].cpu_hours).toBe('0');
	});
});
