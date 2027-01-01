import { get } from '#lib/api.ts';
import { untrack } from 'svelte';
import { USAGE_TIMEOUT_MS, initialRange, rangeQuery, type Range } from '#lib/usage.ts';

/** Reads the figures of one range of a usage page, within the page's time limit. */
export type UsageReader<T> = (path: string, query: string, timeoutMs: number) => Promise<T>;

/**
 * A usage page's figures for the range picked: the load's answer first (the last 30 days), then
 * read again whenever the range changes. A read that fails keeps the last figures and says so;
 * they are marked as from an earlier range until the range picked has been read.
 *
 * Each read takes the number of the newest read. Every change of the range picked, and every
 * answer of the load, starts a new number, so a read that is still pending becomes out of date:
 * its answer and its failure change nothing. The failure shown belongs to the newest read alone.
 */
export class UsageView<T> {
	range = $state<Range>(initialRange());
	value = $state<T>() as T;
	/** The read of the range picked failed: the figures shown are not its own. */
	failed = $state(false);
	/** The API query of the figures shown; empty for the load's answer, which has no query. */
	#loaded = $state('');
	#again = $state(0);
	/**
	 * The API query of the range picked, or null when it has none. Worked out when the range is
	 * picked and at each try, not from the clock in between: "This month" is another query once the
	 * month ends, and a read on its way then would answer neither.
	 */
	#picked = $derived.by(() => {
		void this.#again;
		return rangeQuery(this.range);
	});
	#newest = 0;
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
		// They are the newest: a read started before them ends uncounted, and the range picked,
		// if it is another one, is read again.
		$effect(() => {
			const first = this.#initial();
			this.value = first;
			this.#loaded = '';
			this.failed = false;
			this.#newest += 1;
			// Asking for the range picked again does not depend on itself: the count is changed
			// outside what this effect follows.
			untrack(() => {
				this.#again += 1;
			});
		});
		// Every change of the range picked makes a pending read out of date, also when no read of
		// the new range starts.
		$effect(() => {
			const { kind, from, to } = this.range;
			void kind;
			void from;
			void to;
			this.#newest += 1;
		});
		$effect(() => {
			void this.#again;
			void rangeQuery(this.range); // Follows the range itself, also when it asks for the same.
			const query = this.#picked;
			// A range with no query (custom dates that are incomplete or reversed) is not being
			// read: nothing is asked and nothing failed, so no failure is shown.
			if (query === null) {
				this.failed = false;
				return;
			}
			// The figures shown are those of the range picked: nothing is read and nothing failed.
			if (query === this.#loaded) {
				this.failed = false;
				return;
			}
			const asked = query;
			const number = ++this.#newest;
			this.failed = false;
			this.#read(this.#path(), asked, USAGE_TIMEOUT_MS).then(
				(answer) => {
					if (number !== this.#newest || this.#picked !== asked) return;
					this.#loaded = asked;
					this.value = answer;
				},
				() => {
					if (number !== this.#newest || this.#picked !== asked) return;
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
		return this.#picked !== null && this.#picked !== this.#loaded;
	}

	/**
	 * The figures shown are the successful answer for the range picked: not a pending or failed
	 * read, and not custom dates that ask for nothing.
	 */
	get current(): boolean {
		return this.#picked !== null && this.#picked === this.#loaded;
	}

	/** Reads the range picked again, after a read that failed. */
	retry(): void {
		this.#again += 1;
	}
}
