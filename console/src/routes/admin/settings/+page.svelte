<script lang="ts">
	import { Button, EmptyState, hint, Input, Label, Section, Select } from '@cerulean-works/ui';
	import { invalidateAll } from '$app/navigation';
	import { resolve } from '$app/paths';
	import {
		ApiError,
		MalformedResponseError,
		post,
		RequestTimeoutError,
		SignedOut
	} from '#lib/api.ts';
	import { revoked } from '#lib/components/admin/admin.ts';
	import { change } from '#lib/change.ts';
	import ActionDialog from '#lib/components/ActionDialog.svelte';
	import Notice from '#lib/components/Notice.svelte';
	import Page from '#lib/components/Page.svelte';
	import Table, { type Column } from '#lib/components/Table.svelte';
	import { short, when } from '#lib/messages.ts';
	import { m } from '#lib/paraglide/messages.js';
	import {
		parseSettingsChange,
		readRuntimeSettings,
		SETTINGS_TIMEOUT_MS,
		SettingsAnswerError,
		type SettingsChangeResult
	} from '#lib/runtime-settings.ts';
	import type {
		Replica,
		RuntimeSettingField,
		RuntimeSettingSection,
		RuntimeSettings
	} from '#lib/types.ts';
	import type { PageProps } from './$types';

	let { data }: PageProps = $props();
	const view = $derived(data.settings);

	const isConsole = (s: RuntimeSettingSection) =>
		s.scope === 'deployment' && s.section === 'console';
	const sectionTitle = (s: RuntimeSettingSection) =>
		s.section === 'console'
			? m.settings_section_console()
			: s.section === 'limits'
				? m.settings_section_limits()
				: s.title || s.section;
	const consoleSection = $derived(view?.sections.find(isConsole) ?? null);
	const canImport = $derived(!!view?.database && !!consoleSection && !consoleSection.stored);
	const canEdit = $derived(!!view?.database && !!consoleSection?.stored && consoleSection.applied);
	const editVersion = $derived(consoleSection?.stored?.version ?? null);

	const editDescription = $derived.by(() => {
		if (editVersion === null) return '';
		return m.settings_edit_description({
			current: String(editVersion),
			next: String(editVersion + 1)
		});
	});

	const SOURCES: Record<string, string> = {
		default: m.common_default(),
		file: m.admin_settings_source_file(),
		env: m.admin_settings_source_env(),
		'env (overrides file)': m.admin_settings_source_env(),
		database: m.admin_settings_source_database()
	};

	/** One field, with the section it belongs to. */
	interface FieldRow {
		f: RuntimeSettingField;
		s: RuntimeSettingSection;
	}

	// One set of column stops for every table on the page, so columns line up across sections.
	const KEY_WIDTH = 260;
	const VALUE_WIDTH = 240;
	const SOURCE_WIDTH = 140;

	/** The stored column once a stored version loads; invalid versions show their problem instead. */
	const storedShown = (s: RuntimeSettingSection) => !!s.stored && s.valid;

	const columnsFor = (section: RuntimeSettingSection): Column<FieldRow>[] => {
		const columns: Column<FieldRow>[] = [
			{ id: 'key', label: m.admin_settings_setting(), width: KEY_WIDTH, cell: keyCell },
			{ id: 'value', label: m.admin_settings_in_force(), width: VALUE_WIDTH, cell: valueCell }
		];
		const source = (r: FieldRow) =>
			r.f.source === 'default' ? '—' : (SOURCES[r.f.source] ?? r.f.source);
		if (!storedShown(section))
			return [
				...columns,
				{ id: 'source', label: m.admin_settings_source(), minWidth: SOURCE_WIDTH, format: source }
			];
		return [
			...columns,
			{ id: 'source', label: m.admin_settings_source(), width: SOURCE_WIDTH, format: source },
			{
				id: 'stored',
				label: m.admin_settings_stored_version({ version: String(section.stored?.version) }),
				minWidth: 160,
				cell: storedCell
			}
		];
	};

	const REPLICA_COLUMNS: Column<Replica>[] = [
		{ id: 'replica', label: m.admin_settings_replica(), width: KEY_WIDTH, cell: replicaCell },
		{
			id: 'heartbeat',
			label: m.admin_settings_heartbeat(),
			width: VALUE_WIDTH,
			cell: heartbeatCell
		},
		{ id: 'version', label: 'Nest', width: SOURCE_WIDTH, format: (r) => r.nest_version ?? '—' },
		{ id: 'drift', label: m.admin_settings_differs(), minWidth: 160, cell: driftCell }
	];

	/** A stored version that isn't in force: version label and whether it fails to load. */
	const storedState = (s: RuntimeSettingSection) =>
		s.stored && (!s.valid || !s.applied)
			? {
					version: m.admin_settings_version({ version: String(s.stored.version) }),
					invalid: !s.valid
				}
			: null;

	/** Text split so setting keys and quoted values are set in mono, the prose not. */
	const TOKEN = /([a-z_]+\.[a-z_.]+|'[^']*'|\d[\d:-]*\d)/g;
	const parts = (text: string) => text.split(TOKEN).map((t, i) => ({ text: t, code: i % 2 === 1 }));

	interface EditForm {
		controller_address: string;
		controller_tls: string;
		hosted_profile: string;
		install_ref: string;
	}
	let importOpen = $state(false);
	let editOpen = $state(false);
	let editing = $state<{ version: number } | null>(null);
	let retryBlocked = $state(false);
	let form = $state<EditForm>({
		controller_address: '',
		controller_tls: 'unset',
		hosted_profile: 'unset',
		install_ref: ''
	});

	const TLS_OPTIONS = [
		{ value: 'unset', label: m.settings_option_unset() },
		{ value: 'true', label: m.settings_tls_true() },
		{ value: 'false', label: m.settings_tls_false() }
	];
	const PROFILE_OPTIONS = [
		{ value: 'unset', label: m.settings_option_unset() },
		{ value: 'off', label: m.settings_profile_off() },
		{ value: 'pilot', label: m.settings_profile_pilot() }
	];

	function openEdit(section: RuntimeSettingSection) {
		const version = section.stored?.version;
		if (version === undefined) return;
		const stored = (key: string) => section.fields.find((f) => f.key === key)?.stored ?? null;
		const address = stored('console.controller_address');
		const tls = stored('console.controller_tls');
		const hosted = stored('console.hosted_profile');
		const ref = stored('console.install_ref');
		form = {
			controller_address: typeof address === 'string' ? address : '',
			controller_tls: typeof tls === 'boolean' ? String(tls) : 'unset',
			hosted_profile: hosted === 'off' || hosted === 'pilot' ? hosted : 'unset',
			install_ref: typeof ref === 'string' ? ref : ''
		};
		editing = { version };
		editOpen = true;
	}

	function documentOf(f: EditForm): Record<string, string | boolean> {
		const document: Record<string, string | boolean> = {};
		const address = f.controller_address.trim();
		if (address) document.controller_address = address;
		if (f.controller_tls === 'true') document.controller_tls = true;
		else if (f.controller_tls === 'false') document.controller_tls = false;
		if (f.hosted_profile === 'off' || f.hosted_profile === 'pilot')
			document.hosted_profile = f.hosted_profile;
		const ref = f.install_ref.trim();
		if (ref) document.install_ref = ref;
		return document;
	}

	const isPositiveVersion = (value: unknown): value is number =>
		typeof value === 'number' && Number.isInteger(value) && value >= 1;

	/**
	 * A write did not confirm whether it landed: read the current version again before allowing
	 * a retry, so a timed-out or malformed answer never leads to a blind second write.
	 */
	async function readVersionAfterUnknown(kind: 'timeout' | 'malformed' | 'other'): Promise<never> {
		retryBlocked = true;
		let refreshed: RuntimeSettings;
		try {
			refreshed = await readRuntimeSettings(globalThis.fetch);
		} catch {
			throw new Error(m.settings_uncertain_unreloaded());
		}
		if (editing) {
			const section = refreshed.sections.find(isConsole) ?? null;
			const current = section?.stored?.version;
			if (!isPositiveVersion(current)) {
				throw new Error(m.settings_uncertain_unreloaded());
			}
			editing.version = current;
		}
		try {
			await invalidateAll();
		} catch {
			// The refreshed view already gave us the current version; keep the dialog usable.
		}
		retryBlocked = false;
		if (kind === 'timeout') throw new Error(m.settings_timeout_refreshed());
		if (kind === 'malformed') throw new Error(m.settings_malformed_refreshed());
		throw new Error(m.settings_uncertain_refreshed());
	}

	async function settingsFailure(failure: unknown): Promise<never> {
		const cause = failure instanceof Error ? failure.cause : undefined;
		if (cause instanceof ApiError) {
			if (cause.code === 'version_conflict') {
				await invalidateAll();
				const current = cause.body.current_version;
				if (isPositiveVersion(current)) {
					if (editing) editing.version = current;
					throw new Error(m.settings_conflict({ version: String(current) }));
				}
				throw new Error(m.settings_conflict_unknown());
			}
			if (cause.code === 'invalid_settings') {
				const problems = Array.isArray(cause.body.problems)
					? cause.body.problems.filter((p): p is string => typeof p === 'string')
					: [];
				if (problems.length)
					throw new Error(m.settings_invalid_values({ problems: problems.join('; ') }));
			}
			if (cause.code === 'not_imported') {
				await invalidateAll();
				throw new Error(m.settings_not_imported());
			}
			if (cause.status >= 500) return readVersionAfterUnknown('other');
			throw failure;
		}
		if (cause instanceof SignedOut) throw failure;
		if (cause instanceof RequestTimeoutError) return readVersionAfterUnknown('timeout');
		if (cause instanceof SettingsAnswerError) return readVersionAfterUnknown(cause.kind);
		if (cause instanceof MalformedResponseError) return readVersionAfterUnknown('malformed');
		if (cause instanceof Error) return readVersionAfterUnknown('other');
		throw failure;
	}

	/**
	 * A settings write carries the page's 10-second limit, unlike other Platform changes; a lost
	 * admin role or session reads the shell again like `adminChange`.
	 */
	async function writeSettings(
		path: string,
		body: Record<string, unknown>,
		done: string | ((r: SettingsChangeResult) => string)
	): Promise<SettingsChangeResult> {
		try {
			return await change(
				async () =>
					parseSettingsChange(
						await post<unknown>(path, body, globalThis.fetch, SETTINGS_TIMEOUT_MS)
					),
				done
			);
		} catch (failure) {
			revoked((failure as Error).cause);
			throw failure;
		}
	}

	async function importConsole(reason: string) {
		try {
			await writeSettings(
				'/api/admin/settings/import',
				{ scope: 'deployment', section: 'console', reason },
				(r) => m.settings_imported_done({ version: String(r.version) })
			);
		} catch (failure) {
			await settingsFailure(failure);
		}
	}

	async function saveConsole(reason: string) {
		if (!editing) return;
		const document = documentOf(form);
		const expected = editing.version;
		try {
			await writeSettings(
				'/api/admin/settings/console',
				{ document, expected_version: expected, reason },
				(r) => m.settings_saved_done({ version: String(r.version) })
			);
		} catch (failure) {
			await settingsFailure(failure);
		}
	}
</script>

{#snippet keyCell({ f }: FieldRow)}
	<span class="min-w-0 truncate font-mono text-small" {@attach hint(f.env)}>{f.key}</span>
{/snippet}

{#snippet valueCell({ f, s }: FieldRow)}
	{#if s.stored && s.applied && !s.valid}
		<span
			class="min-w-0 truncate whitespace-nowrap text-destructive"
			{@attach hint(s.problems.join('; '))}>{m.settings_invalid_value()}</span
		>
	{:else if f.value === null}
		<span class="min-w-0 truncate whitespace-nowrap text-muted-foreground"
			>{m.admin_settings_not_set()}</span
		>
	{:else}
		<code class="min-w-0 truncate font-mono text-small whitespace-nowrap">{String(f.value)}</code>
	{/if}
{/snippet}

{#snippet storedCell({ f, s }: FieldRow)}
	{#if f.drifted}
		<span
			class="min-w-0 truncate whitespace-nowrap text-foreground"
			{@attach hint(s.applied ? m.settings_ignored_hint() : m.admin_settings_differs_hint())}
			>{#if f.stored === null}{m.admin_settings_not_set()}{:else}<code class="font-mono text-small"
					>{String(f.stored)}</code
				>{/if}</span
		>
	{:else}
		<span class="min-w-0 truncate whitespace-nowrap text-muted-foreground"
			>{#if f.stored === null}{m.admin_settings_not_set()}{:else}<code class="font-mono text-small"
					>{String(f.stored)}</code
				>{/if}</span
		>
	{/if}
{/snippet}

{#snippet replicaCell(r: Replica)}
	<span class="min-w-0 truncate font-mono text-small">{r.replica_id.slice(0, 8)}</span>
	{#if r.this}<span class="ml-1.5 text-muted-foreground">{m.admin_settings_this_replica()}</span
		>{/if}
{/snippet}

{#snippet heartbeatCell(r: Replica)}
	<span class="min-w-0 truncate" {@attach hint(when(r.heartbeat_at))}>{short(r.heartbeat_at)}</span>
	{#if !r.live}<span class="ml-1.5 text-destructive">{m.admin_settings_stale()}</span>{/if}
{/snippet}

{#snippet driftCell(r: Replica)}
	{@const fields = r.reports.flatMap((report) => report.drifted_fields)}
	{#if !r.live}
		<span class="text-muted-foreground">{m.state_unknown()}</span>
	{:else if fields.length}
		<span class="min-w-0 truncate font-mono text-small">{fields.join(', ')}</span>
	{:else}
		<span class="text-muted-foreground">{m.admin_settings_nothing()}</span>
	{/if}
{/snippet}

{#snippet problemsText(problems: string[])}
	{#each problems as problem, i (problem)}{i
			? '; '
			: ''}{#each parts(problem) as part, j (j)}{#if part.code}<code class="font-mono text-small"
					>{part.text}</code
				>{:else}{part.text}{/if}{/each}{/each}
{/snippet}

{#snippet consoleActions()}
	{#if canImport}
		<Button size="sm" onclick={() => (importOpen = true)}>{m.settings_import()}</Button>
	{:else if canEdit}
		<Button
			size="sm"
			onclick={() => {
				if (consoleSection) openEdit(consoleSection);
			}}>{m.settings_edit()}</Button
		>
	{/if}
{/snippet}

<Page
	title={m.nav_runtime_settings()}
	breadcrumbs={[{ label: m.nav_platform(), href: resolve('/admin') }]}
>
	{#if data.loadError}
		<Notice tone="bad" class="max-w-2xl">
			<p>{data.loadError}</p>
			<Button size="sm" class="mt-2" onclick={() => void invalidateAll()}
				>{m.common_try_again()}</Button
			>
		</Notice>
	{:else if view}
		{#if view.stale}
			<Notice tone="warn" class="max-w-2xl">
				{m.admin_settings_db_unreadable()}
			</Notice>
		{/if}
		{#each view.sections as section (section.section)}
			{@const state = storedState(section)}
			{@const drifted = section.fields.filter((f) => f.drifted).map((f) => f.key)}
			<Section
				title={sectionTitle(section)}
				id={`settings-${section.section}`}
				actions={isConsole(section) ? consoleActions : undefined}
			>
				{#if state?.invalid}
					<Notice tone="bad" class="mb-3 max-w-2xl">
						{m.admin_settings_invalid({ version: state.version })}
						{@render problemsText(section.problems)}
					</Notice>
				{:else if state}
					<Notice tone="warn" class="mb-3 max-w-2xl">
						{m.admin_settings_unapplied({ version: state.version })}
					</Notice>
				{/if}
				{#if section.applied && section.valid && drifted.length}
					<Notice tone="warn" class="mb-3 max-w-2xl">
						{m.settings_ignored_values({ fields: drifted.join(', ') })}
					</Notice>
				{/if}
				<Table
					label={sectionTitle(section)}
					columns={columnsFor(section)}
					rows={section.fields.map((f) => ({ f, s: section }))}
					key={(r) => r.f.key}
				/>
			</Section>
		{/each}

		{#if view.database}
			<Section
				title={m.admin_settings_replicas()}
				count={String(view.replicas.length)}
				id="settings-replicas"
			>
				<Table
					label={m.admin_settings_controller_replicas()}
					columns={REPLICA_COLUMNS}
					rows={view.replicas}
					key={(r) => r.replica_id}
				>
					{#snippet empty()}
						<EmptyState
							title={view.replicas_error
								? m.admin_settings_heartbeats_unreadable()
								: m.admin_settings_no_replica()}
							class="py-4"
						/>
					{/snippet}
				</Table>
			</Section>
		{/if}
	{/if}
</Page>

<ActionDialog
	bind:open={importOpen}
	title={m.settings_import_title()}
	description={m.settings_import_description()}
	submit={m.settings_import()}
	run={importConsole}
	reason=""
	ready={!retryBlocked}
/>

{#if editVersion !== null}
	<ActionDialog
		bind:open={editOpen}
		title={m.settings_edit_title()}
		description={editDescription}
		submit={m.settings_save()}
		run={saveConsole}
		reason=""
		reasonOptional
		ready={!retryBlocked}
	>
		{#if consoleSection && !consoleSection.valid}
			<Notice tone="bad">
				{m.admin_settings_invalid({
					version: m.admin_settings_version({ version: String(editVersion) })
				})}
				{@render problemsText(consoleSection.problems)}
			</Notice>
		{/if}
		<div class="grid gap-1.5">
			<Label for="settings-controller-address">{m.settings_controller_address()}</Label>
			<Input
				id="settings-controller-address"
				bind:value={form.controller_address}
				autocomplete="off"
				spellcheck="false"
			/>
			<p class="text-small text-muted-foreground">
				{m.settings_controller_address_hint()}
			</p>
		</div>
		<div class="grid gap-1.5">
			<Label for="settings-controller-tls">{m.settings_controller_tls()}</Label>
			<Select.Root type="single" bind:value={form.controller_tls} items={TLS_OPTIONS}>
				<Select.Trigger id="settings-controller-tls" class="w-full" />
				<Select.Content>
					{#each TLS_OPTIONS as option (option.value)}
						<Select.Item value={option.value} label={option.label} />
					{/each}
				</Select.Content>
			</Select.Root>
			<p class="text-small text-muted-foreground">
				{m.settings_controller_tls_hint()}
			</p>
		</div>
		<div class="grid gap-1.5">
			<Label for="settings-hosted-profile">{m.settings_hosted_profile()}</Label>
			<Select.Root type="single" bind:value={form.hosted_profile} items={PROFILE_OPTIONS}>
				<Select.Trigger id="settings-hosted-profile" class="w-full" />
				<Select.Content>
					{#each PROFILE_OPTIONS as option (option.value)}
						<Select.Item value={option.value} label={option.label} />
					{/each}
				</Select.Content>
			</Select.Root>
			<p class="text-small text-muted-foreground">
				{m.settings_hosted_profile_hint()}
			</p>
		</div>
		<div class="grid gap-1.5">
			<Label for="settings-install-ref">{m.settings_install_ref()}</Label>
			<Input
				id="settings-install-ref"
				bind:value={form.install_ref}
				autocomplete="off"
				spellcheck="false"
			/>
			<p class="text-small text-muted-foreground">
				{m.settings_install_ref_hint()}
			</p>
		</div>
	</ActionDialog>
{/if}
