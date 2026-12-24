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
	import { m } from '#lib/paraglide/messages.js';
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
			label: d === 365 ? m.token_one_year() : m.token_days({ count: String(d) })
		}))
	);
	$effect(() => {
		if (platform && Number(days) > ADMIN_MAX_DAYS) days = String(ADMIN_MAX_DAYS);
	});

	const problem = $derived.by(() => {
		if (!name.trim()) return m.token_problem_name();
		if (reach === 'some' && !chosen.length) return m.token_problem_projects();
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
			issued = await change(() =>
				post<IssuedToken>('/api/account/api-tokens', {
					name: name.trim(),
					scopes: [
						USAGE_SCOPE,
						...(identity ? [IDENTITY_SCOPE] : []),
						...(platform ? [ADMIN_SCOPE] : [])
					],
					...(reach === 'all' ? { all_projects: true } : { project_ids: chosen }),
					expires_in_days: Number(days)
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
	<Dialog.Content class="max-h-[calc(100dvh-2rem)] max-w-lg overflow-y-auto">
		<Dialog.Header>
			<Dialog.Title>{issued ? m.token_copy_new() : m.token_new_title()}</Dialog.Title>
		</Dialog.Header>
		{#if issued}
			<TokenValue value={issued.value} />
			<Dialog.Footer>
				<Dialog.Close>{m.common_done()}</Dialog.Close>
			</Dialog.Footer>
		{:else}
			<form class="grid gap-4" {onsubmit} novalidate>
				<div class="grid gap-1.5">
					<Label for="token-name">{m.token_name()}</Label>
					<Input
						id="token-name"
						autocomplete="off"
						maxlength={100}
						placeholder={m.token_name_placeholder()}
						bind:value={name}
					/>
				</div>

				<fieldset class="grid gap-2">
					<legend class="mb-2 text-body font-medium">{m.nav_projects()}</legend>
					<Segmented
						label={m.nav_projects()}
						size="sm"
						bind:value={reach}
						options={[
							{ value: 'some', label: m.token_chosen_projects() },
							{
								value: 'all',
								label: admin && platform ? m.token_every_project() : m.token_all_your_projects()
							}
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
								<p class="text-body text-muted-foreground">{m.common_no_project_yet()}</p>
							{/each}
						</div>
					{:else}
						<p class="text-small text-muted-foreground">
							{m.token_all_projects_hint()}
						</p>
					{/if}
				</fieldset>

				<fieldset class="grid justify-items-start gap-2">
					<legend class="mb-2 text-body font-medium">{m.token_access()}</legend>
					<Label class="font-normal">
						<Checkbox bind:checked={identity} />
						{m.token_identity_option()}
					</Label>
					{#if admin}
						<Label class="font-normal">
							<Checkbox bind:checked={platform} />
							{m.token_platform_option()}
						</Label>
					{/if}
				</fieldset>

				<div class="grid gap-1.5">
					<Label for="token-expiry">{m.token_expires_after()}</Label>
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
					<Dialog.Close>{m.common_cancel()}</Dialog.Close>
					<Button type="submit" variant="primary" {pending} disabled={!!problem}
						>{m.token_create()}</Button
					>
				</Dialog.Footer>
			</form>
		{/if}
	</Dialog.Content>
</Dialog.Root>
