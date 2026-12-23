// The hard-coded-string finder behind check-messages.js (#466), kept apart so its rules are tested
// (strings.test.js): what in a Svelte or TypeScript file reads as English a person would see.
import { parse } from 'svelte/compiler';
import ts from 'typescript';

/**
 * The finders for one configuration (messages/i18n-files.json): `names` stay as written in every
 * language, `identifiers` are whole literals that are code, not words.
 */
export function finder(config) {
	/** Words that stay as they are in every language: names and technical terms (see GLOSSARY.md). */
	const NAMES = new Set(config.names ?? []);
	/** Whole literals that are identifiers, not words: key names, header names. */
	const IDENTIFIERS = new Set(config.identifiers ?? []);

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

	/** Attributes whose value is never shown: names, addresses, classes, tokens of a component's API. */
	const TECHNICAL = new Set([
		'class',
		'codeClass',
		'generics',
		'lang',
		'id',
		'for',
		'name',
		'href',
		'src',
		'rel',
		'target',
		'type',
		'role',
		'dir',
		'value',
		'autocomplete',
		'inputmode',
		'pattern',
		'method',
		'action',
		'icon',
		'variant',
		'size',
		'tone',
		'side',
		'align',
		'as',
		'this',
		'slot',
		'key',
		'mode',
		'width',
		'height',
		'viewBox',
		'fill',
		'stroke',
		'd',
		'xmlns'
	]);
	const technical = (name) =>
		TECHNICAL.has(name) || /^(data-|on|bind:|aria-(?!label|description))/.test(name);

	/** Text with a word in it once names are taken out. */
	const words = (text) =>
		text
			.split(/[^\p{L}]+/u)
			.filter((w) => w.length > 1 && !NAMES.has(w))
			.join(' ');

	/**
	 * A literal that reads as English: a capitalized word that isn't a name, or a phrase of two or
	 * more words starting with a letter ("No runs match", "Do not close this window", "if you leave").
	 */
	const english = (text) => {
		if (IDENTIFIERS.has(text)) return false;
		const t = text.trim();
		if (/^[A-Za-z][A-Za-z'’]*(?:,? [a-z][a-z'’]*)+,?\s*[.?!…:]*$/.test(t)) return true;
		if (/\b[A-Z][a-z]{2,}\b/.test(text) && words(text)) {
			// A literal of names only, such as 'GPU' or 'Slurm', is fine.
			return text.split(/[^A-Za-z]+/).some((w) => /^[A-Z][a-z]{2,}$/.test(w) && !NAMES.has(w));
		}
		return false;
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
					// Attributes people read: any words. Any other but a technical one: words that read as
					// English, so a component's own text prop (`text`, `heading`, `group`) is checked too.
					if (
						READ.has(parent.name) ? words(node.data) : !technical(parent.name) && english(node.data)
					)
						add(node, node.data);
				} else if (
					parent?.type === 'Fragment' &&
					!parents.some(
						(p) => p.type === 'RegularElement' && ['code', 'pre', 'kbd'].includes(p.name)
					)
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
			if (
				ts.isImportDeclaration(node) ||
				ts.isExportDeclaration(node) ||
				ts.isLiteralTypeNode(node)
			)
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

	return { english, svelteFindings, tsFindings };
}
