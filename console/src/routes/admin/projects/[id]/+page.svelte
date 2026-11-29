<script lang="ts">
	import { resolve } from '$app/paths';
	import { page } from '$app/state';
	import Placeholder from '#lib/components/Placeholder.svelte';
</script>

<Placeholder
	title="Access"
	trail={[
		{ label: 'Platform', href: resolve('/admin') },
		{ label: 'All projects', href: resolve('/admin') }
	]}
	legacy="#/admin/projects/{page.params.id}"
/>
