<script lang="ts">
	import mark from '#lib/assets/cerulean-mark.png';

	let { class: className = 'size-7' }: { class?: string } = $props();
</script>

<!-- Cerulean's mark, the supplied gradient disc, until Nest has a logo of its own. A circular crop
     of website/public/images/design/logo.png with its matte removed (the style guide's "prepared
     circular crop"), never redrawn or recoloured. -->
<img src={mark} alt="" class={['flex-none rounded-full', className]} draggable="false" />
