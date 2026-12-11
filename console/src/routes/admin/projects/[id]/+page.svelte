<script lang="ts">
	import CheckIcon from '@lucide/svelte/icons/circle-check';
	import CircleIcon from '@lucide/svelte/icons/circle-dashed';
	import { resolve } from '$app/paths';
	import { page } from '$app/state';
	import type { Shell } from '#lib/api.ts';
	import ActionDialog from '#lib/components/ActionDialog.svelte';
	import ActivityList from '#lib/components/admin/ActivityList.svelte';
	import {
		adminChange,
		nameOf,
		ORDER,
		readinessOf,
		REQUIREMENTS
	} from '#lib/components/admin/admin.ts';
	import ApproveProviderDialog from '#lib/components/admin/ApproveProviderDialog.svelte';
	import GrantPlatformDialog from '#lib/components/admin/GrantPlatformDialog.svelte';
	import JoinSupportDialog from '#lib/components/admin/JoinSupportDialog.svelte';
	import LinkAccountDialog from '#lib/components/admin/LinkAccountDialog.svelte';
	import { effectOf, policyLine } from '#lib/components/admin/provider.ts';
	import CopyButton from '#lib/components/CopyButton.svelte';
	import DataTable, { type Column } from '#lib/components/DataTable.svelte';
	import Page from '#lib/components/Page.svelte';
	import Section from '#lib/components/Section.svelte';
	import Status from '#lib/components/Status.svelte';
	import { Button } from '#lib/components/ui/button/index.js';
	import { day, title } from '#lib/messages.ts';
	import { supportLabel } from '#lib/projects.ts';
	import type {
		AccountLink,
		AdminMember,
		Platform,
		ProviderApproval,
		Requirement
	} from '#lib/types.ts';
	import type { PageProps } from './$types';

	let { data }: PageProps = $props();

	const access = $derived(data.access);
	const project = $derived(access?.project);
	const readiness = $derived(access ? readinessOf(access) : null);

	// Each requirement in place, as the server judges it; where it can't, what is recorded.
	const done = (k: Requirement) => {
		if (!access || !readiness) return false;
		if (readiness.evaluated) return !readiness.missing.includes(k);
		if (k === 'platform') return access.platforms.length > 0;
		if (k === 'account') return access.accounts.some((l) => l.is_default);
		return access.provider_approvals.some((a) => a.status === 'approved');
	};
	const ready = $derived(!!readiness?.evaluated && !readiness.missing.length);
	/** The caller's own membership, from the shell: administering a Project doesn't make it theirs. */
	const membership = $derived(
		(page.data.shell as Shell).projects.find((p) => p.id === project?.id) ?? null
	);

	const platformName = (id: string) => {
		const p = access?.platforms.find((x) => x.id === id) ?? data.catalog?.find((x) => x.id === id);
		return p ? p.display_name : id;
	};
	const grantable = $derived(
		(data.catalog ?? []).filter(
			(p) => p.status !== 'disabled' && !access?.platforms.some((g) => g.id === p.id)
		)
	);
	const members = $derived(
		[...(access?.members ?? [])].sort(
			(a, b) => Number(b.role === 'owner') - Number(a.role === 'owner')
		)
	);

	// Which dialog is open, and what it acts on.
	let granting = $state(false);
	let joining = $state(false);
	let linking = $state(false);
	let approving = $state(false);
	let revokingPlatform = $state<Platform | null>(null);
	let unlinking = $state<AccountLink | null>(null);
	let revokingApproval = $state<ProviderApproval | null>(null);
	// Bound to the dialogs; set when one of the targets above is.
	let revokePlatformOpen = $state(false);
	let unlinkOpen = $state(false);
	let revokeApprovalOpen = $state(false);

	const ACTION: Record<Requirement, { label: string; open: () => void }> = {
		provider: { label: 'Approve', open: () => (approving = true) },
		platform: { label: 'Grant a Platform', open: () => (granting = true) },
		account: { label: 'Link an account', open: () => (linking = true) }
	};

	const MEMBER_COLUMNS: Column[] = [
		{ id: 'name', label: 'Name', fill: true },
		{ id: 'email', label: 'Email', from: 'sm' },
		{ id: 'role', label: 'Role' },
		{ id: 'added', label: 'Added', align: 'end', from: 'md' }
	];
	const APPROVAL_COLUMNS: Column[] = [
		{ id: 'provider', label: 'Provider' },
		{ id: 'status', label: 'Record' },
		{ id: 'effect', label: 'Effect here', fill: true, from: 'sm' },
		{ id: 'updated', label: 'Updated', align: 'end', from: 'md' },
		{ id: 'actions', label: 'Actions', quiet: true, align: 'end' }
	];
	const BUTTON_ROW =
		'flex items-center gap-3 border-b border-divider py-2 text-[13px] last:border-b-0';
</script>

{#if access && project && readiness}
	<Page
		title={project.name}
		trail={[
			{ label: 'Platform', href: resolve('/admin') },
			{ label: 'All projects', href: resolve('/admin') }
		]}
	>
		<p class="flex flex-wrap items-center gap-x-4 gap-y-1 text-[13px] text-muted-foreground">
			<span>
				Owner: <span class="text-foreground"
					>{project.owner
						? nameOf(project.owner)
						: nameOf(members.find((m) => m.role === 'owner'))}</span
				>
			</span>
			<span>Created {day(project.created_at)}</span>
			<span class="inline-flex items-center gap-0.5">
				ID <span class="font-mono text-[12px]">{project.id}</span>
				<CopyButton text={project.id} label="Copy Project ID" />
			</span>
		</p>
		<p class="mt-1 text-[13px] text-muted-foreground">
			{#if membership}
				You’re its {title(membership.role)}.
				<a
					href={resolve('/projects/[id]', { id: project.id })}
					class="text-link underline-offset-3 hover:underline">Open it in your Projects</a
				>
			{:else}
				You aren’t a member, so it isn’t in your Projects. Administering it here gives you no
				compute access in it.
			{/if}
		</p>
		{#if !membership && !project.deleted_at}
			<div class="mt-2">
				<Button size="sm" variant="outline" onclick={() => (joining = true)}>Join as support</Button
				>
				<span class="ml-2 text-xs text-muted-foreground"
					>Time-limited and audited; the Owner and Admins are told.</span
				>
			</div>
		{/if}

		<div class="mt-6">
			<Section
				id="ready-h"
				title="Ready to run"
				lead={ready
					? 'Everything is in place. Members with the Member role or above can run work.'
					: 'Its members can run work once all three are in place. Each is granted on its own.'}
			>
				<ul class="rounded-md border border-divider px-3">
					{#each ORDER as k (k)}
						{@const ok = done(k)}
						<li class={BUTTON_ROW}>
							{#if ok}
								<CheckIcon class="size-4 flex-none text-state-finished" aria-hidden="true" />
							{:else}
								<CircleIcon class="size-4 flex-none text-faint" aria-hidden="true" />
							{/if}
							<div class="min-w-0 flex-1">
								<p class="font-medium">
									{REQUIREMENTS[k].label}
									<span class="sr-only">{ok ? '(in place)' : '(missing)'}</span>
								</p>
								<p class="text-xs text-muted-foreground">{REQUIREMENTS[k].gloss}</p>
							</div>
							{#if !ok}
								<Button size="sm" onclick={ACTION[k].open}>{ACTION[k].label}</Button>
							{/if}
						</li>
					{/each}
				</ul>
				{#if !readiness.evaluated}
					<p class="mt-2 text-xs text-muted-foreground">
						This Nest doesn’t report whether the Project can run here, so these show what is
						recorded. The Controller still checks on every call.
					</p>
				{/if}
			</Section>

			<Section
				id="members-h"
				title="Members ({members.length})"
				lead="The Owner and Admins invite and manage members from the Project’s own page. Being a platform administrator doesn’t make you one."
			>
				{#if access.members}
					<DataTable
						columns={MEMBER_COLUMNS}
						rows={members}
						key={(m: AdminMember) => m.user_id}
						label="Members"
					>
						{#snippet cell(m, id)}
							{#if id === 'name'}
								<a
									class="font-medium hover:underline"
									href={resolve('/admin/users/[id]', { id: m.user_id })}>{nameOf(m)}</a
								>
							{:else if id === 'email'}
								<span class="text-muted-foreground">{m.email ?? '—'}</span>
							{:else if id === 'role'}
								{title(m.role)}
								{#if supportLabel(m.support_expires_at)}
									<span class="block text-xs text-muted-foreground"
										>{supportLabel(m.support_expires_at)}</span
									>
								{/if}
							{:else}
								<span class="text-muted-foreground">{day(m.created_at)}</span>
							{/if}
						{/snippet}
						{#snippet empty()}No members.{/snippet}
					</DataTable>
				{:else}
					<p class="text-[13px] text-muted-foreground">This Nest doesn’t list members here yet.</p>
				{/if}
			</Section>

			<Section id="platforms-h" title="Platforms" lead={REQUIREMENTS.platform.gloss}>
				{#snippet action()}
					<Button size="sm" variant="outline" onclick={() => (granting = true)}>Grant</Button>
				{/snippet}
				{#each access.platforms as p (p.id)}
					<div class={BUTTON_ROW}>
						<span class="min-w-0 flex-1"
							><span class="font-medium">{p.display_name}</span>
							<span class="text-muted-foreground">({p.slug})</span></span
						>
						<Button
							size="sm"
							variant="ghost"
							class="text-destructive"
							aria-label="Revoke {p.display_name}"
							onclick={() => {
								revokingPlatform = p;
								revokePlatformOpen = true;
							}}>Revoke</Button
						>
					</div>
				{:else}
					<p class="text-[13px] text-muted-foreground">No Platform granted yet.</p>
				{/each}
			</Section>

			<Section id="accounts-h" title="Slurm accounts" lead={REQUIREMENTS.account.gloss}>
				{#snippet action()}
					<Button size="sm" variant="outline" onclick={() => (linking = true)}>Link</Button>
				{/snippet}
				{#each access.accounts as l (`${l.platform_id}:${l.account.account_name}`)}
					<div class={BUTTON_ROW}>
						<span class="min-w-0 flex-1">
							<span class="font-mono font-medium">{l.account.account_name}</span>
							<span class="text-muted-foreground">on {platformName(l.platform_id)}</span>
							{#if l.is_default}<span class="ml-1"><Status tone="info">Default</Status></span>{/if}
						</span>
						<Button
							size="sm"
							variant="ghost"
							class="text-destructive"
							aria-label="Unlink {l.account.account_name}"
							onclick={() => {
								unlinking = l;
								unlinkOpen = true;
							}}>Unlink</Button
						>
					</div>
				{:else}
					<p class="text-[13px] text-muted-foreground">No Slurm account linked yet.</p>
				{/each}
			</Section>

			<Section id="provider-h" title="Provider approvals" lead={policyLine(access.policy)}>
				{#snippet action()}
					<Button size="sm" variant="outline" onclick={() => (approving = true)}>Approve</Button>
				{/snippet}
				<DataTable
					columns={APPROVAL_COLUMNS}
					rows={access.provider_approvals}
					key={(a) => a.provider}
					label="Provider approvals"
				>
					{#snippet cell(a, id)}
						{#if id === 'provider'}
							<span class="font-mono">{a.provider}</span>
						{:else if id === 'status'}
							<Status
								tone={a.status === 'approved' ? 'ok' : a.status === 'revoked' ? 'bad' : 'plain'}
								>{title(a.status)}</Status
							>
						{:else if id === 'effect'}
							<span class="text-muted-foreground">{effectOf(a, access.policy)}</span>
						{:else if id === 'updated'}
							<span class="text-muted-foreground">{day(a.updated_at)}</span>
						{:else if a.status === 'approved'}
							<Button
								size="sm"
								variant="ghost"
								class="text-destructive"
								aria-label="Revoke the {a.provider} approval"
								onclick={() => {
									revokingApproval = a;
									revokeApprovalOpen = true;
								}}>Revoke</Button
							>
						{/if}
					{/snippet}
					{#snippet empty()}No approval recorded yet.{/snippet}
				</DataTable>
			</Section>

			<Section id="activity-h" title="Recent changes" lead="From the security audit log.">
				{#if data.events}
					<ActivityList events={data.events} names={data.names ?? {}} label="Recent changes" />
				{:else}
					<p class="text-[13px] text-muted-foreground">The audit log couldn’t be read.</p>
				{/if}
			</Section>
		</div>
	</Page>

	<JoinSupportDialog bind:open={joining} projectId={project.id} projectName={project.name} />
	<GrantPlatformDialog
		bind:open={granting}
		projectId={project.id}
		projectName={project.name}
		choices={grantable}
	/>
	<LinkAccountDialog
		bind:open={linking}
		projectId={project.id}
		projectName={project.name}
		platforms={access.platforms}
		defaults={access.accounts.filter((l) => l.is_default).map((l) => l.platform_id)}
		linked={access.accounts}
	/>
	<ApproveProviderDialog
		bind:open={approving}
		projectId={project.id}
		projectName={project.name}
		policy={access.policy}
	/>
	{#if revokingPlatform}
		{@const p = revokingPlatform}
		<ActionDialog
			bind:open={revokePlatformOpen}
			danger
			title="Revoke {p.display_name}?"
			description="New work of {project.name} can no longer run on {p.display_name}. Work already running isn’t stopped."
			submit="Revoke"
			reason="Revoke {p.display_name} from {project.name}"
			run={(reason) =>
				adminChange(
					`/api/admin/projects/${project.id}/platforms/revoke`,
					{ platform: p.slug, reason },
					`Revoked ${p.display_name}.`
				)}
		/>
	{/if}
	{#if unlinking}
		{@const l = unlinking}
		<ActionDialog
			bind:open={unlinkOpen}
			danger
			title="Unlink {l.account.account_name}?"
			description="{project.name} can no longer charge this account.{l.is_default
				? ' It is the default, so work that names no account is refused until another is made the default.'
				: ''}"
			submit="Unlink"
			reason="Unlink {l.account.account_name} from {project.name}"
			run={(reason) =>
				adminChange(
					`/api/admin/projects/${project.id}/accounts/unlink`,
					{ platform: l.platform_id, account: l.account.account_name, reason },
					`Unlinked ${l.account.account_name}.`
				)}
		/>
	{/if}
	{#if revokingApproval}
		{@const a = revokingApproval}
		<ActionDialog
			bind:open={revokeApprovalOpen}
			danger
			title="Revoke the {a.provider} approval?"
			description="New work of {project.name} is refused on Controllers that check {a.provider}."
			submit="Revoke approval"
			reason="Revoke {project.name}’s {a.provider} approval"
			run={(reason) =>
				adminChange(
					'/api/admin/provider-approvals/revoke',
					{ provider: a.provider, project_id: project.id, reason },
					'Approval revoked.'
				)}
		/>
	{/if}
{/if}
