<script lang="ts">
	import {
		Avatar,
		Button,
		CopyBlock,
		FormError,
		hint,
		Icon,
		Input,
		Label
	} from '@cerulean-works/ui';
	import { get, q } from '#lib/api.ts';
	import { describe } from '#lib/messages.ts';
	import type { DirectoryUser } from '#lib/types.ts';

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

<!-- The shared Picker filters a list it already holds; this one asks the server as you type, so
     it stays here, drawn with the library's field, avatar and menu surface. -->
<div class="grid gap-1.5">
	<Label for={id}>{label}</Label>
	{#if value}
		<!-- The choice, as a person rather than an ID. -->
		<div class="flex h-8 items-center gap-2 rounded-md border border-input pr-1 pl-2.5 text-body">
			<Avatar name={name(value)} decorative />
			<p class="min-w-0 flex-1 truncate">
				<span class="font-medium">{name(value)}</span>
				{#if value.email && value.display_name}
					<span class="text-muted-foreground"> · {value.email}</span>
				{/if}
			</p>
			<Button
				{id}
				variant="ghost"
				size="icon-xs"
				icon="x"
				class="text-muted-foreground"
				aria-label="Choose someone else"
				{@attach hint('Choose someone else')}
				onclick={() => (value = null)}
			/>
		</div>
	{:else}
		<div class="relative">
			<Icon
				name="search"
				size="sm"
				class="pointer-events-none absolute top-1/2 left-2.5 -translate-y-1/2 text-muted-foreground"
			/>
			<Input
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
				class="pl-8"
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
					class="absolute inset-x-0 top-full z-20 mt-1 max-h-64 overflow-y-auto rounded-lg bg-popover p-1 shadow-popover"
				>
					{#each found as user, i (user.id)}
						<li
							id="{id}-opt-{i}"
							role="option"
							aria-selected={i === active}
							class={[
								'flex h-8 cursor-default items-center gap-2 rounded-sm px-2 text-body',
								i === active && 'bg-foreground/7'
							]}
							onmousedown={(e) => {
								e.preventDefault();
								choose(user);
							}}
							onmousemove={() => (active = i)}
						>
							<Avatar name={name(user)} decorative />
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
		<p id="{id}-hint" class="text-small text-muted-foreground">
			Search the people who have signed in to Nest. No user ID needed.
		</p>
		{#if more}
			<p class="text-small text-muted-foreground" role="status">
				More people match “{searched}” than are listed. Type more of their name or email.
			</p>
		{/if}
		{#if error}
			<FormError {error} />
		{:else if searched && !found.length}
			<!-- Nobody yet: what to do about it, not a dead end. -->
			<div class="grid gap-1.5 text-body" role="status">
				<p>
					Nobody matching “{searched}” has signed in to Nest yet. People appear here after their
					first sign-in. Send them this link, then search again:
				</p>
				<CopyBlock text={signIn} label="Copy sign-in link" />
			</div>
		{/if}
	{/if}
</div>
