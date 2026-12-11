<script lang="ts" module>
	export interface Column {
		id: string;
		label: string;
		/** Right-aligned, for numbers and dates. */
		align?: 'end';
		/**
		 * Shown once the table's own width reaches this size, not the window's: the sidebar (open,
		 * resized or hidden) leaves the page column narrower than the window.
		 */
		from?: 'sm' | 'md' | 'lg';
		/** The header says nothing (an actions column). */
		quiet?: boolean;
		/** Takes the spare width (names). */
		fill?: boolean;
		/** With `fill`: the cell gives way (its text truncates) rather than widening the table. */
		clip?: boolean;
	}

	/** On the link in a row's main cell: it covers the whole row. */
	export const ROW_LINK =
		'outline-none after:absolute after:inset-0 focus-visible:after:ring-3 focus-visible:after:ring-ring/50 focus-visible:after:ring-inset';
</script>

<script lang="ts" generics="T">
	import type { Snippet } from 'svelte';
	import { listKeys } from '#lib/keys.svelte.ts';

	interface Props {
		columns: Column[];
		rows: readonly T[];
		key: (row: T) => string;
		cell: Snippet<[T, string]>;
		/** The table's name, for screen readers. */
		label: string;
		empty?: Snippet;
		footer?: Snippet;
	}

	let { columns, rows, key, cell, label, empty, footer }: Props = $props();

	// Container widths (see `@container` below): 30rem is a phone, 42rem a tablet or a narrow
	// window beside the sidebar, 56rem the page column of a wide window.
	const SHOWN = {
		sm: 'hidden @min-[30rem]:table-cell',
		md: 'hidden @min-[42rem]:table-cell',
		lg: 'hidden @min-[56rem]:table-cell'
	};
	const cls = (c: Column) => [
		'px-2 first:pl-0 last:pr-0',
		c.from && SHOWN[c.from],
		c.align === 'end' && 'text-right tabular-nums',
		c.fill ? ['w-full', c.clip && 'max-w-0'] : 'whitespace-nowrap'
	];
</script>

<!-- Flock's list: a quiet header, hairline rows, j/k to move and Enter to open. Its columns
     follow the table's own width; a table still too wide scrolls inside its box, never the page. -->
<div class="@container w-full [scrollbar-width:thin] overflow-x-auto">
	<table class="w-full border-collapse text-[13px]" aria-label={label}>
		<thead>
			<tr class="h-9 border-b border-divider text-left text-xs font-medium text-muted-foreground">
				{#each columns as c (c.id)}
					<th scope="col" class={[cls(c), 'font-medium']}>
						{#if c.quiet}<span class="sr-only">{c.label}</span>{:else}{c.label}{/if}
					</th>
				{/each}
			</tr>
		</thead>
		<tbody {@attach listKeys()}>
			{#each rows as row (key(row))}
				<tr
					class="relative h-10 border-b border-divider hover:bg-muted data-cursor:bg-muted data-cursor:shadow-[inset_2px_0_0_var(--ring)]"
					data-keyrow
				>
					{#each columns as c (c.id)}
						<td class={[cls(c), 'py-1.5']}>{@render cell(row, c.id)}</td>
					{/each}
				</tr>
			{:else}
				{#if empty}
					<tr class="border-b border-divider">
						<td colspan={columns.length} class="py-6 text-muted-foreground">{@render empty()}</td>
					</tr>
				{/if}
			{/each}
		</tbody>
	</table>
</div>
{#if footer}
	<div class="flex items-center gap-3 pt-3">{@render footer()}</div>
{/if}
