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
import { parse } from 'svelte/compiler';
import ts from 'typescript';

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

/** Words that stay as they are in every language: names and technical terms (see GLOSSARY.md). */
const NAMES = new Set(config.names);
/** Whole literals that are identifiers, not words: key names, header names. */
const IDENTIFIERS = new Set(config.identifiers);
/** Attributes whose text people read or hear. */
const READ = new Set([
	'aria-label',
	'aria-description',
	'alt',
	'title',
	'label',
	'placeholder',
	'description',
	'message',
	'confirmLabel',
	'cancelLabel'
]);

/** Text with a word in it once names are taken out. */
const words = (text) =>
	text
		.split(/[^\p{L}]+/u)
		.filter((w) => w.length > 1 && !NAMES.has(w))
		.join(' ');

/** A literal that reads as English: a capitalized word, or two or more plain words. */
const english = (text) => {
	if (IDENTIFIERS.has(text)) return false;
	if (/\b[A-Z][a-z]{2,}\b/.test(text) && words(text)) {
		// A literal of names only, such as 'GPU' or 'Slurm', is fine.
		return text.split(/[^A-Za-z]+/).some((w) => /^[A-Z][a-z]{2,}$/.test(w) && !NAMES.has(w));
	}
	return /^[a-z]+(?: [a-z]+)+[.?!]?$/.test(text.trim());
};

function lineOf(source, offset) {
	return source.slice(0, offset).split('\n').length;
}

function ignored(source, line) {
	const lines = source.split('\n');
	return /i18n-ignore/.test(lines[line - 1] ?? '') || /i18n-ignore/.test(lines[line - 2] ?? '');
}

function svelteFindings(path, source) {
	const found = [];
	const add = (node, text) => {
		const line = lineOf(source, node.start);
		if (!ignored(source, line))
			found.push(`${path}:${line}: "${text.trim().replace(/\s+/g, ' ').slice(0, 60)}"`);
	};
	const ast = parse(source, { modern: true });
	const walk = (node, parents) => {
		if (!node || typeof node !== 'object') return;
		if (Array.isArray(node)) return node.forEach((n) => walk(n, parents));
		const parent = parents.at(-1);
		if (node.type === 'Comment' || node.type === 'StyleSheet') return;
		if (
			node.type === 'ImportDeclaration' ||
			(node.type === 'ExportNamedDeclaration' && node.source)
		)
			return;
		if (node.type === 'TSLiteralType' || node.type === 'TSTypeAnnotation') return;
		// A palette row's `keywords` are search terms in English, beside its translated label.
		if (node.type === 'Property' && node.key?.name === 'keywords') return;
		if (node.type === 'Text') {
			if (parent?.type === 'Attribute') {
				if (READ.has(parent.name) && words(node.data)) add(node, node.data);
			} else if (
				parent?.type === 'Fragment' &&
				!parents.some((p) => p.type === 'RegularElement' && ['code', 'pre', 'kbd'].includes(p.name))
			) {
				if (words(node.data)) add(node, node.data);
			}
			return;
		}
		if (node.type === 'Literal' && typeof node.value === 'string') {
			const key = parent?.type === 'Property' && parent.key === node;
			if (!key && english(node.value)) add(node, node.value);
			return;
		}
		if (node.type === 'TemplateElement') {
			if (english(node.value.cooked ?? '')) add(node, node.value.cooked);
			return;
		}
		for (const [k, v] of Object.entries(node)) {
			if (k === 'parent' || k === 'metadata' || k === 'loc') continue;
			if (v && typeof v === 'object') walk(v, [...parents, node]);
		}
	};
	walk(ast, []);
	return found;
}

function tsFindings(path, source) {
	const found = [];
	const file = ts.createSourceFile(path, source, ts.ScriptTarget.Latest, true);
	const visit = (node) => {
		if (ts.isImportDeclaration(node) || ts.isExportDeclaration(node) || ts.isLiteralTypeNode(node))
			return;
		if (ts.isPropertyAssignment(node) && node.name.getText() === 'keywords') return;
		if (
			ts.isStringLiteral(node) ||
			ts.isNoSubstitutionTemplateLiteral(node) ||
			ts.isTemplateHead(node) ||
			ts.isTemplateMiddle(node) ||
			ts.isTemplateTail(node)
		) {
			const parent = node.parent;
			const key = parent && ts.isPropertyAssignment(parent) && parent.name === node;
			if (!key && english(node.text)) {
				const line = file.getLineAndCharacterOfPosition(node.getStart()).line + 1;
				if (!ignored(source, line)) found.push(`${path}:${line}: "${node.text.slice(0, 60)}"`);
			}
		}
		ts.forEachChild(node, visit);
	};
	visit(file);
	return found;
}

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
