<script lang="ts">
	import {
		Button,
		Checkbox,
		Dialog,
		FormError,
		Input,
		Label,
		Segmented,
		Select
	} from '@cerulean-works/ui';
	import { post, type Project } from '#lib/api.ts';
	import {
		ADMIN_MAX_DAYS,
		ADMIN_SCOPE,
		IDENTITY_SCOPE,
		LIFETIMES,
		USAGE_SCOPE,
		type IssuedToken
	} from '#lib/api-tokens.ts';
	import TokenValue from '#lib/components/account/TokenValue.svelte';
	import { change } from '#lib/change.ts';
	import { labelOf } from '#lib/projects.ts';

	interface Props {
		open: boolean;
		/** The caller's Projects: a token reads only Projects its owner can. */
		projects: Project[];
		/** A platform administrator may also give a token every Project's usage. */
		admin: boolean;
	}

	let { open = $bindable(), projects, admin }: Props = $props();

	let name = $state('');
	let identity = $state(false);
	let platform = $state(false);
	let reach = $state<'all' | 'some'>('some');
	let chosen = $state<string[]>([]);
	let days = $state('90');
	let pending = $state(false);
	let error = $state<string | null>(null);
	let issued = $state<IssuedToken | null>(null);

	// Each opening starts a new token.
	let wasOpen = false;
	$effect(() => {
		if (open && !wasOpen) {
			name = '';
			identity = false;
			platform = false;
			reach = 'some';
			chosen = projects.length === 1 ? [projects[0].id] : [];
			days = '90';
			error = null;
			issued = null;
		}
		wasOpen = open;
	});

	const lifetimes = $derived(
		LIFETIMES.filter((d) => !platform || d <= ADMIN_MAX_DAYS).map((d) => ({
			value: String(d),
			label: d === 365 ? '1 year' : `${d} days`
		}))
	);
	$effect(() => {
		if (platform && Number(days) > ADMIN_MAX_DAYS) days = String(ADMIN_MAX_DAYS);
	});

	const problem = $derived.by(() => {
		if (!name.trim()) return 'Name the token, so you can tell it apart later.';
		if (reach === 'some' && !chosen.length) return 'Choose the Projects it may read.';
		return null;
	});

	async function onsubmit(e: SubmitEvent) {
		e.preventDefault();
		if (problem) {
			error = problem;
			return;
		}
		pending = true;
		error = null;
		try {
			issued = await change(
				() =>
					post<IssuedToken>('/api/account/api-tokens', {
						name: name.trim(),
						scopes: [
							USAGE_SCOPE,
							...(identity ? [IDENTITY_SCOPE] : []),
							...(platform ? [ADMIN_SCOPE] : [])
						],
						...(reach === 'all' ? { all_projects: true } : { project_ids: chosen }),
						expires_in_days: Number(days)
					}),
				'Token created.'
			);
		} catch (failure) {
			error = (failure as Error).message;
		} finally {
			pending = false;
		}
	}
</script>

<Dialog.Root bind:open>
	<Dialog.Content class="max-h-[calc(100dvh-2rem)] max-w-lg overflow-y-auto">
		<Dialog.Header>
			<Dialog.Title>{issued ? `${issued.name} is ready` : 'New API token'}</Dialog.Title>
			<Dialog.Description>
				{issued
					? 'A service sends it as a Bearer token to read GPU usage.'
					: 'It reads GPU usage for a service, never more than you can see yourself.'}
			</Dialog.Description>
		</Dialog.Header>
		{#if issued}
			<TokenValue value={issued.value} />
			<Dialog.Footer>
				<Dialog.Close>Done</Dialog.Close>
			</Dialog.Footer>
		{:else}
			<form class="grid gap-4" {onsubmit} novalidate>
				<div class="grid gap-1.5">
					<Label for="token-name">Name</Label>
					<Input
						id="token-name"
						autocomplete="off"
						maxlength={100}
						placeholder="e.g. Canopy showback"
						bind:value={name}
					/>
				</div>

				<fieldset class="grid gap-2">
					<legend class="mb-2 text-body font-medium">Projects</legend>
					<Segmented
						label="Projects"
						size="sm"
						bind:value={reach}
						options={[
							{ value: 'some', label: 'Chosen Projects' },
							{ value: 'all', label: admin && platform ? 'Every Project' : 'All your Projects' }
						]}
					/>
					{#if reach === 'some'}
						<div class="grid max-h-48 justify-items-start gap-2 overflow-y-auto">
							{#each projects as p (p.id)}
								<Label class="font-normal">
									<Checkbox
										bind:checked={
											() => chosen.includes(p.id),
											(on) => (chosen = on ? [...chosen, p.id] : chosen.filter((id) => id !== p.id))
										}
									/>
									{labelOf(p, projects)}
								</Label>
							{:else}
								<p class="text-body text-muted-foreground">You aren’t in any Project yet.</p>
							{/each}
						</div>
					{:else}
						<p class="text-small text-muted-foreground">
							Including Projects you join later, while you’re in them.
						</p>
					{/if}
				</fieldset>

				<fieldset class="grid justify-items-start gap-2">
					<legend class="mb-2 text-body font-medium">Also</legend>
					<Label class="font-normal">
						<Checkbox bind:checked={identity} />
						Names and emails of people you can see
					</Label>
					{#if admin}
						<Label class="font-normal">
							<Checkbox bind:checked={platform} />
							Every Project’s usage, while you’re a platform administrator
						</Label>
					{/if}
				</fieldset>

				<div class="grid gap-1.5">
					<Label for="token-expiry">Expires after</Label>
					<Select.Root type="single" bind:value={days} items={lifetimes}>
						<Select.Trigger id="token-expiry" class="w-40" />
						<Select.Content>
							{#each lifetimes as o (o.value)}
								<Select.Item value={o.value} label={o.label} />
							{/each}
						</Select.Content>
					</Select.Root>
				</div>

				<FormError {error} />
				<Dialog.Footer>
					<Dialog.Close>Cancel</Dialog.Close>
					<Button type="submit" variant="primary" {pending}>Create token</Button>
				</Dialog.Footer>
			</form>
		{/if}
	</Dialog.Content>
</Dialog.Root>
