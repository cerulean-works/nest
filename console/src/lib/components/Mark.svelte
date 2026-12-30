<script lang="ts">
	import mark from '#lib/assets/nest-mark.svg';

	let { class: className = 'size-7' }: { class?: string } = $props();
</script>

<img src={mark} alt="" class={['flex-none', className]} draggable="false" />
