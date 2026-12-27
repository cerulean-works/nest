import { get, MalformedResponseError, q, RequestTimeoutError } from '#lib/api.ts';
import { revoked } from '#lib/components/admin/admin.ts';
import { describe } from '#lib/messages.ts';
import { m } from '#lib/paraglide/messages.js';
import type { InterconnectResult, PlatformDiskCheck, PlatformStorage } from '#lib/types.ts';

/** How long each section's read may take before it reports its own error. */
export const STORAGE_TIMEOUT_MS = 10_000;
export const INTERCONNECT_TIMEOUT_MS = 10_000;

/** The most recent results the interconnect section asks for; the API accepts 1 to 100. */
export const INTERCONNECT_LIMIT = 50;

/** The result of reading a Platform's storage health; a failure stays in its own section. */
export interface PlatformStorageRead {
	storage: PlatformStorage | null;
	error: string | null;
}

/** The result of reading a Platform's recent interconnect results; a failure stays in its section. */
export interface PlatformInterconnectRead {
	results: InterconnectResult[] | null;
	error: string | null;
}

const isRecord = (value: unknown): value is Record<string, unknown> =>
	typeof value === 'object' && value !== null && !Array.isArray(value);

const isCount = (value: unknown): value is number =>
	typeof value === 'number' && Number.isInteger(value) && value >= 0;

const isPositiveCount = (value: unknown): value is number => isCount(value) && value > 0;

const isPercent = (value: unknown): value is number => isCount(value) && value <= 100;

const isTime = (value: unknown): value is string =>
	typeof value === 'string' && value !== '' && Number.isFinite(Date.parse(value));

/** A valid disk check, `null` for none; `undefined` when the answer is malformed. */
function parseDisk(value: unknown): PlatformDiskCheck | null | undefined {
	if (value === null) return null;
	if (!isRecord(value)) return undefined;
	const { level, used_percent, checked_at } = value;
	if (typeof level !== 'string' || !level) return undefined;
	if (used_percent !== null && !isPercent(used_percent)) return undefined;
	if (!isTime(checked_at)) return undefined;
	return { level, used_percent, checked_at };
}

/**
 * Reads a storage answer's fields, or null when one the page uses is missing or mistyped.
 * Extra fields are left out, so the API can grow.
 */
function parseStorage(value: unknown): PlatformStorage | null {
	if (!isRecord(value)) return null;
	const archive = isRecord(value.archive) ? value.archive : null;
	const sweep = isRecord(value.sweep) ? value.sweep : null;
	const input = isRecord(value.input_deletion) ? value.input_deletion : null;
	if (!archive || !sweep || !input) return null;
	const { pending, archived, failed, refused } = archive;
	if (!isCount(pending) || !isCount(archived) || !isCount(failed) || !isCount(refused)) return null;
	const { swept, refused: sweepRefused } = sweep;
	if (!isCount(swept) || !isCount(sweepRefused)) return null;
	const { deleted, missing, refused: inputRefused } = input;
	if (!isCount(deleted) || !isCount(missing) || !isCount(inputRefused)) return null;
	const disk = parseDisk(value.disk);
	if (disk === undefined) return null;
	return {
		archive: { pending, archived, failed, refused },
		sweep: { swept, refused: sweepRefused },
		input_deletion: { deleted, missing, refused: inputRefused },
		disk
	};
}

const INTERCONNECT_STATUSES = new Set(['PASS', 'WARN', 'UNSUPPORTED', 'INCONCLUSIVE', 'SKIPPED']);

/** One well-typed preflight result, or null when the answer is malformed. */
function parseInterconnectResult(value: unknown): InterconnectResult | null {
	if (!isRecord(value)) return null;
	const {
		attempt_id,
		execution_id,
		project_id,
		project_name,
		attempt,
		status,
		reason_code,
		node_count,
		recorded_at
	} = value;
	if (typeof attempt_id !== 'string' || !attempt_id) return null;
	if (typeof execution_id !== 'string' || !execution_id) return null;
	if (typeof project_id !== 'string' || !project_id) return null;
	if (typeof project_name !== 'string' || !project_name) return null;
	if (!isPositiveCount(attempt)) return null;
	if (typeof status !== 'string' || !INTERCONNECT_STATUSES.has(status)) return null;
	if (reason_code !== null && typeof reason_code !== 'string') return null;
	if (!isCount(node_count)) return null;
	if (!isTime(recorded_at)) return null;
	return {
		attempt_id,
		execution_id,
		project_id,
		project_name,
		attempt,
		status,
		reason_code,
		node_count,
		recorded_at
	};
}

/**
 * Reads a recent-results answer's fields, or null when it is malformed. Every result must be
 * well typed and have a unique `attempt_id`; extra fields are left out, so the API can grow.
 */
function parseInterconnect(value: unknown): InterconnectResult[] | null {
	if (!isRecord(value) || !Array.isArray(value.results)) return null;
	const results: InterconnectResult[] = [];
	const seen = new Set<string>();
	for (const item of value.results) {
		const result = parseInterconnectResult(item);
		if (!result || seen.has(result.attempt_id)) return null;
		seen.add(result.attempt_id);
		results.push(result);
	}
	return results;
}

/** Whether the browser aborted the read for its timeout rather than Nest refusing it. */
const isTimeoutFailure = (failure: unknown): boolean => {
	if (typeof failure !== 'object' || failure === null || !('name' in failure)) return false;
	const name = (failure as { name?: unknown }).name;
	return name === 'TimeoutError' || name === 'AbortError';
};

type TimedRead = { ok: true; value: unknown } | { ok: false; failure: unknown; timedOut: boolean };

/**
 * One section's read, with a timeout and a signal the browser aborts too. An admin role revoked
 * mid-read refreshes the shell; the caller turns every failure into its own section's error.
 */
async function readWithTimeout(
	path: string,
	fetch: typeof globalThis.fetch,
	timeoutMs: number
): Promise<TimedRead> {
	const signal = timeoutMs > 0 ? AbortSignal.timeout(timeoutMs) : undefined;
	const timedFetch: typeof globalThis.fetch = (input, init) =>
		fetch(input, signal ? { ...(init ?? {}), signal } : init);

	let timer: ReturnType<typeof setTimeout> | undefined;
	const timeout = new Promise<{ ok: false; failure: null; timedOut: true }>((resolve) => {
		if (timeoutMs > 0)
			timer = setTimeout(() => resolve({ ok: false, failure: null, timedOut: true }), timeoutMs);
	});
	const request = get<unknown>(path, timedFetch).then(
		(value) => ({ ok: true as const, value }),
		(failure: unknown) => ({ ok: false as const, failure, timedOut: false })
	);
	const answer = await Promise.race([request, timeout]);
	if (timer !== undefined) clearTimeout(timer);
	if (!answer.ok) {
		revoked(answer.failure);
		return {
			ok: false,
			failure: answer.failure,
			timedOut: answer.timedOut || isTimeoutFailure(answer.failure)
		};
	}
	return answer;
}

/**
 * Reads a Platform's run storage health on its own, with a timeout. Every failure — a refusal,
 * a timeout, an unreachable Nest or a malformed answer — becomes this section's own error.
 * An admin role revoked mid-read refreshes the shell too.
 */
export async function readPlatformStorage(
	slug: string,
	fetch: typeof globalThis.fetch = globalThis.fetch,
	timeoutMs: number = STORAGE_TIMEOUT_MS
): Promise<PlatformStorageRead> {
	const path = `/api/admin/platforms/${q(slug)}/storage`;
	const answer = await readWithTimeout(path, fetch, timeoutMs);
	if (!answer.ok) {
		const failure = answer.failure;
		return {
			storage: null,
			error:
				answer.timedOut || failure instanceof RequestTimeoutError || isTimeoutFailure(failure)
					? m.platforms_storage_timeout()
					: failure instanceof MalformedResponseError
						? m.platforms_storage_malformed()
						: describe(failure)
		};
	}
	const storage = parseStorage(answer.value);
	return storage
		? { storage, error: null }
		: { storage: null, error: m.platforms_storage_malformed() };
}

/**
 * Reads a Platform's recent interconnect preflight results on its own, with a timeout. Every
 * failure — a refusal, a timeout, an unreachable Nest or a malformed answer — becomes this
 * section's own error; an admin role revoked mid-read refreshes the shell too.
 */
export async function readPlatformInterconnect(
	slug: string,
	fetch: typeof globalThis.fetch = globalThis.fetch,
	timeoutMs: number = INTERCONNECT_TIMEOUT_MS
): Promise<PlatformInterconnectRead> {
	const path = `/api/admin/platforms/${q(slug)}/interconnect?limit=${INTERCONNECT_LIMIT}`;
	const answer = await readWithTimeout(path, fetch, timeoutMs);
	if (!answer.ok) {
		const failure = answer.failure;
		return {
			results: null,
			error:
				answer.timedOut || failure instanceof RequestTimeoutError || isTimeoutFailure(failure)
					? m.platforms_trend_timeout()
					: failure instanceof MalformedResponseError
						? m.platforms_trend_malformed()
						: describe(failure)
		};
	}
	const results = parseInterconnect(answer.value);
	return results
		? { results, error: null }
		: { results: null, error: m.platforms_trend_malformed() };
}
