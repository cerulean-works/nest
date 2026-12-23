// The hard-coded-string finder's rules (#466): `node --test scripts/strings.test.js`, run by `check:messages`.
import assert from 'node:assert/strict';
import { test } from 'node:test';
import { finder } from './strings.js';

const { english, svelteFindings, tsFindings } = finder({
	names: ['Nest', 'Slurm', 'GPU', 'ID'],
	identifiers: ['Escape']
});
const svelte = (markup) => svelteFindings('x.svelte', markup);
const typescript = (source) => tsFindings('x.ts', source);

test('a phrase starting with a short word reads as English', () => {
	for (const text of [
		'No runs match these filters.',
		'Do not close this window',
		'If you leave, …',
		'Copy the ID',
		'Cancelled'
	])
		assert.ok(english(text), text);
});

test('names, identifiers and code do not', () => {
	for (const text of [
		'Slurm',
		'GPU',
		'Escape',
		'nest-locale',
		'font-mono text-small',
		'/api/account/locale',
		'polite',
		'2-digit',
		'application/json',
		''
	])
		assert.ok(!english(text), text);
});

test("a component's static text prop is checked, not only read attributes", () => {
	assert.equal(svelte('<CopyButton text="Copy the ID" />').length, 1);
	assert.equal(svelte('<Section heading="Recent runs" />').length, 1);
	assert.equal(svelte('<Item group="Go to" />').length, 1);
	assert.equal(svelte('<button aria-label="Close">x</button>').length, 1);
});

test('technical attributes are not', () => {
	assert.deepEqual(
		svelte(
			'<a class="font-mono text-small" href="/console" rel="noopener" data-testid="Some Thing"' +
				' aria-live="polite" variant="ghost" icon="globe">{x}</a>'
		),
		[]
	);
	assert.deepEqual(svelte('<script lang="ts" generics="Row">let x = 1;</script>'), []);
});

test('markup text and literals are checked; code, keywords and i18n-ignore are not', () => {
	assert.equal(svelte('<p>Nothing here</p>').length, 1);
	assert.equal(svelte('<p>{"No runs match these filters."}</p>').length, 1);
	assert.equal(svelte('<p>{ok ? "Saved" : "Not saved"}</p>').length, 2);
	assert.deepEqual(svelte('<code>nest login</code>'), []);
	assert.equal(typescript('const a = `Run ${id} failed`;').length, 1);
	assert.deepEqual(typescript("const a = { keywords: ['log out', 'sign off'] };"), []);
	assert.deepEqual(typescript("// i18n-ignore: an error page's own words\nthrow 'Not found';"), []);
	assert.deepEqual(typescript("import x from 'Some Module';"), []);
});
