// The Console's message check (#466), run in CI after the build's compile step:
//
// 1. Every language in project.inlang/settings.json has every message, and no other: the same
//    keys, each a non-empty string with the same `{inputs}` as English.
// 2. Every message is used: `m.<key>` appears somewhere under src/.
// 3. No user-visible English is written into a translated file (messages/i18n-files.json):
//    markup text, the text of attributes people read (`aria-label`, `title`, `label`, ...) and
//    string literals that read as words. Technical identifiers are allowed; a line that must keep
//    a literal says why with `i18n-ignore` on it or the line before.
//
// Every source file under src/ is either translated or listed in `pending` (the pages still to
// translate), so a new file is checked unless someone lists it there on purpose.
//
// Usage: node scripts/check-messages.js [--report] (with --report, every finding in every file,
// pending ones included, for moving a file across).
import { readdirSync, readFileSync } from 'node:fs';
import { join } from 'node:path';
import { fileURLToPath } from 'node:url';
import { finder } from './strings.js';

const ROOT = fileURLToPath(new URL('..', import.meta.url));
const read = (path) => readFileSync(join(ROOT, path), 'utf8');
const report = process.argv.includes('--report');
const problems = [];
const fail = (message) => problems.push(message);

// --- 1. The same messages in every language ------------------------------------------------

const settings = JSON.parse(read('project.inlang/settings.json'));
const pattern = settings['plugin.inlang.messageFormat'].pathPattern;
const catalogs = Object.fromEntries(
	settings.locales.map((locale) => {
		const raw = JSON.parse(read(pattern.replace('{locale}', locale)));
		delete raw.$schema;
		return [locale, raw];
	})
);
const base = catalogs[settings.baseLocale];
const inputs = (text) =>
	[...text.matchAll(/\{(\w+)\}/g)]
		.map((x) => x[1])
		.sort()
		.join(',');

for (const [locale, catalog] of Object.entries(catalogs)) {
	for (const key of Object.keys(base))
		if (!(key in catalog)) fail(`messages/${locale}.json: missing "${key}"`);
	for (const [key, text] of Object.entries(catalog)) {
		if (!(key in base)) fail(`messages/${locale}.json: "${key}" is not in ${settings.baseLocale}`);
		else if (typeof text !== 'string' || !text.trim())
			fail(`messages/${locale}.json: "${key}" is empty or not text`);
		else if (inputs(text) !== inputs(base[key]))
			fail(
				`messages/${locale}.json: "${key}" has inputs {${inputs(text)}}, not {${inputs(base[key])}}`
			);
	}
}

// --- The source files ---------------------------------------------------------------------

/** Source files under src/, as paths from console/, without tests and generated messages. */
function sources(dir = 'src') {
	return readdirSync(join(ROOT, dir), { withFileTypes: true }).flatMap((entry) => {
		const path = `${dir}/${entry.name}`;
		if (entry.isDirectory())
			return path === 'src/lib/paraglide' || path === 'src/test-stubs' ? [] : sources(path);
		// Tests and their harnesses (`*Harness.svelte`) are not the Console.
		return /\.(svelte|ts)$/.test(entry.name) &&
			!/(\.(spec|test)\.ts|Harness\.svelte)$/.test(entry.name)
			? [path]
			: [];
	});
}
const files = sources().sort();

// --- 2. Every message used ----------------------------------------------------------------

const code = files.map(read).join('\n');
for (const key of Object.keys(base))
	if (!new RegExp(`\\bm\\.${key}\\b`).test(code))
		fail(`messages/${settings.baseLocale}.json: "${key}" is never used (m.${key})`);

// --- 3. No hard-coded English in translated files ------------------------------------------

const config = JSON.parse(read('messages/i18n-files.json'));
const pending = new Set(config.pending);
for (const path of pending)
	if (!files.includes(path)) fail(`messages/i18n-files.json: pending "${path}" doesn't exist`);

const { svelteFindings, tsFindings } = finder(config);

let translated = 0;
for (const path of files) {
	const checked = !pending.has(path);
	if (!checked && !report) continue;
	const source = read(path);
	const found = path.endsWith('.svelte') ? svelteFindings(path, source) : tsFindings(path, source);
	if (checked) {
		translated += 1;
		found.forEach((f) => fail(`${f} is hard-coded: put it in messages/ (or i18n-ignore it)`));
	} else if (report) {
		console.log(`pending ${path}: ${found.length} strings`);
	}
}

if (problems.length) {
	console.error(problems.join('\n'));
	console.error(`\n${problems.length} problems. See messages/README.md.`);
	process.exit(1);
}
console.log(
	`Messages: ${Object.keys(base).length} in ${settings.locales.join(', ')}; ` +
		`${translated} translated files checked, ${pending.size} pending.`
);
// Shown so the check's log names what is left (#466 PR 2 empties it).
if (pending.size) console.log(`Pending:\n  ${[...pending].join('\n  ')}`);
