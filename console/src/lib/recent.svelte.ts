/**
 * Pages opened lately (a Project, a Project's setup page, a user), newest first, kept in this
 * browser per signed-in user: the command menu lists them first, as Flock's does. Only a page's
 * address and its name are kept, never a token.
 */
export interface Visit {
	href: string;
	label: string;
	kind: 'project' | 'setup' | 'user';
}

const PREFIX = 'nest.console.recent.';
const MAX = 6;

class Recent {
	all = $state<Visit[]>([]);
	#user: string | null = null;

	/** Reads the signed-in user's list (another user on this browser keeps their own). */
	use(user: string) {
		if (user === this.#user) return;
		// A visit recorded before the user was known (a page's effect can run first) is theirs.
		const early = this.#user === null ? this.all : [];
		this.#user = user;
		let stored: Visit[];
		try {
			const raw = JSON.parse(localStorage.getItem(PREFIX + user) ?? '[]');
			stored = Array.isArray(raw) ? raw : [];
		} catch {
			stored = [];
		}
		this.all = [...early, ...stored.filter((v) => !early.some((e) => e.href === v.href))].slice(
			0,
			MAX
		);
		if (early.length) this.#save();
	}

	#save() {
		if (!this.#user) return;
		try {
			localStorage.setItem(PREFIX + this.#user, JSON.stringify(this.all));
		} catch {
			// Kept for this visit.
		}
	}

	record(visit: Visit) {
		this.all = [visit, ...this.all.filter((v) => v.href !== visit.href)].slice(0, MAX);
		this.#save();
	}

	/** A page that's gone (no access any more): dropped from the list. */
	forget(href: string) {
		this.all = this.all.filter((v) => v.href !== href);
		this.#save();
	}
}

export const recent = new Recent();
