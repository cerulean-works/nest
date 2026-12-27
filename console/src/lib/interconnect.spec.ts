import { describe, expect, it } from 'vitest';
import {
	interconnectDevicesValue,
	interconnectEccValue,
	interconnectGpuLines,
	interconnectHcaLines,
	interconnectLibraryName,
	interconnectLibraryValue,
	interconnectNcclEnv,
	interconnectNvlinkValue,
	interconnectPeermemValue,
	interconnectReason,
	interconnectTone,
	interconnectVerbsValue,
	interconnectXidValue,
	parseInterconnectReport,
	type InterconnectGpu
} from './interconnect.ts';

const gpu: InterconnectGpu = {
	requested: 2,
	visible: ['0', '1'],
	expected: 2,
	count: 2,
	driver: '570.86.15',
	cuda: '13.2',
	models: ['NVIDIA H100 80GB HBM3'],
	names: ['NVIDIA H100 80GB HBM3']
};

describe('interconnect', () => {
	it('colours every preflight status honestly', () => {
		expect(interconnectTone('PASS')).toBe('finished');
		expect(interconnectTone('WARN')).toBe('preempting');
		expect(interconnectTone('UNSUPPORTED')).toBe('failed');
		expect(interconnectTone('INCONCLUSIVE')).toBe('idle');
		expect(interconnectTone('SKIPPED')).toBe('idle');
	});

	it('chooses reason text by code or constant phrase and never echoes unknown text', () => {
		expect(interconnectReason('all_passed')).toBe('all applicable checks passed');
		expect(interconnectReason('skipped_cpu_only')).toBe('CPU-only call');
		expect(interconnectReason('CPU-only call')).toBe('CPU-only call');
		expect(interconnectReason('no RDMA port is active')).toBe('no RDMA port is active');
		expect(interconnectReason('gpu_scope_unattributed')).toBe(
			"ECC and NVLink are information only because the GPUs on the node cannot be told apart from this job's GPUs"
		);
		expect(interconnectReason('a code from a newer Controller')).toBe(
			'No recognized reason was given.'
		);
		expect(interconnectReason('a phrase from a newer Controller')).toBe(
			'No recognized reason was given.'
		);
	});

	it('says what GPUs the container sees beside the Slurm assignment', () => {
		expect(interconnectGpuLines(gpu)).toEqual([
			'NVIDIA H100 80GB HBM3',
			'CUDA devices 2 · Visible 0, 1 · Assigned 2 · Requested 2'
		]);
		expect(interconnectGpuLines({ ...gpu, models: [], visible: null, expected: null })).toEqual([
			'Not recorded',
			'CUDA devices 2 · Not set · Requested 2'
		]);
		expect(interconnectGpuLines({ ...gpu, count: null, visible: [] })).toEqual([
			'NVIDIA H100 80GB HBM3',
			'Visible None · Assigned 2 · Requested 2'
		]);
	});

	it('never claims an unreadable or missing health check passed', () => {
		expect(interconnectEccValue({ readable: true, uncorrected: 0, corrected: 3 })).toBe(
			'Uncorrected 0 · Corrected 3'
		);
		expect(interconnectEccValue({ readable: false, uncorrected: null, corrected: null })).toBe(
			'Unreadable'
		);
		expect(interconnectEccValue({ readable: true, uncorrected: null, corrected: null })).toBe(
			'Not recorded'
		);
		expect(interconnectXidValue({ readable: true, errors: 0, codes: [] })).toBe(
			'Errors recorded 0'
		);
		expect(interconnectXidValue({ readable: true, errors: 2, codes: [79, 119] })).toBe(
			'Errors recorded 2 · Codes 79, 119'
		);
		expect(interconnectXidValue({ readable: false, errors: null, codes: [] })).toBe('Unreadable');
		expect(interconnectNvlinkValue({ readable: true, links: 18, active: 18 })).toBe(
			'18 of 18 links active'
		);
		expect(interconnectNvlinkValue({ readable: true, links: null, active: null })).toBe(
			'Not recorded'
		);
		expect(interconnectNvlinkValue({ readable: false, links: null, active: null })).toBe(
			'Unreadable'
		);
		expect(interconnectPeermemValue({ readable: true, loaded: true })).toBe('Loaded');
		expect(interconnectPeermemValue({ readable: true, loaded: false })).toBe('Not loaded');
		expect(interconnectPeermemValue({ readable: false, loaded: null })).toBe('Unreadable');
	});

	it('describes RDMA devices, verbs, HCAs and communication libraries', () => {
		expect(interconnectDevicesValue([])).toBe('None');
		expect(interconnectDevicesValue(['uverbs0', 'uverbs1'])).toBe('uverbs0, uverbs1');
		expect(interconnectVerbsValue({ loaded: false, devices: [] })).toBe('Not loaded');
		expect(interconnectVerbsValue({ loaded: true, devices: [] })).toBe('No devices');
		expect(interconnectVerbsValue({ loaded: true, devices: ['mlx5_0'] })).toBe('mlx5_0');
		expect(interconnectHcaLines([])).toEqual(['None']);
		expect(interconnectHcaLines([{ name: 'mlx5_0', ports: [] }])).toEqual(['mlx5_0 (no ports)']);
		expect(
			interconnectHcaLines([
				{
					name: 'mlx5_0',
					ports: [
						{ port: '1', state: 'ACTIVE', link_layer: 'InfiniBand', rate: '400 Gb/sec (4X NDR)' },
						{ port: '2', state: null, link_layer: null, rate: null }
					]
				}
			])
		).toEqual([
			'mlx5_0 port 1: ACTIVE · InfiniBand · 400 Gb/sec (4X NDR)',
			'mlx5_0 port 2: Not recorded'
		]);
		expect(interconnectLibraryName('libnccl.so.2')).toBe('NCCL');
		expect(interconnectLibraryName('libucp.so.0')).toBe('UCX');
		expect(interconnectLibraryName('libmpi.so.40')).toBe('MPI');
		expect(interconnectLibraryName('libibverbs.so.1')).toBe('RDMA verbs');
		expect(interconnectLibraryName('libunknown.so')).toBe('libunknown.so');
		expect(interconnectLibraryValue({ loaded: true, version: '2.21.5' })).toBe('2.21.5');
		expect(interconnectLibraryValue({ loaded: true })).toBe('Loaded');
		expect(interconnectLibraryValue({ loaded: false })).toBe('Not loaded');
		expect(interconnectNcclEnv([])).toEqual(['None set']);
		expect(interconnectNcclEnv(['NCCL_DEBUG', 'NCCL_IB_DISABLE'])).toEqual([
			'NCCL_DEBUG',
			'NCCL_IB_DISABLE'
		]);
	});

	it('shape-checks a stored report and drops legacy sensitive fields', () => {
		const raw = {
			status: 'PASS',
			reason: 'all applicable checks passed',
			reason_code: 'all_passed',
			mode: 'warn',
			node_count: 1,
			recorded_at: '2026-12-27T10:00:00+00:00',
			started_at: null,
			finished_at: null,
			platform_id: 'nano',
			slurm_job_id: '12',
			image: '/CANARY/IMAGE.sif',
			image_sha256: 'a'.repeat(64),
			nodes: [
				{
					node: 0,
					hostname: 'CANARY_HOST',
					status: 'PASS',
					reason: 'all applicable checks passed',
					reason_code: 'all_passed',
					started_at: null,
					finished_at: null,
					devices: ['uverbs0'],
					hcas: [{ name: 'mlx5_0', ports: [] }],
					verbs: { loaded: true, devices: ['mlx5_0'] },
					interfaces: [{ name: 'CANARY_IFACE', kind: 'CANARY_KIND', state: 'up' }],
					node_gpus: 1,
					gpu: {
						requested: 1,
						visible: ['0'],
						expected: 1,
						count: 1,
						driver: '570.86.15',
						cuda: '13.2',
						models: ['NVIDIA H100 80GB HBM3'],
						names: ['NVIDIA H100 80GB HBM3']
					},
					ecc: { readable: true, uncorrected: 0, corrected: 0 },
					xid: { readable: true, errors: 0, codes: [] },
					nvlink: { readable: true, links: 18, active: 0, topology: ['CANARY_TOPO'] },
					peermem: { readable: true, loaded: false },
					checks: { ecc: 'PASS' },
					libraries: { 'libnccl.so.2': { loaded: true, version: '2.21.5' } },
					nccl_env: { NCCL_DEBUG: 'CANARY_VALUE', NCCL_IB_DISABLE: '0' }
				}
			]
		};
		expect(parseInterconnectReport(raw)).toBeNull();
		const legacy = { ...raw, nodes: [{ ...raw.nodes[0], nccl_env: ['NCCL_DEBUG'] }] };
		const parsed = parseInterconnectReport(legacy);
		expect(parsed).not.toBeNull();
		expect(parsed?.nodes[0].nccl_env).toEqual(['NCCL_DEBUG']);
		expect(JSON.stringify(parsed)).not.toContain('CANARY');
		expect(JSON.stringify(parsed)).not.toContain('hostname');
		expect(JSON.stringify(parsed)).not.toContain('topology');
		expect(parseInterconnectReport({ ...legacy, nodes: 'not a list' })).toBeNull();
	});

	it('fills a missing reason code from the constant phrase on the report and its nodes', () => {
		const legacy = {
			status: 'WARN',
			reason: 'no RDMA port is active',
			mode: 'warn',
			node_count: 1,
			recorded_at: '2026-12-27T10:00:00+00:00',
			started_at: null,
			finished_at: null,
			platform_id: 'nano',
			slurm_job_id: '12',
			image_sha256: null,
			nodes: [
				{
					node: 0,
					status: 'WARN',
					reason: 'no RDMA port is active',
					started_at: null,
					finished_at: null,
					devices: [],
					hcas: [],
					verbs: { loaded: false, devices: [] },
					node_gpus: 1,
					gpu: {
						requested: 1,
						visible: ['0'],
						expected: 1,
						count: 1,
						driver: '570.86.15',
						cuda: '13.2',
						models: ['NVIDIA H100 80GB HBM3'],
						names: ['NVIDIA H100 80GB HBM3']
					},
					ecc: { readable: true, uncorrected: 0, corrected: 0 },
					xid: { readable: true, errors: 0, codes: [] },
					nvlink: { readable: true, links: 1, active: 1 },
					peermem: { readable: true, loaded: true },
					checks: { fabric: 'WARN' },
					libraries: {},
					nccl_env: []
				}
			]
		};
		const parsed = parseInterconnectReport(legacy);
		expect(parsed?.reason_code).toBe('no_active_port');
		expect(parsed?.nodes[0].reason_code).toBe('no_active_port');
		// A future code stays unknown instead of being replaced by a phrase lookup.
		const future = parseInterconnectReport({
			...legacy,
			reason_code: 'future_code',
			nodes: [{ ...legacy.nodes[0], reason_code: 'future_code' }]
		});
		expect(future?.reason_code).toBe('future_code');
		expect(future?.nodes[0].reason_code).toBe('future_code');
		// An unknown phrase never becomes a reason.
		const unknown = parseInterconnectReport({
			...legacy,
			reason: 'a phrase from a newer Controller'
		});
		expect(unknown?.reason_code).toBeNull();
	});
});

type RawObject = Record<string, unknown>;

function rawReport(): RawObject {
	return {
		status: 'PASS',
		reason: 'all applicable checks passed',
		reason_code: 'all_passed',
		mode: 'warn',
		node_count: 1,
		recorded_at: '2026-01-02T03:04:06+00:00',
		started_at: '2026-01-02T03:04:05+00:00',
		finished_at: '2026-01-02T03:04:06+00:00',
		platform_id: 'nano4',
		slurm_job_id: '4242',
		image_sha256: 'a'.repeat(64),
		nodes: [
			{
				node: 0,
				status: 'PASS',
				reason: 'all applicable checks passed',
				reason_code: 'all_passed',
				started_at: '2026-01-02T03:04:05+00:00',
				finished_at: '2026-01-02T03:04:06+00:00',
				devices: ['uverbs0'],
				hcas: [
					{
						name: 'mlx5_0',
						ports: [
							{
								port: '1',
								state: 'ACTIVE',
								link_layer: 'InfiniBand',
								rate: '400 Gb/sec (4X NDR)'
							}
						]
					}
				],
				verbs: { loaded: true, devices: ['mlx5_0'] },
				node_gpus: 1,
				gpu: {
					requested: 1,
					visible: ['0'],
					expected: 1,
					count: 1,
					driver: '570.86.15',
					cuda: '13.2',
					models: ['NVIDIA H100 80GB HBM3'],
					names: ['NVIDIA H100 80GB HBM3']
				},
				ecc: { readable: true, uncorrected: 0, corrected: 0 },
				xid: { readable: true, errors: 0, codes: [] },
				nvlink: { readable: true, links: 1, active: 1 },
				peermem: { readable: true, loaded: true },
				checks: { gpu_visibility: 'PASS' },
				libraries: {
					'libibverbs.so.1': { loaded: true, providers: ['libmlx5-rdmav34.so'] },
					'libnccl.so.2': { loaded: true, version: '2.21.5' }
				},
				nccl_env: ['NCCL_DEBUG']
			}
		]
	};
}

function step(root: unknown, key: string | number): unknown {
	return (root as Record<string | number, unknown>)[key];
}

function setAt(root: RawObject, path: (string | number)[], value: unknown): void {
	let target: unknown = root;
	for (const key of path.slice(0, -1)) target = step(target, key);
	const last = path[path.length - 1];
	(target as Record<string | number, unknown>)[last] = value;
}

describe('retained text formats', () => {
	const canaries = [
		'/home/alice/private/runtime.sif',
		'NCCL_DEBUG=INFO',
		'nvidia-smi: GPU 0000:01:00.0 lost /dev/nvidia0'
	];
	const node = ['nodes', 0];

	const cases: [string, (root: RawObject, canary: string) => void][] = [
		['report.mode', (r, c) => setAt(r, ['mode'], c)],
		['report.recorded_at', (r, c) => setAt(r, ['recorded_at'], c)],
		['report.started_at', (r, c) => setAt(r, ['started_at'], c)],
		['report.finished_at', (r, c) => setAt(r, ['finished_at'], c)],
		['report.platform_id', (r, c) => setAt(r, ['platform_id'], c)],
		['report.slurm_job_id', (r, c) => setAt(r, ['slurm_job_id'], c)],
		['report.image_sha256', (r, c) => setAt(r, ['image_sha256'], c)],
		['report.reason', (r, c) => setAt(r, ['reason'], c)],
		['report.reason_code', (r, c) => setAt(r, ['reason_code'], c)],
		['node.started_at', (r, c) => setAt(r, [...node, 'started_at'], c)],
		['node.finished_at', (r, c) => setAt(r, [...node, 'finished_at'], c)],
		['node.devices', (r, c) => setAt(r, [...node, 'devices'], [c])],
		['node.hcas.name', (r, c) => setAt(r, [...node, 'hcas', 0, 'name'], c)],
		['node.hcas.port', (r, c) => setAt(r, [...node, 'hcas', 0, 'ports', 0, 'port'], c)],
		['node.hcas.state', (r, c) => setAt(r, [...node, 'hcas', 0, 'ports', 0, 'state'], c)],
		['node.hcas.link_layer', (r, c) => setAt(r, [...node, 'hcas', 0, 'ports', 0, 'link_layer'], c)],
		['node.hcas.rate', (r, c) => setAt(r, [...node, 'hcas', 0, 'ports', 0, 'rate'], c)],
		['node.verbs.devices', (r, c) => setAt(r, [...node, 'verbs', 'devices'], [c])],
		['node.gpu.visible', (r, c) => setAt(r, [...node, 'gpu', 'visible'], [c])],
		['node.gpu.driver', (r, c) => setAt(r, [...node, 'gpu', 'driver'], c)],
		['node.gpu.cuda', (r, c) => setAt(r, [...node, 'gpu', 'cuda'], c)],
		['node.gpu.models', (r, c) => setAt(r, [...node, 'gpu', 'models'], [c])],
		['node.gpu.names', (r, c) => setAt(r, [...node, 'gpu', 'names'], [c])],
		[
			'node.libraries.name',
			(r, c) => {
				const libraries = step(step(r, 'nodes'), 0);
				const entries = step(libraries, 'libraries') as RawObject;
				entries[c] = { loaded: true };
			}
		],
		[
			'node.libraries.version',
			(r, c) => setAt(r, [...node, 'libraries', 'libnccl.so.2', 'version'], c)
		],
		[
			'node.libraries.providers',
			(r, c) => setAt(r, [...node, 'libraries', 'libibverbs.so.1', 'providers'], [c])
		],
		['node.nccl_env', (r, c) => setAt(r, [...node, 'nccl_env'], [c])],
		[
			'node.checks.name',
			(r, c) => {
				const checks = step(step(step(r, 'nodes'), 0), 'checks') as RawObject;
				checks[c] = 'PASS';
			}
		],
		['node.checks.status', (r, c) => setAt(r, [...node, 'checks', 'ecc'], c)],
		['node.reason', (r, c) => setAt(r, [...node, 'reason'], c)],
		['node.reason_code', (r, c) => setAt(r, [...node, 'reason_code'], c)]
	];

	it('drops every untrusted text field value and counts it without changing a status', () => {
		for (const [name, mutate] of cases) {
			for (const canary of canaries) {
				const raw = rawReport();
				mutate(raw, canary);
				const parsed = parseInterconnectReport(raw);
				expect(parsed, `${name}: ${canary}`).not.toBeNull();
				expect(JSON.stringify(parsed), `${name}: ${canary}`).not.toContain(canary);
				expect(parsed?.status, `${name}: ${canary}`).toBe('PASS');
				expect(parsed?.nodes[0].status, `${name}: ${canary}`).toBe('PASS');
				expect(parsed?.dropped_values, `${name}: ${canary}`).toBeGreaterThanOrEqual(1);
			}
		}
	});

	it('keeps a base dropped counter and rejects an invalid report status', () => {
		const raw = rawReport();
		raw.dropped_values = 7;
		setAt(raw, ['gpu'], null);
		setAt(raw, [...node, 'gpu', 'models'], ['/home/alice/private/runtime.sif']);
		const parsed = parseInterconnectReport(raw);
		expect(parsed?.dropped_values).toBe(8);
		const negative = parseInterconnectReport({ ...rawReport(), dropped_values: -3 });
		expect(negative?.dropped_values).toBe(0);
		const badStatus = rawReport();
		badStatus.status = '/home/alice/private/runtime.sif';
		expect(parseInterconnectReport(badStatus)).toBeNull();
		const badNodeStatus = rawReport();
		setAt(badNodeStatus, [...node, 'status'], 'nvidia-smi: GPU lost');
		expect(parseInterconnectReport(badNodeStatus)).toBeNull();
	});

	it('accepts real GPU, HCA and provider names without drops', () => {
		const raw = rawReport();
		const models = [
			'NVIDIA H100 80GB HBM3',
			'NVIDIA H200',
			'NVIDIA L40S',
			'V100-SXM2',
			'NVIDIA RTX 6000 Ada Generation',
			'MIG 1g.10gb',
			'NVIDIA A100-SXM4-40GB MIG 1g.10gb',
			'1g.10gb'
		];
		const hcas = ['mlx5_0', 'mlx5_bond_0', 'bnxt_re0', 'irdma0'];
		const rates = [
			'400 Gb/sec (4X NDR)',
			'10 Gb/sec (4X)',
			'2.5 Gb/sec (1X)',
			'100 Gb/sec (4X EDR)'
		];
		const visible = [
			'0',
			'0000:3b:00.0',
			'PCI:0000:3b:00.0',
			'MIG-GPU-11111111-1111-2222-3333-444444444444/7/0'
		];
		setAt(raw, [...node, 'gpu', 'models'], models);
		setAt(raw, [...node, 'gpu', 'names'], models);
		setAt(raw, [...node, 'gpu', 'visible'], visible);
		setAt(
			raw,
			[...node, 'hcas'],
			hcas.map((name, index) => ({
				name,
				ports: [
					{
						port: '1',
						state: 'ACTIVE',
						link_layer: index % 2 === 0 ? 'InfiniBand' : 'Ethernet',
						rate: rates[index % rates.length]
					}
				]
			}))
		);
		setAt(raw, [...node, 'verbs', 'devices'], hcas);
		setAt(
			raw,
			[...node, 'libraries', 'libibverbs.so.1', 'providers'],
			['libmlx5-rdmav34.so', 'libbnxt_re-rdmav34.so', 'libirdma-rdmav34.so']
		);
		const parsed = parseInterconnectReport(raw);
		expect(parsed?.dropped_values).toBe(0);
		expect(parsed?.nodes[0].gpu?.models).toEqual(models);
		expect(parsed?.nodes[0].gpu?.names).toEqual(models);
		expect(parsed?.nodes[0].gpu?.visible).toEqual(visible);
		expect(parsed?.nodes[0].hcas.map((hca) => hca.name)).toEqual(hcas);
		expect(parsed?.nodes[0].hcas.map((hca) => hca.ports[0].rate)).toEqual(
			hcas.map((_name, index) => rates[index % rates.length])
		);
		expect(parsed?.nodes[0].verbs?.devices).toEqual(hcas);
		expect(parsed?.nodes[0].libraries['libibverbs.so.1'].providers).toEqual([
			'libmlx5-rdmav34.so',
			'libbnxt_re-rdmav34.so',
			'libirdma-rdmav34.so'
		]);
	});

	it('drops malformed SDR rates and pre-R470 MIG ids and counts them', () => {
		const raw = rawReport();
		setAt(
			raw,
			[...node, 'gpu', 'visible'],
			[
				'MIG-GPU-11111111-1111-2222-3333-444444444444/7/0',
				'MIG-GPU-11111111-1111-2222-3333-444444444444/7'
			]
		);
		setAt(
			raw,
			[...node, 'hcas'],
			[
				{
					name: 'mlx5_0',
					ports: [
						{
							port: '1',
							state: 'ACTIVE',
							link_layer: 'InfiniBand',
							rate: '10 Gb/sec (4X)'
						}
					]
				},
				{
					name: 'mlx5_1',
					ports: [
						{
							port: '1',
							state: 'ACTIVE',
							link_layer: 'InfiniBand',
							rate: '10 Gb/sec (4X /bad)'
						}
					]
				}
			]
		);
		const parsed = parseInterconnectReport(raw);
		expect(parsed?.dropped_values).toBe(2);
		expect(parsed?.nodes[0].gpu?.visible).toEqual([
			'MIG-GPU-11111111-1111-2222-3333-444444444444/7/0'
		]);
		expect(parsed?.nodes[0].hcas[0].ports[0].rate).toBe('10 Gb/sec (4X)');
		expect(parsed?.nodes[0].hcas[1].ports[0].rate).toBeNull();
	});
});
