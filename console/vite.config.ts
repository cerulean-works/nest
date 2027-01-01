import { fileURLToPath } from 'node:url';
import { paraglideVitePlugin } from '@inlang/paraglide-js';
import tailwindcss from '@tailwindcss/vite';
import { defineConfig } from 'vitest/config';
import { playwright } from '@vitest/browser-playwright';
import adapter from '@sveltejs/adapter-static';
import { sveltekit } from '@sveltejs/kit/vite';
import { svelte } from '@sveltejs/vite-plugin-svelte';

// The built Console is committed into the Python package, which serves it at /console with no
// Node at run time. CI rebuilds it and fails if the committed files differ.
const OUT = '../src/nest/auth/console_assets/app';

// The messages in messages/{locale}.json, compiled to one function per message (#466). The page's
// language is chosen by the listener (`console_locale` in console.py) and read from <html lang>
// (#lib/i18n.ts), so the strategy is that one, then English. Keep in step with `pnpm run i18n`.
const messages = () =>
	paraglideVitePlugin({
		project: './project.inlang',
		outdir: './src/lib/paraglide',
		strategy: ['custom-nest', 'baseLocale']
	});

export default defineConfig({
	// Every asset as a file: the CSP admits images from 'self' only, never a data: URL.
	build: { assetsInlineLimit: 0 },
	plugins: [
		messages(),
		tailwindcss(),
		sveltekit({
			compilerOptions: {
				// Force runes mode for the project, except for libraries. Can be removed in svelte 6.
				runes: ({ filename }) =>
					filename.split(/[/\\]/).includes('node_modules') ? undefined : true
			},
			// One page, rendered in the browser: the listener serves index.html at /console and the
			// hashed files under /console/_app/.
			adapter: adapter({ pages: OUT, assets: OUT, fallback: 'index.html', strict: true }),
			paths: { base: '/console', relative: false },
			// Pages live in the address's hash (/console#/projects/<id>), as the Console's always
			// have, so old links keep working and the server needs no route per page.
			router: { type: 'hash' },
			// The same build on every machine: no timestamp in the version, so CI's rebuild matches.
			version: { name: 'console', pollInterval: 0 },
			// One script and one stylesheet. The listener's own pages (src/nest/auth/web.py) link
			// that stylesheet too, and the server refuses to start unless the built index.html links
			// exactly one: keep 'single', or teach `_stylesheet` in console.py to find the right one.
			output: { bundleStrategy: 'single' }
		})
	],
	test: {
		expect: { requireAssertions: true },
		projects: [
			{
				// Components in a real browser, without SvelteKit: its plugin has no test page to serve.
				plugins: [
					messages(),
					tailwindcss(),
					svelte({
						compilerOptions: {
							runes: ({ filename }) =>
								filename.split(/[/\\]/).includes('node_modules') ? undefined : true
						}
					})
				],
				resolve: {
					conditions: ['browser'],
					// SvelteKit's modules, which only its plugin provides.
					alias: {
						'$app/navigation': fileURLToPath(
							new URL('./src/test-stubs/app-navigation.ts', import.meta.url)
						),
						'$app/paths': fileURLToPath(new URL('./src/test-stubs/app-paths.ts', import.meta.url)),
						'$app/state': fileURLToPath(
							new URL('./src/test-stubs/app-state.svelte.ts', import.meta.url)
						)
					}
				},
				test: {
					name: 'client',
					browser: {
						enabled: true,
						provider: playwright(),
						instances: [{ browser: 'chromium', headless: true }]
					},
					include: ['src/**/*.svelte.{test,spec}.{js,ts}']
				}
			},
			{
				extends: './vite.config.ts',
				test: {
					name: 'server',
					environment: 'node',
					include: ['src/**/*.{test,spec}.{js,ts}'],
					exclude: ['src/**/*.svelte.{test,spec}.{js,ts}']
				}
			}
		]
	}
});
