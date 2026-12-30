/**
 * Tells the newest of a page's reads of one thing from the older ones, whose answers may arrive
 * after it. Only the newest read may change what the page shows: its text, its failure and
 * whether it is loading.
 *
 * A read that `start` or `drop` made out of date changes nothing any more, its own loading flag
 * included, so whoever drops a read ends its loading.
 */
export class Newest {
	#number = 0;

	/** Starts a read, which makes every earlier one out of date. The answer says whether it is still the newest. */
	start(): () => boolean {
		const number = ++this.#number;
		return () => number === this.#number;
	}

	/** Makes every read so far out of date, with no new one in their place. */
	drop(): void {
		this.#number += 1;
	}
}
