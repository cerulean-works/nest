/**
 * Short messages after a change ("Platform granted."), shown at the foot of the window and read
 * by screen readers. No toast library: the Console's CSP admits no inline style attributes.
 */
export interface Note {
	id: number;
	text: string;
	tone: 'ok' | 'bad';
}

export const notes = $state<Note[]>([]);
let next = 0;

export function notify(text: string, tone: Note['tone'] = 'ok') {
	const id = ++next;
	notes.push({ id, text, tone });
	setTimeout(() => dismiss(id), tone === 'bad' ? 8000 : 4000);
}

export function dismiss(id: number) {
	const i = notes.findIndex((n) => n.id === id);
	if (i >= 0) notes.splice(i, 1);
}
