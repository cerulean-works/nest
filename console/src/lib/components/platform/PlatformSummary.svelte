<script lang="ts">
	import { Properties, Property, StateMark } from '@cerulean-works/ui';
	import { title } from '#lib/messages.ts';
	import { m } from '#lib/paraglide/messages.js';
	import { gpuLabel, platformSource, platformStatus } from '#lib/platforms.ts';
	import type { Platform } from '#lib/types.ts';

	let { platform }: { platform: Platform } = $props();

	const state = $derived(platformStatus(platform.status));
	const gpu = $derived(gpuLabel(platform.gpu));
</script>

<Properties label={m.platforms_summary()}>
	<Property label={m.common_status()}>
		<StateMark state={state.tone} label={state.label} />
	</Property>
	<Property label={m.platforms_col_slug()} mono>
		<span data-testid="platform-slug">{platform.slug}</span>
	</Property>
	<Property label={m.platforms_col_operator()} value={platform.operator_name} />
	<Property
		label={m.platforms_col_scheduler()}
		value={platform.scheduler ? title(platform.scheduler) : null}
	/>
	<Property label={m.platforms_col_source()} value={platformSource(platform.source)} />
	{#if platform.gpu}
		<Property label={m.platforms_gpu()}>
			<span data-testid="platform-gpu">{gpu}</span>
		</Property>
	{/if}
	<Property label={m.common_default()}>
		{#if platform.is_default}
			<StateMark state="running" label={m.common_default()} />
		{:else}
			<span class="text-faint">–</span>
		{/if}
	</Property>
</Properties>
