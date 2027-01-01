<script lang="ts">
	import { Button, hint, Icon, Input } from '@cerulean-works/ui';
	import { renderLog } from '#lib/ansi.ts';
	import {
		EMPTY_SEARCH,
		indexLog,
		MAX_MATCHES,
		markLog,
		searchLog,
		stepMatch,
		type MatchHit
	} from '#lib/log-search.ts';
	import { logHighlight } from '#lib/log-view.svelte.ts';
	import { untrack } from 'svelte';
	import { m } from '#lib/paraglide/messages.js';

	interface Props {
		/** The log as read, escape sequences and all. */
		text: string;
		/** The accessible name. */
		name: string;
		/** Mute Nest's own lines: the worker log. */
		platform?: boolean;
		height?: string;
		/** Offer literal search over this loaded log. */
		searchable?: boolean;
		/** Whether the search bar is open; the toolbar that toggles it owns this. */
		searchOpen?: boolean;
		/** The log window the search belongs to: another one clears the query. */
		source?: string;
		/** Called when the reader closes the search from inside it. */
		onsearchclose?: () => void;
	}

	// A line's end, kept as text in the preformatted block.
	const NL = '\n';
	// Highlighting adds a marker and never a background, so every terminal colour keeps its
	// measured contrast against the log's own background.
	const MATCH = 'underline decoration-link decoration-2 underline-offset-2';
	const CURRENT = `${MATCH} rounded-xs outline outline-2 outline-link`;

	let {
		text,
		name,
		platform = false,
		height = 'max-h-128',
		searchable = false,
		searchOpen = false,
		source = '',
		onsearchclose
	}: Props = $props();

	const uid = $props.id();

	const lines = $derived(
		renderLog(text, { highlight: logHighlight.on, platform: logHighlight.on && platform })
	);

	let pre = $state<HTMLPreElement | null>(null);
	let input = $state<HTMLInputElement | null>(null);
	// The query and the selection belong to one source and one log text: changing either makes a
	// held value stale at once, and the effects below forget it instead of letting it return.
	let held = $state({ source: '', query: '', text: '', index: 0 });
	let seenSource = untrack(() => source);
	let seenText = untrack(() => text);

	const active = $derived(searchable && searchOpen);
	const query = $derived(held.source === source ? held.query : '');
	// Built once per rendered log while the search is open, not per query or navigation.
	const index = $derived(active ? indexLog(lines) : null);
	const found = $derived(index && query ? searchLog(index, query) : EMPTY_SEARCH);
	const total = $derived(found.matches.length);
	const current = $derived(
		held.source === source && held.query === query && held.text === text && held.index < total
			? held.index
			: 0
	);
	const marked = $derived(active && total ? markLog(lines, found, current) : null);
	const count = $derived.by(() => {
		if (!query) return '';
		if (!total) return m.exec_detail_search_none();
		const size = found.limited ? `${total}+` : String(total);
		return m.exec_detail_search_count({ current: String(current + 1), total: size });
	});

	function hitClass(hit: MatchHit): string {
		return hit === 2 ? CURRENT : hit === 1 ? MATCH : '';
	}

	// Closing the search forgets its query.
	$effect(() => {
		if (!active) held = { source: '', query: '', text: '', index: 0 };
	});

	// Another log window starts with no query; new text in the same window keeps the query but
	// starts again at the first match, so a moved or truncated log never keeps an old current.
	$effect(() => {
		if (source !== seenSource) {
			seenSource = source;
			seenText = text;
			held = { source: '', query: '', text, index: 0 };
		} else if (text !== seenText) {
			seenText = text;
			held = { ...held, text, index: 0 };
		}
	});

	// Opening the search moves focus into it, ready to type.
	$effect(() => {
		if (active) input?.focus();
	});

	// A new match or a changed result brings the current match into the log's own scroll box,
	// without scrolling the page around it.
	$effect(() => {
		const marks = marked;
		if (!active || !total || !pre || !marks) return;
		void current;
		const target = pre.querySelector<HTMLElement>('[data-match="current"]');
		if (!target) return;
		const box = pre.getBoundingClientRect();
		const at = target.getBoundingClientRect();
		const pad = 12; // the pre's p-3
		if (at.top < box.top + pad) pre.scrollTop -= box.top + pad - at.top;
		else if (at.bottom > box.bottom - pad) pre.scrollTop += at.bottom - (box.bottom - pad);
	});

	function setQuery(value: string) {
		held = { source, query: value, text, index: 0 };
	}

	function move(delta: 1 | -1) {
		if (!total) return;
		held = { source, query, text, index: stepMatch(current, total, delta) };
	}

	function onkeydown(event: KeyboardEvent) {
		if (event.key === 'Enter' && event.target === input) {
			event.preventDefault();
			move(event.shiftKey ? -1 : 1);
		} else if (event.key === 'Escape') {
			event.preventDefault();
			event.stopPropagation();
			onsearchclose?.();
		}
	}
</script>

{#if active}
	<!-- Search belongs to this loaded text only: it sends nothing and runs nowhere else. -->
	<!-- svelte-ignore a11y_no_noninteractive_element_interactions -->
	<div
		class="mb-2 flex flex-col gap-1.5"
		role="search"
		aria-label={m.exec_detail_search()}
		{onkeydown}
	>
		<div class="flex flex-wrap items-center gap-2">
			<div class="relative min-w-0 flex-1 basis-56">
				<Icon
					name="search"
					size="sm"
					class="pointer-events-none absolute top-1/2 left-2.5 -translate-y-1/2 text-muted-foreground"
				/>
				<Input
					bind:ref={input}
					type="search"
					class="pl-8"
					autocomplete="off"
					spellcheck="false"
					placeholder={m.exec_detail_search_placeholder()}
					aria-label={m.exec_detail_search()}
					aria-describedby="{uid}-scope"
					value={query}
					oninput={(event) => setQuery(event.currentTarget.value)}
				/>
			</div>
			<div class="flex items-center gap-1 max-sm:w-full">
				<span
					class="min-w-14 text-small text-muted-foreground tabular-nums max-sm:flex-1"
					role="status"
					aria-live="polite"
					aria-atomic="true">{count}</span
				>
				<Button
					type="button"
					size="icon-bar"
					variant="quiet"
					icon="chevron-up"
					aria-label={m.exec_detail_search_previous()}
					disabled={!total}
					onclick={() => move(-1)}
					{@attach hint(m.exec_detail_search_previous())}
				/>
				<Button
					type="button"
					size="icon-bar"
					variant="quiet"
					icon="chevron-down"
					aria-label={m.exec_detail_search_next()}
					disabled={!total}
					onclick={() => move(1)}
					{@attach hint(m.exec_detail_search_next())}
				/>
				<Button
					type="button"
					size="icon-bar"
					variant="quiet"
					icon="x"
					aria-label={m.exec_detail_search_close()}
					onclick={() => onsearchclose?.()}
					{@attach hint(m.exec_detail_search_close())}
				/>
			</div>
		</div>
		<p id="{uid}-scope" class="text-small text-muted-foreground">
			{m.exec_detail_search_scope()}
		</p>
		{#if found.limited}
			<p class="text-small text-muted-foreground">
				{m.exec_detail_search_capped({ max: String(MAX_MATCHES) })}
			</p>
		{/if}
	</div>
{/if}

<!-- Text nodes and class names only, never markup: Svelte escapes every span. Focusable, so the
keyboard scrolls it (WCAG 2.1.1). -->
<!-- svelte-ignore a11y_no_noninteractive_tabindex -->
<pre
	bind:this={pre}
	class={[
		'w-full overflow-auto rounded-md bg-card p-3 font-mono text-small leading-[1.5] break-words whitespace-pre-wrap',
		height
	]}
	tabindex="0"
	aria-label={name}>{#each lines as line, i (i)}{@const hits = marked?.get(i)}<span
			class={line.kind === 'platform' ? 'text-muted-foreground' : undefined}
			>{#if hits}{#each hits as span, j (j)}{#if span.cls || span.hit}<span
							class={[span.cls, hitClass(span.hit)]}
							data-match={span.hit === 2 ? 'current' : span.hit === 1 ? 'match' : undefined}
							>{span.text}</span
						>{:else}{span.text}{/if}{/each}{:else}{#each line.spans as span, j (j)}{#if span.cls}<span
							class={span.cls}>{span.text}</span
						>{:else}{span.text}{/if}{/each}{/if}</span
		>{NL}{/each}</pre>
