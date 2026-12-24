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
	import { m } from '#lib/paraglide/messages.js';

	let { open = $bindable(), token }: { open: boolean; token: ApiToken } = $props();

	/** When the old value stops: at once, or after the service has picked up the new one. */
	const OVERLAPS = [
		{ value: '0', label: m.token_overlap_now() },
		{ value: '1', label: m.token_overlap_hour() },
		{ value: '24', label: m.token_overlap_day() },
		{ value: '168', label: m.token_overlap_week() }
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
			(d) => ({
				value: String(d),
				label: d === 365 ? m.token_one_year() : m.token_days({ count: String(d) })
			})
		)
	);

	async function onsubmit(e: SubmitEvent) {
		e.preventDefault();
		pending = true;
		error = null;
		try {
			issued = await change(() =>
				post<IssuedToken>(`/api/account/api-tokens/${q(token.id)}/rotate`, {
					expires_in_days: Number(days),
					overlap_hours: Number(overlap)
				})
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
			<Dialog.Title
				>{issued ? m.token_copy_value() : m.token_rotate_name({ name: token.name })}</Dialog.Title
			>
		</Dialog.Header>
		{#if issued}
			<TokenValue value={issued.value} />
			<Dialog.Footer>
				<Dialog.Close>{m.common_done()}</Dialog.Close>
			</Dialog.Footer>
		{:else}
			<form class="grid gap-4" {onsubmit}>
				<div class="grid gap-3 sm:grid-cols-2">
					<div class="grid gap-1.5">
						<Label for="rotate-overlap">{m.token_old_stops()}</Label>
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
						<Label for="rotate-expiry">{m.token_new_expires()}</Label>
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
					<Dialog.Close>{m.common_cancel()}</Dialog.Close>
					<Button type="submit" variant="primary" {pending}>{m.token_rotate_submit()}</Button>
				</Dialog.Footer>
			</form>
		{/if}
	</Dialog.Content>
</Dialog.Root>
