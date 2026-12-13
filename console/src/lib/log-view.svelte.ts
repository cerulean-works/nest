/**
 * Whether the log viewer adds light highlighting (tracebacks, ERROR/WARNING prefixes, Nest's own
 * lines in the worker log). On unless turned off; the choice is kept in this browser. ANSI colour
 * a program wrote itself is always shown.
 */
const KEY = 'nest.console.log-highlight';

class LogHighlight {
	on = $state(true);

	constructor() {
		try {
			if (typeof localStorage !== 'undefined') this.on = localStorage.getItem(KEY) !== 'off';
		} catch {
			// Storage is unavailable: on, for this visit.
		}
	}

	set(value: boolean) {
		this.on = value;
		try {
			localStorage.setItem(KEY, value ? 'on' : 'off');
		} catch {
			// Kept for this visit.
		}
	}
}

export const logHighlight = new LogHighlight();
