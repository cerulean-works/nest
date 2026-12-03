<script lang="ts">
	import * as AlertDialog from '#lib/components/ui/alert-dialog/index.js';
	import { Button } from '#lib/components/ui/button/index.js';
	import FormError from './FormError.svelte';

	interface Props {
		open: boolean;
		title: string;
		description: string;
		confirm: string;
		/** Runs the change; throws its failure's sentence (see `change`). */
		run: () => Promise<unknown>;
		danger?: boolean;
	}

	let { open = $bindable(), title, description, confirm, run, danger = true }: Props = $props();

	let cancel = $state<HTMLButtonElement | null>(null);
	let pending = $state(false);
	let error = $state<string | null>(null);

	async function submit(e: SubmitEvent) {
		e.preventDefault();
		pending = true;
		error = null;
		try {
			await run();
			open = false;
		} catch (failure) {
			error = (failure as Error).message;
		} finally {
			pending = false;
		}
	}
</script>

<AlertDialog.Root bind:open onOpenChange={(o) => o || (error = null)}>
	<!-- Focus opens on Cancel: Enter right after opening a destructive change undoes nothing. -->
	<AlertDialog.Content
		class="sm:max-w-md"
		onOpenAutoFocus={(e) => {
			e.preventDefault();
			cancel?.focus();
		}}
	>
		<AlertDialog.Header>
			<AlertDialog.Title>{title}</AlertDialog.Title>
			<AlertDialog.Description>{description}</AlertDialog.Description>
		</AlertDialog.Header>
		<form class="grid gap-4" onsubmit={submit}>
			<FormError {error} />
			<AlertDialog.Footer>
				<AlertDialog.Cancel bind:ref={cancel}>Cancel</AlertDialog.Cancel>
				<Button type="submit" variant={danger ? 'destructive' : 'default'} {pending}
					>{confirm}</Button
				>
			</AlertDialog.Footer>
		</form>
	</AlertDialog.Content>
</AlertDialog.Root>
