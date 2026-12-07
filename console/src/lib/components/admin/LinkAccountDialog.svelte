<script lang="ts">
	import { Checkbox, FormError, Input, Label, Select } from '@cerulean-works/ui';
	import { get } from '#lib/api.ts';
	import ActionDialog from '#lib/components/ActionDialog.svelte';
	import type { AccountLink, Platform, SlurmAccount } from '#lib/types.ts';
	import { adminChange } from './admin.ts';

	interface Props {
		open: boolean;
		projectId: string;
		projectName: string;
		/** The Platforms granted to the Project: an account can be linked only on one of them. */
		platforms: Platform[];
		/** IDs of the Platforms that already have a default account: on the others, the new link
		 * becomes the default unless unticked. A default is per Platform. */
		defaults: string[];
		/** The accounts already linked: linking one again would rewrite its settings, so they
		 * aren't offered here (unlink first to change one). */
		linked: AccountLink[];
	}

	let { open = $bindable(), projectId, projectName, platforms, defaults, linked }: Props = $props();

	let platform = $state('');
	let account = $state('');
	/** The chosen Platform's accounts; null while loading or when they can't be listed. */
	let accounts = $state<SlurmAccount[] | null>(null);
	let loading = $state(false);

	// Opening starts on a Platform still without a default, if any: the one setup most needs.
	let wasOpen = false;
	$effect(() => {
		if (open && !wasOpen)
			platform = (platforms.find((p) => !defaults.includes(p.id)) ?? platforms[0])?.slug ?? '';
		wasOpen = open;
	});

	const chosen = $derived(platforms.find((p) => p.slug === platform));
	const needsDefault = $derived(!!chosen && !defaults.includes(chosen.id));
	// Follows the chosen Platform (ticked where it has no default yet) until the admin changes it.
	let makeDefault = $derived(needsDefault);

	// The chosen Platform's registered accounts, for the picker.
	$effect(() => {
		const slug = platform;
		account = '';
		accounts = null;
		if (!open || !slug) return;
		loading = true;
		let live = true;
		get<{ accounts: SlurmAccount[] }>(`/api/admin/platforms/${encodeURIComponent(slug)}/accounts`)
			.then(
				(r) => {
					if (!live) return;
					accounts = r.accounts.filter(
						(a) => a.status !== 'disabled' && !isLinked(a.platform_id, a.account_name)
					);
					account = accounts[0]?.account_name ?? '';
				},
				() => live && (accounts = [])
			)
			.finally(() => live && (loading = false));
		return () => (live = false);
	});

	const where = $derived(chosen?.display_name ?? platform);
	const platformOptions = $derived(
		platforms.map((p) => ({ value: p.slug, label: `${p.display_name} (${p.slug})` }))
	);
	const accountOptions = $derived(
		(accounts ?? []).map((a) => ({ value: a.account_name, label: a.account_name }))
	);

	function isLinked(platformId: string | undefined, name: string) {
		return linked.some((l) => l.platform_id === platformId && l.account.account_name === name);
	}
	/** A typed account that's already linked here. */
	const again = $derived(!!account.trim() && isLinked(chosen?.id, account.trim()));
</script>

<ActionDialog
	bind:open
	title="Link a Slurm account"
	description="The account on the Platform that {projectName}’s work is charged to. Work that names no account uses the default."
	submit="Link account"
	ready={!!platform && !!account.trim() && !again}
	reason="Link {account.trim() || 'a Slurm account'} on {where} to {projectName}"
	run={(reason) =>
		adminChange(
			`/api/admin/projects/${projectId}/accounts/link`,
			{ platform, account: account.trim(), modes: ['A'], default: makeDefault, reason },
			`Linked ${account.trim()}${makeDefault ? ' as the default' : ''}.`
		)}
>
	{#if !platforms.length}
		<p class="text-body text-muted-foreground">
			Grant the Project a Platform first: an account can be linked only on a Platform it may use.
		</p>
	{:else}
		<div class="grid gap-1.5">
			<Label for="link-platform">Platform</Label>
			<Select.Root type="single" bind:value={platform} items={platformOptions}>
				<Select.Trigger id="link-platform" class="w-full" />
				<Select.Content>
					{#each platformOptions as o (o.value)}
						<Select.Item value={o.value} label={o.label} />
					{/each}
				</Select.Content>
			</Select.Root>
		</div>
		<div class="grid gap-1.5">
			<Label for="link-account">Slurm account</Label>
			{#if accountOptions.length}
				<Select.Root type="single" bind:value={account} items={accountOptions}>
					<Select.Trigger id="link-account" class="w-full" />
					<Select.Content>
						{#each accountOptions as o (o.value)}
							<Select.Item value={o.value} label={o.label} />
						{/each}
					</Select.Content>
				</Select.Root>
			{:else}
				<Input
					id="link-account"
					bind:value={account}
					class="font-mono"
					autocomplete="off"
					spellcheck="false"
					placeholder="e.g. MST113264"
					disabled={loading}
				/>
				<p class="text-small text-muted-foreground">
					{loading
						? 'Looking up the accounts registered on this Platform…'
						: 'No unlinked accounts are registered on this Platform in Nest. Type the account name as Slurm knows it (sacctmgr).'}
				</p>
				<FormError
					error={again
						? `The account ${account.trim()} is already linked on ${where}. To change it, unlink it first.`
						: null}
				/>
			{/if}
		</div>
		<Label class="items-start">
			<Checkbox bind:checked={makeDefault} class="mt-0.5" />
			<span>
				Make it the default account
				<span class="block text-small text-muted-foreground">
					{needsDefault
						? 'The Project has no default yet, and needs one to run work.'
						: 'Replaces the current default.'}
				</span>
			</span>
		</Label>
	{/if}
</ActionDialog>
