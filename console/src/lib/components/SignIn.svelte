<script lang="ts">
	import { LOGIN_URL, RETURN_KEY } from '#lib/api.ts';
	import NestMark from '#lib/components/NestMark.svelte';
	import { Button } from '#lib/components/ui/button/index.js';

	interface Props {
		/** The page's one heading, centred under the mark. */
		title: string;
		/** Why this shows: signed out, or Nest out of reach. */
		message?: string | null;
		/** Nest could not be reached: a Try again button in place of signing in. */
		onretry?: () => void;
	}

	let { title, message = null, onretry }: Props = $props();

	/** Keeps the page asked for (`#/projects/<id>`) for when sign-in comes back. */
	function remember() {
		try {
			if (location.hash.startsWith('#/')) sessionStorage.setItem(RETURN_KEY, location.hash);
			else sessionStorage.removeItem(RETURN_KEY);
		} catch {
			// Storage refused (private browsing): sign-in lands on Home.
		}
	}
</script>

<!-- Signed out: Flock's sign-in card (360px, the mark and a 22px title centred at its head), on
     the base plane. Signing in is a full navigation to Google and back to /console. -->
<main class="flex h-full items-center justify-center overflow-y-auto bg-sidebar px-4 py-16">
	<div
		class="w-full max-w-90 rounded-2xl bg-background px-8 pt-10 pb-8 shadow-[0_1px_2px_rgb(0_0_0/0.06),0_16px_48px_-12px_rgb(0_0_0/0.18)] ring-1 ring-foreground/8"
	>
		<div class="flex justify-center"><NestMark class="size-8" /></div>
		<h1 class="mt-5 text-center text-[22px] leading-7 font-medium tracking-[-0.015em] text-balance">
			{title}
		</h1>
		{#if message}
			<p class="mt-2 text-center text-[14px] leading-[1.45] text-muted-foreground" role="status">
				{message}
			</p>
		{/if}
		<div class="mt-7">
			{#if onretry}
				<Button variant="outline" class="h-10 w-full text-sm" onclick={onretry}>Try again</Button>
			{:else}
				<Button
					variant="outline"
					class="h-10 w-full gap-2.5 text-sm"
					href={LOGIN_URL}
					onclick={remember}
					data-sveltekit-reload
				>
					<!-- Google's "G" mark, in its own colors, as Google's sign-in guidelines ask. -->
					<svg viewBox="0 0 48 48" class="size-[18px]" aria-hidden="true">
						<path
							fill="#EA4335"
							d="M24 9.5c3.54 0 6.71 1.22 9.21 3.6l6.85-6.85C35.9 2.38 30.47 0 24 0 14.62 0 6.51 5.38 2.56 13.22l7.98 6.19C12.43 13.72 17.74 9.5 24 9.5z"
						/>
						<path
							fill="#4285F4"
							d="M46.98 24.55c0-1.57-.15-3.09-.38-4.55H24v9.02h12.94c-.58 2.96-2.26 5.48-4.78 7.18l7.73 6c4.51-4.18 7.09-10.36 7.09-17.65z"
						/>
						<path
							fill="#FBBC05"
							d="M10.53 28.59c-.48-1.45-.76-2.99-.76-4.59s.27-3.14.76-4.59l-7.98-6.19C.92 16.46 0 20.12 0 24c0 3.88.92 7.54 2.56 10.78l7.97-6.19z"
						/>
						<path
							fill="#34A853"
							d="M24 48c6.48 0 11.93-2.13 15.89-5.81l-7.73-6c-2.15 1.45-4.92 2.3-8.16 2.3-6.26 0-11.57-4.22-13.47-9.91l-7.98 6.19C6.51 42.62 14.62 48 24 48z"
						/>
					</svg>
					Continue with Google
				</Button>
				<p class="mt-4 text-center text-xs text-balance text-muted-foreground">
					Nest never asks for your HPC password or one-time code.
				</p>
			{/if}
		</div>
	</div>
</main>
