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
						{ port: '1', state: '4: ACTIVE', link_layer: 'InfiniBand', rate: '200 Gb/s' },
						{ port: '2', state: null, link_layer: null, rate: null }
					]
				}
			])
		).toEqual(['mlx5_0 port 1: 4: ACTIVE · InfiniBand · 200 Gb/s', 'mlx5_0 port 2: Not recorded']);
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
