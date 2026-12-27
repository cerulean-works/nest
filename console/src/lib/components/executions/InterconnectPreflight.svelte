<script lang="ts">
	import { Icon, Properties, Property, Section, StateMark } from '@cerulean-works/ui';
	import type { Attempt } from '#lib/executions.ts';
	import { WIDE_LABELS } from '#lib/facts.ts';
	import {
		interconnectDevicesValue,
		interconnectEccValue,
		interconnectGpuLines,
		interconnectHcaLines,
		interconnectLibraryName,
		interconnectLibraryValue,
		interconnectNcclEnv,
		interconnectNvlinkValue,
		interconnectPeermemValue,
		interconnectReason,
		interconnectTone,
		interconnectVerbsValue,
		interconnectXidValue,
		type InterconnectNode
	} from '#lib/interconnect.ts';
	import { m } from '#lib/paraglide/messages.js';

	interface Props {
		/** Every attempt of the execution; those without a stored report are left out. */
		attempts: Pick<Attempt, 'attempt' | 'interconnect'>[];
	}

	let { attempts }: Props = $props();

	const reports = $derived(
		attempts.flatMap((attempt) =>
			attempt.interconnect ? [{ attempt: attempt.attempt, report: attempt.interconnect }] : []
		)
	);

	const multiple = $derived(attempts.length > 1);

	const libraryRows = (node: InterconnectNode) =>
		Object.entries(node.libraries).map(([key, library]) => ({
			key,
			label: interconnectLibraryName(key),
			value: interconnectLibraryValue(library)
		}));
</script>

{#if reports.length}
	<Section title={m.interconnect_title()} id="interconnect-h">
		{#each reports as item (item.attempt)}
			{@const report = item.report}
			<div class="mb-4 last:mb-0" data-testid="interconnect-attempt">
				{#if multiple}
					<h3 class="mb-2 text-body font-medium">
						{m.exec_detail_attempt({ n: String(item.attempt) })}
					</h3>
				{/if}
				{#if report.nodes.length}
					<details class="group" data-testid="interconnect-details" data-status={report.status}>
						<summary
							class="flex min-w-0 cursor-pointer list-none items-start gap-2 rounded-xs py-1 [&::-webkit-details-marker]:hidden"
						>
							<Icon
								name="chevron-right"
								size="sm"
								class="mt-0.5 flex-none text-muted-foreground group-open:rotate-90"
							/>
							<span class="flex min-w-0 flex-1 flex-wrap items-baseline gap-x-2 gap-y-1">
								<StateMark state={interconnectTone(report.status)} label={report.status} />
								<span
									class="min-w-0 break-words text-muted-foreground"
									data-testid="interconnect-reason">{interconnectReason(report.reason_code)}</span
								>
							</span>
						</summary>
						<div class="mt-2 grid gap-4" data-testid="interconnect-nodes">
							{#each report.nodes as node (node.node)}
								{@const gpu = interconnectGpuLines(node.gpu)}
								{@const libraries = libraryRows(node)}
								<div
									class="not-first:border-t not-first:border-divider not-first:pt-4"
									data-testid="interconnect-node"
									data-node={node.node}
								>
									<div class="mb-1 flex min-w-0 flex-wrap items-baseline gap-x-2 gap-y-1">
										<h4 class="text-body font-medium">
											{m.interconnect_node({
												node: String(node.node),
												hostname: node.hostname
											})}
										</h4>
										<StateMark state={interconnectTone(node.status)} label={node.status} />
									</div>
									<p class="mb-2 text-small break-words text-muted-foreground">
										{interconnectReason(node.reason_code)}
									</p>
									<Properties label={node.hostname} class={WIDE_LABELS}>
										<Property label={m.interconnect_gpu()} stack>
											<span class="min-w-0 break-words">{gpu[0]}</span>
											<span class="text-small break-words text-muted-foreground">{gpu[1]}</span>
										</Property>
										<Property
											label={m.interconnect_driver()}
											value={node.gpu.driver ?? m.interconnect_not_recorded()}
										/>
										<Property
											label={m.interconnect_cuda()}
											value={node.gpu.cuda ?? m.interconnect_not_recorded()}
										/>
										<Property label={m.interconnect_ecc()} value={interconnectEccValue(node.ecc)} />
										<Property label={m.interconnect_xid()} value={interconnectXidValue(node.xid)} />
										<Property
											label={m.interconnect_nvlink()}
											value={interconnectNvlinkValue(node.nvlink)}
										/>
										<Property label={m.interconnect_nvlink_topology()} stack>
											{#if node.nvlink.topology.length}
												<pre
													class="max-w-full overflow-x-auto font-mono text-small whitespace-pre"
													data-testid="interconnect-topology">{node.nvlink.topology.join(
														'\n'
													)}</pre>
											{:else}
												<span class="text-muted-foreground">{m.interconnect_not_recorded()}</span>
											{/if}
										</Property>
										<Property
											label={m.interconnect_peermem()}
											value={interconnectPeermemValue(node.peermem)}
										/>
										<Property
											label={m.interconnect_rdma_devices()}
											value={interconnectDevicesValue(node.devices)}
										/>
										<Property
											label={m.interconnect_rdma_verbs()}
											value={interconnectVerbsValue(node.verbs)}
										/>
										<Property label={m.interconnect_hcas()} stack>
											{#each interconnectHcaLines(node.hcas) as line, i (i)}
												<span class="min-w-0 font-mono text-small break-words">{line}</span>
											{/each}
										</Property>
										{#if libraries.length}
											{#each libraries as library (library.key)}
												<Property label={library.label} value={library.value} />
											{/each}
										{:else}
											<Property
												label={m.interconnect_libraries()}
												value={m.interconnect_not_recorded()}
											/>
										{/if}
										<Property label={m.interconnect_nccl_env()} stack>
											{#each interconnectNcclEnv(node.nccl_env) as line, i (i)}
												<span class="min-w-0 font-mono text-small break-words">{line}</span>
											{/each}
										</Property>
									</Properties>
								</div>
							{/each}
						</div>
					</details>
				{:else}
					<div class="flex min-w-0 flex-wrap items-baseline gap-x-2 gap-y-1 py-1">
						<StateMark state={interconnectTone(report.status)} label={report.status} />
						<span class="min-w-0 break-words text-muted-foreground"
							>{interconnectReason(report.reason_code)}</span
						>
					</div>
					{#if report.status !== 'SKIPPED'}
						<p class="text-small text-muted-foreground">{m.interconnect_no_nodes()}</p>
					{/if}
				{/if}
			</div>
		{/each}
	</Section>
{/if}
