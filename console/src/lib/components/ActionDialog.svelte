<script lang="ts">
	import type { Snippet } from 'svelte';
	import { Button } from '#lib/components/ui/button/index.js';
	import * as Dialog from '#lib/components/ui/dialog/index.js';
	import { Input } from '#lib/components/ui/input/index.js';
	import { Label } from '#lib/components/ui/label/index.js';
	import FormError from './FormError.svelte';

	interface Props {
		open: boolean;
		title: string;
		/** One sentence: what this does, and what it doesn't. */
		description: string;
		submit: string;
		/**
		 * Runs the change with the reason given; throws its failure's sentence (see `change`).
		 * Without `reason`, the dialog asks for none.
		 */
		run: (reason: string) => Promise<unknown>;
		/** The audit reason's starting text, which the admin can edit. */
		reason?: string;
		/** The dialog's own fields, above the reason. */
		children?: Snippet;
		danger?: boolean;
		/** The fields are complete (the submit button waits until they are). */
		ready?: boolean;
	}

	let {
		open = $bindable(),
		title,
		description,
		submit,
		run,
		reason,
		children,
		danger = false,
		ready = true
	}: Props = $props();

	let why = $state('');
	let pending = $state(false);
	let error = $state<string | null>(null);

	// Each opening starts from the suggested reason.
	// Each opening starts again from the suggestion, which follows the dialog's fields until the
	// admin edits the reason themselves: then it stays as they left it.
	let edited = $state(false);
	let wasOpen = false;
	$effect(() => {
		if (open && !wasOpen) {
			edited = false;
			error = null;
		}
		wasOpen = open;
	});
	$effect(() => {
		if (open && !edited) why = reason ?? '';
	});

	async function onsubmit(e: SubmitEvent) {
		e.preventDefault();
		if (reason !== undefined && !why.trim()) {
			error = 'Say why: the reason goes into the security audit log.';
			return;
		}
		pending = true;
		error = null;
		try {
			await run(why.trim());
			open = false;
		} catch (failure) {
			error = (failure as Error).message;
		} finally {
			pending = false;
		}
	}
</script>

<!-- One change, its fields and its reason together: the reason is asked where it's needed. -->
<Dialog.Root bind:open>
	<Dialog.Content class="max-h-[calc(100dvh-2rem)] overflow-y-auto sm:max-w-lg">
		<Dialog.Header>
			<Dialog.Title>{title}</Dialog.Title>
			<Dialog.Description>{description}</Dialog.Description>
		</Dialog.Header>
		<form class="grid gap-4" {onsubmit}>
			{#if children}{@render children()}{/if}
			{#if reason !== undefined}
				<div class="grid gap-1.5">
					<Label for="action-reason">Reason</Label>
					<Input
						id="action-reason"
						bind:value={why}
						oninput={() => (edited = true)}
						maxlength={1000}
						autocomplete="off"
					/>
					<p class="text-xs text-muted-foreground">
						Saved in the security audit log with your name. Edit it if there's more to say.
					</p>
				</div>
			{/if}
			<FormError {error} />
			<Dialog.Footer>
				<Dialog.Close>
					{#snippet child({ props })}
						<Button {...props} variant="outline">Cancel</Button>
					{/snippet}
				</Dialog.Close>
				<Button
					type="submit"
					variant={danger ? 'destructive' : 'default'}
					{pending}
					disabled={!ready}>{submit}</Button
				>
			</Dialog.Footer>
		</form>
	</Dialog.Content>
</Dialog.Root>
