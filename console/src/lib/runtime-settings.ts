import { get, MalformedResponseError, RequestTimeoutError } from '#lib/api.ts';
import { m } from '#lib/paraglide/messages.js';
import type {
	Replica,
	ReplicaReport,
	RuntimeSettingField,
	RuntimeSettingSection,
	RuntimeSettings
} from '#lib/types.ts';

/** How long one settings read or write may take before the page gives up on it. */
export const SETTINGS_TIMEOUT_MS = 10_000;

/** A settings answer the page could not trust: it timed out or had the wrong shape. */
export class SettingsAnswerError extends Error {
	constructor(
		readonly kind: 'timeout' | 'malformed',
		message: string
	) {
		super(message);
		this.name = 'SettingsAnswerError';
	}
}

export interface SettingsChangeResult {
	scope: string;
	section: string;
	version: number;
	settings: RuntimeSettings;
}

const isRecord = (value: unknown): value is Record<string, unknown> =>
	typeof value === 'object' && value !== null && !Array.isArray(value);

const isString = (value: unknown): value is string => typeof value === 'string';

const isBoolean = (value: unknown): value is boolean => typeof value === 'boolean';

const isPositiveInt = (value: unknown): value is number =>
	typeof value === 'number' && Number.isInteger(value) && value >= 1;

const isNullableString = (value: unknown): value is string | null =>
	value === null || isString(value);

const isSettingValue = (value: unknown): value is string | number | boolean | null =>
	value === null ||
	isString(value) ||
	isBoolean(value) ||
	(typeof value === 'number' && Number.isFinite(value));

function parseArray<T>(value: unknown, parse: (item: unknown) => T | null): T[] | null {
	if (!Array.isArray(value)) return null;
	const out: T[] = [];
	for (const item of value) {
		const parsed = parse(item);
		if (parsed === null) return null;
		out.push(parsed);
	}
	return out;
}

function parseStringArray(value: unknown): string[] | null {
	if (!Array.isArray(value)) return null;
	return value.every(isString) ? [...value] : null;
}

function parseField(value: unknown): RuntimeSettingField | null {
	if (!isRecord(value)) return null;
	const { key, env, source, value: effective, stored, safety, drifted } = value;
	if (!isString(key) || !isString(env) || !isString(source)) return null;
	if (!isSettingValue(effective) || !isSettingValue(stored)) return null;
	if (safety !== undefined && !isBoolean(safety)) return null;
	if (!isBoolean(drifted)) return null;
	return { key, env, source, value: effective, stored, safety: safety === true, drifted };
}

function parseStored(value: unknown): RuntimeSettingSection['stored'] | undefined {
	if (value === null) return null;
	if (!isRecord(value)) return undefined;
	const { version, schema_version, actor, reason, created_at } = value;
	if (!isPositiveInt(version)) return undefined;
	if (schema_version !== undefined && !isPositiveInt(schema_version)) return undefined;
	if (actor !== undefined && !isString(actor)) return undefined;
	if (reason !== undefined && !isNullableString(reason)) return undefined;
	if (created_at !== undefined && !isNullableString(created_at)) return undefined;
	return {
		version,
		schema_version: schema_version ?? 1,
		actor: actor ?? '',
		reason: reason ?? null,
		created_at: created_at ?? null
	};
}

function parseSection(value: unknown): RuntimeSettingSection | null {
	if (!isRecord(value)) return null;
	const { scope, section, title, schema_version, owner, applied, stored, valid, problems, fields } =
		value;
	if (scope !== 'deployment' && scope !== 'platform') return null;
	if (!isString(section) || !isString(title)) return null;
	if (schema_version !== undefined && !isPositiveInt(schema_version)) return null;
	if (owner !== undefined && owner !== 'database' && owner !== 'bootstrap') return null;
	if (!isBoolean(applied) || !isBoolean(valid)) return null;
	const parsedStored = parseStored(stored);
	if (parsedStored === undefined) return null;
	const parsedProblems = parseStringArray(problems);
	const parsedFields = parseArray(fields, parseField);
	if (!parsedProblems || !parsedFields) return null;
	return {
		scope,
		section,
		title,
		schema_version: schema_version ?? 1,
		owner: owner ?? 'bootstrap',
		applied,
		stored: parsedStored,
		valid,
		problems: parsedProblems,
		fields: parsedFields
	};
}

function parseReport(value: unknown): ReplicaReport | null {
	if (!isRecord(value)) return null;
	const {
		section,
		document_version,
		schema_version,
		bootstrap_digest,
		drifted_fields,
		reported_at
	} = value;
	if (section !== undefined && !isString(section)) return null;
	if (bootstrap_digest !== undefined && !isString(bootstrap_digest)) return null;
	if (
		document_version !== undefined &&
		document_version !== null &&
		!isPositiveInt(document_version)
	)
		return null;
	if (schema_version !== undefined && schema_version !== null && !isPositiveInt(schema_version))
		return null;
	const drifted = parseStringArray(drifted_fields);
	if (!drifted) return null;
	if (reported_at !== undefined && !isNullableString(reported_at)) return null;
	return {
		section: section ?? '',
		document_version: document_version ?? null,
		schema_version: schema_version ?? null,
		bootstrap_digest: bootstrap_digest ?? '',
		drifted_fields: drifted,
		reported_at: reported_at ?? null
	};
}

function parseReplica(value: unknown): Replica | null {
	if (!isRecord(value)) return null;
	const {
		replica_id,
		this: isThis,
		started_at,
		heartbeat_at,
		lease_expires_at,
		live,
		nest_version,
		reports
	} = value;
	if (!isString(replica_id) || !isBoolean(isThis) || !isBoolean(live)) return null;
	if (started_at !== undefined && !isNullableString(started_at)) return null;
	if (!isNullableString(heartbeat_at) || !isNullableString(nest_version)) return null;
	if (lease_expires_at !== undefined && !isNullableString(lease_expires_at)) return null;
	const parsedReports = parseArray(reports, parseReport);
	if (!parsedReports) return null;
	return {
		replica_id,
		this: isThis,
		started_at: started_at ?? null,
		heartbeat_at,
		lease_expires_at: lease_expires_at ?? null,
		live,
		nest_version,
		reports: parsedReports
	};
}

/**
 * Reads every field the page uses and returns a fresh object, or null when one is missing or has
 * the wrong type. Extra fields are left out so the API can grow without breaking this Console.
 */
export function parseRuntimeSettings(value: unknown): RuntimeSettings | null {
	if (!isRecord(value)) return null;
	const { database, sections, replicas } = value;
	if (!isBoolean(database)) return null;
	if ('stale' in value && !isBoolean(value.stale)) return null;
	if ('replicas_error' in value && value.replicas_error !== null && !isString(value.replicas_error))
		return null;
	const parsedSections = parseArray(sections, parseSection);
	const parsedReplicas = parseArray(replicas, parseReplica);
	if (!parsedSections || !parsedReplicas) return null;
	return {
		database,
		stale: value.stale === true,
		replicas_error: typeof value.replicas_error === 'string' ? value.replicas_error : null,
		sections: parsedSections,
		replicas: parsedReplicas
	};
}

/** A write answer must still be a valid settings view with `changed: true` and a valid version. */
export function parseSettingsChange(value: unknown): SettingsChangeResult {
	const settings = parseRuntimeSettings(value);
	if (!settings || !isRecord(value)) {
		throw new SettingsAnswerError('malformed', m.settings_load_malformed());
	}
	const { changed, version, scope, section } = value;
	if (changed !== true || !isPositiveInt(version) || !isString(scope) || !isString(section)) {
		throw new SettingsAnswerError('malformed', m.settings_load_malformed());
	}
	return { scope, section, version, settings };
}

/**
 * Reads `GET /api/admin/settings`, with a time limit, and rejects an answer missing a field the
 * page uses. Non-answer failures (signed out, forbidden, 5xx) keep their own errors.
 */
export async function readRuntimeSettings(
	fetch: typeof globalThis.fetch = globalThis.fetch,
	timeoutMs: number = SETTINGS_TIMEOUT_MS
): Promise<RuntimeSettings> {
	let value: unknown;
	try {
		value = await get<unknown>('/api/admin/settings', fetch, timeoutMs);
	} catch (failure) {
		if (failure instanceof RequestTimeoutError) {
			throw new SettingsAnswerError('timeout', m.settings_load_timeout());
		}
		if (failure instanceof MalformedResponseError) {
			throw new SettingsAnswerError('malformed', m.settings_load_malformed());
		}
		throw failure;
	}
	const settings = parseRuntimeSettings(value);
	if (!settings) throw new SettingsAnswerError('malformed', m.settings_load_malformed());
	return settings;
}
