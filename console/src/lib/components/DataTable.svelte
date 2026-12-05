<script lang="ts" module>
	export interface Column {
		id: string;
		label: string;
		/** Right-aligned, for numbers and dates. */
		align?: 'end';
		/** Shown from this width up. */
		from?: 'sm' | 'md' | 'lg';
		/** The header says nothing (an actions column). */
		quiet?: boolean;
		/** Takes the spare width (names). */
		fill?: boolean;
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

	const SHOWN = {
		sm: 'hidden sm:table-cell',
		md: 'hidden md:table-cell',
		lg: 'hidden lg:table-cell'
	};
	const cls = (c: Column) => [
		'px-2 first:pl-0 last:pr-0',
		c.from && SHOWN[c.from],
		c.align === 'end' && 'text-right tabular-nums',
		c.fill ? 'w-full' : 'whitespace-nowrap'
	];
</script>

<!-- Flock's list: a quiet header, hairline rows, j/k to move and Enter to open. -->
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
{#if footer}
	<div class="flex items-center gap-3 pt-3">{@render footer()}</div>
{/if}
