<script lang="ts">
	import {
		Button,
		EmptyState,
		FormError,
		Input,
		Label,
		Section,
		StateMark,
		toast,
		type StateTone
	} from '@cerulean-works/ui';
	import { resolve } from '$app/paths';
	import { page } from '$app/state';
	import { ApiError, get, post, type Shell } from '#lib/api.ts';
	import { revoked } from '#lib/components/admin/admin.ts';
	import Page from '#lib/components/Page.svelte';
	import Table, { type Column } from '#lib/components/Table.svelte';
	import { describe, when } from '#lib/messages.ts';
	import { Newest } from '#lib/newest.ts';
	import Rich from '#lib/components/Rich.svelte';
	import { gap } from '#lib/i18n.ts';
	import { m } from '#lib/paraglide/messages.js';
	import type { TestEmail } from '#lib/types.ts';
	import type { PageProps } from './$types';

	let { data }: PageProps = $props();

	const settings = $derived(data.settings);
	const session = $derived((page.data.shell as Shell).session);

	/** The newest history read; the load's until the first refresh. */
	let fresh = $state<TestEmail[] | null>(null);
	const tests = $derived(fresh ?? data.tests);

	// The admin's own verified address first, since that's the inbox they can check.
	let recipient = $state('');
	let touched = $state(false);
	$effect(() => {
		if (!touched && session.email) recipient = session.email;
	});

	/**
	 * Focus selects the prefilled address, so typing replaces it rather than appending. The
	 * mouseup that focused the field would place the caret and drop the selection: it's skipped.
	 */
	let selected = false;
	function selectPrefill(e: FocusEvent & { currentTarget: HTMLInputElement }) {
		if (touched || !recipient) return;
		e.currentTarget.select();
		selected = true;
	}

	/**
	 * The idempotency key of the send in progress. A send that never got an answer (the network
	 * dropped) reuses it, so the server answers the message it may already have queued rather
	 * than queuing a second; any answer ends it, and the next click is a new, deliberate send.
	 */
	let requestId: string | null = null;
	/** The address that `requestId` was sent with: another address is another send. */
	let requestFor: string | null = null;
	let pending = $state(false);
	let error = $state<string | null>(null);

	/** An example address, the same in every language. */
	const EXAMPLE_ADDRESS = 'ada@example.org'; // i18n-ignore: an e-mail address
	const ADDRESS = /^[^\s@,;<>"]+@[^\s@,;<>"]+\.[^\s@,;<>"]+$/;

	function minutes(seconds: unknown): string {
		const n = Math.max(1, Math.ceil(Number(seconds) / 60) || 1);
		return n === 1 ? m.admin_email_minute_one() : m.admin_email_minutes({ n: String(n) });
	}

	function limitSentence(failure: ApiError): string {
		const limits = settings?.limits;
		const wait = minutes(failure.body.retry_after);
		switch (failure.body.limit) {
			case 'admin':
				return m.admin_email_limit_admin({ limit: String(limits?.per_admin_per_hour), wait });
			case 'deployment':
				return m.admin_email_limit_deployment({
					limit: String(limits?.per_deployment_per_hour),
					wait
				});
			case 'unsent':
				return m.admin_email_limit_unsent();
			default:
				return describe(failure);
		}
	}

	async function onsubmit(e: SubmitEvent) {
		e.preventDefault();
		error = null;
		const address = recipient.trim();
		if (!ADDRESS.test(address)) return (error = m.admin_email_invalid());
		pending = true;
		if (requestFor !== address) requestId = null;
		requestId ??= crypto.randomUUID();
		requestFor = address;
		try {
			const queued = await post<TestEmail>('/api/admin/email/tests', {
				recipient: address,
				request_id: requestId
			});
			requestId = null;
			fresh = [queued, ...tests.filter((t) => t.id !== queued.id)];
			watchUntil = Date.now() + WATCH_MS;
			// A history read that began before may not know this test: a new one takes its place.
			if (refreshing) void refresh();
			toast.success(m.admin_email_queued({ address }));
		} catch (failure) {
			if (failure instanceof ApiError) requestId = null;
			if (revoked(failure)) return;
			error =
				failure instanceof ApiError && failure.code === 'rate_limited'
					? limitSentence(failure)
					: describe(failure);
		} finally {
			pending = false;
		}
	}

	// Watching: while a message is on its way, read the history every few seconds, for a while.
	const POLL_MS = 3000;
	const WATCH_MS = 5 * 60_000;
	/** How long one read may take: one that never ends must not stop the watching. */
	const READ_TIMEOUT_MS = 30_000;
	let watchUntil = $state(Date.now() + WATCH_MS);
	let refreshing = $state(false);
	let refreshError = $state<string | null>(null);
	const unsent = $derived(tests.some((t) => t.status === 'pending' || t.status === 'sending'));

	const newest = new Newest();

	async function refresh() {
		const current = newest.start();
		refreshing = true;
		try {
			const read = await get<{ tests: TestEmail[] }>(
				'/api/admin/email/tests',
				undefined,
				READ_TIMEOUT_MS
			);
			if (!current()) return;
			fresh = read.tests;
			refreshError = null;
		} catch (failure) {
			if (!current()) return;
			if (!revoked(failure)) refreshError = describe(failure);
		} finally {
			if (current()) refreshing = false;
		}
	}

	$effect(() => {
		if (!unsent || refreshing || Date.now() > watchUntil) return;
		const timer = setTimeout(refresh, POLL_MS);
		return () => clearTimeout(timer);
	});

	function stateOf(t: TestEmail): { state: StateTone; text: string } {
		if (t.status === 'sent') return { state: 'finished', text: m.admin_email_accepted_smtp() };
		if (t.status === 'failed') return { state: 'failed', text: m.state_failed() };
		if (t.status === 'sending') return { state: 'running', text: m.admin_email_sending() };
		return t.attempts > 0
			? { state: 'preempting', text: m.admin_email_retrying() }
			: { state: 'idle', text: m.state_queued() };
	}

	function detailOf(t: TestEmail): string {
		if (t.status === 'sent') return m.admin_email_accepted_at({ when: when(t.sent_at) });
		if (t.status === 'failed')
			return t.last_error_kind === 'permanent'
				? m.admin_email_rejected()
				: m.admin_email_out_of_attempts();
		if (t.attempts > 0) return m.admin_email_next_attempt({ when: when(t.next_attempt_at) });
		return m.admin_email_waiting();
	}

	const columns: Column<TestEmail>[] = [
		{ id: 'when', label: m.admin_email_requested(), minWidth: 160, cell: whenCell },
		{ id: 'to', label: m.admin_email_to_column(), from: 'sm', format: (t) => t.recipient_hint },
		{ id: 'status', label: m.common_status(), minWidth: 120, cell: statusCell },
		{
			id: 'attempts',
			label: m.admin_email_attempts(),
			from: 'md',
			width: 90,
			format: (t) =>
				m.admin_email_attempts_of({ n: String(t.attempts), max: String(t.max_attempts) })
		},
		{ id: 'detail', label: m.admin_email_details(), from: 'lg', format: detailOf }
	];

	/** The section of the (English) Nest documentation, named as it is there. */
	const DOC_SECTION = 'Email delivery'; // i18n-ignore: a heading in the English documentation

	const TLS: Record<string, string> = {
		starttls: m.admin_email_tls_starttls(),
		implicit: m.admin_email_tls_implicit()
	};
</script>

{#snippet whenCell(t: TestEmail)}
	<span class="min-w-0 truncate" data-cell-hint>
		{when(t.created_at)}
		<!-- The To column shows from sm up; narrower, the recipient is told here. -->
		<span class="text-muted-foreground @min-[30rem]:hidden"
			>{m.admin_email_to({ recipient: t.recipient_hint })}</span
		>
		<span class="hidden text-muted-foreground @min-[30rem]:inline">
			{m.admin_email_by({ name: t.requested_by.name ?? m.admin_email_an_administrator() })}
		</span>
	</span>
{/snippet}

{#snippet statusCell(t: TestEmail)}
	{@const s = stateOf(t)}
	<StateMark state={s.state} label={s.text} class="flex-none" />
	{#if t.last_error}
		<span class="ml-1.5 min-w-0 truncate font-mono text-small text-muted-foreground" data-cell-hint>
			{t.last_error}
		</span>
	{/if}
{/snippet}

<Page title={m.nav_email()} breadcrumbs={[{ label: m.nav_platform(), href: resolve('/admin') }]}>
	{#if settings}
		<p class="mb-6 max-w-2xl text-body text-muted-foreground">
			{m.admin_email_intro()}
		</p>

		<Section title={m.admin_email_delivery()} id="email-delivery">
			{#if settings.enabled}
				<StateMark state="finished" label={m.admin_email_on()} />
				<dl class="mt-4 grid max-w-xl grid-cols-[auto_1fr] gap-x-6 gap-y-2 text-body">
					<dt class="text-muted-foreground">{m.admin_email_sender()}</dt>
					<dd>{settings.sender}</dd>
					<dt class="text-muted-foreground">{m.common_provider()}</dt>
					<dd>{settings.provider?.toUpperCase()}</dd>
					<dt class="text-muted-foreground">{m.admin_email_encryption()}</dt>
					<dd>{TLS[settings.tls_mode ?? ''] ?? settings.tls_mode}</dd>
					<dt class="text-muted-foreground">{m.admin_email_sign_in()}</dt>
					<dd>
						{settings.authenticated ? m.admin_email_with_credentials() : m.admin_email_relay()}
					</dd>
					<dt class="text-muted-foreground">{m.admin_email_ca()}</dt>
					<dd>{settings.custom_ca ? m.admin_email_private_ca() : m.admin_email_system_roots()}</dd>
					<dt class="text-muted-foreground">{m.admin_email_attempts_per_message()}</dt>
					<dd>{settings.max_attempts}</dd>
					<dt class="text-muted-foreground">{m.admin_email_deployment()}</dt>
					<dd class="break-all">{settings.public_url}</dd>
				</dl>
			{:else}
				<div class="grid max-w-2xl gap-1 text-body">
					<StateMark state="preempting" label={m.admin_email_off()} />
					<p class="text-muted-foreground">
						{m.admin_email_off_note()}
					</p>
					<p class="text-muted-foreground">
						<Rich
							message={m.admin_email_turn_on}
							code={{
								enabled: 'NEST_EMAIL_ENABLED=true',
								from: 'NEST_EMAIL_FROM',
								url: 'NEST_PUBLIC_URL',
								smtp: 'NEST_SMTP_*'
							}}
						/>{gap(m.admin_email_turn_on({ enabled: '', from: '', url: '', smtp: '' }))}<Rich
							message={m.admin_email_see_docs}
							as="span"
							codeClass="italic"
							code={{ section: DOC_SECTION }}
						/>
					</p>
				</div>
			{/if}
		</Section>

		{#if settings.enabled}
			<Section title={m.admin_email_send_title()} id="email-send">
				<form class="grid max-w-lg gap-3" {onsubmit} novalidate>
					<div class="grid gap-1.5">
						<Label for="email-recipient">{m.admin_email_recipient()}</Label>
						<Input
							id="email-recipient"
							type="email"
							bind:value={recipient}
							oninput={() => (touched = true)}
							onfocus={selectPrefill}
							onmouseup={(e) => {
								if (selected) e.preventDefault();
								selected = false;
							}}
							onblur={() => (selected = false)}
							maxlength={320}
							autocomplete="email"
							placeholder={EXAMPLE_ADDRESS}
						/>
						<p class="text-small text-muted-foreground">
							{m.admin_email_hint({
								admin: String(settings.limits.per_admin_per_hour),
								deployment: String(settings.limits.per_deployment_per_hour)
							})}
						</p>
					</div>
					<FormError {error} />
					<div>
						<Button type="submit" variant="primary" {pending}>{m.admin_email_send()}</Button>
					</div>
				</form>
			</Section>
		{/if}

		<Section title={m.admin_email_recent()} id="email-history">
			{#snippet actions()}
				<Button size="sm" pending={refreshing} onclick={refresh}>{m.common_refresh()}</Button>
			{/snippet}
			<p class="mb-3 max-w-2xl text-body text-muted-foreground">
				<Rich
					message={m.admin_email_accepted_note}
					as="span"
					codeClass="font-medium text-foreground"
					code={{ accepted: m.admin_email_accepted_smtp() }}
				/>
			</p>
			<Table label={m.admin_email_recent()} {columns} rows={tests} key={(t) => String(t.id)}>
				{#snippet empty()}<EmptyState title={m.admin_email_none()} class="py-4" />{/snippet}
			</Table>
			<div class="flex items-center gap-3 pt-3"><FormError error={refreshError} /></div>
		</Section>
	{/if}
</Page>
