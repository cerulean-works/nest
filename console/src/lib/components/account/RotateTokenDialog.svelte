<script lang="ts">
	import { Button, Dialog, FormError, Label, Select } from '@cerulean-works/ui';
	import { post, q } from '#lib/api.ts';
	import {
		ADMIN_MAX_DAYS,
		ADMIN_SCOPE,
		LIFETIMES,
		type ApiToken,
		type IssuedToken
	} from '#lib/api-tokens.ts';
	import TokenValue from '#lib/components/account/TokenValue.svelte';
	import { change } from '#lib/change.ts';

	let { open = $bindable(), token }: { open: boolean; token: ApiToken } = $props();

	/** When the old value stops: at once, or after the service has picked up the new one. */
	const OVERLAPS = [
		{ value: '0', label: 'Now' },
		{ value: '1', label: 'In 1 hour' },
		{ value: '24', label: 'In 1 day' },
		{ value: '168', label: 'In 7 days' }
	];

	let days = $state('90');
	let overlap = $state('0');
	let pending = $state(false);
	let error = $state<string | null>(null);
	let issued = $state<IssuedToken | null>(null);

	let wasOpen = false;
	$effect(() => {
		if (open && !wasOpen) {
			days = '90';
			overlap = '0';
			error = null;
			issued = null;
		}
		wasOpen = open;
	});

	const lifetimes = $derived(
		LIFETIMES.filter((d) => !token.scopes.includes(ADMIN_SCOPE) || d <= ADMIN_MAX_DAYS).map(
			(d) => ({ value: String(d), label: d === 365 ? '1 year' : `${d} days` })
		)
	);

	async function onsubmit(e: SubmitEvent) {
		e.preventDefault();
		pending = true;
		error = null;
		try {
			issued = await change(
				() =>
					post<IssuedToken>(`/api/account/api-tokens/${q(token.id)}/rotate`, {
						expires_in_days: Number(days),
						overlap_hours: Number(overlap)
					}),
				'Token rotated.'
			);
		} catch (failure) {
			error = (failure as Error).message;
		} finally {
			pending = false;
		}
	}
</script>

<Dialog.Root bind:open>
	<Dialog.Content class="max-w-lg">
		<Dialog.Header>
			<Dialog.Title>{issued ? 'New value for ' : 'Rotate '}{token.name}</Dialog.Title>
			<Dialog.Description>
				{issued
					? 'Put it in the service before the old value stops.'
					: 'A new value with the same access. The old one stops when you choose.'}
			</Dialog.Description>
		</Dialog.Header>
		{#if issued}
			<TokenValue value={issued.value} />
			<Dialog.Footer>
				<Dialog.Close>Done</Dialog.Close>
			</Dialog.Footer>
		{:else}
			<form class="grid gap-4" {onsubmit}>
				<div class="grid gap-3 sm:grid-cols-2">
					<div class="grid gap-1.5">
						<Label for="rotate-overlap">Old value stops</Label>
						<Select.Root type="single" bind:value={overlap} items={OVERLAPS}>
							<Select.Trigger id="rotate-overlap" class="w-full" />
							<Select.Content>
								{#each OVERLAPS as o (o.value)}
									<Select.Item value={o.value} label={o.label} />
								{/each}
							</Select.Content>
						</Select.Root>
					</div>
					<div class="grid gap-1.5">
						<Label for="rotate-expiry">New value expires after</Label>
						<Select.Root type="single" bind:value={days} items={lifetimes}>
							<Select.Trigger id="rotate-expiry" class="w-full" />
							<Select.Content>
								{#each lifetimes as o (o.value)}
									<Select.Item value={o.value} label={o.label} />
								{/each}
							</Select.Content>
						</Select.Root>
					</div>
				</div>
				<FormError {error} />
				<Dialog.Footer>
					<Dialog.Close>Cancel</Dialog.Close>
					<Button type="submit" variant="primary" {pending}>Rotate token</Button>
				</Dialog.Footer>
			</form>
		{/if}
	</Dialog.Content>
</Dialog.Root>
