<script lang="ts">
	import { Button, CopyButton, EmptyState, Icon, Section, StateMark } from '@cerulean-works/ui';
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
	import Page from '#lib/components/Page.svelte';
	import Rich from '#lib/components/Rich.svelte';
	import { m } from '#lib/paraglide/messages.js';
	import Table, { type Column } from '#lib/components/Table.svelte';
	import { cpuOnlyLabel, day, title } from '#lib/messages.ts';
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
	const ready = $derived(!!readiness?.evaluated && !readiness.missing.length);

	// Each requirement in place, as the server judges it; where it can't, what is recorded.
	const done = (k: Requirement) => {
		if (!access || !readiness) return false;
		if (readiness.evaluated) return !readiness.missing.includes(k);
		if (k === 'platform') return access.platforms.length > 0;
		if (k === 'account') return access.accounts.some((l) => l.is_default);
		return access.provider_approvals.some((a) => a.status === 'approved');
	};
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
		provider: { label: m.common_approve(), open: () => (approving = true) },
		platform: { label: m.admin_grant_title(), open: () => (granting = true) },
		account: { label: m.admin_action_link_account(), open: () => (linking = true) }
	};

	const ROLE_NAMES: Record<string, () => string> = {
		owner: m.role_owner,
		admin: m.role_admin,
		member: m.role_member,
		viewer: m.role_viewer
	};
	/** A role's name, in the page's language; a role this Console doesn't know, as the server says it. */
	const roleName = (r: string) => (Object.hasOwn(ROLE_NAMES, r) ? ROLE_NAMES[r]() : title(r));
	const APPROVAL_STATUSES: Record<string, () => string> = {
		approved: m.admin_approval_approved,
		revoked: m.admin_approval_revoked
	};
	const approvalStatus = (s: string) =>
		Object.hasOwn(APPROVAL_STATUSES, s) ? APPROVAL_STATUSES[s]() : title(s);

	const MEMBER_COLUMNS: Column<AdminMember>[] = [
		{ id: 'name', label: m.common_name(), minWidth: 160, cell: memberCell },
		{ id: 'email', label: m.common_email(), from: 'sm', cell: emailCell },
		{ id: 'role', label: m.common_role(), width: 110, cell: roleCell },
		{
			id: 'added',
			label: m.admin_member_added(),
			from: 'md',
			align: 'end',
			format: (x) => day(x.created_at)
		}
	];
	const APPROVAL_COLUMNS: Column<ProviderApproval>[] = [
		{ id: 'provider', label: m.common_provider(), width: 160, cell: providerCell },
		{ id: 'status', label: m.admin_approval_record(), width: 120, cell: recordCell },
		{ id: 'effect', label: m.admin_approval_effect(), from: 'sm', cell: effectCell },
		{
			id: 'updated',
			label: m.common_updated(),
			from: 'md',
			align: 'end',
			format: (a) => day(a.updated_at)
		},
		{ id: 'actions', label: '', align: 'end', minWidth: 80, cell: approvalActionsCell }
	];
	const BUTTON_ROW = 'flex items-center gap-3 border-b border-divider py-2 last:border-b-0';
</script>

{#snippet memberCell(member: AdminMember)}
	<span class="min-w-0 truncate font-medium" data-cell-hint>{nameOf(member)}</span>
{/snippet}

{#snippet emailCell(member: AdminMember)}
	<span class="min-w-0 truncate text-muted-foreground" data-cell-hint>{member.email}</span>
{/snippet}

{#snippet roleCell(member: AdminMember)}
	<span class="min-w-0 truncate" data-cell-hint>
		{roleName(member.role)}
		{#if supportLabel(member.support_expires_at)}
			<span class="text-muted-foreground">· {supportLabel(member.support_expires_at)}</span>
		{/if}
	</span>
{/snippet}

{#snippet providerCell(a: ProviderApproval)}
	<span class="min-w-0 truncate font-mono" data-cell-hint>{a.provider}</span>
{/snippet}

{#snippet recordCell(a: ProviderApproval)}
	<StateMark
		state={a.status === 'approved' ? 'finished' : a.status === 'revoked' ? 'failed' : 'idle'}
		label={approvalStatus(a.status)}
	/>
{/snippet}

{#snippet effectCell(a: ProviderApproval)}
	<span class="min-w-0 truncate text-muted-foreground" data-cell-hint>
		{access && effectOf(a, access.policy)}
	</span>
{/snippet}

{#snippet approvalActionsCell(a: ProviderApproval)}
	{#if a.status === 'approved'}
		<Button
			size="xs"
			variant="ghost"
			class="text-destructive"
			aria-label={m.admin_approval_revoke_aria({ provider: a.provider })}
			onclick={() => {
				revokingApproval = a;
				revokeApprovalOpen = true;
			}}>{m.common_revoke()}</Button
		>
	{/if}
{/snippet}

{#if access && project && readiness}
	<Page
		title={project.name}
		breadcrumbs={[
			{ label: m.nav_platform(), href: resolve('/admin') },
			{ label: m.nav_all_projects(), href: resolve('/admin') }
		]}
	>
		<p class="flex flex-wrap items-center gap-x-4 gap-y-1 text-body text-muted-foreground">
			<span>
				<Rich
					message={m.admin_project_owner}
					as="span"
					codeClass="text-foreground"
					code={{
						name: project.owner
							? nameOf(project.owner)
							: nameOf(members.find((x) => x.role === 'owner'))
					}}
				/>
			</span>
			<span>{m.admin_project_created({ date: day(project.created_at) })}</span>
			<span class="inline-flex items-center gap-0.5">
				ID <span class="font-mono text-small">{project.id}</span>
				<CopyButton text={project.id} label={m.admin_project_copy_id()} size="icon-xs" />
			</span>
		</p>
		<p class="mt-1 text-body text-muted-foreground">
			{#if membership}
				{m.admin_project_your_role({ role: roleName(membership.role) })}
				<a
					href={resolve('/projects/[id]', { id: project.id })}
					class="text-link underline-offset-4 hover:underline">{m.admin_project_open_yours()}</a
				>
			{:else}
				{m.admin_project_not_member()}
			{/if}
		</p>
		{#if !membership && !project.deleted_at}
			<div class="mt-2 flex flex-wrap items-center gap-x-2 gap-y-1">
				<Button size="sm" onclick={() => (joining = true)}>{m.admin_project_join_support()}</Button>
				<span class="text-small text-muted-foreground">
					{m.admin_project_join_note()}
				</span>
			</div>
		{/if}

		<div class="mt-6">
			<Section id="ready-h" title={m.admin_ready_title()}>
				<!-- The section's state in words, not a caption: it changes with the checklist. -->
				<p class="mb-3 text-muted-foreground">
					{ready ? m.admin_ready_all() : m.admin_ready_needed()}
				</p>
				<ul class="rounded-md border border-divider px-3">
					{#each ORDER as k (k)}
						{@const ok = done(k)}
						<li class={BUTTON_ROW}>
							{#if ok}
								<Icon name="circle-check" class="text-state-finished" />
							{:else}
								<Icon name="circle-dashed" class="text-faint" />
							{/if}
							<div class="min-w-0 flex-1">
								<p class="font-medium">
									{REQUIREMENTS[k].label}
									<span class="sr-only"
										>{ok ? m.admin_ready_in_place() : m.admin_ready_missing()}</span
									>
								</p>
								<p class="text-small text-muted-foreground">{REQUIREMENTS[k].gloss}</p>
							</div>
							{#if !ok}
								<Button size="sm" variant="primary" onclick={ACTION[k].open}
									>{ACTION[k].label}</Button
								>
							{/if}
						</li>
					{/each}
				</ul>
				{#if !readiness.evaluated}
					<p class="mt-2 text-small text-muted-foreground">
						{m.admin_ready_unevaluated()}
					</p>
				{/if}
			</Section>

			<Section id="members-h" title={m.nav_members()} count={members.length}>
				<p class="mb-3 max-w-2xl text-body text-muted-foreground">
					{m.admin_members_note()}
				</p>
				{#if access.members}
					<Table
						columns={MEMBER_COLUMNS}
						rows={members}
						key={(x) => x.user_id}
						label={m.nav_members()}
						href={(x) => resolve('/admin/users/[id]', { id: x.user_id })}
						rowLabel={nameOf}
					>
						{#snippet empty()}<EmptyState title={m.admin_members_none()} class="py-4" />{/snippet}
					</Table>
				{:else}
					<p class="text-body text-muted-foreground">{m.admin_members_unlisted()}</p>
				{/if}
			</Section>

			<Section id="platforms-h" title={m.admin_platforms_title()}>
				{#snippet actions()}
					<Button size="sm" onclick={() => (granting = true)}>{m.admin_grant()}</Button>
				{/snippet}
				{#each access.platforms as p (p.id)}
					<div class={BUTTON_ROW}>
						<span class="min-w-0 flex-1"
							><span class="font-medium">{p.display_name}</span>
							<span class="text-muted-foreground">({p.slug})</span>
							{#if p.gpu === 'none'}<span class="text-muted-foreground">· {cpuOnlyLabel()}</span
								>{/if}</span
						>
						<Button
							size="sm"
							variant="ghost"
							class="text-destructive"
							aria-label={m.admin_platform_revoke_aria({ platform: p.display_name })}
							onclick={() => {
								revokingPlatform = p;
								revokePlatformOpen = true;
							}}>{m.common_revoke()}</Button
						>
					</div>
				{:else}
					<p class="text-body text-muted-foreground">{m.admin_platforms_none()}</p>
				{/each}
			</Section>

			<Section id="accounts-h" title={m.admin_accounts_title()}>
				{#snippet actions()}
					<Button size="sm" onclick={() => (linking = true)}>{m.common_link()}</Button>
				{/snippet}
				{#each access.accounts as l (`${l.platform_id}:${l.account.account_name}`)}
					<div class={BUTTON_ROW}>
						<span class="min-w-0 flex-1">
							<span class="font-mono font-medium">{l.account.account_name}</span>
							<span class="text-muted-foreground"
								>{m.admin_account_on({ platform: platformName(l.platform_id) })}</span
							>
							{#if l.is_default}
								<StateMark state="running" label={m.common_default()} class="ml-1 align-middle" />
							{/if}
						</span>
						<Button
							size="sm"
							variant="ghost"
							class="text-destructive"
							aria-label={m.admin_unlink_aria({ account: l.account.account_name })}
							onclick={() => {
								unlinking = l;
								unlinkOpen = true;
							}}>{m.admin_unlink()}</Button
						>
					</div>
				{:else}
					<p class="text-body text-muted-foreground">{m.admin_accounts_none()}</p>
				{/each}
			</Section>

			<Section id="provider-h" title={m.admin_approvals_title()}>
				{#snippet actions()}
					<Button size="sm" onclick={() => (approving = true)}>{m.common_approve()}</Button>
				{/snippet}
				<!-- Which rule decides here, which the records below may or may not change. -->
				<p class="mb-3 text-muted-foreground">{policyLine(access.policy)}</p>
				<Table
					columns={APPROVAL_COLUMNS}
					rows={access.provider_approvals}
					key={(a) => a.provider}
					label={m.admin_approvals_title()}
				>
					{#snippet empty()}<EmptyState title={m.admin_approvals_none()} class="py-4" />{/snippet}
				</Table>
			</Section>

			<Section id="activity-h" title={m.admin_recent_changes()}>
				{#if data.events}
					<ActivityList
						events={data.events}
						names={data.names ?? {}}
						label={m.admin_recent_changes()}
					/>
				{:else}
					<p class="text-body text-muted-foreground">{m.admin_audit_unreadable()}</p>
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
			title={m.admin_revoke_platform_title({ platform: p.display_name })}
			description={m.admin_revoke_platform_description({
				project: project.name,
				platform: p.display_name
			})}
			submit={m.common_revoke()}
			reason={m.admin_revoke_platform_reason({ platform: p.display_name, project: project.name })}
			run={(reason) =>
				adminChange(
					`/api/admin/projects/${project.id}/platforms/revoke`,
					{ platform: p.slug, reason },
					m.admin_revoke_platform_done({ platform: p.display_name })
				)}
		/>
	{/if}
	{#if unlinking}
		{@const l = unlinking}
		<ActionDialog
			bind:open={unlinkOpen}
			danger
			title={m.admin_unlink_title({ account: l.account.account_name })}
			description={l.is_default
				? m.admin_unlink_description_default({ project: project.name })
				: m.admin_unlink_description({ project: project.name })}
			submit={m.admin_unlink()}
			reason={m.admin_unlink_reason({ account: l.account.account_name, project: project.name })}
			run={(reason) =>
				adminChange(
					`/api/admin/projects/${project.id}/accounts/unlink`,
					{ platform: l.platform_id, account: l.account.account_name, reason },
					m.admin_unlink_done({ account: l.account.account_name })
				)}
		/>
	{/if}
	{#if revokingApproval}
		{@const a = revokingApproval}
		<ActionDialog
			bind:open={revokeApprovalOpen}
			danger
			title={m.admin_revoke_approval_title({ provider: a.provider })}
			description={m.admin_revoke_approval_description({
				project: project.name,
				provider: a.provider
			})}
			submit={m.admin_revoke_approval_submit()}
			reason={m.admin_revoke_approval_reason({ project: project.name, provider: a.provider })}
			run={(reason) =>
				adminChange(
					'/api/admin/provider-approvals/revoke',
					{ provider: a.provider, project_id: project.id, reason },
					m.admin_revoke_approval_done()
				)}
		/>
	{/if}
{/if}
