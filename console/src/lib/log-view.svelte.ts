/**
 * Whether the log viewer adds light highlighting (tracebacks, ERROR/WARNING prefixes, Nest's own
 * lines in the worker log). On unless turned off; the choice is kept in this browser. ANSI colour
 * a program wrote itself is always shown.
 */
const KEY = 'nest.console.log-highlight';

/** Lines Nest writes in a worker log, not the program: shown muted while highlighting is on. */
export const NEST_LINES =
	/^(Nest worker job_id=|Received execution ID: |Length: \d|Shell-escaped value: |Artifact directory: |Environment ID: |Worker bundle|Runtime ID: |User Python|Environment verified|Environment is not ready|nest: |hint: )/;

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
