<script lang="ts">
	import Notice from '#lib/components/Notice.svelte';
	import Rich from '#lib/components/Rich.svelte';
	import { computeNetworkNotice } from '#lib/messages.ts';
	import { m } from '#lib/paraglide/messages.js';

	interface Props {
		/** The Platform's `compute_network` as the server reports it; only `none` shows anything. */
		computeNetwork: string | null | undefined;
		class?: string;
	}

	let { computeNetwork, class: className }: Props = $props();

	// i18n-ignore: commands, shown as code in every language
	const COMMANDS = { pip: 'pip install', offline: 'HF_HUB_OFFLINE=1' };
</script>

<!-- The guide is named, not linked: the Console reaches no other origin. Said before and during a run on a Platform whose compute nodes reach nothing outside the
     cluster (#435). A Platform that reports `full`, or a server that says nothing, shows nothing. -->
{#if computeNetwork === 'none'}
	<Notice tone="warn" class={className}>
		<span data-testid="compute-network-notice">{computeNetworkNotice()}</span>
		<span class="text-muted-foreground">
			<Rich message={m.platform_no_network_help} code={COMMANDS} codeClass="" />
		</span>
	</Notice>
{/if}
