import { getKeymap, getPalette, type IconName } from '@cerulean-works/ui';

/** Something a page can do: a ⌘K row and, with `keys`, a shortcut. */
export interface PageAction {
	id: string;
	label: string;
	icon: IconName;
	/** As drawn: `'C'`. Listed in the `?` sheet under the page's name. */
	keys?: string;
	keywords?: string[];
	/** Runs it; for a filter, flips it. */
	run: () => void;
	/** A filter's state: the row is drawn ticked and stays open after a flip. */
	checked?: boolean;
}

/**
 * Registers a page's actions while it is shown, in the palette under `group` and in the keymap.
 * Call while the page initialises; `actions` is read live, so an action can come and go with the
 * caller's role or a filter's state.
 */
export function pageActions(group: () => string, actions: () => PageAction[]): void {
	const keymap = getKeymap();
	const palette = getPalette();
	const keyed = $derived(actions().filter((a) => a.keys));

	$effect(() =>
		keymap.register({
			shortcuts: keyed.map((a) => ({
				id: `page:${a.id}`,
				label: a.label,
				keys: a.keys!,
				group: group(),
				run: a.run
			}))
		})
	);
	$effect(() =>
		palette.source({
			id: 'page',
			// First with nothing typed: what can be done here, above Recent (-1) and where to go.
			order: -2,
			items: () =>
				actions().map((a) => ({
					id: a.id,
					label: a.label,
					group: group(),
					icon: a.icon,
					keywords: a.keywords,
					shortcut: a.keys ? `page:${a.id}` : undefined,
					...(a.checked === undefined
						? { run: a.run }
						: { checked: a.checked, toggle: a.run, stay: true })
				}))
		})
	);
}
