<script lang="ts">
	import { get } from '#lib/api.ts';
	import ActionDialog from '#lib/components/ActionDialog.svelte';
	import { Input } from '#lib/components/ui/input/index.js';
	import { Label } from '#lib/components/ui/label/index.js';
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

	const SELECT =
		'h-8 rounded-md border border-input bg-transparent px-2 text-[13px] outline-none focus-visible:border-ring focus-visible:ring-3 focus-visible:ring-ring/50';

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
		<p class="text-[13px] text-muted-foreground">
			Grant the Project a Platform first: an account can be linked only on a Platform it may use.
		</p>
	{:else}
		<div class="grid gap-1.5">
			<Label for="link-platform">Platform</Label>
			<select id="link-platform" bind:value={platform} class={SELECT}>
				{#each platforms as p (p.id)}
					<option value={p.slug}>{p.display_name} ({p.slug})</option>
				{/each}
			</select>
		</div>
		<div class="grid gap-1.5">
			<Label for="link-account">Slurm account</Label>
			{#if accounts?.length}
				<select id="link-account" bind:value={account} class={SELECT}>
					{#each accounts as a (a.id)}
						<option value={a.account_name}>{a.account_name}</option>
					{/each}
				</select>
			{:else}
				<Input
					id="link-account"
					bind:value={account}
					class="font-mono"
					autocomplete="off"
					spellcheck="false"
					placeholder="e.g. ABC123456"
					disabled={loading}
				/>
				<p class="text-xs text-muted-foreground">
					{loading
						? 'Looking up the accounts registered on this Platform…'
						: 'No unlinked accounts are registered on this Platform in Nest. Type the account name as Slurm knows it (sacctmgr).'}
				</p>
				{#if again}
					<p class="text-[13px] text-destructive" role="alert">
						{account.trim()} is already linked on {where}. To change it, unlink it first.
					</p>
				{/if}
			{/if}
		</div>
		<label class="flex items-start gap-2 text-[13px]">
			<input type="checkbox" bind:checked={makeDefault} class="mt-0.5 size-4 accent-primary" />
			<span>
				Make it the default account
				<span class="block text-xs text-muted-foreground">
					{needsDefault
						? 'The Project has no default yet, and needs one to run work.'
						: 'Replaces the current default.'}
				</span>
			</span>
		</label>
	{/if}
</ActionDialog>
