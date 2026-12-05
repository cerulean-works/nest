<script lang="ts">
	import { invalidate } from '$app/navigation';
	import { SHELL } from '#lib/api.ts';

	// The session ended while the page was read: read the shell again, which shows sign-in.
	$effect(() => {
		void invalidate(SHELL);
	});
</script>
