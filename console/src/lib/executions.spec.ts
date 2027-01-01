import { describe, expect, it, vi } from 'vitest';
import {
	accessPeople,
	buildStep,
	checkDownload,
	checkNotice,
	submissionSteps,
	bytes,
	cpuUse,
	downloadSize,
	elapsed,
	filtersFromUrl,
	filtersToUrl,
	gpuUse,
	hidesNames,
	idLike,
	isFiltered,
	unusable,
	blocked,
	listQuery,
	localToIso,
	memoryUse,
	NO_FILTERS,
	noLog,
	packageProgress,
	ranges,
	readExecution,
	rebuildText,
	reversed,
	refLabel,
	shape,
	shapeCore,
	since,
	span,
	stageLabel,
	stageText,
	stateLabel,
	submitter,
	timeZone,
	toneOf,
	withInterconnectShape,
	type Accounting,
	type ExecutionDetail,
	type Filters,
	type PackageDownload,
	type RebuildNotice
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
		expect(listQuery({ limit: 50, states: ['FAILED'], mine: true, page: 'abc=' })).toBe(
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

	describe('packages', () => {
		it.each([
			[0, '0 kB'],
			[999, '0 kB'],
			[1_999, '1 kB'],
			[999_999, '999 kB'],
			[1_000_000, '1 MB'],
			[312_400_000, '312 MB'],
			// An exact half goes to the even digit, as Python rounds it for the CLI.
			[2_500_000, '2 MB'],
			[3_500_000, '4 MB'],
			[999_499_999, '999 MB'],
			[999_500_000, '1.0 GB'],
			[1_150_000_000, '1.1 GB'],
			[1_200_000_000, '1.2 GB'],
			[1_250_000_000, '1.2 GB'],
			[1_350_000_000, '1.4 GB'],
			[1_750_000_000, '1.8 GB'],
			[12_345_000_000, '12.3 GB']
		])('says a download of %d bytes as the CLI does: %s', (count, text) => {
			expect(downloadSize(count)).toBe(text);
		});

		const known: PackageDownload = {
			phase: 'downloading',
			files: 40,
			files_done: 3,
			bytes: 1_200_000_000,
			bytes_done: 312_000_000
		};
		it.each<[string, Partial<PackageDownload>, string, string]>([
			['size known', {}, 'Downloading packages', '312 MB of 1.2 GB'],
			['size unknown', { bytes: null }, 'Downloading packages', '3 of 40 files'],
			['one file', { bytes: null, files: 1, files_done: 0 }, 'Downloading packages', '0 of 1 file'],
			['nothing known yet', { bytes: null, files: null }, 'Waiting to download packages', ''],
			['waiting', { phase: 'waiting' }, 'Waiting to download packages', ''],
			['checking', { phase: 'checking' }, 'Checking the downloaded files', ''],
			['a phase of a newer server', { phase: 'paused' }, 'Preparing packages', '']
		])('says how far a download is: %s', (_, change, stage, progress) => {
			const download = { ...known, ...change };
			expect(stageText({ stage: 'downloading_packages', package_download: download })).toBe(stage);
			expect(packageProgress(download)).toBe(progress);
		});

		it('shows another stage, and an older server’s run, as before', () => {
			expect(stageText({ stage: 'staging', package_download: null })).toBe('Staging the call');
			expect(
				stageText({ stage: 'staging', package_download: { ...known, phase: 'waiting' } })
			).toBe('Staging the call');
			expect(stageText({ stage: 'downloading_packages', package_download: null })).toBe(
				'Downloading packages'
			);
			expect(packageProgress(null)).toBe('');
		});

		it('names the stage, and shows one it does not know as the server says it', () => {
			expect(stageLabel('downloading_packages')).toBe('Downloading packages');
			expect(stageLabel('something_new')).toBe('something_new');
		});

		const start = 'This environment works, but it can’t be rebuilt on this Platform: ';
		const notice = (packages: number, names: string[] | null): RebuildNotice => ({
			packages,
			names
		});
		it.each<[string, RebuildNotice, string]>([
			['one name', notice(1, ['demo']), 'demo has no usable wheel.'],
			['two names', notice(2, ['demo', 'inner']), 'demo, inner have no usable wheel.'],
			[
				'one name withheld',
				notice(1, null),
				'1 package has no usable wheel. Only the run’s submitter and the Project’s Owners and Admins can see its name.'
			],
			[
				'more names withheld',
				notice(12, null),
				'12 packages have no usable wheel. Only the run’s submitter and the Project’s Owners and Admins can see their names.'
			],
			['no name to show a reader', notice(2, []), '2 packages have no usable wheel.']
		])('says why an environment cannot be rebuilt: %s', (_, given, text) => {
			expect(rebuildText(given)).toBe(start + text);
		});

		it('shows five names, and every one when asked', () => {
			const names = ['a', 'b', 'c', 'd', 'e', 'f', 'g'];
			const text = (count: number, all = false) =>
				rebuildText(notice(count, names.slice(0, count)), all);
			expect(text(5)).toBe(`${start}a, b, c, d, e have no usable wheel.`);
			expect(text(6)).toBe(`${start}a, b, c, d, e and 1 more have no usable wheel.`);
			expect(text(7)).toBe(`${start}a, b, c, d, e and 2 more have no usable wheel.`);
			// A name the server left out still counts.
			expect(rebuildText(notice(3, ['a', 'b']), true)).toBe(
				`${start}a, b and 1 more have no usable wheel.`
			);
			expect(text(7, true)).toBe(`${start}a, b, c, d, e, f, g have no usable wheel.`);
		});

		it('offers the other names only when it has them', () => {
			const names = ['a', 'b', 'c', 'd', 'e', 'f', 'g'];
			expect(hidesNames(notice(6, names.slice(0, 6)))).toBe(true);
			// Three packages stay a number: opening would add nothing.
			expect(hidesNames(notice(8, names.slice(0, 5)))).toBe(false);
			expect(hidesNames(notice(8, null))).toBe(false);
			expect(hidesNames('malformed')).toBe(false);
			const some = notice(8, names.slice(0, 6));
			expect(rebuildText(some)).toBe(`${start}a, b, c, d, e and 3 more have no usable wheel.`);
			expect(rebuildText(some, true)).toBe(
				`${start}a, b, c, d, e, f and 2 more have no usable wheel.`
			);
		});

		const MISSING = Symbol('missing');
		const put = (row: object, key: string, value: unknown) =>
			Object.fromEntries(
				Object.entries({ ...row, [key]: value }).filter(([, held]) => held !== MISSING)
			);
		const containers = [[], [1], {}, { a: 1 }];
		const notCounts = [MISSING, '3', '', true, false, -1, 1.5, 2 ** 53, NaN, ...containers];

		const badDownload: [string, unknown[]][] = [
			['phase', [MISSING, null, 3, true, ...containers]],
			['files', notCounts],
			['bytes', notCounts],
			['files_done', [null, ...notCounts]],
			['bytes_done', [null, ...notCounts]]
		];
		it.each(badDownload)('takes a download with a wrong `%s` for malformed', (key, values) => {
			for (const value of values)
				expect(checkDownload(put(known, key, value)), String(value)).toBe('malformed');
		});

		it('reads a download and a notice that are right, whatever else they hold', () => {
			expect(checkDownload({ ...known, added: [1] })).toEqual(known);
			const zero = { phase: '', files: 0, files_done: 0, bytes: 0, bytes_done: 0 };
			expect(checkDownload(zero)).toEqual(zero);
			const unknown = { ...known, files: null, bytes: null };
			expect(checkDownload(unknown)).toEqual(unknown);
			for (const names of [['a', 'b'], [], null])
				expect(checkNotice({ environment_id: 'e', packages: 2, names, added: 1 })).toEqual({
					packages: 2,
					names
				});
		});

		it.each([['a string'], [''], [0], [7], [true], [false], [[]], [[known]]])(
			'takes %j in place of either for malformed',
			(value) => {
				expect(checkDownload(value)).toBe('malformed');
				expect(checkNotice(value)).toBe('malformed');
			}
		);

		it('takes null, and an older server’s answer without either, for none', () => {
			for (const none of [null, undefined]) {
				expect(checkDownload(none)).toBeNull();
				expect(checkNotice(none)).toBeNull();
			}
		});

		it.each<[string, unknown[]]>([
			['packages', [null, 0, ...notCounts]],
			['names', [MISSING, 'demo', '', 3, true, {}, { 0: 'a' }, [1], ['a', null], [['a']]]]
		])('takes a notice with a wrong `%s` for malformed', (key, values) => {
			for (const value of values)
				expect(checkNotice(put({ packages: 2, names: ['a'] }, key, value)), String(value)).toBe(
					'malformed'
				);
		});

		it('says nothing of the packages of a malformed notice', () => {
			for (const all of [false, true])
				expect(rebuildText('malformed', all)).toBe(
					'This environment works, but it can’t be rebuilt on this Platform. The details couldn’t be read.'
				);
		});

		it('says no more than that packages are prepared for a malformed download', () => {
			expect(stageText({ stage: 'downloading_packages', package_download: 'malformed' })).toBe(
				'Preparing packages'
			);
			expect(stageText({ stage: 'staging', package_download: 'malformed' })).toBe(
				'Staging the call'
			);
			expect(packageProgress('malformed')).toBe('');
		});

		it('checks the run and every attempt of an answer', async () => {
			const answer = (row: object) =>
				vi.fn(async () => new Response(JSON.stringify({ execution: row, attempts: [row, row] })));
			const wrong = { state: 'RUNNING', package_download: 'x', rebuild_notice: { packages: 0 } };
			const read = await readExecution('/api/run', answer(wrong));
			expect(read.execution).toMatchObject({ state: 'RUNNING', package_download: 'malformed' });
			for (const attempt of read.attempts)
				expect(attempt).toMatchObject({
					package_download: 'malformed',
					rebuild_notice: 'malformed'
				});
			// An older server sends neither.
			const older = await readExecution('/api/run', answer({ state: 'RUNNING' }));
			expect(older.execution.package_download).toBeNull();
			expect(older.attempts[1]).toMatchObject({ package_download: null, rebuild_notice: null });
		});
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

	describe('run search', () => {
		const DIGEST = `sha256:${'ab'.repeat(32)}`;
		const ALL: Filters = {
			q: 'train',
			states: ['FAILED', 'CANCELLED'],
			range: 'custom',
			from: '2026-12-01T08:30',
			to: '2026-12-09T18:00',
			mine: true,
			submitter: '0f8fad5b-d9cb-469f-a165-70867728950e',
			partition: 'gpu',
			gpu_type: 'h200',
			environment_digest: DIGEST
		};
		/** The zone the process started in, put back after a test that names another. */
		const original = process.env.TZ;

		/** Runs `body` in a zone, and puts the process's own back afterwards. */
		function inZone<T>(zone: string, body: () => T, names = [zone]): T {
			process.env.TZ = zone;
			try {
				// Node takes up a new zone as it is set; this says where it does not.
				expect(names, `process.env.TZ=${zone} did not take effect`).toContain(timeZone());
				return body();
			} finally {
				if (original === undefined) delete process.env.TZ;
				else process.env.TZ = original;
			}
		}

		it('sees a filter only where one narrows the listing', () => {
			expect(isFiltered(NO_FILTERS)).toBe(false);
			expect(isFiltered({ ...NO_FILTERS, q: '  ' })).toBe(false);
			expect(isFiltered({ ...NO_FILTERS, states: [] })).toBe(false);
			// A custom range with no bound set yet asks for every time, as "any time" does.
			expect(isFiltered({ ...NO_FILTERS, range: 'custom' })).toBe(false);
			// A bound outside a custom range is never sent, so it narrows nothing.
			expect(isFiltered({ ...NO_FILTERS, from: '2026-12-01T08:30' })).toBe(false);
			const narrowing: [string, Filters][] = [
				['q', { ...NO_FILTERS, q: 'train' }],
				['states', { ...NO_FILTERS, states: ['FAILED'] }],
				['range', { ...NO_FILTERS, range: '24' }],
				['from', { ...NO_FILTERS, range: 'custom', from: '2026-12-01T08:30' }],
				['to', { ...NO_FILTERS, range: 'custom', to: '2026-12-09T18:00' }],
				['mine', { ...NO_FILTERS, mine: true }],
				['submitter', { ...NO_FILTERS, submitter: 'u-1' }],
				['partition', { ...NO_FILTERS, partition: 'gpu' }],
				['gpu_type', { ...NO_FILTERS, gpu_type: 'h200' }],
				['environment_digest', { ...NO_FILTERS, environment_digest: DIGEST }]
			];
			for (const [field, f] of narrowing) expect(isFiltered(f), field).toBe(true);
			expect(isFiltered(ALL)).toBe(true);
		});

		it('asks the server for a term that can only be a job ID or an Execution ID', () => {
			for (const term of ['42', '1234567890123456789', ' 7 ', 'deadbeef', 'DEADBEEF', 'a1b2c3d4'])
				expect(idLike(term), term).toBe(true);
			for (const term of [
				'',
				' ',
				'a1b2c3d',
				'deadbee g',
				'job 42',
				'42a',
				'a1b2c3d4-5',
				'１２３４'
			])
				expect(idLike(term), term).toBe(false);
		});

		it('turns a time entered in the zone into an instant, and refuses what is not a time', () => {
			expect(localToIso('')).toBeUndefined();
			for (const bad of [
				'2026-12-01',
				'2026-12-01T08',
				'2026-12-01 08:30',
				'2026-13-01T08:30',
				'2026-02-30T08:30',
				'2026-12-01T24:00',
				'now',
				'1'
			])
				expect(localToIso(bad), bad).toBeUndefined();
		});

		it('uses the offset in force on the date, either side of a daylight-saving change', () => {
			inZone('Europe/Berlin', () => {
				// Central European Time: an hour ahead of UTC in winter, two in summer.
				expect(localToIso('2026-01-15T12:00')).toBe('2026-01-15T11:00:00.000Z');
				expect(localToIso('2026-07-01T12:00')).toBe('2026-07-01T10:00:00.000Z');
				// 29 March 2026: the clocks go from 02:00 to 03:00 at 01:00 UTC.
				expect(localToIso('2026-03-29T01:30')).toBe('2026-03-29T00:30:00.000Z');
				expect(localToIso('2026-03-29T03:30')).toBe('2026-03-29T01:30:00.000Z');
				// 25 October 2026: they go back from 03:00 to 02:00 at 01:00 UTC.
				expect(localToIso('2026-10-25T01:30')).toBe('2026-10-24T23:30:00.000Z');
				expect(localToIso('2026-10-25T03:30')).toBe('2026-10-25T02:30:00.000Z');
			});
		});

		it('reads an instant back in the zone of whoever opens the page', () => {
			// 00:30 UTC on 29 October 2026, four days after Berlin left summer time.
			const link = 'range=custom&from=2026-10-29T00:30:00.000Z';
			inZone('Europe/Berlin', () => {
				expect(filtersFromUrl(new URLSearchParams(link)).from).toBe('2026-10-29T01:30');
			});
			inZone('Asia/Tokyo', () => {
				expect(filtersFromUrl(new URLSearchParams(link)).from).toBe('2026-10-29T09:30');
			});
			// The same instant written with its offset, as another Nest client may.
			inZone('Europe/Berlin', () => {
				const offset = 'range=custom&from=2026-10-29T02%3A30%3A00%2B02%3A00';
				expect(filtersFromUrl(new URLSearchParams(offset)).from).toBe('2026-10-29T01:30');
			});
		});

		it('keeps a range that spans a daylight-saving change at the instants entered', () => {
			inZone('Europe/Berlin', () => {
				// Noon on 24 October is at summer time, noon on the 26th at winter time.
				const f = filtersFromUrl(
					new URLSearchParams(
						'range=custom&from=2026-10-24T10:00:00.000Z&to=2026-10-26T11:00:00.000Z'
					)
				);
				expect([f.from, f.to]).toEqual(['2026-10-24T12:00', '2026-10-26T12:00']);
				expect(reversed(f)).toBe(false);
				expect(filtersToUrl(f).toString()).toBe(
					'range=custom&from=2026-10-24T10%3A00%3A00.000Z&to=2026-10-26T11%3A00%3A00.000Z'
				);
				// 49 hours apart, though both are "12:00".
				expect(Date.parse(localToIso(f.to)!) - Date.parse(localToIso(f.from)!)).toBe(
					49 * 3_600_000
				);
			});
		});

		it('asks the server for a range across a daylight-saving change at the instants entered', () => {
			inZone('America/New_York', () => {
				// Eastern Time: five hours behind UTC in winter, four in summer. The clocks go
				// from 02:00 to 03:00 at 07:00 UTC on 8 March 2026, and back an hour at 06:00 UTC on
				// 1 November 2026.
				const f = filtersFromUrl(
					new URLSearchParams(
						'range=custom&from=2026-03-07T17:00:00.000Z&to=2026-03-08T20:00:00.000Z'
					)
				);
				expect([f.from, f.to]).toEqual(['2026-03-07T12:00', '2026-03-08T16:00']);
				// 27 hours apart, though noon to four the next day reads as 28 on the clock.
				const from = localToIso(f.from)!;
				const to = localToIso(f.to)!;
				expect(from).toBe('2026-03-07T17:00:00.000Z');
				expect(to).toBe('2026-03-08T20:00:00.000Z');
				expect(Date.parse(to) - Date.parse(from)).toBe(27 * 3_600_000);
				expect(reversed(f)).toBe(false);
				const query = new URLSearchParams(listQuery({ ...f, limit: 50 }));
				expect(query.get('created_after')).toBe(from);
				expect(query.get('created_before')).toBe(to);
				expect(filtersToUrl(f).get('from')).toBe(from);
				expect(filtersToUrl(f).get('to')).toBe(to);
				// 02:30 doesn't happen that night: it moves to the first time that does, 03:00, as
				// either bound.
				for (const side of ['from', 'to'] as const) {
					expect(localToIso('2026-03-08T02:30', side)).toBe('2026-03-08T07:00:00.000Z');
					expect(localToIso('2026-03-08T03:00', side)).toBe('2026-03-08T07:00:00.000Z');
					expect(localToIso('2026-03-08T01:59', side)).toBe('2026-03-08T06:59:00.000Z');
				}
				// 01:30 happens twice that night: the range takes in both.
				expect(localToIso('2026-11-01T01:30', 'from')).toBe('2026-11-01T05:30:00.000Z');
				expect(localToIso('2026-11-01T01:30', 'to')).toBe('2026-11-01T06:30:00.000Z');
				expect(localToIso('2026-11-01T02:00', 'to')).toBe('2026-11-01T07:00:00.000Z');
				const typed = { ...NO_FILTERS, range: 'custom', from: '2026-11-01T01:30' };
				const whole = { ...typed, to: '2026-11-01T01:30' };
				expect(reversed(whole)).toBe(false);
				expect(listQuery(whole)).toBe(
					'?created_after=2026-11-01T05%3A30%3A00.000Z&created_before=2026-11-01T06%3A30%3A00.000Z'
				);
			});
			// The same wall-clock bounds are other instants in a zone with no change: a link keeps
			// its instants wherever it is opened, and never its clock times.
			inZone('Asia/Tokyo', () => {
				const f = filtersFromUrl(
					new URLSearchParams(
						'range=custom&from=2026-03-07T17:00:00.000Z&to=2026-03-08T20:00:00.000Z'
					)
				);
				expect([f.from, f.to]).toEqual(['2026-03-08T02:00', '2026-03-09T05:00']);
				expect(listQuery({ ...f, limit: 50 })).toBe(
					'?limit=50&created_after=2026-03-07T17%3A00%3A00.000Z&created_before=2026-03-08T20%3A00%3A00.000Z'
				);
			});
		});

		it('keeps a shared bound in the hour the clocks repeat, until that bound is edited', () => {
			// 1 November 2026 in New York: 01:30 is at 05:30Z (EDT) and again at 06:30Z (EST).
			const link = 'range=custom&from=2026-11-01T06%3A30%3A00.000Z&to=2026-11-01T06%3A45%3A00.000Z';
			inZone('America/New_York', () => {
				const f = filtersFromUrl(new URLSearchParams(link));
				expect([f.from, f.to]).toEqual(['2026-11-01T01:30', '2026-11-01T01:45']);
				const query = new URLSearchParams(listQuery({ ...f, limit: 50 }));
				expect(query.get('created_after')).toBe('2026-11-01T06:30:00.000Z');
				expect(query.get('created_before')).toBe('2026-11-01T06:45:00.000Z');
				// Sharing it again, or choosing another filter, names the same instants.
				expect(filtersToUrl({ ...f, mine: true }).get('from')).toBe('2026-11-01T06:30:00.000Z');
				expect(filtersToUrl(f).get('to')).toBe('2026-11-01T06:45:00.000Z');
				// A bound that is edited is the time entered; the other stays as shared.
				const edited = filtersToUrl({ ...f, from: '2026-11-01T00:30' });
				expect(edited.get('from')).toBe('2026-11-01T04:30:00.000Z');
				expect(edited.get('to')).toBe('2026-11-01T06:45:00.000Z');
				// Two instants an hour apart read the same on the clock, and are still in order.
				const both = filtersFromUrl(
					new URLSearchParams(
						'range=custom&from=2026-11-01T05:30:00.000Z&to=2026-11-01T06:30:00.000Z'
					)
				);
				expect(both.from).toBe(both.to);
				// The other way round, the same two readings are a range that runs backwards.
				const backwards = filtersFromUrl(
					new URLSearchParams(
						'range=custom&from=2026-11-01T06:30:00.000Z&to=2026-11-01T05:30:00.000Z'
					)
				);
				expect(backwards.from).toBe(backwards.to);
				expect(reversed(backwards)).toBe(true);
				// The first occurrence is kept as the end, the second as the start, seconds and all.
				const first = filtersFromUrl(
					new URLSearchParams(
						'range=custom&to=2026-11-01T05:30:45.000Z&from=2026-11-01T05:30:15.000Z'
					)
				);
				expect(listQuery(first)).toBe(
					'?created_after=2026-11-01T05%3A30%3A15.000Z&created_before=2026-11-01T05%3A30%3A45.000Z'
				);
				// Show more asks with the same filters, and a token.
				expect(listQuery({ ...both, page: 'next' })).toBe(
					'?created_after=2026-11-01T05%3A30%3A00.000Z&created_before=2026-11-01T06%3A30%3A00.000Z&page_token=next'
				);
				expect(reversed(both)).toBe(false);
				expect(filtersToUrl(both).get('from')).toBe('2026-11-01T05:30:00.000Z');
				expect(filtersToUrl(both).get('to')).toBe('2026-11-01T06:30:00.000Z');
			});
			inZone('Asia/Tokyo', () => {
				const f = filtersFromUrl(new URLSearchParams(link));
				expect(filtersToUrl(f).get('from')).toBe('2026-11-01T06:30:00.000Z');
				expect(filtersToUrl(f).get('to')).toBe('2026-11-01T06:45:00.000Z');
			});
		});

		it('moves a skipped time to the first one there is, also across midnight', () => {
			// Nuuk skips from 23:00 on 28 March 2026 to midnight, at 01:00 UTC on the 29th.
			const nuuk = () => {
				for (const side of ['from', 'to'] as const) {
					expect(localToIso('2026-03-28T23:30', side)).toBe('2026-03-29T01:00:00.000Z');
					expect(localToIso('2026-03-28T23:00', side)).toBe('2026-03-29T01:00:00.000Z');
				}
				const f = { ...NO_FILTERS, range: 'custom', from: '2026-03-28T23:30' };
				expect(listQuery(f)).toBe('?created_after=2026-03-29T01%3A00%3A00.000Z');
				// A date no calendar has is still no time.
				expect(localToIso('2026-02-30T12:00')).toBeUndefined();
				expect(localToIso('2026-04-31T23:30')).toBeUndefined();
			};
			// Some builds of the zone data still call it Godthab.
			inZone('America/Nuuk', nuuk, ['America/Nuuk', 'America/Godthab']);
			// Samoa skipped the whole of 30 December 2011, at 10:00 UTC.
			inZone('Pacific/Apia', () => {
				expect(localToIso('2011-12-30T12:00')).toBe('2011-12-30T10:00:00.000Z');
			});
		});

		it('keeps every filter the URL names that cannot be used, and reads nothing for it', () => {
			const id = '0f8fad5b-d9cb-469f-a165-70867728950e';
			// The query, the filters it marks, and what they say otherwise.
			const table: [string, string[], Record<string, unknown>][] = [
				['state=BOGUS', ['state'], { states: [] }],
				['state=FAILED,BOGUS', ['state'], { states: ['FAILED'] }],
				['state=%2C', ['state'], { states: [] }],
				['state=FAILED%2C%2C', ['state'], { states: ['FAILED'] }],
				['state=%2CFAILED', ['state'], { states: ['FAILED'] }],
				['state=%20', ['state'], { states: [] }],
				['state=FAILED%2C', ['state'], { states: ['FAILED'] }],
				['state=FAILED%2CFAILED', [], { states: ['FAILED'] }],
				['range=custom&from=2026-04-30T24:00:00Z', ['from'], { from: '' }],
				['range=custom&to=2026-04-30T24:00:00.000Z', ['to'], { to: '' }],
				['range=99', ['range'], { range: '0' }],
				['range=foo', ['range'], { range: '0' }],
				['from=2026-11-01T06:30:00Z', [], { range: 'custom' }],
				['range=24&from=2026-11-01T06:30:00Z', ['from'], { range: '24', from: '' }],
				['range=99&to=2026-11-01T06:30:00Z', ['range', 'to'], { to: '' }],
				['from=garbage', ['from'], { range: 'custom', from: '' }],
				['range=custom&from=garbage', ['from'], { from: '' }],
				['range=custom&to=2026-02-30T00:00:00Z', ['to'], { to: '' }],
				['range=custom&from=2026-11-01T14:30:00+08:00', ['from'], { from: '' }],
				['mine=yes', ['mine'], { mine: false }],
				['mine=1', [], { mine: true }],
				['mine=true', [], { mine: true }],
				['mine=0', [], { mine: false }],
				['mine=false', [], { mine: false }],
				['q=a&q=b', ['q'], {}],
				['state=FAILED&state=SUCCEEDED', ['state'], {}],
				['partition=dev&partition=gpu', ['partition'], {}],
				['submitter=ann', ['submitter'], { submitter: 'ann' }],
				[`submitter=${id}`, [], { submitter: id }],
				['partition=a%20b', ['partition'], { partition: 'a b' }],
				[`partition=${'p'.repeat(65)}`, ['partition'], {}],
				['gpu_type=h200&gpu_type=a100', ['gpu_type'], {}],
				['gpu_type=h200', [], { gpu_type: 'h200' }],
				[`gpu_type=${'a'.repeat(32)}`, [], { gpu_type: 'a'.repeat(32) }],
				[`gpu_type=${'a'.repeat(33)}`, ['gpu_type'], {}],
				['gpu_type=H200', ['gpu_type'], {}],
				['gpu_type=%2Dh200', ['gpu_type'], {}],
				['gpu_type=h200%20x', ['gpu_type'], {}],
				["gpu_type=h200'%3B%20DROP%20TABLE%20executions%3B--", ['gpu_type'], {}],
				['environment_digest=sha256%3Aabc', ['environment_digest'], {}],
				[`environment_digest=${encodeURIComponent(DIGEST)}`, [], { environment_digest: DIGEST }],
				[
					`environment_digest=${encodeURIComponent(DIGEST)}&environment_digest=${encodeURIComponent(DIGEST)}`,
					['environment_digest'],
					{}
				],
				[
					`environment_digest=${encodeURIComponent(`sha256:${'AB'.repeat(32)}`)}`,
					['environment_digest'],
					{}
				],
				[
					`environment_digest=${encodeURIComponent(`sha512:${'ab'.repeat(32)}`)}`,
					['environment_digest'],
					{}
				],
				[`environment_digest=${encodeURIComponent(`${DIGEST}0`)}`, ['environment_digest'], {}],
				[
					`environment_digest=${encodeURIComponent(`${DIGEST}'%3B%20DROP%20TABLE%20executions%3B--`)}`,
					['environment_digest'],
					{}
				],
				[`q=${'a'.repeat(201)}`, ['q'], {}],
				[`q=${'a'.repeat(200)}`, [], {}],
				['q=a%00b', ['q'], {}],
				[
					'state=&range=&from=&to=&mine=&submitter=&partition=&gpu_type=&environment_digest=&q=',
					[],
					NO_FILTERS as never
				]
			];
			for (const [query, marked, says] of table) {
				const params = new URLSearchParams(query);
				const f = filtersFromUrl(params);
				expect(Object.keys(f.invalid ?? {}).sort(), query).toEqual([...marked].sort());
				expect(f, query).toMatchObject(says);
				expect(blocked(f), query).toBe(marked.length > 0);
				// A reload, Back or another filter keeps what was marked, as it was written.
				const back = filtersToUrl(f);
				for (const key of marked) expect(back.getAll(key), query).toEqual(params.getAll(key));
				expect(filtersFromUrl(back), query).toEqual(f);
				if (marked.length > 0) expect(isFiltered(f), query).toBe(true);
			}
			// A range that runs backwards asks for nothing either.
			const backwards = 'range=custom&from=2026-11-02T00:00:00.000Z&to=2026-11-01T00:00:00.000Z';
			expect(blocked(filtersFromUrl(new URLSearchParams(backwards)))).toBe(true);
			// Typed text that is no time is as unusable; an empty field is simply no bound.
			const typed = { ...NO_FILTERS, range: 'custom', to: '2026-02-30T12:00' };
			expect([unusable(typed, 'from'), unusable(typed, 'to')]).toEqual([false, true]);
			expect(unusable({ ...typed, range: '24' }, 'to')).toBe(false);
		});

		it('reads the filters the page URL names', () => {
			expect(filtersFromUrl(new URLSearchParams(''))).toEqual(NO_FILTERS);
			expect(filtersFromUrl(new URLSearchParams('state=FAILED,QUEUED,FAILED')).states).toEqual([
				'FAILED',
				'QUEUED'
			]);
			for (const r of ranges())
				expect(filtersFromUrl(new URLSearchParams(`range=${r.value}`)).range).toBe(r.value);
			expect(filtersToUrl({ ...NO_FILTERS, from: '2026-10-29T00:30' }).toString()).toBe('');
			// One bound that is not a time is marked; the other is kept.
			inZone('UTC', () => {
				expect(
					filtersFromUrl(new URLSearchParams('range=custom&from=1&to=2026-10-29T00:30:00.000Z'))
				).toMatchObject({ from: '', to: '2026-10-29T00:30', invalid: { from: ['1'] } });
			});
		});

		it('carries a search in the page URL and reads it back unchanged', () => {
			expect(filtersToUrl(NO_FILTERS).toString()).toBe('');
			const url = filtersToUrl(ALL).toString();
			expect(url).toBe(
				[
					'q=train',
					'state=FAILED%2CCANCELLED',
					'range=custom',
					`from=${localToIso(ALL.from)!.replace(/:/g, '%3A')}`,
					`to=${localToIso(ALL.to)!.replace(/:/g, '%3A')}`,
					'mine=1',
					'submitter=0f8fad5b-d9cb-469f-a165-70867728950e',
					'partition=gpu',
					'gpu_type=h200',
					`environment_digest=${encodeURIComponent(DIGEST)}`
				].join('&')
			);
			expect(filtersFromUrl(new URLSearchParams(url))).toEqual(ALL);
			expect(filtersToUrl(filtersFromUrl(new URLSearchParams(url))).toString()).toBe(url);
			// A term is carried as typed, whatever characters it holds.
			const typed = filtersFromUrl(new URLSearchParams('q=a%2Bb+%26+c&mine=1'));
			expect(typed.q).toBe('a+b & c');
			expect(filtersToUrl(typed).toString()).toBe('q=a%2Bb+%26+c&mine=1');
		});

		it('tells a custom range whose end is not after its start', () => {
			expect(reversed(NO_FILTERS)).toBe(false);
			expect(reversed({ ...ALL, range: '24' })).toBe(false);
			// One bound alone cannot be reversed.
			expect(reversed({ ...ALL, to: '' })).toBe(false);
			expect(reversed({ ...ALL, from: 'nonsense' })).toBe(false);
			expect(reversed(ALL)).toBe(false);
			expect(reversed({ ...ALL, from: '2026-12-09T18:00' })).toBe(true);
			expect(reversed({ ...ALL, from: '2026-12-10T00:00' })).toBe(true);
		});

		it('asks the server for a search, a range back from now or a custom one', () => {
			const now = new Date('2026-12-09T12:00:00Z').getTime();
			expect(
				listQuery({ ...ALL, states: [], range: '0', from: '', to: '', page: 'abc=' }, now)
			).toBe(
				[
					'?q=train',
					'mine=1',
					'submitter=0f8fad5b-d9cb-469f-a165-70867728950e',
					'partition=gpu',
					'gpu_type=h200',
					`environment_digest=${encodeURIComponent(DIGEST)}`,
					'page_token=abc%3D'
				].join('&')
			);
			expect(listQuery({ gpu_type: 'h200', environment_digest: DIGEST }, now)).toBe(
				`?gpu_type=h200&environment_digest=${encodeURIComponent(DIGEST)}`
			);
			expect(listQuery({ states: ['FAILED', 'QUEUED'], limit: 50 }, now)).toBe(
				'?limit=50&state=FAILED%2CQUEUED'
			);
			expect(listQuery({ range: '24' }, now)).toBe(
				`?created_after=${encodeURIComponent('2026-12-08T12:00:00.000Z')}`
			);
			expect(listQuery({ range: '0' }, now)).toBe('');
			expect(listQuery({ range: 'custom' }, now)).toBe('');
			expect(listQuery({ range: 'custom', from: ALL.from }, now)).toBe(
				`?created_after=${encodeURIComponent(localToIso(ALL.from)!)}`
			);
			expect(listQuery({ range: 'custom', from: ALL.from, to: ALL.to }, now)).toBe(
				`?created_after=${encodeURIComponent(localToIso(ALL.from)!)}&created_before=${encodeURIComponent(
					localToIso(ALL.to)!
				)}`
			);
			// A time that isn't one sends no bound.
			expect(listQuery({ range: 'custom', from: '1', to: '' }, now)).toBe('');
		});
	});
});

describe('withInterconnectShape', () => {
	it('keeps a valid report, drops a malformed one and leaves older attempts alone', () => {
		const detail = {
			attempts: [
				{ attempt: 1 },
				{
					attempt: 2,
					interconnect: {
						status: 'SKIPPED',
						reason: 'CPU-only call',
						reason_code: 'skipped_cpu_only',
						mode: null,
						node_count: 0,
						recorded_at: '2026-12-27T10:00:00+00:00',
						started_at: null,
						finished_at: null,
						platform_id: 'nano',
						slurm_job_id: null,
						image_sha256: null,
						nodes: []
					}
				},
				{ attempt: 3, interconnect: { status: 'PASS', nodes: 'nonsense' } }
			]
		} as unknown as ExecutionDetail;
		const shaped = withInterconnectShape(detail);
		expect(shaped.attempts[0].interconnect).toBeNull();
		expect(shaped.attempts[1].interconnect?.status).toBe('SKIPPED');
		expect(shaped.attempts[2].interconnect).toBeNull();
	});
});
