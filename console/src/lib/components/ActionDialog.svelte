<script lang="ts">
	import { Button, Dialog, FormError, Input, Label } from '@cerulean-works/ui';
	import { m } from '#lib/paraglide/messages.js';
	import type { Snippet } from 'svelte';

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
		/** The reason may be left empty: asked for, but not required. */
		reasonOptional?: boolean;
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
		reasonOptional = false,
		children,
		danger = false,
		ready = true
	}: Props = $props();

	let why = $state('');
	let pending = $state(false);
	let error = $state<string | null>(null);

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
		if (reason !== undefined && !reasonOptional && !why.trim()) {
			error = m.common_reason_required();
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

<!-- One change, its fields and its reason together: the reason is asked where it's needed. The
     shared library's ConfirmDialog takes no fields, so this form stays here, on its Dialog. -->
<Dialog.Root bind:open>
	<Dialog.Content class="max-h-[calc(100dvh-2rem)] max-w-lg overflow-y-auto">
		<Dialog.Header>
			<Dialog.Title>{title}</Dialog.Title>
			<Dialog.Description>{description}</Dialog.Description>
		</Dialog.Header>
		<form class="grid gap-4" {onsubmit}>
			{#if children}{@render children()}{/if}
			{#if reason !== undefined}
				<div class="grid gap-1.5">
					<Label for="action-reason">{m.common_reason()}</Label>
					<Input
						id="action-reason"
						bind:value={why}
						oninput={() => (edited = true)}
						maxlength={1000}
						autocomplete="off"
					/>
					<p class="text-small text-muted-foreground">
						{m.common_reason_hint_dialog()}
					</p>
				</div>
			{/if}
			<FormError {error} />
			<Dialog.Footer>
				<Dialog.Close>{m.common_cancel()}</Dialog.Close>
				<Button
					type="submit"
					variant={danger ? 'destructive' : 'primary'}
					{pending}
					disabled={!ready}>{submit}</Button
				>
			</Dialog.Footer>
		</form>
	</Dialog.Content>
</Dialog.Root>
