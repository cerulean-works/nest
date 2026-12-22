import { describe, expect, it } from 'vitest';
import { hashQuery } from './hash.ts';

describe('hashQuery', () => {
	it('reads the query inside the hash, not the outer address', () => {
		const url = new URL('https://nest.example/console?status=pending#/admin/ci-access?status=all');
		expect(hashQuery(url).get('status')).toBe('all');
	});

	it('is empty without a query in the hash', () => {
		expect([...hashQuery(new URL('https://nest.example/console#/admin/ci-access')).keys()]).toEqual(
			[]
		);
		expect([...hashQuery(new URL('https://nest.example/console')).keys()]).toEqual([]);
	});
});
