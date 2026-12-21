import { get } from '#lib/api.ts';
import { initialRange, rangeQuery, type Range } from '#lib/usage.ts';

/**
 * A usage page's figures for the range picked: the load's answer first (the last 30 days), then
 * read again whenever the range changes. A read that fails keeps the last figures and says so.
 */
export class UsageView<T> {
	range = $state<Range>(initialRange());
	value = $state<T>() as T;
	failed = $state(false);
	#loaded = '';

	constructor(path: () => string, initial: () => T) {
		this.value = initial();
		$effect(() => {
			const query = rangeQuery(this.range);
			if (query === null || query === this.#loaded) return;
			const asked = query;
			get<T>(path() + query).then(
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
}
