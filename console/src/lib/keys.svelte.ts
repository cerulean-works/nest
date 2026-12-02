import type { Attachment } from 'svelte/attachments';

/** A key meant for a field, or one with a modifier: not the page's to take. */
export function typing(e: KeyboardEvent): boolean {
	if (e.metaKey || e.ctrlKey || e.altKey) return true;
	const t = e.target;
	return (
		t instanceof Element &&
		!!t.closest('input, textarea, select, [contenteditable]') &&
		!t.closest('[data-state="closed"]')
	);
}

/** A dialog, menu or list box is open, and takes the keys itself. */
export function layerOpen(): boolean {
	return [
		...document.querySelectorAll(
			'[role="dialog"], [role="alertdialog"], [role="menu"], [role="listbox"]'
		)
	].some((el) => !el.closest('[data-state="closed"]'));
}

/**
 * Flock's list keys: j and k (and the arrows, once a row is picked) move a cursor over the rows
 * marked `data-keyrow` inside the element; Enter opens the row's first link; Esc lets go. The row
 * in the cursor carries `data-cursor`, for its style.
 */
export function listKeys(): Attachment<HTMLElement> {
	return (node) => {
		// The row itself, not its position: rows that come and go (a refresh) can't move the
		// cursor onto another one, and a row that's gone lets go of the cursor.
		let row: HTMLElement | null = null;
		const rows = () => [...node.querySelectorAll<HTMLElement>('[data-keyrow]')];
		const mark = (list: HTMLElement[]) => {
			list.forEach((r) => r.toggleAttribute('data-cursor', r === row));
			row?.scrollIntoView({ block: 'nearest' });
		};
		const onkeydown = (e: KeyboardEvent) => {
			if (e.defaultPrevented || typing(e) || layerOpen()) return;
			const list = rows();
			if (row && !list.includes(row)) row = null;
			if (!list.length) return;
			const at = row ? list.indexOf(row) : -1;
			const down = e.key === 'j' || (row && e.key === 'ArrowDown');
			const up = e.key === 'k' || (row && e.key === 'ArrowUp');
			if (down || up) {
				e.preventDefault();
				row = list[Math.max(0, Math.min(list.length - 1, at < 0 ? 0 : at + (down ? 1 : -1)))];
				mark(list);
			} else if (
				row &&
				e.key === 'Enter' &&
				// A focused control (a row's Decline, a link) answers Enter itself.
				!(e.target instanceof Element && e.target.closest('a[href], button, [role="button"]'))
			) {
				e.preventDefault();
				row.querySelector<HTMLElement>('a[href], button')?.click();
			} else if (row && e.key === 'Escape') {
				row = null;
				mark(list);
			}
		};
		const onpointermove = () => {
			if (!row) return;
			row = null;
			mark(rows());
		};
		window.addEventListener('keydown', onkeydown);
		node.addEventListener('pointermove', onpointermove);
		return () => {
			window.removeEventListener('keydown', onkeydown);
			node.removeEventListener('pointermove', onpointermove);
		};
	};
}
