<script lang="ts" module>
	import type { DataTableColumn } from '@cerulean-works/ui';

	export type Column<Row> = DataTableColumn<Row>;
</script>

<script lang="ts" generics="Row">
	import { DataTable, getKeymap, listKeys, type DataTableProps } from '@cerulean-works/ui';

	let { sort = $bindable(null), ...rest }: DataTableProps<Row> = $props();

	// The app's layout sets the keymap; a component test renders a table without one.
	const keymap = (() => {
		try {
			return getKeymap();
		} catch {
			return undefined;
		}
	})();
</script>

<!-- The shared table with the list keys (J/K, Enter, Escape, / to search), which the ? sheet lists
     while a table is shown. -->
<!-- In a box sized by the page, not by its content (`@container`): a table wider than the page
     scrolls inside it, never the page. -->
<div class="@container">
	<DataTable bind:sort {...rest} {@attach listKeys({ keymap })} />
</div>
