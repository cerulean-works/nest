<script lang="ts">
	import { CopyBlock, EmptyState, Label, Section, Select } from '@cerulean-works/ui';
	import { resolve } from '$app/paths';
	import type { Shell } from '#lib/api.ts';
	import Notice from '#lib/components/Notice.svelte';
	import Page from '#lib/components/Page.svelte';
	import ComputeNetworkNotice from '#lib/components/platform/ComputeNetworkNotice.svelte';
	import { eligibility } from '#lib/components/project/eligibility.ts';
	import { gap } from '#lib/i18n.ts';
	import { lastProject, rememberProject } from '#lib/components/project/load.ts';
	import SignedOutGate from '#lib/components/project/SignedOutGate.svelte';
	import Rich from '#lib/components/Rich.svelte';
	import { ineligible } from '#lib/messages.ts';
	import { m } from '#lib/paraglide/messages.js';
	import { labelOf, UUID } from '#lib/projects.ts';
	import type { PageProps } from './$types';

	let { data }: PageProps = $props();

	const shell = $derived(data.shell as Shell);
	const list = $derived(shell.projects);
	const info = $derived(data.connect);
	const profiles = $derived(info?.profiles ?? []);
	// Why there is no profile (from the server), and what the operator would set to publish one.
	const PLACEHOLDER: Record<string, string> = {
		NEST_CONSOLE_CONTROLLER_ADDRESS: '<host:port>',
		NEST_CONSOLE_CONTROLLER_TLS: '<true|false>'
	};
	const missing = $derived(
		info?.missing_profile ?? { reason: 'unpublished', operator_settings: [] }
	);
	// Only a platform admin is told what to set (the server sends the settings to no one else);
	// a member is told to ask the operator.
	const operatorLines = $derived(
		shell.admin
			? missing.operator_settings.map(([n, v]) => `${n}=${v ?? PLACEHOLDER[n] ?? '…'}`)
			: []
	);

	// Connect's own choice of Project: the last one opened here, else the first that can run,
	// else the first. There is no global "current Project" any more.
	function initial(): string {
		const last = lastProject(shell.session.user_id);
		if (last && list.some((p) => p.id === last)) return last;
		const ready = list.find((p) => eligibility(info, p.id).eligible);
		return (ready ?? list[0])?.id ?? '';
	}
	let chosen = $state(initial());
	$effect(() => {
		if (chosen) rememberProject(shell.session.user_id, chosen);
	});

	// The hosted gateway when the server offers it (an approved pilot, or the default), else
	// the first profile; the user can still choose another.
	const firstProfile = () => (profiles.find((p) => p.id === 'hosted') ?? profiles[0])?.id ?? '';
	let profileId = $state(firstProfile());
	const profile = $derived(profiles.find((p) => p.id === profileId) ?? profiles[0] ?? null);

	const project = $derived(list.find((p) => p.id === chosen) ?? null);
	const e = $derived(project ? eligibility(info, project.id) : null);
	const pid = $derived(project && UUID.test(project.id) ? project.id.toLowerCase() : null);
	// Runnable commands only for a Project the server says can run here: otherwise the SDK could
	// pick another Project (saved, exported or the only eligible one).
	const runnable = $derived(!!(profile && pid && e?.known && e.eligible));
	const several = $derived(list.filter((p) => eligibility(info, p.id).eligible).length > 1);
	const name = $derived(project ? labelOf(project, list) : '');
	// No export at all where the sign-in origin is already the CLI's default.
	const exports = $derived(
		(profile ? profile.exports : [info?.auth_export ?? null]).filter((x): x is string => !!x)
	);

	/**
	 * A Project role, as the option's lower-case suffix ("owner"); one this Console doesn't know,
	 * as the server names it.
	 */
	const ROLES: Record<string, () => string> = {
		owner: m.role_owner,
		admin: m.role_admin,
		member: m.role_member,
		viewer: m.role_viewer
	};
	const roleWord = (role: string) =>
		Object.hasOwn(ROLES, role) ? ROLES[role]().toLocaleLowerCase() : role;

	// Commands and code, shown as written in every language.
	const SELECT = 'uv run nest projects select'; // i18n-ignore: a command
	const choose = $derived(
		`uv run nest projects use ${pid}\nuv run nest projects current` // i18n-ignore: commands
	);
	const EXAMPLE = [
		'import nest', // i18n-ignore: Python code
		'',
		'',
		'@nest.remote()',
		'def add(a, b):',
		'    return a + b',
		'',
		'',
		'print(add.remote(40, 2))  # 42'
	].join('\n');

	const options = $derived(
		list.map((p) => {
			const pe = eligibility(info, p.id);
			const suffix = pe.known
				? pe.eligible
					? m.connect_option_can_run()
					: m.connect_option_cannot_run()
				: roleWord(p.role);
			return { value: p.id, label: `${labelOf(p, list)} · ${suffix}` };
		})
	);
</script>

{#if data.signedOut}
	<SignedOutGate />
{:else}
	<Page title={m.nav_connect()} width="narrow">
		{#if !info}
			<div id="connect-unavailable">
				<EmptyState
					tone="error"
					icon="cloud-off"
					title={m.connect_unavailable_title()}
					description={data.refused
						? m.connect_unavailable_refused()
						: m.connect_unavailable_reload()}
				/>
			</div>
		{:else}
			<Section title={m.connect_your_project()} id="connect-project-h">
				<div class="grid gap-4">
					{#if list.length}
						<div class="grid gap-1.5">
							<Label for="connect-project">{m.common_project()}</Label>
							<Select.Root type="single" bind:value={chosen} items={options}>
								<Select.Trigger id="connect-project" class="w-full" />
								<Select.Content>
									{#each options as o (o.value)}<Select.Item
											value={o.value}
											label={o.label}
										/>{/each}
								</Select.Content>
							</Select.Root>
							<p class="text-small text-muted-foreground">
								{m.connect_project_hint()}
							</p>
						</div>
					{:else}
						<div class="grid gap-2 text-body" role="status">
							<p>
								{m.common_no_project_yet()}{gap(m.common_no_project_yet())}<span
									class="text-muted-foreground"
									>{m.connect_no_project_before()}<a
										href={resolve('/invitations')}
										class="text-link underline-offset-4 hover:underline"
										>{m.connect_no_project_link()}</a
									>{m.connect_no_project_after()}</span
								>
							</p>
						</div>
					{/if}

					{#if project && e?.known && !e.eligible}
						<Notice tone="warn">
							{m.connect_cannot_run({ project: name })}
							<ul class="mt-1 list-disc pl-5 text-muted-foreground">
								{#each e.reasons as r (r)}<li>
										{ineligible(r)}
									</li>{/each}
							</ul>
						</Notice>
					{:else if project && e?.eligible}
						<Notice tone="ok">{m.connect_can_run({ project: name })}</Notice>
					{/if}
					<ComputeNetworkNotice computeNetwork={info.compute_network} />

					{#if profiles.length > 1}
						<fieldset class="grid gap-2">
							<legend class="mb-1.5 text-small font-medium text-muted-foreground"
								>{m.connect_how()}</legend
							>
							{#each profiles as p (p.id)}
								<label
									class="flex cursor-pointer items-start gap-2.5 rounded-md border border-divider px-3 py-2.5 has-checked:border-ring"
								>
									<input
										type="radio"
										name="profile"
										value={p.id}
										bind:group={profileId}
										class="mt-1"
									/>
									<span class="text-body">
										<span class="font-medium">{p.label}</span>
										{#if p.status === 'pilot'}<span class="ml-1 text-small text-state-preempting"
												>{m.connect_pilot()}</span
											>{/if}
										<span class="block text-muted-foreground">{p.summary}</span>
									</span>
								</label>
							{/each}
						</fieldset>
					{:else if profiles.length === 1}
						<p class="text-body text-muted-foreground">
							<span class="font-medium text-foreground"
								>{m.connect_profile_label({ label: profiles[0].label })}</span
							>
							{#if profiles[0].status === 'pilot'}<span class="text-state-preempting"
									>{m.connect_pilot_sentence()}</span
								>{/if}
							{profiles[0].summary}
						</p>
					{:else}
						<Notice tone="warn">
							<span id="connect-no-profile" data-reason={missing.reason}>
								{#if missing.reason === 'pilot_unavailable'}
									{m.connect_missing_pilot_unavailable()}
								{:else if missing.reason === 'pilot_not_approved'}
									{m.connect_missing_pilot_not_approved()}
								{:else}
									{m.connect_missing_unpublished()}{#if !shell.admin}{gap(
											m.connect_missing_unpublished()
										)}{m.connect_missing_ask_operator()}{/if}
								{/if}
							</span>
							{#if operatorLines.length && !['pilot_unavailable', 'pilot_not_approved'].includes(missing.reason)}
								<details class="mt-2" id="connect-operator">
									<summary class="cursor-pointer font-medium">{m.connect_for_operator()}</summary>
									<p class="mt-1 mb-2 text-muted-foreground">
										{#if missing.reason === 'pilot_elsewhere'}
											<Rich
												message={m.connect_pilot_elsewhere}
												code={{ setting: 'NEST_CONSOLE_HOSTED_PROFILE=pilot' }}
												as="span"
												codeClass=""
											/>
										{/if}
										{m.connect_operator_set()}
									</p>
									<code
										class="block overflow-x-auto rounded-md bg-muted px-3 py-2 font-mono text-small whitespace-pre"
										>{operatorLines.join('\n')}</code
									>
								</details>
							{/if}
						</Notice>
					{/if}
				</div>
			</Section>

			<Section title={m.connect_setup_title()} id="steps-h">
				<ol class="grid gap-6">
					<li class="grid gap-2">
						<h3 class="text-body font-medium">{m.connect_step_install()}</h3>
						<p class="text-body text-muted-foreground">
							{m.connect_step_install_text()}
						</p>
						<CopyBlock label={m.connect_copy_install()} text={info.install} />
						{#if info.install_ref === 'revision' && info.build_revision}
							<p class="text-small text-muted-foreground">
								<Rich
									message={m.connect_install_revision}
									code={{ commit: info.build_revision.slice(0, 12) }}
									codeClass="font-mono"
								/>
							</p>
						{:else if info.install_ref === 'main'}
							<p class="text-small text-muted-foreground">
								<Rich
									message={m.connect_install_main}
									code={{ branch: 'main' }}
									codeClass="font-mono"
								/>
							</p>
						{/if}
					</li>
					<li class="grid gap-2">
						<h3 class="text-body font-medium">
							{profile?.status === 'default'
								? m.connect_step_sign_in()
								: profile
									? m.connect_step_connect_terminal()
									: m.connect_step_sign_in_terminal()}
						</h3>
						<p class="text-body text-muted-foreground">
							{#if profile?.status === 'default'}
								{m.connect_sign_in_default()}
							{:else if !profile}
								{m.connect_sign_in_auth()}
							{:else if profile.transport === 'private-network'}
								{m.connect_sign_in_private()}
							{:else}
								{m.connect_sign_in_profile()}
							{/if}
						</p>
						<CopyBlock
							label={m.connect_copy_sign_in()}
							text={[...exports, ...info.setup.map((s) => s.command)].join('\n')}
						/>
					</li>
					{#if !profile}
						<li class="grid gap-2" id="connect-needs-controller">
							<h3 class="text-body font-medium">{m.connect_step_choose_run()}</h3>
							<Notice tone="warn">
								{#if missing.reason === 'pilot_unavailable'}
									{m.connect_needs_pilot_unavailable()}
								{:else if missing.reason === 'pilot_not_approved'}
									{m.connect_needs_pilot_not_approved()}
								{:else if shell.admin}
									{m.connect_needs_admin()}
								{:else}
									{m.connect_needs_member()}
								{/if}
							</Notice>
						</li>
					{:else if !runnable}
						<li class="grid gap-2" id="connect-not-runnable">
							<h3 class="text-body font-medium">{m.connect_step_choose_run()}</h3>
							<Notice tone="warn">
								{#if !project}
									{m.connect_not_runnable_no_project()}
								{:else if !pid}
									{m.connect_not_runnable_no_id({ project: name })}
								{:else if !e?.known}
									{m.connect_not_runnable_unknown({ project: name })}{gap(
										m.connect_not_runnable_unknown({ project: name })
									)}<span class="text-muted-foreground">{m.connect_reload_check()}</span>
								{:else}
									{m.connect_not_runnable_ineligible({ project: name })}{gap(
										m.connect_not_runnable_ineligible({ project: name })
									)}<span class="text-muted-foreground">{m.connect_other_project_risk()}</span>
								{/if}
							</Notice>
						</li>
					{:else}
						<li class="grid gap-2">
							<h3 class="text-body font-medium">{m.connect_step_choose()}</h3>
							<p class="text-body text-muted-foreground">
								{#if several}
									<Rich message={m.connect_choose_several} code={{ command: SELECT }} />
								{:else}
									{m.connect_choose_one()}
								{/if}
							</p>
							<CopyBlock label={m.connect_copy_choose()} text={choose} />
							<p class="text-small text-muted-foreground">
								<Rich message={m.connect_env_precedence} code={{ env: 'NEST_PROJECT_ID' }} />
							</p>
						</li>
						<li class="grid gap-2">
							<h3 class="text-body font-medium">{m.connect_step_run()}</h3>
							<p class="text-body text-muted-foreground">
								<Rich message={m.connect_run_text} code={{ file: 'main.py' }} />
							</p>
							<CopyBlock label={m.connect_copy_example({ file: 'main.py' })} text={EXAMPLE} />
							<CopyBlock
								label={m.connect_copy_run()}
								text={`NEST_PROJECT_ID=${pid} uv run python main.py`}
							/>
							<p class="text-small text-muted-foreground">
								<Rich
									message={m.connect_run_env}
									code={{ env: 'NEST_PROJECT_ID' }}
									values={{ project: name }}
								/>
							</p>
						</li>
					{/if}
				</ol>
			</Section>
		{/if}
	</Page>
{/if}
