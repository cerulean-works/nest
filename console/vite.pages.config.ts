import tailwindcss from '@tailwindcss/vite';
import { defineConfig, type Plugin } from 'vite';

// The auth listener's own pages (src/pages/pages.css) as one stylesheet and its fonts, built from
// the Console's tokens and committed beside the Console build. File names carry no hash: the
// listener's server-rendered pages link `/console/pages/pages.css` and send `no-store`.
const OUT = '../src/nest/auth/console_assets/pages';

/**
 * The pages run no script, so they can't set the Console's `.dark` class: its token block
 * becomes the same values under `prefers-color-scheme: dark`. A custom-property block holds no
 * nested braces; anything other than exactly one such block fails the build.
 */
function darkFromSystem(): Plugin {
	return {
		name: 'nest-pages-dark-from-system',
		generateBundle(_, bundle) {
			for (const file of Object.values(bundle)) {
				if (file.type !== 'asset' || !file.fileName.endsWith('.css')) continue;
				const css = String(file.source);
				const blocks = css.match(/\.dark\{[^{}]*\}/g) ?? [];
				if (blocks.length !== 1 || css.replace(blocks[0], '').includes('.dark')) {
					this.error(`expected one .dark token block in ${file.fileName}, found ${blocks.length}`);
				}
				file.source = css.replace(
					/\.dark\{([^{}]*)\}/,
					'@media (prefers-color-scheme:dark){:root{$1}}'
				);
			}
		}
	};
}

export default defineConfig({
	plugins: [tailwindcss(), darkFromSystem()],
	// Font URLs relative to the stylesheet, which the listener serves at /console/pages/.
	base: './',
	build: {
		outDir: OUT,
		emptyOutDir: true,
		// Fonts as files: the pages' CSP admits fonts from 'self' only, never a data: URL.
		assetsInlineLimit: 0,
		rollupOptions: {
			input: { pages: 'src/pages/pages.css' },
			output: { assetFileNames: '[name][extname]' }
		}
	}
});
