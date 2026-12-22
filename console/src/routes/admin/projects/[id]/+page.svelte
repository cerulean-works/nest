<script lang="ts">
	import {
		Button,
		Chip,
		CopyButton,
		EmptyState,
		Icon,
		DropdownMenu,
		hint,
		Section,
		ConfirmDialog
	} from '@cerulean-works/ui';
	import { resolve } from '$app/paths';
	import { page } from '$app/state';
	import type { Shell } from '#lib/api.ts';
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
	import Table, { type Column } from '#lib/components/Table.svelte';
	import { CPU_ONLY_LABEL, day, title } from '#lib/messages.ts';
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

	/** A provider by its platform's name where one is granted, else its slug: one name per thing. */
	const providerName = (slug: string) =>
		access?.platforms.find((p) => p.slug === slug)?.display_name ?? slug;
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

	/** To a section of this page: a bare `#id` would be a route in the hash router. */
	function jump(e: MouseEvent, id: string) {
		e.preventDefault();
		const heading = document.getElementById(id);
		heading?.scrollIntoView({ block: 'start' });
		heading?.setAttribute('tabindex', '-1');
		heading?.focus({ preventScroll: true });
	}

	/** Where each requirement is acted on: its section, the one place with its button. */
	const SECTION: Record<Requirement, string> = {
		provider: 'provider-h',
		platform: 'platforms-h',
		account: 'accounts-h'
	};

	const MEMBER_COLUMNS: Column<AdminMember>[] = [
		{ id: 'name', label: 'Name', minWidth: 160, cell: memberCell },
		{ id: 'email', label: 'Email', from: 480, cell: emailCell },
		{ id: 'role', label: 'Role', width: 110, cell: roleCell },
		{ id: 'added', label: 'Added', from: 672, align: 'end', format: (m) => day(m.created_at) }
	];
	const APPROVAL_COLUMNS: Column<ProviderApproval>[] = [
		{ id: 'provider', label: 'Provider', width: 160, cell: providerCell },
		{ id: 'status', label: 'Record', width: 120, cell: recordCell },
		{ id: 'effect', label: 'Effect here', from: 480, cell: effectCell },
		{ id: 'updated', label: 'Updated', from: 672, align: 'end', format: (a) => day(a.updated_at) }
	];
	const BUTTON_ROW = 'flex items-center gap-3 border-b border-divider py-2 last:border-b-0';
	/** A row's own action: quiet until the row is hovered or focused; the dialog carries the red. */
	const ROW_ACTION =
		'opacity-0 group-hover/row:opacity-100 focus-visible:opacity-100 pointer-coarse:opacity-100';
</script>

{#snippet memberCell(m: AdminMember)}
	<span class="min-w-0 truncate font-medium" data-cell-hint>{nameOf(m)}</span>
{/snippet}

{#snippet emailCell(m: AdminMember)}
	<span class="min-w-0 truncate text-muted-foreground" data-cell-hint>{m.email}</span>
{/snippet}

{#snippet roleCell(m: AdminMember)}
	<span class="min-w-0 truncate" data-cell-hint>
		{title(m.role)}
		{#if supportLabel(m.support_expires_at)}
			<span class="text-muted-foreground">· {supportLabel(m.support_expires_at)}</span>
		{/if}
	</span>
{/snippet}

{#snippet providerCell(a: ProviderApproval)}
	<span class="min-w-0 truncate" data-cell-hint>{providerName(a.provider)}</span>
{/snippet}

{#snippet recordCell(a: ProviderApproval)}
	<!-- A record, not a state that needs a look: words only. -->
	<span class="min-w-0 truncate">{title(a.status)}</span>
{/snippet}

{#snippet effectCell(a: ProviderApproval)}
	<span class="min-w-0 truncate text-muted-foreground" data-cell-hint>
		{access && effectOf(a, access.policy)}
	</span>
{/snippet}

{#snippet approvalMenu(a: ProviderApproval)}
	<DropdownMenu.Item
		icon="octagon-x"
		variant="destructive"
		onSelect={() => {
			revokingApproval = a;
			revokeApprovalOpen = true;
		}}>Revoke approval…</DropdownMenu.Item
	>
{/snippet}

{#if access && project && readiness}
	<Page
		title={project.name}
		breadcrumbs={[
			{ label: 'Platform', href: resolve('/admin') },
			{ label: 'All projects', href: resolve('/admin') }
		]}
	>
		<p class="flex flex-wrap items-center gap-x-4 gap-y-1 text-body text-muted-foreground">
			<span>
				Owner: <span class="text-foreground"
					>{project.owner
						? nameOf(project.owner)
						: nameOf(members.find((m) => m.role === 'owner'))}</span
				>
			</span>
			<span>Created {day(project.created_at)}</span>
			<span class="inline-flex items-center gap-0.5">
				ID <span class="font-mono text-small">{project.id}</span>
				<CopyButton text={project.id} label="Copy Project ID" size="icon-xs" />
			</span>
		</p>
		<p class="mt-1 text-body text-muted-foreground">
			{#if membership}
				Your role here: {title(membership.role)}.
				<a
					href={resolve('/projects/[id]', { id: project.id })}
					class="text-link underline-offset-4 hover:underline">Open it in your projects</a
				>
			{:else}
				You aren’t a member, so it isn’t in your projects. Administering it here gives you no
				compute access in it.
			{/if}
		</p>
		{#if !membership && !project.deleted_at}
			<div class="mt-2 flex flex-wrap items-center gap-x-2 gap-y-1">
				<Button size="sm" onclick={() => (joining = true)}>Join as support</Button>
				<span class="text-small text-muted-foreground">
					Time-limited and audited; the Owner and Admins are told.
				</span>
			</div>
		{/if}

		<div class="mt-6">
			<Section id="ready-h" title={ready ? 'Ready to run' : 'Not ready to run'}>
				<!-- The heading says the state; each missing item names what it is on its hover and
				     goes to the section that acts on it. -->
				<ul>
					{#each ORDER as k (k)}
						{@const ok = done(k)}
						<li class={BUTTON_ROW}>
							{#if ok}
								<Icon name="circle-check" class="text-state-finished" />
							{:else}
								<Icon name="circle-dashed" class="text-faint" />
							{/if}
							<p class="min-w-0 flex-1 font-medium">
								{#if ok}
									<span {@attach hint(REQUIREMENTS[k].gloss)}>{REQUIREMENTS[k].label}</span>
								{:else}
									<a
										class="inline-flex items-center gap-1 text-link underline-offset-4 hover:underline"
										href="#{SECTION[k]}"
										onclick={(e) => jump(e, SECTION[k])}
										>{REQUIREMENTS[k].label}<Icon name="arrow-down" size="sm" /></a
									>
								{/if}
								<span class="sr-only">{ok ? '(in place)' : '(missing)'}</span>
								{#if !ok}
									<span class="block text-small font-normal text-muted-foreground"
										>{REQUIREMENTS[k].gloss}</span
									>
								{/if}
							</p>
						</li>
					{/each}
				</ul>
				{#if !readiness.evaluated}
					<p class="mt-2 text-small text-muted-foreground">
						This Nest doesn’t report whether the project can run here, so these show what is
						recorded. The Controller still checks on every call.
					</p>
				{/if}
			</Section>

			<Section id="members-h" title="Members" count={members.length}>
				{#if access.members}
					<Table
						columns={MEMBER_COLUMNS}
						rows={members}
						key={(m) => m.user_id}
						label="Members"
						href={(m) => resolve('/admin/users/[id]', { id: m.user_id })}
						rowLabel={nameOf}
					>
						{#snippet empty()}<EmptyState title="No members" compact />{/snippet}
					</Table>
				{:else}
					<p class="text-body text-muted-foreground">This Nest doesn’t list members here yet.</p>
				{/if}
			</Section>

			<Section id="platforms-h" title="Platforms">
				{#snippet actions()}
					<Button size="sm" onclick={() => (granting = true)}>Grant</Button>
				{/snippet}
				{#each access.platforms as p (p.id)}
					<div class="group/row {BUTTON_ROW}">
						<span class="min-w-0 flex-1"
							><span class="font-medium" {@attach hint(p.slug)}>{p.display_name}</span>
							{#if p.gpu === 'none'}<span class="text-muted-foreground">· {CPU_ONLY_LABEL}</span
								>{/if}</span
						>
						<Button
							size="sm"
							variant="ghost"
							class={ROW_ACTION}
							aria-label="Revoke {p.display_name}"
							onclick={() => {
								revokingPlatform = p;
								revokePlatformOpen = true;
							}}>Revoke</Button
						>
					</div>
				{:else}
					<EmptyState title="No platform granted" compact />
				{/each}
			</Section>

			<Section id="accounts-h" title="Slurm accounts">
				{#snippet actions()}
					<Button size="sm" onclick={() => (linking = true)}>Link</Button>
				{/snippet}
				{#each access.accounts as l (`${l.platform_id}:${l.account.account_name}`)}
					<div class="group/row {BUTTON_ROW}">
						<span class="min-w-0 flex-1">
							<span class="font-mono font-medium">{l.account.account_name}</span>
							<span class="text-muted-foreground">on {platformName(l.platform_id)}</span>
							{#if l.is_default}
								<Chip label="Default" class="ml-1 align-middle" />
							{/if}
						</span>
						<Button
							size="sm"
							variant="ghost"
							class={ROW_ACTION}
							aria-label="Unlink {l.account.account_name}"
							onclick={() => {
								unlinking = l;
								unlinkOpen = true;
							}}>Unlink</Button
						>
					</div>
				{:else}
					<EmptyState title="No Slurm account linked" compact />
				{/each}
			</Section>

			<Section id="provider-h" title="Provider approvals">
				{#snippet actions()}
					<Button size="sm" onclick={() => (approving = true)}>Approve</Button>
				{/snippet}
				<!-- Which rule decides here, which the records below may or may not change. -->
				<p class="mb-3 text-muted-foreground">{policyLine(access.policy)}</p>
				<Table
					columns={APPROVAL_COLUMNS}
					rows={access.provider_approvals}
					key={(a) => a.provider}
					label="Provider approvals"
					rowLabel={(a) => a.provider}
					menu={approvalMenu}
					hasMenu={(a) => a.status === 'approved'}
				>
					{#snippet empty()}<EmptyState title="No approval recorded" compact />{/snippet}
				</Table>
			</Section>

			<Section id="activity-h" title="Recent changes">
				{#if data.events}
					<ActivityList events={data.events} names={data.names ?? {}} label="Recent changes" />
				{:else}
					<p class="text-body text-muted-foreground">The audit log couldn’t be read.</p>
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
		<ConfirmDialog
			bind:open={revokePlatformOpen}
			danger
			title="Revoke {p.display_name}?"
			description="New work of {project.name} can no longer run on {p.display_name}. Work already running isn’t stopped."
			confirmLabel="Revoke"
			reason="Revoke {p.display_name} from {project.name}"
			onconfirm={(reason) =>
				adminChange(
					`/api/admin/projects/${project.id}/platforms/revoke`,
					{ platform: p.slug, reason },
					`Revoked ${p.display_name}.`
				)}
		/>
	{/if}
	{#if unlinking}
		{@const l = unlinking}
		<ConfirmDialog
			bind:open={unlinkOpen}
			danger
			title="Unlink {l.account.account_name}?"
			description="{project.name} can no longer charge this account.{l.is_default
				? ' It is the default, so work that names no account is refused until another is made the default.'
				: ''}"
			confirmLabel="Unlink"
			reason="Unlink {l.account.account_name} from {project.name}"
			onconfirm={(reason) =>
				adminChange(
					`/api/admin/projects/${project.id}/accounts/unlink`,
					{ platform: l.platform_id, account: l.account.account_name, reason },
					`Unlinked ${l.account.account_name}.`
				)}
		/>
	{/if}
	{#if revokingApproval}
		{@const a = revokingApproval}
		<ConfirmDialog
			bind:open={revokeApprovalOpen}
			danger
			title="Revoke the {a.provider} approval?"
			description="New work of {project.name} is refused on Controllers that check {a.provider}."
			confirmLabel="Revoke approval"
			reason="Revoke {project.name}’s {a.provider} approval"
			onconfirm={(reason) =>
				adminChange(
					'/api/admin/provider-approvals/revoke',
					{ provider: a.provider, project_id: project.id, reason },
					'Approval revoked.'
				)}
		/>
	{/if}
{/if}
