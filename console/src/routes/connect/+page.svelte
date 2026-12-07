<script lang="ts">
	import { CopyBlock, EmptyState, Label, Section, Select, StateMark } from '@cerulean-works/ui';
	import { resolve } from '$app/paths';
	import type { Shell } from '#lib/api.ts';
	import Page from '#lib/components/Page.svelte';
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

	// A StateMark is one line and cuts what doesn't fit; these sentences are read whole.
	const WHOLE = 'whitespace-normal [&>span:last-child]:whitespace-normal';
</script>

{#if data.signedOut}
	<SignedOutGate />
{:else}
	<Page title="Connect" width="narrow">
		{#if !info}
			<EmptyState
				tone="error"
				icon="cloud-off"
				title="Nest couldn’t load the connection settings"
				description="Reload the page to try again."
			/>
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
						<div class="grid gap-1 text-body">
							<StateMark
								state="preempting"
								label="{name} can’t run on this Controller yet."
								class={WHOLE}
							/>
							<ul class="list-disc pl-8 text-muted-foreground">
								{#each e.reasons as r (r)}<li>
										{INELIGIBLE[r] ?? 'A requirement is missing.'}
									</li>{/each}
							</ul>
						</div>
					{:else if project && e?.eligible}
						<StateMark state="finished" label="{name} can run on this Controller." class={WHOLE} />
					{/if}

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
						<div class="grid gap-1 text-body">
							<StateMark
								state="preempting"
								label="The operator hasn’t published connection settings for this Nest in the Console yet."
								class={WHOLE}
							/>
							<p class="pl-3 text-muted-foreground">
								You can install Nest and sign in below; to choose a Project and run work, ask them
								for the Controller address and transport.
							</p>
						</div>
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
					</li>
					<li class="grid gap-2">
						<h3 class="text-body font-medium">
							2. {profile
								? 'Connect and sign in (each new terminal)'
								: 'Sign in (each new terminal)'}
						</h3>
						<p class="text-body text-muted-foreground">
							{#if !profile}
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
							<div class="grid gap-1 text-body">
								<StateMark
									state="preempting"
									label="Choosing a Project and running functions need the Controller’s connection settings, which the operator hasn’t published here."
									class={WHOLE}
								/>
								<p class="pl-3 text-muted-foreground">
									Ask them for the Controller address and transport, then use:
									<code class="font-mono">uv run nest projects select</code>
								</p>
							</div>
						</li>
					{:else if !runnable}
						<li class="grid gap-2" id="connect-not-runnable">
							<h3 class="text-body font-medium">3. Choose the Project and run</h3>
							<div class="grid gap-1 text-body">
								{#if !project}
									<StateMark
										state="preempting"
										label="Join a Project to run work: accept an invitation, then come back to this page for the commands."
										class={WHOLE}
									/>
								{:else if !pid}
									<StateMark
										state="preempting"
										label="{name} has no valid Project ID, so no commands are offered for it."
										class={WHOLE}
									/>
								{:else if !e?.known}
									<StateMark
										state="preempting"
										label="Nest couldn’t confirm that {name} can run on this Controller, so no commands that would run work are offered."
										class={WHOLE}
									/>
									<p class="pl-3 text-muted-foreground">Reload this page to check again.</p>
								{:else}
									<StateMark
										state="preempting"
										label="The commands to choose and run appear here once {name} can run on this Controller (see what’s missing above)."
										class={WHOLE}
									/>
									<p class="pl-3 text-muted-foreground">
										Running now could use another of your Projects instead.
									</p>
								{/if}
							</div>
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
