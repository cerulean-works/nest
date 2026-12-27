import { describe, expect, it } from 'vitest';
import {
	countText,
	diskHint,
	diskLabel,
	diskTone,
	gpuLabel,
	percentText,
	platformSource,
	platformStatus
} from './platforms.ts';

describe('counts and percentages', () => {
	it('writes whole counts and percentages in the page language', () => {
		expect(countText(0)).toBe('0');
		expect(countText(12345)).toBe('12,345');
		expect(percentText(0)).toBe('0%');
		expect(percentText(85)).toBe('85%');
		expect(percentText(87.25)).toBe('87.3%');
	});
});

describe('Platform labels', () => {
	it('maps active and disabled to their marks, and capitalises an unknown status', () => {
		expect(platformStatus('active')).toEqual({ tone: 'finished', label: 'Active' });
		expect(platformStatus('disabled')).toEqual({ tone: 'idle', label: 'Disabled' });
		expect(platformStatus('draining')).toEqual({ tone: 'idle', label: 'Draining' });
	});

	it('names where the Platform record comes from', () => {
		expect(platformSource('operator')).toBe('Operator');
		expect(platformSource('env')).toBe('Environment');
		expect(platformSource('manual')).toBe('Manual');
	});

	it('marks CPU-only Platforms and says nothing for an older server', () => {
		expect(gpuLabel('none')).toBe('CPU only');
		expect(gpuLabel('available')).toBe('Available');
		expect(gpuLabel(undefined)).toBe('');
	});
});

describe('disk check labels', () => {
	it('maps each known level to a tone, a word and a hint', () => {
		expect(diskTone('ok')).toBe('finished');
		expect(diskTone('high')).toBe('preempting');
		expect(diskTone('critical')).toBe('failed');
		expect(diskTone('unknown')).toBe('idle');
		expect(diskTone('future')).toBe('idle');

		expect(diskLabel('ok')).toBe('OK');
		expect(diskLabel('high')).toBe('High');
		expect(diskLabel('critical')).toBe('Critical');
		expect(diskLabel('unknown')).toBe('Unknown');
		expect(diskLabel('stale')).toBe('Stale');

		expect(diskHint('ok')).toBe('Disk use is below the high threshold.');
		expect(diskHint('high')).toBe('Disk use is at or above the high threshold.');
		expect(diskHint('critical')).toBe('Disk use is at or above the critical threshold.');
		expect(diskHint('unknown')).toBe('The login node didn’t answer the latest disk check.');
		expect(diskHint('stale')).toBeNull();
	});
});
