<script lang="ts">
	import {
		Button,
		Checkbox,
		ConfirmDialog,
		CopyButton,
		EmptyState,
		FormError,
		Input,
		Label,
		Section,
		Select
	} from '@cerulean-works/ui';
	import { resolve } from '$app/paths';
	import { post, q, type Shell } from '#lib/api.ts';
	import Page from '#lib/components/Page.svelte';
	import InviteeField from '#lib/components/project/InviteeField.svelte';
	import { roleHint, roleLabel, ROLE_OPTIONS } from '#lib/components/project/roles.ts';
	import ShownOnce from '#lib/components/project/ShownOnce.svelte';
	import Unavailable from '#lib/components/project/Unavailable.svelte';
	import Table, { type Column } from '#lib/components/Table.svelte';
	import { change } from '#lib/change.ts';
	import {
		MAX_BATCH,
		mergeAddresses,
		OUTCOME,
		splitAddresses,
		summarize,
		toRetry
	} from '#lib/invites.ts';
	import { day, title } from '#lib/messages.ts';
	import { gap } from '#lib/i18n.ts';
	import { m } from '#lib/paraglide/messages.js';
	import { labelOf, MANAGERS } from '#lib/projects.ts';
	import type { InviteLink, InviteOutcome, ProjectInvitation } from '#lib/types.ts';
	import type { PageProps } from './$types';

	let { data }: PageProps = $props();

	const shell = $derived(data.shell as Shell);
	const project = $derived(data.project.ok ? data.project.value : null);
	const label = $derived(
		project
			? labelOf({ id: project.id, name: project.name, role: project.role ?? '' }, shell.projects)
			: ''
	);
	const breadcrumbs = $derived([{ label, href: resolve('/projects/[id]', { id: data.id }) }]);
	const manager = $derived(!!project?.role && MANAGERS.includes(project.role));
	const invitations = $derived(data.lists?.ok ? data.lists.value[0].invitations : []);
	const links = $derived(data.lists?.ok ? data.lists.value[1].invite_links : []);
	const path = $derived(`/api/projects/${q(data.id)}`);

	// The one secret the server shows once, whichever form made it.
	// Kept with the Project it was made for: the page is reused when another Project's opens, and a
	// request still in flight must not show its link there.
	let made = $state<{ id: string; label: string; link: string; lead?: string } | null>(null);
	const shown = $derived(made?.id === data.id ? made : null);

	// Email invitations: any number of addresses typed or pasted, all with one role.
	let email = $state('');
	let role = $state('member');
	let send = $state(true);
	let inviting = $state(false);
	let inviteError = $state<string | null>(null);
	const addresses = $derived(mergeAddresses(splitAddresses(email)));

	// A batch's outcome per address, kept with the Project it was for, like `made`.
	let outcome = $state<{ id: string; results: InviteOutcome[] } | null>(null);
	const results = $derived(outcome?.id === data.id ? outcome.results : null);

	async function invite(ev: SubmitEvent) {
		const forId = data.id;
		ev.preventDefault();
		const batch = addresses;
		inviteError = null;
		if (!batch.length) {
			inviteError = m.invite_none_entered();
			return;
		}
		if (batch.length > MAX_BATCH) {
			inviteError = m.invite_too_many({ max: MAX_BATCH, count: batch.length });
			return;
		}
		inviting = true;
		try {
			const r = await change(
				() =>
					post<{ results: InviteOutcome[] }>(`${path}/invitations/batch`, {
						emails: batch,
						role,
						send_email: send
					}),
				(r) => summarize(r.results)
			);
			const [only] = r.results;
			if (r.results.length === 1 && only.status === 'created' && only.link) {
				// One address: its link, shown once, as a single invitation always was.
				outcome = null;
				made = {
					id: forId,
					label: m.invite_link_label(),
					link: only.link,
					lead: only.emailed
						? m.invite_emailed_to({ email: only.email })
						: m.invite_created_for({ email: only.email })
				};
			} else {
				made = null;
				outcome = { id: forId, results: r.results };
			}
			// What's worth fixing or retrying stays in the field; the rest is done.
			email = toRetry(r.results).join('\n');
		} catch (failure) {
			inviteError = (failure as Error).message;
		} finally {
			inviting = false;
		}
	}

	async function resend(i: ProjectInvitation) {
		const forId = data.id;
		try {
			const r = await change(
				() => post<{ link: string; emailed: boolean }>(`${path}/invitations/${i.id}/resend`),
				m.invite_renewed()
			);
			made = {
				id: forId,
				label: m.invite_new_link_label(),
				link: r.link,
				lead: m.invite_renewed_for({ email: i.email })
			};
		} catch (failure) {
			inviteError = (failure as Error).message;
		}
	}

	let revoking = $state<ProjectInvitation | null>(null);
	let revokeOpen = $state(false);

	// Invite Links.
	let linkRole = $state('viewer');
	let uses = $state(1);
	let creating = $state(false);
	let linkError = $state<string | null>(null);

	async function createLink(ev: SubmitEvent) {
		const forId = data.id;
		ev.preventDefault();
		creating = true;
		linkError = null;
		try {
			const r = await change(
				() =>
					post<{ link: string }>(`${path}/invite-links`, {
						role: linkRole,
						max_uses: Number(uses)
					}),
				m.invite_link_created()
			);
			made = { id: forId, label: m.invite_invite_link(), link: r.link };
		} catch (failure) {
			linkError = (failure as Error).message;
		} finally {
			creating = false;
		}
	}

	let closing = $state<InviteLink | null>(null);
	let closeOpen = $state(false);

	/** An invitation's or link's state in words; one this Console doesn't know, title-cased. */
	const STATUSES: Record<string, () => string> = {
		pending: m.invite_status_pending,
		accepted: m.invite_status_accepted,
		declined: m.invite_status_declined,
		revoked: m.invite_status_revoked,
		expired: m.invite_status_expired,
		active: m.invite_status_active,
		exhausted: m.invite_status_exhausted
	};
	const statusLabel = (s: string) => (Object.hasOwn(STATUSES, s) ? STATUSES[s]() : title(s));
	/** An invitation email's delivery state, as the server names it when unknown. */
	const DELIVERIES: Record<string, () => string> = {
		pending: m.invite_delivery_pending,
		sending: m.invite_delivery_sending,
		sent: m.invite_delivery_sent,
		failed: m.invite_delivery_failed
	};
	const deliveryLabel = (s: string) => (Object.hasOwn(DELIVERIES, s) ? DELIVERIES[s]() : s);

	const INVITES: Column<ProjectInvitation>[] = [
		{ id: 'email', label: m.common_email(), minWidth: 160, format: (i) => i.email },
		{ id: 'role', label: m.common_role(), width: 110, format: (i) => roleLabel(i.role) },
		{
			id: 'status',
			label: m.common_status(),
			from: 'sm',
			format: (i) =>
				i.delivery
					? m.invite_status_with_delivery({
							status: statusLabel(i.status),
							delivery: deliveryLabel(i.delivery.status)
						})
					: statusLabel(i.status)
		},
		{
			id: 'expires',
			label: m.invite_col_expires(),
			from: 'md',
			align: 'end',
			format: (i) => day(i.expires_at)
		},
		{ id: 'actions', label: '', align: 'end', minWidth: 140, cell: inviteActions }
	];
	const RESULTS: Column<InviteOutcome>[] = [
		{ id: 'email', label: m.common_email(), minWidth: 140, format: (r) => r.email },
		{ id: 'outcome', label: m.invite_col_outcome(), cell: outcomeCell },
		{ id: 'link', label: '', align: 'end', minWidth: 48, cell: resultLink }
	];
	const LINKS: Column<InviteLink>[] = [
		{ id: 'role', label: m.common_role(), format: (l) => roleLabel(l.role) },
		{
			id: 'used',
			label: m.invite_col_used(),
			align: 'end',
			format: (l) => `${l.use_count} / ${l.max_uses}`
		},
		{
			id: 'status',
			label: m.common_status(),
			from: 'sm',
			width: 110,
			format: (l) => statusLabel(l.status)
		},
		{
			id: 'expires',
			label: m.invite_col_expires(),
			from: 'md',
			align: 'end',
			format: (l) => day(l.expires_at)
		},
		{ id: 'actions', label: '', align: 'end', minWidth: 80, cell: linkActions }
	];
</script>

{#snippet inviteActions(i: ProjectInvitation)}
	<Button
		size="xs"
		variant="ghost"
		aria-label={m.invite_resend_to({ email: i.email })}
		onclick={() => resend(i)}>{m.invite_resend()}</Button
	>
	<Button
		size="xs"
		variant="ghost"
		class="text-destructive"
		aria-label={m.invite_revoke_to({ email: i.email })}
		onclick={() => {
			revoking = i;
			revokeOpen = true;
		}}>{m.common_revoke()}</Button
	>
{/snippet}

{#snippet outcomeCell(r: InviteOutcome)}
	<span
		class={['min-w-0 truncate', r.status !== 'created' && 'text-muted-foreground']}
		data-cell-hint
	>
		{r.status === 'created' && r.emailed ? m.invite_outcome_queued() : OUTCOME[r.status]}
	</span>
{/snippet}

{#snippet resultLink(r: InviteOutcome)}
	{#if r.link}
		<CopyButton text={r.link} label={m.invite_copy_link_for({ email: r.email })} size="icon-xs" />
	{/if}
{/snippet}

{#snippet linkActions(l: InviteLink)}
	<Button
		size="xs"
		variant="ghost"
		class="text-destructive"
		aria-label={m.invite_revoke_link_aria({
			role: roleLabel(l.role),
			used: l.use_count,
			max: l.max_uses
		})}
		onclick={() => {
			closing = l;
			closeOpen = true;
		}}>{m.common_revoke()}</Button
	>
{/snippet}

{#snippet roles(id: string, value: string, set: (role: string) => void)}
	<Select.Root type="single" bind:value={() => value, set} items={ROLE_OPTIONS}>
		<Select.Trigger {id} class="w-full" />
		<Select.Content>
			{#each ROLE_OPTIONS as r (r.value)}<Select.Item value={r.value} label={r.label} />{/each}
		</Select.Content>
	</Select.Root>
{/snippet}

{#if !data.project.ok}
	<Unavailable why={data.project.why} />
{:else if !manager || (data.lists && !data.lists.ok)}
	<Unavailable
		why={data.lists && !data.lists.ok && data.lists.why !== 'refused' ? data.lists.why : 'refused'}
		title={m.nav_invitations()}
		{breadcrumbs}
	/>
{:else}
	<Page title={m.nav_invitations()} {breadcrumbs} width="narrow">
		{#if shown}
			<div class="mb-6"><ShownOnce label={shown.label} link={shown.link} lead={shown.lead} /></div>
		{/if}

		<Section title={m.invite_email_section()} id="inv-h">
			<form class="grid gap-3" onsubmit={invite}>
				<div class="grid gap-3 sm:grid-cols-[1fr_10rem]">
					<InviteeField id="inv-email" bind:text={email} />
					<div class="grid content-start gap-1.5">
						<Label for="inv-role">{m.common_role()}</Label>
						{@render roles('inv-role', role, (r) => (role = r))}
					</div>
				</div>
				<p class="text-small text-muted-foreground">
					{roleHint()}{gap(roleHint())}{m.invite_one_role({ max: MAX_BATCH })}
				</p>
				<Label>
					<Checkbox bind:checked={send} />
					{m.invite_send_email()}
				</Label>
				<FormError error={inviteError} />
				<div>
					<Button type="submit" variant="primary" pending={inviting}>
						{addresses.length > 1
							? m.invite_submit_many({ count: addresses.length })
							: m.invite_submit()}
					</Button>
				</div>
			</form>

			{#if results}
				<h3 class="mt-6 mb-1 text-body font-medium">{m.invite_results()}</h3>
				{#if results.some((r) => r.status === 'created')}
					<p class="mb-2 text-small text-muted-foreground">
						{m.invite_results_once()}
					</p>
				{/if}
				<Table
					label={m.invite_results_table()}
					columns={RESULTS}
					rows={results}
					key={(r) => r.email}
				/>
				{#if results.some((r) => r.status === 'invalid' || r.status === 'rate_limited')}
					<p class="mt-2 text-small text-muted-foreground" role="status">
						{m.invite_results_retry()}
					</p>
				{/if}
			{/if}

			<h3 class="mt-6 mb-1 text-body font-medium">{m.invite_pending()}</h3>
			<Table
				label={m.invite_pending_table()}
				columns={INVITES}
				rows={invitations}
				key={(i) => String(i.id)}
			>
				{#snippet empty()}<EmptyState title={m.invite_none_pending()} class="py-4" />{/snippet}
			</Table>
		</Section>

		<Section title={m.invite_links_section()} id="links-h">
			<form class="grid gap-3" onsubmit={createLink}>
				<div class="grid gap-3 sm:grid-cols-[10rem_8rem]">
					<div class="grid gap-1.5">
						<Label for="link-role">{m.common_role()}</Label>
						{@render roles('link-role', linkRole, (r) => (linkRole = r))}
					</div>
					<div class="grid gap-1.5">
						<Label for="link-uses">{m.invite_uses()}</Label>
						<Input id="link-uses" type="number" min={1} max={1000} required bind:value={uses} />
					</div>
				</div>
				<p class="text-small text-muted-foreground">
					{m.invite_uses_hint()}
				</p>
				<FormError error={linkError} />
				<div>
					<Button type="submit" variant="primary" pending={creating}
						>{m.invite_create_link()}</Button
					>
				</div>
			</form>

			<h3 class="mt-6 mb-1 text-body font-medium">{m.invite_active()}</h3>
			<Table
				label={m.invite_links_section()}
				columns={LINKS}
				rows={links}
				key={(l) => String(l.id)}
			>
				{#snippet empty()}<EmptyState title={m.invite_none_active()} class="py-4" />{/snippet}
			</Table>
		</Section>
	</Page>

	<ConfirmDialog
		bind:open={revokeOpen}
		title={m.invite_revoke_title()}
		description={m.invite_revoke_description({ email: revoking?.email ?? m.invite_them() })}
		confirmLabel={m.invite_revoke()}
		cancelLabel={m.common_cancel()}
		danger
		onconfirm={() =>
			change(() => post(`${path}/invitations/${revoking!.id}/revoke`), m.invite_revoked())}
	/>
	<ConfirmDialog
		bind:open={closeOpen}
		title={m.invite_revoke_link_title()}
		description={m.invite_revoke_link_description()}
		confirmLabel={m.invite_revoke_link()}
		cancelLabel={m.common_cancel()}
		danger
		onconfirm={() =>
			change(() => post(`${path}/invite-links/${closing!.id}/revoke`), m.invite_link_revoked())}
	/>
{/if}
