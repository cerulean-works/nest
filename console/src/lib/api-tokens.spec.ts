import { describe, expect, it } from 'vitest';
import { byState, reach, stateOf, type ApiToken } from './api-tokens.ts';

const token = (over: Partial<ApiToken> = {}): ApiToken => ({
	id: '00000000-0000-0000-0000-000000000001',
	user_id: '00000000-0000-0000-0000-000000000002',
	name: 'Showback',
	prefix: 'nest_pat_00000000',
	scopes: ['usage.read'],
	all_projects: false,
	project_ids: ['p1'],
	created_at: '2026-12-01T00:00:00Z',
	expires_at: '2027-03-01T00:00:00Z',
	last_used_at: null,
	revoked_at: null,
	revoked_reason: null,
	rotated_from: null,
	state: 'active',
	...over
});

describe('API tokens', () => {
	it('says why a token stopped', () => {
		expect(stateOf(token()).text).toBe('Active');
		expect(stateOf(token({ state: 'expired' })).text).toBe('Expired');
		expect(stateOf(token({ state: 'revoked', revoked_reason: 'rotated' })).text).toBe('Replaced');
		expect(stateOf(token({ state: 'revoked', revoked_reason: 'admin' })).text).toBe(
			'Revoked by an administrator'
		);
	});

	it('says what a token reads', () => {
		const names = (id: string) => ({ p1: 'Vision' })[id];
		expect(reach(token(), names)).toBe('GPU usage · Vision');
		expect(reach(token({ project_ids: ['p1', 'p2'] }), names)).toBe('GPU usage · 2 Projects');
		expect(reach(token({ project_ids: ['gone'] }), names)).toBe('GPU usage · a Project you left');
		expect(
			reach(token({ all_projects: true, scopes: ['usage.read', 'users.read_identity'] }), names)
		).toBe('GPU usage, Names and emails · all Projects');
	});

	it('lists active tokens first, newest first', () => {
		const old = token({ id: 'a', created_at: '2026-01-01T00:00:00Z' });
		const recent = token({ id: 'b', created_at: '2026-06-01T00:00:00Z' });
		const revoked = token({ id: 'c', state: 'revoked', created_at: '2026-12-01T00:00:00Z' });
		expect([revoked, old, recent].sort(byState).map((t) => t.id)).toEqual(['b', 'a', 'c']);
	});
});
