import { describe, expect, it } from 'vitest';
import {
	accessPeople,
	buildStep,
	submissionSteps,
	bytes,
	cpuUse,
	elapsed,
	gpuUse,
	listQuery,
	memoryUse,
	noLog,
	refLabel,
	shape,
	shapeCore,
	since,
	span,
	stateLabel,
	submitter,
	toneOf,
	type Accounting
} from './executions.ts';

describe('executions', () => {
	it('names a CI run by its repository and workflow, and an operator principal by its name', () => {
		const ci = {
			repository: 'example-org/pipeline',
			workflow: 'nest.yml',
			ref: 'refs/heads/main',
			request_id: null
		};
		const service = { kind: 'service' as const, user_id: null };
		expect(submitter({ mine: false, owner: { ...service, name: null, ci } })).toBe(
			'CI · example-org/pipeline (nest.yml)'
		);
		expect(submitter({ mine: false, owner: { ...service, name: 'nightly', ci: null } })).toBe(
			'nightly'
		);
		expect(submitter({ mine: false, owner: { ...service, name: null } })).toBe('Service');
		expect(submitter({ mine: false, owner: { kind: 'user', user_id: 'u', name: 'Ada' } })).toBe(
			'Ada'
		);
		expect(submitter({ mine: false, owner: { kind: 'user', user_id: null, name: null } })).toBe(
			'Former member'
		);
		expect(submitter({ mine: true, owner: null })).toBe('You');
		expect(submitter({ mine: false, owner: null })).toBe('—');
		expect(refLabel('refs/heads/main')).toBe('main');
		// A name the server doesn't give is never guessed.
		expect(accessPeople({ requested_by: 'Ada', approved_by: 'Root' })).toBe(
			'Access requested by Ada, approved by Root'
		);
		expect(accessPeople({ requested_by: 'Ada', approved_by: null })).toBe(
			'Access requested by Ada; approver not shown'
		);
		expect(accessPeople({ requested_by: null, approved_by: 'Root' })).toBe(
			'Access approved by Root; requester not shown'
		);
		expect(accessPeople({ requested_by: null, approved_by: null })).toBe('');
		expect(refLabel('refs/tags/v1.2')).toBe('tag v1.2');
	});

	it('never tells a run that ended its log is still coming', () => {
		expect(noLog({ status: 'not_started', terminal: false })).toBe(
			'No Slurm job yet, so there is no log. It appears once the job starts writing.'
		);
		expect(noLog({ status: 'not_started', terminal: true })).toBe(
			'This run ended before a Slurm job started, so there is no log.'
		);
		expect(noLog({ status: 'not_yet_written', terminal: false })).toBe(
			'The job hasn’t written any output yet.'
		);
		const ended =
			'The Slurm job left no log file on the HPC system. It wrote none, or the file was removed or purged since. Nest keeps no copy.';
		expect(noLog({ status: 'missing', terminal: true })).toBe(ended);
		// A run read as live by the log but final by the time it is shown is not told to wait.
		expect(noLog({ status: 'not_yet_written', terminal: true })).toBe(ended);
		for (const status of ['not_started', 'not_yet_written', 'missing'] as const) {
			expect(noLog({ status, terminal: true })).not.toMatch(/\b(yet|appears once)\b/);
		}
	});

	it('says a cache hit ran no build job instead of a log still to come', () => {
		const text = noLog({ status: 'cache_hit', terminal: true });
		expect(text).toMatch(/cache hit/);
		expect(text).not.toMatch(/\b(yet|appears once)\b/);
	});

	it('tells an older run apart, and points only an administrator to the worker log', () => {
		const member = noLog({ status: 'not_separated', terminal: true });
		expect(member).toContain('isn’t available here');
		expect(member).not.toContain('Worker log');
		expect(noLog({ status: 'not_separated', terminal: true }, true)).toContain(
			'only in the Worker log'
		);
	});

	it('says states plainly and never guesses an unknown one', () => {
		expect(stateLabel('SUCCEEDED')).toBe('Succeeded');
		expect(stateLabel('UNKNOWN')).toBe('Unknown');
		expect(stateLabel('RUNNING', true)).toBe('Running · cancel requested');
		expect(stateLabel('CANCELLED', true)).toBe('Cancelled');
		expect(toneOf('SUCCEEDED')).toBe('finished');
		expect(toneOf('FAILED')).toBe('failed');
		expect(toneOf('UNKNOWN')).toBe('preempting');
		expect(toneOf('RUNNING')).toBe('running');
	});

	it('formats spans, sizes and shapes', () => {
		expect(span(3_400)).toBe('3 s');
		expect(span(245_000)).toBe('4 min 05 s');
		expect(span(2 * 3_600_000 + 3 * 60_000)).toBe('2 h 03 min');
		expect(span(-1)).toBe('—');
		expect(bytes(812)).toBe('812 B');
		expect(bytes(65_536)).toBe('64.0 KiB');
		expect(bytes(1_572_864)).toBe('1.5 MiB');
		expect(shape({ cpu: 4, gpu: 2, gpu_type: 'a100', nodes: 2, partition: 'gpu' })).toBe(
			'4 CPU · 2 × a100 · 2 nodes · gpu'
		);
		expect(shape({ cpu: 1, gpu: 0, nodes: 0 })).toBe('1 CPU');
		expect(shape({})).toBe('—');
	});

	it('measures from acceptance to the end, or to now while live', () => {
		const created_at = '2026-12-09T10:00:00+00:00';
		expect(elapsed({ created_at, finished_at: '2026-12-09T10:01:30+00:00', terminal: true })).toBe(
			'1 min 30 s'
		);
		const now = new Date('2026-12-09T10:00:05+00:00').getTime();
		expect(elapsed({ created_at, finished_at: null, terminal: false }, now)).toBe('5 s');
		expect(elapsed({ created_at, finished_at: null, terminal: true }, now)).toBe('—');
	});

	it('builds only the query parts that are set', () => {
		expect(listQuery({})).toBe('');
		expect(listQuery({ limit: 50, state: 'FAILED', mine: true, page: 'abc=' })).toBe(
			'?limit=50&state=FAILED&mine=1&page_token=abc%3D'
		);
		const now = new Date('2026-12-09T12:00:00Z').getTime();
		expect(since('0', now)).toBeUndefined();
		expect(since('24', now)).toBe('2026-12-08T12:00:00.000Z');
	});

	it('says the environment build step plainly', () => {
		const base = {
			environment_id: 'a'.repeat(64),
			queued_at: '2026-12-10T00:00:00+00:00',
			started_at: null,
			finished_at: null,
			failure_reason: null,
			slurm_job_id: null
		};
		expect(
			buildStep(
				{ ...base, source: 'cache_hit', state: 'succeeded', finished_at: base.queued_at },
				true
			)
		).toEqual({
			at: base.queued_at,
			text: 'Environment ready (cache hit)',
			tone: 'finished'
		});
		const built = {
			...base,
			source: 'build' as const,
			slurm_job_id: 41,
			started_at: '2026-12-10T00:01:00+00:00'
		};
		expect(
			buildStep({ ...built, state: 'succeeded', finished_at: '2026-12-10T00:04:30+00:00' }, true)
				.text
		).toBe('Environment built in 3 min 30 s (job 41)');
		const failed = buildStep(
			{
				...built,
				state: 'failed',
				finished_at: '2026-12-10T00:02:00+00:00',
				failure_reason: 'Environment build 41 failed: FAILED'
			},
			true
		);
		expect(failed).toMatchObject({
			text: 'Environment build failed (job 41): Environment build 41 failed: FAILED',
			tone: 'failed'
		});
		const now = new Date('2026-12-10T00:03:05+00:00').getTime();
		expect(buildStep({ ...built, state: 'running' }, false, now).text).toBe(
			'Environment build running for 2 min 05 s (job 41)'
		);
		expect(buildStep({ ...base, source: 'build', state: 'pending' }, false).text).toBe(
			'Environment build pending'
		);
		// An attempt that ended without the build's outcome: unknown, never guessed.
		expect(buildStep({ ...built, state: 'running' }, true)).toMatchObject({
			text: 'Environment build (job 41): last seen running, outcome not recorded',
			tone: 'preempting'
		});
	});

	it('compares allocated with used and never assumes what Slurm did not report', () => {
		const none: Accounting = {
			status: 'recorded',
			slurm_state: 'COMPLETED',
			exit_code: '0:0',
			submit_time: null,
			start_time: null,
			end_time: null,
			queue_wait_seconds: null,
			elapsed_seconds: null,
			alloc_tres: null,
			alloc_cpus: null,
			alloc_memory_mb: null,
			alloc_gpus: null,
			gpu_type: null,
			node_list: null,
			total_cpu_seconds: null,
			max_rss_bytes: null
		};
		expect(cpuUse(none)).toBe('Not reported');
		expect(memoryUse(none)).toBe('Not reported');
		expect(gpuUse(none)).toBe('None reported');
		const used = {
			...none,
			elapsed_seconds: 100,
			alloc_cpus: 4,
			total_cpu_seconds: 300,
			alloc_memory_mb: 16384,
			max_rss_bytes: 1_572_864,
			alloc_gpus: 2,
			gpu_type: 'a100'
		};
		expect(cpuUse(used)).toBe('4 allocated · 3.0 busy on average (75%)');
		expect(cpuUse({ ...used, total_cpu_seconds: null })).toBe('4 allocated');
		expect(memoryUse(used)).toBe('16.0 GiB allocated · 1.5 MiB peak');
		expect(gpuUse(used)).toBe('2 × a100');
		expect(gpuUse({ ...used, gpu_type: null })).toBe('2');
	});

	describe('submissionSteps', () => {
		const attempt = (over: object) =>
			({
				created_at: '2026-12-10T06:00:00+00:00',
				sbatch_started_at: null,
				submitted_at: null,
				cancel_requested_at: null,
				cancel_signalled_at: null,
				slurm_job_id: null,
				state: 'RUNNING',
				environment_build: null,
				...over
			}) as unknown as Parameters<typeof submissionSteps>[0];
		const env = {
			environment_id: 'a'.repeat(64),
			queued_at: '2026-12-10T06:01:00+00:00',
			started_at: '2026-12-10T06:01:10+00:00',
			finished_at: '2026-12-10T06:02:52+00:00',
			failure_reason: null,
			slurm_job_id: 41
		};

		it('orders a fresh build: build submitted, built, worker sent, Slurm accepted', () => {
			const steps = submissionSteps(
				attempt({
					sbatch_started_at: '2026-12-10T06:01:00+00:00',
					submitted_at: '2026-12-10T06:03:00+00:00',
					slurm_job_id: 42,
					environment_build: { ...env, source: 'build', state: 'succeeded' }
				})
			);
			expect(steps.map((s) => s.text)).toEqual([
				'Accepted by Nest',
				'Environment build submitted (job 41)',
				'Environment built in 1 min 42 s (job 41)',
				'Slurm submission started (sbatch)',
				'Slurm job 42 recorded'
			]);
			// The build's sbatch time is on the build row, not the worker's.
			expect(steps[1].at).toBe('2026-12-10T06:01:00+00:00');
			expect(steps[3].at).toBeNull();
			expect(steps[4].at).toBe('2026-12-10T06:03:00+00:00');
		});

		it('shows the worker sbatch time on a built run, with the same label as a run without one', () => {
			const built = submissionSteps(
				attempt({
					sbatch_started_at: '2026-12-10T06:01:00+00:00',
					worker_sbatch_at: '2026-12-10T06:02:55+00:00',
					submitted_at: '2026-12-10T06:03:00+00:00',
					slurm_job_id: 42,
					environment_build: { ...env, source: 'build', state: 'succeeded' }
				})
			);
			expect(built[3]).toMatchObject({
				at: '2026-12-10T06:02:55+00:00',
				text: 'Slurm submission started (sbatch)'
			});
			const plain = submissionSteps(
				attempt({ sbatch_started_at: '2026-12-10T06:01:00+00:00', slurm_job_id: 7 })
			);
			expect(plain.find((s) => s.text.startsWith('Slurm submission started'))?.text).toBe(
				built[3].text
			);
		});

		it('says only that submission started when the fence passed but no job was recorded', () => {
			const steps = submissionSteps(
				attempt({
					state: 'UNKNOWN',
					sbatch_started_at: '2026-12-10T06:01:00+00:00',
					worker_sbatch_at: '2026-12-10T06:02:55+00:00',
					submitted_at: null,
					slurm_job_id: null,
					environment_build: { ...env, source: 'build', state: 'succeeded' }
				})
			);
			expect(steps.map((s) => s.text)).toEqual([
				'Accepted by Nest',
				'Environment build submitted (job 41)',
				'Environment built in 1 min 42 s (job 41)',
				'Slurm submission started (sbatch)'
			]);
			expect(steps[3].at).toBe('2026-12-10T06:02:55+00:00');
		});

		it('puts a cache hit in the same place, before the worker sbatch', () => {
			const steps = submissionSteps(
				attempt({
					sbatch_started_at: '2026-12-10T06:01:05+00:00',
					submitted_at: '2026-12-10T06:01:06+00:00',
					slurm_job_id: 42,
					environment_build: { ...env, source: 'cache_hit', state: 'succeeded', slurm_job_id: null }
				})
			);
			expect(steps.map((s) => s.text)).toEqual([
				'Accepted by Nest',
				'Environment ready (cache hit)',
				'Slurm submission started (sbatch)',
				'Slurm job 42 recorded'
			]);
			expect(steps[2].at).toBe('2026-12-10T06:01:05+00:00');
		});

		it('does not call a failed build or a bare fence a submission', () => {
			const failed = submissionSteps(
				attempt({
					state: 'FAILED',
					sbatch_started_at: '2026-12-10T06:01:00+00:00',
					environment_build: {
						...env,
						source: 'build',
						state: 'failed',
						failure_reason: 'boom'
					}
				})
			);
			expect(failed.map((s) => s.text)).toEqual([
				'Accepted by Nest',
				'Environment build submitted (job 41)',
				'Environment build failed (job 41): boom'
			]);
			// Fence passed, no build job recorded yet: nothing says Slurm has it.
			const fence = submissionSteps(
				attempt({
					sbatch_started_at: '2026-12-10T06:01:00+00:00',
					environment_build: { ...env, source: 'build', state: 'pending', slurm_job_id: null }
				})
			);
			expect(fence.map((s) => s.text)).toEqual(['Accepted by Nest', 'Environment build pending']);
			const cancelled = submissionSteps(
				attempt({
					state: 'CANCELLED',
					cancel_requested_at: '2026-12-10T06:01:30+00:00',
					environment_build: { ...env, source: 'build', state: 'running' }
				})
			);
			expect(cancelled.map((s) => s.text)).toContain(
				'Environment build (job 41): last seen running, outcome not recorded'
			);
		});

		it('shows only Accepted for a run with no sbatch evidence', () => {
			expect(submissionSteps(attempt({})).map((s) => s.text)).toEqual(['Accepted by Nest']);
			// A reconciled job: recorded without a worker row's time of its own.
			expect(
				submissionSteps(
					attempt({ submitted_at: '2026-12-10T07:00:00+00:00', slurm_job_id: 9 })
				).map((s) => s.text)
			).toEqual(['Accepted by Nest', 'Slurm job 9 recorded']);
		});

		it('keeps an attempt without a recorded environment as before', () => {
			const steps = submissionSteps(
				attempt({
					sbatch_started_at: '2026-12-10T06:01:05+00:00',
					submitted_at: '2026-12-10T06:01:06+00:00'
				})
			);
			expect(steps.map((s) => s.text)).toEqual([
				'Accepted by Nest',
				'Slurm submission started (sbatch)',
				'Slurm job recorded'
			]);
		});
	});

	it('splits the partition off the shape so a long one can be truncated on its own', () => {
		const r = { cpu: 8, gpu: 8, gpu_type: 'H100', partition: 'gpu-long-priority-queue' };
		expect(shapeCore(r)).toBe('8 CPU · 8 × H100');
		expect(shape(r)).toBe('8 CPU · 8 × H100 · gpu-long-priority-queue');
		expect(shapeCore({ partition: 'gpu' })).toBe('');
		expect(shape({})).toBe('—');
	});
});

describe('Executions table Resources cell', () => {
	it('keeps the separator on the same line as its neighbours', async () => {
		const { readFileSync } = await import('node:fs');
		const page = readFileSync(
			new URL('../routes/projects/[id]/executions/+page.svelte', import.meta.url),
			'utf8'
		);
		const start = page.indexOf('{#snippet shapeCell(');
		const cell = page.slice(start, page.indexOf('{/snippet}', start));
		// One text that truncates (nowrap), so the separator can't land on a line of its own.
		expect(cell).toContain('truncate');
		expect(cell).toContain("join(' · ')");
	});
});
