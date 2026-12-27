import { get, MalformedResponseError, q, RequestTimeoutError } from '#lib/api.ts';
import { revoked } from '#lib/components/admin/admin.ts';
import { describe } from '#lib/messages.ts';
import { m } from '#lib/paraglide/messages.js';
import type { PlatformDiskCheck, PlatformStorage } from '#lib/types.ts';

/** How long the storage read may take before its section reports an error. */
export const STORAGE_TIMEOUT_MS = 10_000;

/** The result of reading a Platform's storage health; a failure stays in its own section. */
export interface PlatformStorageRead {
	storage: PlatformStorage | null;
	error: string | null;
}

const isRecord = (value: unknown): value is Record<string, unknown> =>
	typeof value === 'object' && value !== null && !Array.isArray(value);

const isCount = (value: unknown): value is number =>
	typeof value === 'number' && Number.isInteger(value) && value >= 0;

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

/** Whether the browser aborted the read for its timeout rather than Nest refusing it. */
const isTimeoutFailure = (failure: unknown): boolean => {
	if (typeof failure !== 'object' || failure === null || !('name' in failure)) return false;
	const name = (failure as { name?: unknown }).name;
	return name === 'TimeoutError' || name === 'AbortError';
};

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
	const signal = timeoutMs > 0 ? AbortSignal.timeout(timeoutMs) : undefined;
	const timedFetch: typeof globalThis.fetch = (input, init) =>
		fetch(input, signal ? { ...(init ?? {}), signal } : init);

	let timer: ReturnType<typeof setTimeout> | undefined;
	const timeout = new Promise<null>((resolve) => {
		if (timeoutMs > 0) timer = setTimeout(() => resolve(null), timeoutMs);
	});
	const request = get<unknown>(path, timedFetch).then(
		(value) => ({ value, failure: null }),
		(failure: unknown) => ({ value: null, failure })
	);
	const answer = await Promise.race([request, timeout.then(() => null)]);
	if (timer !== undefined) clearTimeout(timer);
	if (answer === null) return { storage: null, error: m.platforms_storage_timeout() };
	if (answer.failure) {
		revoked(answer.failure);
		const failure = answer.failure;
		return {
			storage: null,
			error:
				failure instanceof RequestTimeoutError || isTimeoutFailure(failure)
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
