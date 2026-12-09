import { describe, expect, it } from 'vitest';
import {
	currentTerm,
	mergeAddresses,
	normalize,
	OUTCOME,
	RETRY,
	splitAddresses,
	summarize,
	toRetry
} from './invites.ts';
import type { InviteOutcome } from './types.ts';

const outcome = (email: string, status: InviteOutcome['status'], emailed = false): InviteOutcome =>
	status === 'created'
		? { email, status, emailed, link: `https://nest.test/${email}` }
		: { email, status };

describe('splitAddresses', () => {
	it('splits on commas, semicolons, spaces and line breaks', () => {
		expect(splitAddresses(' a@x.org, b@x.org;c@x.org\n\nd@x.org\te@x.org ')).toEqual([
			'a@x.org',
			'b@x.org',
			'c@x.org',
			'd@x.org',
			'e@x.org'
		]);
	});

	it('finds nothing in separators alone', () => {
		expect(splitAddresses('')).toEqual([]);
		expect(splitAddresses(' ,; \n')).toEqual([]);
	});
});

describe('mergeAddresses', () => {
	it('keeps the first spelling of each address, in order', () => {
		expect(
			mergeAddresses(['Ada@x.org', ' bo@x.org '], ['ADA@X.ORG', 'cy@x.org', ''], ['bo@x.org'])
		).toEqual(['Ada@x.org', 'bo@x.org', 'cy@x.org']);
	});

	it('compares as the server does', () => {
		expect(normalize('  Ada@Example.ORG ')).toBe('ada@example.org');
	});
});

describe('currentTerm', () => {
	it('is the text after the last separator', () => {
		expect(currentTerm('a@x.org, b@x.org\nann')).toEqual({
			before: 'a@x.org, b@x.org\n',
			term: 'ann'
		});
	});

	it('is the whole text when nothing separates it', () => {
		expect(currentTerm('ann')).toEqual({ before: '', term: 'ann' });
	});

	it('is empty right after a separator', () => {
		expect(currentTerm('a@x.org, ')).toEqual({ before: 'a@x.org, ', term: '' });
	});
});

describe('summarize', () => {
	it('says a single invitation as before', () => {
		expect(summarize([outcome('a@x.org', 'created', true)])).toBe('Invitation sent.');
		expect(summarize([outcome('a@x.org', 'created')])).toBe('Invitation created.');
	});

	it('counts the invitations and the addresses not invited', () => {
		expect(
			summarize([
				outcome('a@x.org', 'created', true),
				outcome('b@x.org', 'created', true),
				outcome('c@x.org', 'already_member')
			])
		).toBe('2 invitations sent. 1 not invited: see below.');
		expect(summarize([outcome('a@x.org', 'created', true), outcome('b@x.org', 'created')])).toBe(
			'2 invitations created.'
		);
		expect(summarize([outcome('a@x.org', 'created'), outcome('nope', 'invalid')])).toBe(
			'1 invitation created. 1 not invited: see below.'
		);
	});

	it('says when nothing was created', () => {
		expect(summarize([outcome('nope', 'invalid')])).toBe(
			'No invitations created. 1 not invited: see below.'
		);
	});
});

describe('toRetry', () => {
	it('keeps only the addresses worth fixing or sending again', () => {
		const results = [
			outcome('a@x.org', 'created'),
			outcome('nope', 'invalid'),
			outcome('b@x.org', 'already_invited'),
			outcome('c@x.org', 'already_member'),
			outcome('d@x.org', 'rate_limited')
		];
		expect(toRetry(results)).toEqual(['nope', 'd@x.org']);
		expect([...RETRY].sort()).toEqual(['invalid', 'rate_limited']);
	});

	it('explains every outcome', () => {
		for (const status of [
			'created',
			'already_invited',
			'already_member',
			'invalid',
			'rate_limited'
		] as const)
			expect(OUTCOME[status]).toBeTruthy();
	});
});
