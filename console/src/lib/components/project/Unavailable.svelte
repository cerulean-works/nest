<script lang="ts">
	import { Button, EmptyState, type BreadcrumbItem } from '@cerulean-works/ui';
	import { resolve } from '$app/paths';
	import Page from '#lib/components/Page.svelte';
	import { m } from '#lib/paraglide/messages.js';
	import SignedOutGate from './SignedOutGate.svelte';

	interface Props {
		why: 'missing' | 'refused' | 'signedOut';
		/** The page's own title, kept when the caller just may not see it. */
		title?: string;
		breadcrumbs?: readonly BreadcrumbItem[];
	}

	let { why, title = m.project_not_available(), breadcrumbs = [] }: Props = $props();
</script>

<!-- What a Project's pages show in place of a read that gave nothing. -->
{#if why === 'signedOut'}
	<SignedOutGate />
{:else}
	<Page title={why === 'missing' ? m.project_not_available() : title} {breadcrumbs}>
		<!-- The header already names the page: the body says why, so no heading shows twice. -->
		<EmptyState
			icon="lock"
			title={why === 'missing' ? m.project_missing() : m.project_managers_only()}
		>
			{#snippet actions()}
				<Button variant="link" href={resolve('/projects')}>{m.project_back()}</Button>
			{/snippet}
		</EmptyState>
	</Page>
{/if}
