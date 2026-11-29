<script lang="ts">
	import { resolve } from '$app/paths';
	import Placeholder from '#lib/components/Placeholder.svelte';
</script>

<Placeholder
	title="Create a Project"
	trail={[{ label: 'Platform', href: resolve('/admin') }]}
	legacy="#/admin/new"
/>
