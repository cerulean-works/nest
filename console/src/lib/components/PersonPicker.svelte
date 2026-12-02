<script lang="ts">
	import SearchIcon from '@lucide/svelte/icons/search';
	import XIcon from '@lucide/svelte/icons/x';
	import { get, q } from '#lib/api.ts';
	import { describe } from '#lib/messages.ts';
	import type { DirectoryUser } from '#lib/types.ts';
	import Avatar from './Avatar.svelte';
	import CopyButton from './CopyButton.svelte';

	interface Props {
		/** The person chosen; null until one is. */
		value: DirectoryUser | null;
		/** The field's label, e.g. "Owner". */
		label: string;
		id: string;
	}

	let { value = $bindable(), label, id }: Props = $props();

	let text = $state('');
	let found = $state<DirectoryUser[]>([]);
	let searched = $state('');
	let error = $state<string | null>(null);
	let active = $state(0);
	let open = $state(false);
	let timer: ReturnType<typeof setTimeout> | undefined;
	let asked = 0;

	/** The address to send someone who hasn't signed in yet: this Console's own. */
	const signIn = `${location.origin}/console`;

	/** More active matches than shown: ask for a narrower search. */
	let more = $state(false);

	function search() {
		clearTimeout(timer);
		// Each keystroke makes the shown matches and any answer on its way stale: none of them may
		// be chosen for what's typed now.
		const mine = ++asked;
		found = [];
		more = false;
		searched = '';
		error = null;
		const term = text.trim();
		if (term.length < 2) return;
		timer = setTimeout(async () => {
			try {
				// Disabled people can't own a Project: read on past them, a few pages at most.
				const eligible: DirectoryUser[] = [];
				let after: string | null = null;
				for (let pages = 0; pages < 4 && eligible.length < 10; pages++) {
					const page: { users: DirectoryUser[]; next_after: string | null } = await get(
						`/api/admin/users?limit=25&q=${q(term)}${after ? `&after=${q(after)}` : ''}`
					);
					if (mine !== asked) return;
					eligible.push(...page.users.filter((u) => u.status === 'active'));
					after = page.next_after;
					if (!after) break;
				}
				found = eligible;
				more = !!after;
				searched = term;
				active = 0;
				open = true;
			} catch (failure) {
				if (mine !== asked) return;
				error = describe(failure);
			}
		}, 200);
	}

	function choose(user: DirectoryUser) {
		value = user;
		text = '';
		found = [];
		open = false;
	}

	function onkeydown(e: KeyboardEvent) {
		if (!open || !found.length) return;
		if (e.key === 'ArrowDown' || e.key === 'ArrowUp') {
			e.preventDefault();
			active = (active + (e.key === 'ArrowDown' ? 1 : found.length - 1)) % found.length;
		} else if (e.key === 'Enter') {
			e.preventDefault();
			choose(found[active]);
		} else if (e.key === 'Escape') {
			e.stopPropagation();
			open = false;
		}
	}

	const name = (u: DirectoryUser) => u.display_name || u.email || 'Unnamed user';
</script>

<div class="grid gap-1.5">
	<label for={id} class="text-[13px] font-medium">{label}</label>
	{#if value}
		<!-- The choice, as a person rather than an ID. -->
		<div class="flex items-center gap-2.5 rounded-md border border-input px-2.5 py-2">
			<Avatar name={name(value)} />
			<div class="min-w-0 flex-1 text-[13px] leading-tight">
				<p class="truncate font-medium">{name(value)}</p>
				{#if value.email && value.display_name}
					<p class="truncate text-muted-foreground">{value.email}</p>
				{/if}
			</div>
			<button
				type="button"
				{id}
				class="grid size-6 place-items-center rounded-sm text-muted-foreground outline-none hover:text-foreground focus-visible:ring-3 focus-visible:ring-ring/50"
				aria-label="Choose someone else"
				onclick={() => (value = null)}
			>
				<XIcon class="size-3.5" />
			</button>
		</div>
	{:else}
		<div class="relative">
			<SearchIcon
				class="pointer-events-none absolute top-1/2 left-2.5 size-3.5 -translate-y-1/2 text-muted-foreground"
				aria-hidden="true"
			/>
			<input
				{id}
				type="search"
				role="combobox"
				aria-expanded={open && found.length > 0}
				aria-controls="{id}-list"
				aria-activedescendant={open && found.length ? `${id}-opt-${active}` : undefined}
				aria-describedby="{id}-hint"
				autocomplete="off"
				spellcheck="false"
				placeholder="Start typing a name or email, e.g. ada@example.org"
				class="h-8 w-full rounded-md border border-input bg-transparent pr-2.5 pl-8 text-[13px] outline-none placeholder:text-muted-foreground focus-visible:border-ring focus-visible:ring-3 focus-visible:ring-ring/50"
				bind:value={text}
				oninput={search}
				{onkeydown}
				onfocus={() => (open = true)}
				onblur={() => setTimeout(() => (open = false), 150)}
			/>
			{#if open && found.length}
				<ul
					id="{id}-list"
					role="listbox"
					aria-label="People matching “{searched}”"
					class="absolute inset-x-0 top-full z-20 mt-1 max-h-64 overflow-y-auto rounded-md border bg-popover p-1 shadow-md"
				>
					{#each found as user, i (user.id)}
						<li
							id="{id}-opt-{i}"
							role="option"
							aria-selected={i === active}
							class={[
								'flex cursor-default items-center gap-2.5 rounded-sm px-2 py-1.5 text-[13px]',
								i === active && 'bg-accent'
							]}
							onmousedown={(e) => {
								e.preventDefault();
								choose(user);
							}}
							onmousemove={() => (active = i)}
						>
							<Avatar name={name(user)} />
							<span class="min-w-0 flex-1 truncate">
								<span class="font-medium">{name(user)}</span>
								{#if user.email && user.display_name}
									<span class="text-muted-foreground"> · {user.email}</span>
								{/if}
							</span>
						</li>
					{/each}
				</ul>
			{/if}
		</div>
		<p id="{id}-hint" class="text-xs text-muted-foreground">
			Search the people who have signed in to Nest. No user ID needed.
		</p>
		{#if more}
			<p class="text-xs text-muted-foreground" role="status">
				More people match “{searched}” than are listed. Type more of their name or email.
			</p>
		{/if}
		{#if error}
			<p class="text-[13px] text-destructive" role="alert">{error}</p>
		{:else if searched && !found.length}
			<!-- Nobody yet: what to do about it, not a dead end. -->
			<div
				class="rounded-md border border-divider bg-muted/50 px-3 py-2.5 text-[13px]"
				role="status"
			>
				<p>
					Nobody matching “{searched}” has signed in to Nest yet. People appear here after their
					first sign-in. Send them this link, then search again:
				</p>
				<div class="mt-1.5 flex items-center gap-1">
					<code class="min-w-0 truncate font-mono text-[12.5px]">{signIn}</code>
					<CopyButton text={signIn} label="Copy sign-in link" />
				</div>
			</div>
		{/if}
	{/if}
</div>
