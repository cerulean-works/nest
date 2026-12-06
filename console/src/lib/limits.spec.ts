import { describe, expect, it } from 'vitest';
import { effective, formatLimit, parseLimit, typedOf, usageOf } from './limits.ts';
import type { LimitName, ProjectLimits } from './types.ts';

const NANO = '11111111-0000-4000-8000-000000000000';
const F1 = '22222222-0000-4000-8000-000000000000';

function view(over: Partial<ProjectLimits> = {}): ProjectLimits {
	const none = {
		cpu_per_request: null,
		gpu_per_request: null,
		nodes_per_request: null,
		walltime_seconds: null,
		cpu_per_project: null,
		gpu_per_project: null,
		active_per_project: null
	} as Record<LimitName, number | null>;
	return {
		project_id: '33333333-0000-4000-8000-000000000000',
		role: 'owner',
		can_edit: true,
		limit_names: Object.keys(none) as LimitName[],
		max_values: Object.fromEntries(Object.keys(none).map((n) => [n, 1_000_000])) as Record<
			LimitName,
			number
		>,
		admission_policy: 'nest',
		platforms: [],
		limits: [],
		ceilings: [],
		deployment: none,
		usage: { total: { active: 0, cpu: 0, gpu: 0 }, platforms: {} },
		...over
	};
}

const limit = (platform_id: string | null, name: LimitName, value: number) => ({
	platform_id,
	limit: name,
	value,
	version: 1,
	locked: false,
	updated_by: null,
	updated_at: null
});
const ceiling = (platform_id: string, name: LimitName, value: number) => ({
	platform_id,
	limit: name,
	value,
	version: 1,
	updated_at: null
});

describe('effective', () => {
	it('is nothing when no one sets a limit: Slurm decides', () => {
		expect(effective(view(), null, 'gpu_per_request')).toBeNull();
		expect(effective(view(), NANO, 'gpu_per_project')).toBeNull();
	});

	it('is the smallest value, naming where it comes from', () => {
		const v = view({
			deployment: { ...view().deployment, gpu_per_request: 4 },
			limits: [limit(null, 'gpu_per_request', 8), limit(NANO, 'gpu_per_request', 3)],
			ceilings: [ceiling(NANO, 'gpu_per_request', 2), ceiling(F1, 'gpu_per_request', 6)]
		});
		expect(effective(v, null, 'gpu_per_request')).toEqual({ value: 4, source: 'deployment' });
		expect(effective(v, NANO, 'gpu_per_request')).toEqual({
			value: 2,
			source: 'platform_ceiling'
		});
		expect(effective(v, F1, 'gpu_per_request')).toEqual({ value: 4, source: 'deployment' });
	});

	it('names the Project on a tie', () => {
		const v = view({
			deployment: { ...view().deployment, cpu_per_request: 16 },
			limits: [limit(null, 'cpu_per_request', 16)],
			ceilings: [ceiling(NANO, 'cpu_per_request', 16)]
		});
		expect(effective(v, NANO, 'cpu_per_request')).toEqual({ value: 16, source: 'project' });
	});

	it('counts a Platform’s own share apart from the Project-wide total', () => {
		const v = view({
			deployment: { ...view().deployment, gpu_per_project: 3 },
			limits: [limit(null, 'gpu_per_project', 10), limit(NANO, 'gpu_per_project', 6)],
			ceilings: [ceiling(NANO, 'gpu_per_project', 4)]
		});
		expect(effective(v, null, 'gpu_per_project')).toEqual({ value: 3, source: 'deployment' });
		expect(effective(v, NANO, 'gpu_per_project')).toEqual({
			value: 4,
			source: 'platform_ceiling'
		});
		expect(effective(v, F1, 'gpu_per_project')).toBeNull();
	});
});

describe('parseLimit', () => {
	it('takes whole numbers within the maximum and the ceiling', () => {
		expect(parseLimit('gpu_per_project', ' 8 ', 1_000_000, null)).toEqual({ value: 8 });
		expect(parseLimit('gpu_per_project', '4', 1_000_000, 4)).toEqual({ value: 4 });
	});

	it('refuses other input with a sentence', () => {
		for (const typed of ['', '0', '-1', '2.5', 'four', '1e3'])
			expect(parseLimit('gpu_per_project', typed, 1_000_000, null)).toHaveProperty('error');
		expect(parseLimit('gpu_per_project', '1000001', 1_000_000, null)).toEqual({
			error: 'Enter at most 1,000,000.'
		});
		expect(parseLimit('gpu_per_project', '5', 1_000_000, 4)).toEqual({
			error: 'This Platform’s ceiling is 4. A platform administrator sets it.'
		});
	});

	it('reads wall time in minutes and stores seconds', () => {
		expect(parseLimit('walltime_seconds', '90', 100_000_000, null)).toEqual({ value: 5400 });
		expect(parseLimit('walltime_seconds', '61', 100_000_000, 3600)).toEqual({
			error: 'This Platform’s ceiling is 1 h. A platform administrator sets it.'
		});
		expect(typedOf('walltime_seconds', 5400)).toBe('90');
		expect(typedOf('gpu_per_project', null)).toBe('');
	});
});

describe('formatLimit and usageOf', () => {
	it('says wall time in hours and minutes', () => {
		expect(formatLimit('walltime_seconds', 5400)).toBe('1 h 30 min');
		expect(formatLimit('walltime_seconds', 86400)).toBe('24 h');
		expect(formatLimit('walltime_seconds', 600)).toBe('10 min');
		expect(formatLimit('gpu_per_project', null)).toBe('—');
	});

	it('counts only the Project-wide limits’ use', () => {
		const used = { active: 2, cpu: 16, gpu: 3 };
		expect(usageOf('gpu_per_project', used)).toBe(3);
		expect(usageOf('active_per_project', used)).toBe(2);
		expect(usageOf('gpu_per_request', used)).toBeNull();
		expect(usageOf('cpu_per_project', undefined)).toBe(0);
	});
});
