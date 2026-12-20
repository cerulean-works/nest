import { describe, expect, it } from 'vitest';
import type { Project } from './api.ts';
import { labelOf, matchesMember, supportLabel, UUID } from './projects.ts';

const project = (id: string, name: string): Project => ({ id, name, role: 'member' });

describe('labelOf', () => {
	it('is the name when no other Project shares it', () => {
		const a = project('11111111-0000-4000-8000-000000000000', 'Alpha');
		const b = project('22222222-0000-4000-8000-000000000000', 'Beta');
		expect(labelOf(a, [a, b])).toBe('Alpha');
	});

	it('adds the ID start for Projects sharing a name, ignoring case', () => {
		const a = project('aaaaaaaa-0000-4000-8000-000000000000', 'Lab');
		const b = project('bbbbbbbb-0000-4000-8000-000000000000', 'lab');
		expect(labelOf(a, [a, b])).toBe('Lab (aaaaaaaa)');
		expect(labelOf(b, [a, b])).toBe('lab (bbbbbbbb)');
	});

	it('grows the ID start until it tells twins apart', () => {
		const a = project('abcdef12-3400-4000-8000-000000000000', 'Lab');
		const b = project('abcdef12-3500-4000-8000-000000000000', 'Lab');
		expect(labelOf(a, [a, b])).toBe('Lab (abcdef12-34)');
		expect(labelOf(b, [a, b])).toBe('Lab (abcdef12-35)');
	});

	it('is the name when the list holds only the Project itself', () => {
		const a = project('abcdef12-3400-4000-8000-000000000000', 'Lab');
		expect(labelOf(a, [a])).toBe('Lab');
		expect(labelOf(a, [])).toBe('Lab');
	});
});

describe('UUID', () => {
	it('accepts a UUID in either case and nothing else', () => {
		expect(UUID.test('569e07a8-9f6f-4065-b8c8-4463d28daa87')).toBe(true);
		expect(UUID.test('569E07A8-9F6F-4065-B8C8-4463D28DAA87')).toBe(true);
		expect(UUID.test('not-a-uuid')).toBe(false);
		expect(UUID.test('569e07a8-9f6f-4065-b8c8-4463d28daa87/x')).toBe(false);
	});
});

describe('supportLabel', () => {
	it('names the expiry of support access', () => {
		const label = supportLabel('2026-12-12T03:00:00+00:00');
		expect(label).toMatch(/^Support access \(expires .*2026.*\)$/);
	});

	it('is nothing for an ordinary membership', () => {
		expect(supportLabel(null)).toBeNull();
		expect(supportLabel(undefined)).toBeNull();
	});
});

describe('matchesMember', () => {
	const ada = { display_name: 'Ada Lovelace', email: 'Ada@Example.org' };
	it('matches name or email, ignoring case and surrounding space', () => {
		expect(matchesMember(ada, '')).toBe(true);
		expect(matchesMember(ada, ' lovel ')).toBe(true);
		expect(matchesMember(ada, 'example.ORG')).toBe(true);
		expect(matchesMember(ada, 'bob')).toBe(false);
	});
	it('copes with a missing name or email', () => {
		expect(matchesMember({ display_name: null }, 'x')).toBe(false);
		expect(matchesMember({ display_name: null, email: 'x@y.z' }, 'x@y')).toBe(true);
	});
});
