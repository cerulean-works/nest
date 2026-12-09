<script lang="ts">
	import XIcon from '@lucide/svelte/icons/x';
	import { get, q } from '#lib/api.ts';
	import Avatar from '#lib/components/Avatar.svelte';
	import { currentTerm, mergeAddresses, MIN_SUGGEST, SUGGEST_DELAY_MS } from '#lib/invites.ts';
	import type { InviteSuggestion } from '#lib/types.ts';

	interface Props {
		id: string;
		/** The Project's invitations route, e.g. `/api/projects/<id>/invitations`. */
		path: string;
		/** People chosen from the suggestions, by address. */
		chips: string[];
		/** What's typed or pasted: any number of addresses. */
		text: string;
	}

	let { id, path, chips = $bindable(), text = $bindable() }: Props = $props();

	let found = $state<InviteSuggestion[]>([]);
	let active = $state(0);
	let open = $state(false);
	let timer: ReturnType<typeof setTimeout> | undefined;
	let asked = 0;

	function suggest() {
		clearTimeout(timer);
		// Each keystroke makes the shown suggestions, and any answer on its way, stale.
		const mine = ++asked;
		found = [];
		const term = currentTerm(text).term.trim();
		if (term.replace(/\s/g, '').length < MIN_SUGGEST) return;
		timer = setTimeout(async () => {
			try {
				const r = await get<{ users: InviteSuggestion[] }>(
					`${path}/suggestions?q=${q(term)}`
				);
				if (mine !== asked) return;
				// People already chosen aren't offered again.
				const taken = new Set(chips.map((c) => c.toLowerCase()));
				found = r.users.filter((u) => !taken.has(u.email.toLowerCase()));
				active = 0;
				open = true;
			} catch {
				// Suggestions only help: a refusal or a limit leaves typing the address, which always works.
				if (mine === asked) found = [];
			}
		}, SUGGEST_DELAY_MS);
	}

	function choose(person: InviteSuggestion) {
		clearTimeout(timer);
		asked++;
		chips = mergeAddresses(chips, [person.email]);
		text = currentTerm(text).before;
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

	const name = (u: InviteSuggestion) => u.display_name || u.email;
	const showing = $derived(open && found.length > 0);
</script>

<div class="grid gap-1.5">
	<label for={id} class="text-[13px] font-medium">Emails</label>
	{#if chips.length}
		<ul class="flex flex-wrap gap-1.5" aria-label="People chosen">
			{#each chips as chip (chip)}
				<li
					class="inline-flex items-center gap-1 rounded-full border border-input bg-muted/50 py-0.5 pr-1 pl-2.5 text-[12.5px]"
				>
					<span>{chip}</span>
					<button
						type="button"
						class="grid size-5 place-items-center rounded-full text-muted-foreground outline-none hover:text-foreground focus-visible:ring-3 focus-visible:ring-ring/50"
						aria-label="Remove {chip}"
						onclick={() => (chips = chips.filter((c) => c !== chip))}
					>
						<XIcon class="size-3" />
					</button>
				</li>
			{/each}
		</ul>
	{/if}
	<div class="relative">
		<textarea
			{id}
			rows="2"
			role="combobox"
			aria-autocomplete="list"
			aria-expanded={showing}
			aria-controls="{id}-list"
			aria-activedescendant={showing ? `${id}-opt-${active}` : undefined}
			aria-describedby="{id}-hint"
			autocomplete="off"
			spellcheck="false"
			placeholder="ada@example.org, grace@example.org"
			class="min-h-14 w-full resize-y rounded-md border border-input bg-transparent px-2.5 py-1.5 text-[13px] outline-none placeholder:text-muted-foreground focus-visible:border-ring focus-visible:ring-3 focus-visible:ring-ring/50"
			bind:value={text}
			oninput={suggest}
			{onkeydown}
			onblur={() => setTimeout(() => (open = false), 150)}
		></textarea>
		{#if showing}
			<ul
				id="{id}-list"
				role="listbox"
				aria-label="People you can invite"
				class="absolute inset-x-0 top-full z-20 mt-1 max-h-64 overflow-y-auto rounded-md border bg-popover p-1 shadow-md"
			>
				{#each found as person, i (person.email)}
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
							choose(person);
						}}
						onmousemove={() => (active = i)}
					>
						<Avatar name={name(person)} />
						<span class="min-w-0 flex-1 truncate">
							<span class="font-medium">{name(person)}</span>
							{#if person.display_name}
								<span class="text-muted-foreground"> · {person.email}</span>
							{/if}
						</span>
					</li>
				{/each}
			</ul>
		{/if}
	</div>
	<p id="{id}-hint" class="text-xs text-muted-foreground">
		Type or paste addresses, separated by commas, spaces or new lines. Suggestions show people who
		already share a Project with you; anyone else can be invited by their full address.
	</p>
</div>
