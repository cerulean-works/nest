<script lang="ts" module>
	import type { DataTableColumn, DataTableProps } from '@cerulean-works/ui';

	export type Column<Row> = Omit<DataTableColumn<Row>, 'from'> & {
		/**
		 * Shown once the table's own width reaches this size, not the window's: the sidebar (open,
		 * resized or hidden) leaves the page column narrower than the window. `sm` is past a phone,
		 * `md` a narrow window beside the sidebar, `lg` the page column of a wide window.
		 */
		from?: 'sm' | 'md' | 'lg';
	};

	const FROM = { sm: 480, md: 672, lg: 896 };
</script>

<script lang="ts" generics="Row">
	import { DataTable, listKeys } from '@cerulean-works/ui';

	let {
		columns,
		class: className,
		sort = $bindable(null),
		...rest
	}: Omit<DataTableProps<Row>, 'columns'> & { columns: readonly Column<Row>[] } = $props();

	let width = $state<number>();
	// ui's own `from` reads the window's width; this one the table's, so ui never sees it.
	const shown = $derived(
		columns
			.filter((c) => !c.from || width === undefined || width >= FROM[c.from])
			.map((c) => ({ ...c, from: undefined }))
	);
</script>

<!-- The shared table with j/k keys, plus columns left out by the table's own width rather than the
     window's (the sidebar takes part of it). One still too wide scrolls inside its own box, never the page. -->
<div class={['@container', className]} bind:clientWidth={width}>
	<DataTable columns={shown} bind:sort {...rest} {@attach listKeys()} />
</div>
