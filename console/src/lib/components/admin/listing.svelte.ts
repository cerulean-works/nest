import { get, q } from '#lib/api.ts';
import { describe } from '#lib/messages.ts';
import { Newest } from '#lib/newest.ts';
import { revoked } from './admin.ts';

/** What a list is asked with, besides its size and place: its query parameters, empty ones left out. */
type Asked = Record<string, string>;

/** The rows on show, with what they were asked with: Load more goes on with exactly that. */
interface List<Row, A extends Asked> {
	rows: readonly Row[];
	next: string | null;
	asked: A;
}

/** A read: what it asks for, the list that it extends (none for a search), and how it stands. */
interface Read<Row, A extends Asked> {
	asked: A;
	from: List<Row, A> | null;
	pending: boolean;
	error: string | null;
}

/**
 * A Platform page's list, read a page at a time. The first page comes with the load; a search
 * replaces it, Load more extends it. Only the newest read may change the list, its failure and
 * whether one is on its way; one that fails leaves the list as it was.
 */
export class AdminListing<
	Answer extends { next_after: string | null },
	Row extends { id: string },
	A extends Asked
> {
	#path: string;
	#rows: (answer: Answer) => readonly Row[];
	#reads = new Newest();
	#shown = $state.raw<List<Row, A> | null>(null);
	#first: List<Row, A> | null;
	#newest = $state.raw<Read<Row, A> | null>(null);

	/** `first` is the load's answer, which was asked with `plain`. */
	constructor(
		path: string,
		rows: (answer: Answer) => readonly Row[],
		first: () => Answer | null,
		plain: A
	) {
		this.#path = path;
		this.#rows = rows;
		this.#first = $derived.by(() => {
			const answer = first();
			return answer && this.#list(answer, plain);
		});
	}

	/** The list on show; null when the load brought none. */
	get list(): List<Row, A> | null {
		return this.#shown ?? this.#first;
	}

	/** The newest read; null once the load replaced the list that it extends. */
	get #read(): Read<Row, A> | null {
		const read = this.#newest;
		return read?.from && read.from !== this.list ? null : read;
	}

	get pending(): boolean {
		return this.#read?.pending ?? false;
	}

	get error(): string | null {
		return this.#read?.error ?? null;
	}

	/** The choice for the page's controls: the one being read, else that of the list on show. */
	get chosen(): A | null {
		return (this.pending ? this.#read : this.list)?.asked ?? null;
	}

	#list(answer: Answer, asked: A): List<Row, A> {
		return { rows: this.#rows(answer), next: answer.next_after, asked };
	}

	async #ask(asked: A, from: List<Row, A> | null): Promise<Answer | null> {
		const params = ['limit=50'];
		for (const [name, value] of Object.entries({ ...asked, after: from?.next ?? '' }))
			if (value) params.push(`${name}=${q(value)}`);
		const current = this.#reads.start();
		this.#newest = { asked, from, pending: true, error: null };
		let answer: Answer | null = null;
		let error: string | null = null;
		try {
			answer = await get<Answer>(`${this.#path}?${params.join('&')}`);
		} catch (failure) {
			if (!revoked(failure)) error = describe(failure);
		}
		if (!current()) return null;
		this.#newest = { asked, from, pending: false, error };
		return answer;
	}

	/** Shows the list asked with `asked` in place of this one, once it is read. */
	async search(asked: A): Promise<void> {
		const answer = await this.#ask(asked, null);
		if (answer) this.#shown = this.#list(answer, asked);
	}

	/** Adds the next rows; not while another read is on its way. */
	async more(): Promise<void> {
		const from = this.list;
		if (!from?.next || this.pending) return;
		const answer = await this.#ask(from.asked, from);
		// The load may have brought a new first page meanwhile.
		if (!answer || this.list !== from) return;
		const seen = from.rows.map((row) => row.id);
		const { rows, next } = this.#list(answer, from.asked);
		this.#shown = {
			...from,
			rows: [...from.rows, ...rows.filter((r) => !seen.includes(r.id))],
			next
		};
	}
}
