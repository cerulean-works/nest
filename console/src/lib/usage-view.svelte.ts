import { get } from '#lib/api.ts';
import { USAGE_TIMEOUT_MS, initialRange, rangeQuery, type Range } from '#lib/usage.ts';

/** Reads the figures of one range of a usage page, within the page's time limit. */
export type UsageReader<T> = (path: string, query: string, timeoutMs: number) => Promise<T>;

/**
 * A usage page's figures for the range picked: the load's answer first (the last 30 days), then
 * read again whenever the range changes. A read that fails keeps the last figures and says so;
 * they are marked as from an earlier range until the range picked has been read.
 */
export class UsageView<T> {
	range = $state<Range>(initialRange());
	value = $state<T>() as T;
	failed = $state(false);
	/** The API query of the figures shown; empty for the load's answer, which has no query. */
	#loaded = $state('');
	#again = $state(0);
	#path: () => string;
	#initial: () => T;
	#read: UsageReader<T>;

	constructor(
		path: () => string,
		initial: () => T,
		read: UsageReader<T> = (path, query, timeoutMs) => get<T>(path + query, undefined, timeoutMs)
	) {
		this.#path = path;
		this.#initial = initial;
		this.#read = read;
		this.value = initial();
		// A load made again after its failure brings new figures, for the range the load asks for.
		$effect(() => {
			const first = this.#initial();
			this.value = first;
			this.#loaded = '';
			this.failed = false;
		});
		$effect(() => {
			void this.#again;
			const query = rangeQuery(this.range);
			if (query === null || query === this.#loaded) return;
			const asked = query;
			this.#read(this.#path(), asked, USAGE_TIMEOUT_MS).then(
				(answer) => {
					if (rangeQuery(this.range) !== asked) return;
					this.#loaded = asked;
					this.value = answer;
					this.failed = false;
				},
				() => {
					this.failed = true;
				}
			);
		});
	}

	/** The API query of the figures shown, for an export of the same range. */
	get query(): string {
		return this.#loaded;
	}

	/** The figures shown are not those of the range picked: its read is pending or has failed. */
	get stale(): boolean {
		const query = rangeQuery(this.range);
		return query !== null && query !== this.#loaded;
	}

	/** Reads the range picked again, after a read that failed. */
	retry(): void {
		this.#again += 1;
	}
}
