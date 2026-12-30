import type { PaletteController } from '@cerulean-works/ui';
import { flushSync } from 'svelte';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { page, userEvent } from 'vitest/browser';
import { render } from 'vitest-browser-svelte';
import appHtml from '../app.html?raw';
import ThemeMenus from '../test-stubs/ThemeMenus.svelte';
import type { Shell } from './api.ts';
import { setTheme, type Theme } from './theme.svelte.ts';

const shell = {
	session: { user_id: 'u1', display_name: 'Ada', email: null },
	projects: [],
	invitations: 0,
	admin: false
} as unknown as Shell;
const root = document.documentElement;
const CHOICES = ['Light', 'Dark', 'System'];

/** What the page keeps for the next visit; its path hides it from a test's own address. */
let cookies: string[];
beforeEach(() => {
	cookies = [];
	vi.spyOn(document, 'cookie', 'set').mockImplementation((value) => void cookies.push(value));
	// The state is the module's, so each test starts from the same one.
	setTheme('system');
	cookies = [];
});
afterEach(() => {
	vi.restoreAllMocks();
	vi.unstubAllGlobals();
	root.lang = 'en';
	delete root.dataset.locales;
	delete root.dataset.theme;
	root.classList.remove('dark');
});

/** Both menus on one page. */
function menus() {
	let palette!: PaletteController;
	render(ThemeMenus, { shell, ready: (p: PaletteController) => (palette = p) });
	flushSync();
	const text = (e: Element) => e.textContent!.trim();
	return {
		account: {
			open: () => page.getByRole('button', { name: /Ada/ }).click(),
			choose: (label: string) => page.getByRole('menuitemradio', { name: label }).click(),
			/** The choices listed, and those marked as the current one. */
			async shows() {
				await expect.poll(() => document.querySelector('[role=menuitemradio]')).not.toBeNull();
				// The first group; the language's, where there is one, comes after it.
				const group = document.querySelector('[role=menu] [role=group]:has([role=menuitemradio])')!;
				const items = [...group.querySelectorAll('[role=menuitemradio]')];
				return {
					listed: items.map(text),
					current: items.filter((i) => i.getAttribute('aria-checked') === 'true').map(text)
				};
			},
			async close() {
				await userEvent.keyboard('{Escape}');
				await expect.poll(() => document.querySelector('[role=menu]')).toBeNull();
			}
		},
		palette: {
			/** Opens the palette at its appearance level, as its Theme row does. */
			open() {
				palette.show();
				flushSync();
				const row = palette.rows.find((r) => r.item.icon === 'palette')!;
				palette.choose(row);
				flushSync();
			},
			choose(label: string) {
				palette.choose(palette.rows.find((r) => r.item.label === label)!);
				flushSync();
			},
			shows: () => {
				flushSync();
				const options = [...document.querySelectorAll('[role=option]')];
				return {
					listed: options.map((o) => text(o.querySelector('.truncate')!)),
					current: options
						.filter((o) => o.querySelector('[aria-label=Current]'))
						.map((o) => text(o.querySelector('.truncate')!))
				};
			},
			close() {
				palette.close();
				flushSync();
			}
		}
	};
}

/** The page and the cookie carry `theme`. */
function kept(theme: Theme, dark: boolean) {
	expect(root.dataset.theme).toBe(theme);
	expect(root.classList.contains('dark')).toBe(dark);
	expect(cookies).toEqual([
		`nest-theme=${theme}; path=/console; max-age=31536000; samesite=strict`
	]);
}

describe('the appearance, chosen in one menu', () => {
	it('shows in the command palette when it was chosen in the account menu', async () => {
		const { account, palette } = menus();
		palette.open();
		expect(palette.shows()).toEqual({ listed: CHOICES, current: ['System'] });
		palette.close();
		await account.open();
		await account.choose('Dark');
		kept('dark', true);
		await account.close();
		palette.open();
		expect(palette.shows()).toEqual({ listed: CHOICES, current: ['Dark'] });
	});

	it('shows in the account menu when it was chosen in the command palette', async () => {
		const { account, palette } = menus();
		await account.open();
		expect(await account.shows()).toEqual({ listed: CHOICES, current: ['System'] });
		await account.close();
		palette.open();
		palette.choose('Dark');
		kept('dark', true);
		// It stays open there, and another may follow.
		expect(palette.shows().current).toEqual(['Dark']);
		cookies = [];
		palette.choose('Light');
		kept('light', false);
		expect(palette.shows().current).toEqual(['Light']);
		palette.close();
		await account.open();
		expect(await account.shows()).toEqual({ listed: CHOICES, current: ['Light'] });
	});

	it('shows at once in a menu that is open', async () => {
		const { account, palette } = menus();
		palette.open();
		setTheme('dark');
		expect(palette.shows().current).toEqual(['Dark']);
		palette.close();
		await account.open();
		setTheme('light');
		flushSync();
		expect((await account.shows()).current).toEqual(['Light']);
	});

	it('is named in the page’s language in both menus', async () => {
		root.dataset.locales = 'en zh-TW';
		root.lang = 'zh-TW';
		const { account, palette } = menus();
		palette.open();
		const shown = { listed: ['淺色', '深色', '跟隨系統'], current: ['跟隨系統'] };
		expect(palette.shows()).toEqual(shown);
		palette.close();
		await account.open();
		expect(await account.shows()).toEqual(shown);
	});
});

describe('the first paint', () => {
	/** Runs app.html's own script with the cookies `saved`; returns the operating system's switch. */
	function paint(saved: string) {
		const real = window.matchMedia.bind(window);
		const system = Object.assign(new EventTarget(), { matches: false });
		vi.stubGlobal('matchMedia', (query: string) =>
			query === '(prefers-color-scheme: dark)' ? system : real(query)
		);
		vi.spyOn(document, 'cookie', 'get').mockReturnValue(saved);
		const script = /<script>([^]*?)<\/script>/.exec(appHtml)![1];
		new Function(script)();
		return (dark: boolean) => {
			system.matches = dark;
			system.dispatchEvent(new Event('change'));
		};
	}

	it('follows the operating system while both menus show System', async () => {
		const turn = paint('');
		const { account, palette } = menus();
		palette.open();
		for (const dark of [true, false, true]) {
			turn(dark);
			expect(root.classList.contains('dark')).toBe(dark);
			expect(palette.shows().current).toEqual(['System']);
		}
		palette.choose('Light');
		turn(true);
		expect(root.classList.contains('dark')).toBe(false);
		// Chosen again, System takes up the system's setting at once.
		palette.choose('System');
		expect(root.classList.contains('dark')).toBe(true);
		palette.choose('Dark');
		turn(false);
		expect(root.classList.contains('dark')).toBe(true);
		palette.choose('System');
		expect(root.classList.contains('dark')).toBe(false);
		palette.close();
		await account.open();
		expect((await account.shows()).current).toEqual(['System']);
	});

	it.each([
		['nest-theme=dark', 'dark', true],
		['a=b; nest-theme=light; c=d', 'light', false],
		['nest-theme=sepia', 'system', false],
		['', 'system', false]
	])('reads the cookie "%s" as %s', (saved, theme, dark) => {
		root.classList.toggle('dark', !dark);
		paint(saved);
		expect(root.dataset.theme).toBe(theme);
		expect(root.classList.contains('dark')).toBe(dark);
	});
});
