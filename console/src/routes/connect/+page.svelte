<script lang="ts">
	import { CopyBlock, EmptyState, Label, Section, Select } from '@cerulean-works/ui';
	import { resolve } from '$app/paths';
	import type { Shell } from '#lib/api.ts';
	import Notice from '#lib/components/Notice.svelte';
	import Page from '#lib/components/Page.svelte';
	import ComputeNetworkNotice from '#lib/components/platform/ComputeNetworkNotice.svelte';
	import { eligibility } from '#lib/components/project/eligibility.ts';
	import { lastProject, rememberProject } from '#lib/components/project/load.ts';
	import SignedOutGate from '#lib/components/project/SignedOutGate.svelte';
	import { INELIGIBLE } from '#lib/messages.ts';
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

	const options = $derived(
		list.map((p) => {
			const pe = eligibility(info, p.id);
			const suffix = pe.known ? (pe.eligible ? 'can run here' : 'can’t run yet') : p.role;
			return { value: p.id, label: `${labelOf(p, list)} · ${suffix}` };
		})
	);
</script>

{#if data.signedOut}
	<SignedOutGate />
{:else}
	<Page title="Connect" width="narrow">
		{#if !info}
			<div id="connect-unavailable">
				<EmptyState
					tone="error"
					icon="cloud-off"
					title="Nest couldn’t load the connection settings"
					description={data.refused
						? 'This session isn’t allowed to read the connection settings. Sign out and sign in again in the Console.'
						: 'Reload the page to try again.'}
				/>
			</div>
		{:else}
			<Section title="Your Project" id="connect-project-h">
				<div class="grid gap-4">
					{#if list.length}
						<div class="grid gap-1.5">
							<Label for="connect-project">Project</Label>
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
								Projects that can’t run on this Controller yet say what’s missing.
							</p>
						</div>
					{:else}
						<div class="grid gap-2 text-body" role="status">
							<p>
								You aren’t in any Project yet.
								<span class="text-muted-foreground">
									You can still install Nest and sign in;
									<a
										href={resolve('/invitations')}
										class="text-link underline-offset-4 hover:underline">accept an invitation</a
									> to run work.
								</span>
							</p>
						</div>
					{/if}

					{#if project && e?.known && !e.eligible}
						<Notice tone="warn">
							{name} can’t run on this Controller yet.
							<ul class="mt-1 list-disc pl-5 text-muted-foreground">
								{#each e.reasons as r (r)}<li>
										{INELIGIBLE[r] ?? 'A requirement is missing.'}
									</li>{/each}
							</ul>
						</Notice>
					{:else if project && e?.eligible}
						<Notice tone="ok">{name} can run on this Controller.</Notice>
					{/if}
					<ComputeNetworkNotice computeNetwork={info.compute_network} />

					{#if profiles.length > 1}
						<fieldset class="grid gap-2">
							<legend class="mb-1.5 text-small font-medium text-muted-foreground"
								>How do you connect?</legend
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
												>Pilot</span
											>{/if}
										<span class="block text-muted-foreground">{p.summary}</span>
									</span>
								</label>
							{/each}
						</fieldset>
					{:else if profiles.length === 1}
						<p class="text-body text-muted-foreground">
							<span class="font-medium text-foreground">{profiles[0].label}:</span>
							{#if profiles[0].status === 'pilot'}<span class="text-state-preempting">Pilot.</span
								>{/if}
							{profiles[0].summary}
						</p>
					{:else}
						<Notice tone="warn">
							<span id="connect-no-profile" data-reason={missing.reason}>
								{#if missing.reason === 'pilot_unavailable'}
									Nest couldn’t check your access to the hosted gateway just now. You can install
									Nest and sign in below; reload this page in a moment to see the connection
									settings.
								{:else if missing.reason === 'pilot_not_approved'}
									This Nest offers its hosted gateway as a pilot, and your account isn’t in it yet.
									You can install Nest and sign in below; ask the operator to add you to the pilot
									to choose a Project and run work.
								{:else}
									This Nest doesn’t offer its connection settings in the Console yet, so commands to
									choose a Project and run aren’t shown. You can install Nest and sign in below.
									{#if !shell.admin}Ask your operator to publish them to run work.{/if}
								{/if}
							</span>
							{#if operatorLines.length && !['pilot_unavailable', 'pilot_not_approved'].includes(missing.reason)}
								<details class="mt-2" id="connect-operator">
									<summary class="cursor-pointer font-medium">For the operator</summary>
									<p class="mt-1 mb-2 text-muted-foreground">
										{#if missing.reason === 'pilot_elsewhere'}
											NEST_CONSOLE_HOSTED_PROFILE=pilot has no effect on this Nest.
										{/if}
										Set these in the Controller’s environment and redeploy it:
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

			<Section title="Set up your computer" id="steps-h">
				<ol class="grid gap-6">
					<li class="grid gap-2">
						<h3 class="text-body font-medium">1. Install Nest (once per uv project)</h3>
						<p class="text-body text-muted-foreground">
							In your uv project directory. Nest needs Python 3.14 or later.
						</p>
						<CopyBlock label="Copy: Install Nest" text={info.install} />
						{#if info.install_ref === 'revision' && info.build_revision}
							<p class="text-small text-muted-foreground">
								This installs commit <code class="font-mono"
									>{info.build_revision.slice(0, 12)}</code
								>, the one this Nest runs.
							</p>
						{:else if info.install_ref === 'main'}
							<p class="text-small text-muted-foreground">
								This Nest doesn’t report the commit it runs, so this installs the development build
								from <code class="font-mono">main</code>, which can be newer than this Nest. If a
								call fails with a version error, ask the operator which commit to install.
							</p>
						{/if}
					</li>
					<li class="grid gap-2">
						<h3 class="text-body font-medium">
							2. {profile?.status === 'default'
								? 'Sign in'
								: profile
									? 'Connect and sign in (each new terminal)'
									: 'Sign in (each new terminal)'}
						</h3>
						<p class="text-body text-muted-foreground">
							{#if profile?.status === 'default'}
								Nest connects to Cerulean-hosted Nest by default, so no setting is needed. Sign-in
								opens a browser approval page; no password is typed in the terminal.
							{:else if !profile}
								This names the Nest you sign in to. Sign-in opens a browser approval page; no
								password is typed in the terminal.
							{:else if profile.transport === 'private-network'}
								These settings name the Controller on your private network. Connect your device to
								that network first.
							{:else}
								These settings name the Controller and the Nest you sign in to. Sign-in opens a
								browser approval page; no password is typed in the terminal.
							{/if}
						</p>
						<CopyBlock
							label="Copy: Connection settings and sign-in"
							text={[...exports, ...info.setup.map((s) => s.command)].join('\n')}
						/>
					</li>
					{#if !profile}
						<li class="grid gap-2" id="connect-needs-controller">
							<h3 class="text-body font-medium">3. Choose the Project and run</h3>
							<Notice tone="warn">
								{#if missing.reason === 'pilot_unavailable'}
									The commands to choose a Project and run appear here once Nest can check your
									access; reload this page to try again.
								{:else if missing.reason === 'pilot_not_approved'}
									The commands to choose a Project and run appear here once the operator adds you to
									the hosted pilot.
								{:else if shell.admin}
									The commands to choose a Project and run appear here once this Nest offers its
									connection settings in the Console (see above).
								{:else}
									The commands to choose a Project and run appear here once your operator publishes
									this Nest’s connection settings.
								{/if}
							</Notice>
						</li>
					{:else if !runnable}
						<li class="grid gap-2" id="connect-not-runnable">
							<h3 class="text-body font-medium">3. Choose the Project and run</h3>
							<Notice tone="warn">
								{#if !project}
									Join a Project to run work: accept an invitation, then come back to this page for
									the commands.
								{:else if !pid}
									{name} has no valid Project ID, so no commands are offered for it.
								{:else if !e?.known}
									Nest couldn’t confirm that {name} can run on this Controller, so no commands that would
									run work are offered.
									<span class="text-muted-foreground">Reload this page to check again.</span>
								{:else}
									The commands to choose and run appear here once {name} can run on this Controller (see
									what’s missing above).
									<span class="text-muted-foreground">
										Running now could use another of your Projects instead.
									</span>
								{/if}
							</Notice>
						</li>
					{:else}
						<li class="grid gap-2">
							<h3 class="text-body font-medium">3. Choose the Project</h3>
							<p class="text-body text-muted-foreground">
								{several
									? 'Saves this Project for this Controller and account. To pick from a list instead, run: uv run nest projects select'
									: 'Optional: with exactly one Project that can run here, the SDK uses it automatically. Saving it keeps that choice if you join more Projects.'}
							</p>
							<CopyBlock
								label="Copy: Choose the Project"
								text={`uv run nest projects use ${pid}\nuv run nest projects current`}
							/>
							<p class="text-small text-muted-foreground">
								An exported NEST_PROJECT_ID always takes precedence over the saved choice.
							</p>
						</li>
						<li class="grid gap-2">
							<h3 class="text-body font-medium">4. Run a remote function</h3>
							<p class="text-body text-muted-foreground">
								Save this as main.py, then run it. The Controller checks your access again on every
								call.
							</p>
							<CopyBlock
								label="Copy: Example main.py"
								text={[
									'import nest',
									'',
									'',
									'@nest.remote()',
									'def add(a, b):',
									'    return a + b',
									'',
									'',
									'print(add.remote(40, 2))  # 42'
								].join('\n')}
							/>
							<CopyBlock
								label="Copy: Run the example"
								text={`NEST_PROJECT_ID=${pid} uv run python main.py`}
							/>
							<p class="text-small text-muted-foreground">
								NEST_PROJECT_ID on this one command runs the example in {name}, even if another
								Project is saved or NEST_PROJECT_ID is exported. It changes no saved or shell
								setting.
							</p>
						</li>
					{/if}
				</ol>
			</Section>
		{/if}
	</Page>
{/if}
