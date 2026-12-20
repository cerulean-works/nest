<script lang="ts">
	import { hint } from '@cerulean-works/ui';
	import { shape, shapeCore, type Resources } from '#lib/executions.ts';

	let { resources }: { resources: Resources } = $props();
</script>

<!-- One line, cut with an ellipsis, the full shape in the hint: never a separator alone on a line.
     "—" where Nest has no record of a value: a blank cell could pass for a display fault. -->
<span class="min-w-0 truncate" data-testid="resources" {@attach hint(shape(resources))}>
	{[shapeCore(resources), resources.partition].filter(Boolean).join(' · ') || '—'}
</span>
