/* eslint-disable @typescript-eslint/no-explicit-any -- malformed fixtures assign wrong JSON types */
import { describe, expect, it, vi } from 'vitest';
import { ApiError } from '#lib/api.ts';
import { m } from '#lib/paraglide/messages.js';
import {
	parseRuntimeSettings,
	parseSettingsChange,
	readRuntimeSettings,
	SETTINGS_TIMEOUT_MS,
	SettingsAnswerError
} from './runtime-settings.ts';

const field = {
	key: 'console.controller_address',
	env: 'NEST_CONSOLE_CONTROLLER_ADDRESS',
	source: 'database',
	value: 'nest.example.ts.net:50051',
	stored: 'nest.example.ts.net:50051',
	safety: false,
	drifted: false
};

const section = {
	scope: 'deployment',
	section: 'console',
	title: 'Console connection',
	schema_version: 1,
	owner: 'database',
	applied: true,
	stored: {
		version: 1,
		schema_version: 1,
		actor: 'admin',
		reason: 'adopt',
		created_at: '2026-12-01T00:00:00Z'
	},
	valid: true,
	problems: [],
	fields: [field]
};

const report = {
	section: 'console',
	document_version: 1,
	schema_version: 1,
	bootstrap_digest: 'a'.repeat(64),
	drifted_fields: ['console.controller_address'],
	reported_at: '2026-12-01T00:00:00Z'
};

const replica = {
	replica_id: '0b8f1c9e-3f43-4c1a-9a57-5d1f0f7c2e11',
	this: true,
	started_at: '2026-12-01T00:00:00Z',
	heartbeat_at: '2026-12-01T00:00:01Z',
	lease_expires_at: '2026-12-01T00:01:31Z',
	live: true,
	nest_version: '0.1.0',
	reports: [report]
};

const view = {
	database: true,
	stale: false,
	replicas_error: null,
	sections: [section],
	replicas: [replica]
};

const clone = <T>(value: T): T => JSON.parse(JSON.stringify(value)) as T;

const json = (status: number, body: unknown) =>
	new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json' } });

describe('parseRuntimeSettings', () => {
	it('accepts a valid view and drops extra fields so the API can grow', () => {
		const withExtras = {
			...clone(view),
			future_top: true,
			configuration_file: 'nest.toml',
			loaded_at: '2026-12-01T00:00:00Z',
			unsupported_sections: [],
			replica_id: replica.replica_id,
			sections: [
				{
					...clone(section),
					future_section: 1,
					stored: { ...clone(section.stored), future_stored: true },
					fields: [{ ...clone(field), future_field: true }]
				}
			],
			replicas: [
				{
					...clone(replica),
					future_replica: true,
					reports: [{ ...clone(report), future_report: true }]
				}
			]
		};
		const parsed = parseRuntimeSettings(withExtras);
		expect(parsed).toEqual(view);
		expect(parsed).not.toHaveProperty('future_top');
		expect(parsed?.sections[0]).not.toHaveProperty('future_section');
		expect(parsed?.sections[0].stored).not.toHaveProperty('future_stored');
		expect(parsed?.sections[0].fields[0]).not.toHaveProperty('future_field');
		expect(parsed?.replicas[0]).not.toHaveProperty('future_replica');
		expect(parsed?.replicas[0].reports[0]).not.toHaveProperty('future_report');
	});

	it('accepts no stored version, no reason, no created_at, no replica report version', () => {
		const blank = clone(view);
		blank.sections[0].owner = 'bootstrap';
		Object.assign(blank.sections[0], { stored: null });
		Object.assign(blank.replicas[0].reports[0], { document_version: null });
		Object.assign(blank.replicas[0].reports[0], { schema_version: null });
		Object.assign(blank, { stale: false, replicas_error: 'unavailable' });
		expect(parseRuntimeSettings(blank)).not.toBeNull();
	});

	it('requires stale boolean and replicas_error string or null when present', () => {
		const noStale = clone(view) as Record<string, unknown>;
		delete noStale.stale;
		expect(parseRuntimeSettings(noStale)).not.toBeNull();
		expect(parseRuntimeSettings({ ...clone(view), stale: 'false' })).toBeNull();
		expect(parseRuntimeSettings({ ...clone(view), stale: null })).toBeNull();
		expect(parseRuntimeSettings({ ...clone(view), replicas_error: 1 })).toBeNull();
		const noReplicaError = clone(view) as Record<string, unknown>;
		delete noReplicaError.replicas_error;
		expect(parseRuntimeSettings(noReplicaError)).not.toBeNull();
	});

	it('accepts a view that omits fields the page does not use', () => {
		const minimal = {
			database: true,
			sections: [
				{
					scope: 'deployment',
					section: 'console',
					title: 'Console connection',
					schema_version: 1,
					owner: 'bootstrap',
					applied: true,
					stored: null,
					valid: true,
					problems: [],
					fields: [
						{
							key: 'console.controller_address',
							env: 'NEST_CONSOLE_CONTROLLER_ADDRESS',
							source: 'env',
							value: 'nest.example.ts.net:50051',
							stored: null,
							drifted: false
						}
					]
				}
			],
			replicas: [
				{
					replica_id: replica.replica_id,
					this: true,
					heartbeat_at: replica.heartbeat_at,
					live: true,
					nest_version: null,
					reports: [{ schema_version: null, drifted_fields: ['console.controller_address'] }]
				}
			]
		};
		const parsed = parseRuntimeSettings(minimal);
		expect(parsed).not.toBeNull();
		expect(parsed?.sections[0].schema_version).toBe(1);
		expect(parsed?.sections[0].owner).toBe('bootstrap');
		expect(parsed?.sections[0].fields[0].safety).toBe(false);
		expect(parsed?.replicas[0].started_at).toBeNull();
		expect(parsed?.replicas[0].reports[0].drifted_fields).toEqual(['console.controller_address']);
	});

	const malformedTop: [string, unknown][] = [
		['null', null],
		['an array', []],
		['a string', 'settings'],
		['missing database', { ...clone(view), database: undefined }],
		['non-boolean database', { ...clone(view), database: 'true' }],
		['missing sections', { ...clone(view), sections: undefined }],
		['non-array sections', { ...clone(view), sections: {} }],
		['missing replicas', { ...clone(view), replicas: undefined }],
		['non-array replicas', { ...clone(view), replicas: {} }]
	];
	for (const [name, body] of malformedTop) {
		it(`rejects malformed top-level view: ${name}`, () => {
			expect(parseRuntimeSettings(body)).toBeNull();
		});
	}

	const malformedSections: [string, (s: Record<string, any>) => void][] = [
		['missing stored', (s) => delete s.stored],
		['a string stored', (s) => (s.stored = '1')],
		['a missing stored.version', (s) => delete s.stored.version],
		['a null stored.version', (s) => (s.stored.version = null)],
		['a string stored.version', (s) => (s.stored.version = '1')],
		['a zero stored.version', (s) => (s.stored.version = 0)],
		['a fractional stored.version', (s) => (s.stored.version = 1.5)],
		['a missing stored.schema_version', (s) => delete s.stored.schema_version],
		['a string stored.schema_version', (s) => (s.stored.schema_version = '1')],
		['a missing stored.actor', (s) => delete s.stored.actor],
		['a null stored.actor', (s) => (s.stored.actor = null)],
		['a numeric stored.reason', (s) => (s.stored.reason = 1)],
		['a missing stored.created_at', (s) => delete s.stored.created_at],
		['a numeric stored.created_at', (s) => (s.stored.created_at = 1)],
		['a missing scope', (s) => delete s.scope],
		['an unknown scope', (s) => (s.scope = 'other')],
		['a missing section', (s) => delete s.section],
		['a numeric title', (s) => (s.title = 1)],
		['a missing schema_version', (s) => delete s.schema_version],
		['a null schema_version', (s) => (s.schema_version = null)],
		['a string schema_version', (s) => (s.schema_version = '1')],
		['a zero schema_version', (s) => (s.schema_version = 0)],
		['a missing owner', (s) => delete s.owner],
		['a null owner', (s) => (s.owner = null)],
		['an unknown owner', (s) => (s.owner = 'server')],
		['a missing applied', (s) => delete s.applied],
		['a null applied', (s) => (s.applied = null)],
		['a string applied', (s) => (s.applied = 'true')],
		['a missing valid', (s) => delete s.valid],
		['a null valid', (s) => (s.valid = null)],
		['a string valid', (s) => (s.valid = 'true')],
		['a missing problems', (s) => delete s.problems],
		['a null problems', (s) => (s.problems = null)],
		['a non-array problems', (s) => (s.problems = 'bad')],
		['a non-string problem', (s) => (s.problems = [1])],
		['a missing fields', (s) => delete s.fields],
		['a null fields', (s) => (s.fields = null)],
		['a non-array fields', (s) => (s.fields = {})],
		['a null field', (s) => (s.fields = [null])],
		['a field missing key', (s) => delete s.fields[0].key],
		['a field missing env', (s) => delete s.fields[0].env],
		['a field missing source', (s) => delete s.fields[0].source],
		['a field missing value', (s) => delete s.fields[0].value],
		['a field missing stored', (s) => delete s.fields[0].stored],
		['a field missing drifted', (s) => delete s.fields[0].drifted],
		['a numeric field key', (s) => (s.fields[0].key = 1)],
		['a numeric field env', (s) => (s.fields[0].env = 1)],
		['a numeric field source', (s) => (s.fields[0].source = 1)],
		['an object field value', (s) => (s.fields[0].value = {})],
		['an object stored field value', (s) => (s.fields[0].stored = [])],
		['a string field safety', (s) => (s.fields[0].safety = 'false')],
		['a numeric field drifted', (s) => (s.fields[0].drifted = 0)]
	];
	for (const [name, mutate] of malformedSections) {
		it(`rejects malformed section: ${name}`, () => {
			const body = clone(view);
			mutate(body.sections[0] as Record<string, any>);
			expect(parseRuntimeSettings(body)).toBeNull();
		});
	}

	const malformedReplicas: [string, (r: Record<string, any>) => void][] = [
		['a null replica', () => {}],
		['a missing replica_id', (r) => delete r.replica_id],
		['a numeric replica_id', (r) => (r.replica_id = 1)],
		['a missing this', (r) => delete r.this],
		['a string this', (r) => (r.this = 'true')],
		['a numeric started_at', (r) => (r.started_at = 1)],
		['a numeric heartbeat_at', (r) => (r.heartbeat_at = 1)],
		['a numeric lease_expires_at', (r) => (r.lease_expires_at = 1)],
		['a missing live', (r) => delete r.live],
		['a numeric live', (r) => (r.live = 1)],
		['a numeric nest_version', (r) => (r.nest_version = 1)],
		['a missing reports', (r) => delete r.reports],
		['a non-array reports', (r) => (r.reports = {})],
		['a null report', (r) => (r.reports = [null])],
		['a string document_version', (r) => (r.reports[0].document_version = '1')],
		['a zero document_version', (r) => (r.reports[0].document_version = 0)],
		['a missing report schema_version', (r) => delete r.reports[0].schema_version],
		['a string schema_version', (r) => (r.reports[0].schema_version = '1')],
		['a missing drifted_fields', (r) => delete r.reports[0].drifted_fields],
		['a non-array drifted_fields', (r) => (r.reports[0].drifted_fields = 'x')],
		['a non-string drifted field', (r) => (r.reports[0].drifted_fields = [1])],
		['a numeric reported_at', (r) => (r.reports[0].reported_at = 1)]
	];
	for (const [name, mutate] of malformedReplicas) {
		it(`rejects malformed replica: ${name}`, () => {
			const body = clone(view);
			if (name === 'a null replica') body.replicas = [null as any];
			else mutate(body.replicas[0] as Record<string, any>);
			expect(parseRuntimeSettings(body)).toBeNull();
		});
	}
});

describe('parseSettingsChange', () => {
	const answer = {
		...clone(view),
		changed: true,
		scope: 'deployment',
		section: 'console',
		version: 2
	};

	it('accepts a changed view with a valid version', () => {
		const parsed = parseSettingsChange(answer);
		expect(parsed.version).toBe(2);
		expect(parsed.scope).toBe('deployment');
		expect(parsed.section).toBe('console');
		expect(parsed.settings).toEqual(view);
	});

	const malformed: [string, unknown][] = [
		['not an object', null],
		[
			'missing changed',
			(() => {
				const v = clone(answer);
				delete (v as any).changed;
				return v;
			})()
		],
		['changed false', { ...clone(answer), changed: false }],
		['changed string', { ...clone(answer), changed: 'true' }],
		[
			'missing version',
			(() => {
				const v = clone(answer);
				delete (v as any).version;
				return v;
			})()
		],
		['null version', { ...clone(answer), version: null }],
		['string version', { ...clone(answer), version: '2' }],
		['zero version', { ...clone(answer), version: 0 }],
		['fractional version', { ...clone(answer), version: 1.5 }],
		[
			'missing scope',
			(() => {
				const v = clone(answer);
				delete (v as any).scope;
				return v;
			})()
		],
		['numeric section', { ...clone(answer), section: 1 }],
		['malformed view', { ...clone(answer), database: 'yes' }]
	];
	for (const [name, body] of malformed) {
		it(`rejects malformed write answer: ${name}`, () => {
			expect(() => parseSettingsChange(body)).toThrow(SettingsAnswerError);
		});
	}
});

describe('readRuntimeSettings', () => {
	it('reads the settings route and returns the sanitized view', async () => {
		const fetch = vi.fn<typeof globalThis.fetch>(async () =>
			json(200, { ...clone(view), configuration_file: 'nest.toml' })
		);
		const result = await readRuntimeSettings(fetch);
		expect(result).toEqual(view);
		expect(fetch).toHaveBeenCalledTimes(1);
		expect(fetch.mock.calls[0][0]).toBe('/api/admin/settings');
	});

	it('reports a non-JSON 200 answer as malformed', async () => {
		const fetch = vi.fn(async () => new Response('not json', { status: 200 }));
		await expect(readRuntimeSettings(fetch)).rejects.toMatchObject({
			name: 'SettingsAnswerError',
			kind: 'malformed',
			message: m.settings_load_malformed()
		});
	});

	it('reports a JSON 200 answer with the wrong shape as malformed', async () => {
		const fetch = vi.fn(async () => json(200, { ...clone(view), database: 'yes' }));
		await expect(readRuntimeSettings(fetch)).rejects.toMatchObject({
			name: 'SettingsAnswerError',
			kind: 'malformed',
			message: m.settings_load_malformed()
		});
	});

	it('times out a read that never answers and aborts its signal', async () => {
		expect(SETTINGS_TIMEOUT_MS).toBe(10_000);
		let signal: AbortSignal | undefined;
		const hang: typeof globalThis.fetch = (_input, init) => {
			signal = init?.signal as AbortSignal | undefined;
			return new Promise<Response>(() => {});
		};
		const started = Date.now();
		await expect(readRuntimeSettings(hang, 20)).rejects.toMatchObject({
			name: 'SettingsAnswerError',
			kind: 'timeout',
			message: m.settings_load_timeout()
		});
		expect(signal).toBeInstanceOf(AbortSignal);
		expect(signal?.aborted).toBe(true);
		expect(Date.now() - started).toBeLessThan(2000);
	});

	it('maps a fetch abort rejection to a timeout', async () => {
		const fetch = vi.fn(async () => {
			throw new DOMException('aborted', 'AbortError');
		});
		await expect(readRuntimeSettings(fetch, 1000)).rejects.toMatchObject({
			name: 'SettingsAnswerError',
			kind: 'timeout'
		});
	});

	it('keeps a server refusal as an ApiError', async () => {
		const fetch = vi.fn(async () => json(503, { error: 'runtime_settings_unavailable' }));
		await expect(readRuntimeSettings(fetch)).rejects.toBeInstanceOf(ApiError);
	});
});
