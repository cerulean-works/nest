<script lang="ts">
	import Notice from '#lib/components/Notice.svelte';
	import { COMPUTE_NETWORK_NOTICE } from '#lib/messages.ts';

	interface Props {
		/** The Platform's `compute_network` as the server reports it; only `none` shows anything. */
		computeNetwork: string | null | undefined;
		class?: string;
	}

	let { computeNetwork, class: className }: Props = $props();
</script>

<!-- The guide is named, not linked: the Console reaches no other origin. Said before and during a run on a Platform whose compute nodes reach nothing outside the
     cluster (#435). A Platform that reports `full`, or a server that says nothing, shows nothing. -->
{#if computeNetwork === 'none'}
	<Notice tone="warn" class={className}>
		<span data-testid="compute-network-notice">{COMPUTE_NETWORK_NOTICE}</span>
		<span class="text-muted-foreground">
			Code that downloads while it runs (model weights, datasets, <code>pip install</code>, an
			online experiment tracker) fails there. Put data and weights on shared storage first, use
			offline modes such as <code>HF_HUB_OFFLINE=1</code>, and sync results afterwards. The Nest
			guide&rsquo;s &ldquo;Run where compute nodes have no network&rdquo; page covers each step.
		</span>
	</Notice>
{/if}
