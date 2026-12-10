<script lang="ts">
	import { resolve } from '$app/paths';
	import { page } from '$app/state';
	import { ApiError, get, post, type Shell } from '#lib/api.ts';
	import { revoked } from '#lib/components/admin/admin.ts';
	import DataTable, { type Column } from '#lib/components/DataTable.svelte';
	import FormError from '#lib/components/FormError.svelte';
	import Page from '#lib/components/Page.svelte';
	import Callout from '#lib/components/project/Callout.svelte';
	import Section from '#lib/components/Section.svelte';
	import Status from '#lib/components/Status.svelte';
	import { Button } from '#lib/components/ui/button/index.js';
	import { Input } from '#lib/components/ui/input/index.js';
	import { Label } from '#lib/components/ui/label/index.js';
	import { describe, when } from '#lib/messages.ts';
	import { notify } from '#lib/notify.svelte.ts';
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
	 * Focusing the offered address selects it, so typing replaces it instead of appending to it.
	 * The click that focused the field would put the caret back on mouseup; that one is kept.
	 */
	let selected = false;
	function selectOffered(e: FocusEvent & { currentTarget: HTMLInputElement }) {
		if (touched || !recipient) return;
		e.currentTarget.select();
		selected = true;
	}
	function keepSelection(e: MouseEvent) {
		if (selected) e.preventDefault();
		selected = false;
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

	const ADDRESS = /^[^\s@,;<>"]+@[^\s@,;<>"]+\.[^\s@,;<>"]+$/;

	function minutes(seconds: unknown): string {
		const n = Math.max(1, Math.ceil(Number(seconds) / 60) || 1);
		return n === 1 ? '1 minute' : `${n} minutes`;
	}

	function limitSentence(failure: ApiError): string {
		const limits = settings?.limits;
		const wait = minutes(failure.body.retry_after);
		switch (failure.body.limit) {
			case 'admin':
				return `You have sent the most test emails allowed in an hour (${limits?.per_admin_per_hour}). Try again in ${wait}.`;
			case 'deployment':
				return `This Nest has sent its hourly allowance of test emails (${limits?.per_deployment_per_hour}). Try again in ${wait}.`;
			case 'unsent':
				return 'Earlier test emails are still waiting to be sent. Wait for them to finish, then try again.';
			default:
				return describe(failure);
		}
	}

	async function onsubmit(e: SubmitEvent) {
		e.preventDefault();
		error = null;
		const address = recipient.trim();
		if (!ADDRESS.test(address))
			return (error = 'Enter one email address, such as ada@example.org.');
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
			notify(`Test email queued for ${address}.`);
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
	let watchUntil = $state(Date.now() + WATCH_MS);
	let refreshing = $state(false);
	let refreshError = $state<string | null>(null);
	const unsent = $derived(tests.some((t) => t.status === 'pending' || t.status === 'sending'));

	async function refresh() {
		refreshing = true;
		try {
			fresh = (await get<{ tests: TestEmail[] }>('/api/admin/email/tests')).tests;
			refreshError = null;
		} catch (failure) {
			if (!revoked(failure)) refreshError = describe(failure);
		} finally {
			refreshing = false;
		}
	}

	$effect(() => {
		if (!unsent || refreshing || Date.now() > watchUntil) return;
		const timer = setTimeout(refresh, POLL_MS);
		return () => clearTimeout(timer);
	});

	function stateOf(t: TestEmail): { tone: 'ok' | 'warn' | 'bad' | 'plain' | 'info'; text: string } {
		if (t.status === 'sent') return { tone: 'ok', text: 'Accepted by SMTP' };
		if (t.status === 'failed') return { tone: 'bad', text: 'Failed' };
		if (t.status === 'sending') return { tone: 'info', text: 'Sending' };
		return t.attempts > 0 ? { tone: 'warn', text: 'Retrying' } : { tone: 'plain', text: 'Queued' };
	}

	function detailOf(t: TestEmail): string {
		if (t.status === 'sent') return `Accepted ${when(t.sent_at)}`;
		if (t.status === 'failed')
			return t.last_error_kind === 'permanent'
				? 'Rejected by the mail server; not retried.'
				: 'Out of attempts.';
		if (t.attempts > 0) return `Next attempt ${when(t.next_attempt_at)}`;
		return 'Waiting for the delivery worker.';
	}

	const COLUMNS: Column[] = [
		{ id: 'when', label: 'Requested', fill: true },
		{ id: 'to', label: 'To', from: 'sm' },
		{ id: 'status', label: 'Status' },
		{ id: 'attempts', label: 'Attempts', from: 'md' },
		{ id: 'detail', label: 'Details', from: 'lg' }
	];

	const TLS: Record<string, string> = {
		starttls: 'STARTTLS, certificate verified',
		implicit: 'Implicit TLS, certificate verified'
	};
</script>

<Page title="Email" trail={[{ label: 'Platform', href: resolve('/admin') }]}>
	{#if settings}
		<p class="mb-6 max-w-[40rem] text-[13px] text-muted-foreground">
			Check that this Nest can send email, without creating a Project or an invitation. A test
			message goes through the same queue, sender and mail server as invitations.
		</p>

		<Section title="Delivery" id="email-delivery">
			{#if settings.enabled}
				<Callout tone="ok"
					><strong>Email delivery is on.</strong> Invitations can be emailed.</Callout
				>
				<dl class="mt-4 grid max-w-[36rem] grid-cols-[auto_1fr] gap-x-6 gap-y-2 text-[13px]">
					<dt class="text-muted-foreground">Sender</dt>
					<dd>{settings.sender}</dd>
					<dt class="text-muted-foreground">Provider</dt>
					<dd>{settings.provider?.toUpperCase()}</dd>
					<dt class="text-muted-foreground">Encryption</dt>
					<dd>{TLS[settings.tls_mode ?? ''] ?? settings.tls_mode}</dd>
					<dt class="text-muted-foreground">Sign-in</dt>
					<dd>{settings.authenticated ? 'With credentials' : 'None (relay)'}</dd>
					<dt class="text-muted-foreground">Certificate authority</dt>
					<dd>{settings.custom_ca ? 'Private CA' : 'System roots'}</dd>
					<dt class="text-muted-foreground">Attempts per message</dt>
					<dd>{settings.max_attempts}</dd>
					<dt class="text-muted-foreground">Deployment</dt>
					<dd class="break-all">{settings.public_url}</dd>
				</dl>
			{:else}
				<Callout tone="warn">
					<p>
						<strong>Email delivery is off.</strong> Nest sends no email; invitation links are shared by
						hand.
					</p>
					<p class="mt-1.5">
						To turn it on, the operator sets <code>NEST_EMAIL_ENABLED=true</code> with the sender (<code
							>NEST_EMAIL_FROM</code
						>), <code>NEST_PUBLIC_URL</code> and the SMTP settings (<code>NEST_SMTP_*</code>), then
						recreates the Controller. See <em>Email delivery</em> in the Nest documentation.
					</p>
				</Callout>
			{/if}
		</Section>

		{#if settings.enabled}
			<Section
				title="Send a test email"
				id="email-send"
				lead="A fixed message naming this deployment. The address needn’t belong to anyone on Nest."
			>
				<form class="grid max-w-[32rem] gap-3" {onsubmit} novalidate>
					<div class="grid gap-1.5">
						<Label for="email-recipient">Recipient</Label>
						<Input
							id="email-recipient"
							type="email"
							bind:value={recipient}
							oninput={() => (touched = true)}
							onfocus={selectOffered}
							onmouseup={keepSelection}
							onblur={() => (selected = false)}
							maxlength={320}
							autocomplete="email"
							placeholder="ada@example.org"
						/>
						<p class="text-xs text-muted-foreground">
							One address. Each click sends one more message. Up to {settings.limits
								.per_admin_per_hour} an hour each, {settings.limits.per_deployment_per_hour} for the whole
							Nest.
						</p>
					</div>
					<FormError {error} />
					<div><Button type="submit" {pending}>Send test email</Button></div>
				</form>
			</Section>
		{/if}

		<Section
			title="Recent test emails"
			id="email-history"
			lead={`The last ${settings.limits.history_size} from the past ${settings.limits.history_days} days, from every administrator.`}
		>
			{#snippet action()}
				<Button variant="outline" size="sm" pending={refreshing} onclick={refresh}>Refresh</Button>
			{/snippet}
			<p class="mb-3 max-w-[40rem] text-[13px] text-muted-foreground">
				<strong class="font-medium text-foreground">Accepted by SMTP</strong> means the mail server took
				the message. It does not prove it reached the inbox: check the inbox and spam folder, and the
				sender domain’s SPF, DKIM and DMARC.
			</p>
			<DataTable
				columns={COLUMNS}
				rows={tests}
				key={(t) => String(t.id)}
				label="Recent test emails"
			>
				{#snippet cell(t, id)}
					{#if id === 'when'}
						<span>{when(t.created_at)}</span>
						<span class="block text-xs text-muted-foreground"
							>by {t.requested_by.name ?? 'an administrator'}</span
						>
						<!-- Narrow, the To column is hidden: the masked recipient shows here instead. -->
						<span class="block text-xs text-muted-foreground sm:hidden">to {t.recipient_hint}</span>
					{:else if id === 'to'}
						<span class="text-muted-foreground">{t.recipient_hint}</span>
					{:else if id === 'status'}
						{@const s = stateOf(t)}
						<Status tone={s.tone}>{s.text}</Status>
						{#if t.last_error}
							<span class="block font-mono text-xs text-muted-foreground">{t.last_error}</span>
						{/if}
					{:else if id === 'attempts'}
						<span class="text-muted-foreground">{t.attempts} of {t.max_attempts}</span>
					{:else}
						<span class="text-muted-foreground">{detailOf(t)}</span>
					{/if}
				{/snippet}
				{#snippet empty()}No test emails yet.{/snippet}
				{#snippet footer()}<FormError error={refreshError} />{/snippet}
			</DataTable>
		</Section>
	{/if}
</Page>
