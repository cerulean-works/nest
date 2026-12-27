<script lang="ts">
	import { EmptyState, hint, Properties, Property, StateMark } from '@cerulean-works/ui';
	import { short, when } from '#lib/messages.ts';
	import { m } from '#lib/paraglide/messages.js';
	import { countText, diskHint, diskLabel, diskTone, percentText } from '#lib/platforms.ts';
	import type { PlatformStorage } from '#lib/types.ts';

	interface Props {
		storage: PlatformStorage | null;
		error?: string | null;
	}

	let { storage, error = null }: Props = $props();
</script>

{#if error}
	<div data-testid="storage-error">
		<EmptyState
			icon="triangle-exclamation-point"
			tone="error"
			title={m.platforms_storage_error_title()}
			description={error}
			class="py-4"
		/>
	</div>
{:else if !storage}
	<p class="text-body text-muted-foreground" data-testid="storage-loading">
		{m.platforms_loading()}
	</p>
{:else}
	<div data-testid="storage-health">
		<div class="flex flex-wrap items-center gap-x-3 gap-y-1.5">
			<h3 class="text-body font-medium">{m.platforms_disk()}</h3>
			{#if storage.disk}
				{@const disk = storage.disk}
				<span data-testid="disk-level" {@attach hint(diskHint(disk.level))}>
					<StateMark state={diskTone(disk.level)} label={diskLabel(disk.level)} />
				</span>
				{#if disk.used_percent !== null}
					<span class="text-body tabular-nums" data-testid="disk-used"
						>{m.platforms_disk_used({ percent: percentText(disk.used_percent) })}</span
					>
				{/if}
				<span
					class="text-small text-muted-foreground tabular-nums"
					data-testid="disk-checked"
					{@attach hint(when(disk.checked_at))}
					>{m.platforms_disk_checked({ when: short(disk.checked_at) })}</span
				>
			{:else}
				<span class="text-body text-muted-foreground" data-testid="disk-none"
					>{m.platforms_disk_none()}</span
				>
			{/if}
		</div>

		<div class="mt-4 grid gap-x-8 gap-y-4 sm:grid-cols-2 lg:grid-cols-3">
			<div>
				<h3 class="mb-1 text-small font-medium text-muted-foreground">
					{m.platforms_archive_title()}
				</h3>
				<Properties label={m.platforms_archive_title()}>
					<Property
						label={m.platforms_archive_pending()}
						value={countText(storage.archive.pending)}
					/>
					<Property
						label={m.platforms_archive_archived()}
						value={countText(storage.archive.archived)}
					/>
					<Property label={m.state_failed()} value={countText(storage.archive.failed)} />
					<Property label={m.platforms_refused()}>
						<span data-testid="archive-refused" {@attach hint(m.platforms_archive_refused_hint())}
							>{countText(storage.archive.refused)}</span
						>
						<span class="text-small text-muted-foreground" data-testid="archive-refused-note"
							>{m.platforms_archive_refused_note()}</span
						>
					</Property>
				</Properties>
			</div>
			<div>
				<h3 class="mb-1 text-small font-medium text-muted-foreground">
					{m.platforms_sweep_title()}
				</h3>
				<Properties label={m.platforms_sweep_title()}>
					<Property label={m.platforms_sweep_swept()} value={countText(storage.sweep.swept)} />
					<Property label={m.platforms_refused()}>
						<span data-testid="sweep-refused" {@attach hint(m.platforms_sweep_refused_hint())}
							>{countText(storage.sweep.refused)}</span
						>
					</Property>
				</Properties>
			</div>
			<div>
				<h3 class="mb-1 text-small font-medium text-muted-foreground">
					{m.platforms_input_title()}
				</h3>
				<Properties label={m.platforms_input_title()}>
					<Property
						label={m.platforms_input_deleted()}
						value={countText(storage.input_deletion.deleted)}
					/>
					<Property label={m.platforms_input_missing()}>
						<span data-testid="input-missing" {@attach hint(m.platforms_input_missing_hint())}
							>{countText(storage.input_deletion.missing)}</span
						>
					</Property>
					<Property label={m.platforms_refused()}>
						<span data-testid="input-refused" {@attach hint(m.platforms_input_refused_hint())}
							>{countText(storage.input_deletion.refused)}</span
						>
					</Property>
				</Properties>
			</div>
		</div>

		<p class="mt-4 max-w-2xl text-small text-muted-foreground" data-testid="storage-off-note">
			{m.platforms_storage_off_note()}
		</p>
	</div>
{/if}
