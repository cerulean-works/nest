import { afterEach, describe, expect, it } from 'vitest';
import { render } from 'vitest-browser-svelte';
import '#lib/i18n.ts';
import {
	interconnectReason,
	type InterconnectNode,
	type InterconnectReport
} from '#lib/interconnect.ts';
import InterconnectPreflight from './InterconnectPreflight.svelte';

function page(lang: string, locales: string) {
	document.documentElement.lang = lang;
	document.documentElement.dataset.locales = locales;
}

afterEach(() => page('en', 'en'));

const REASON_PHRASES = [
	'all applicable checks passed',
	'disabled by the Platform',
	'CPU-only call',
	'preflight skipped',
	'no usable GPU is visible in the container',
	'the NVIDIA driver library libcuda.so.1 is not available',
	'the CUDA driver reported an error',
	'the GPUs visible to CUDA do not match the Slurm allocation',
	'GPU model and driver details could not be read',
	'some GPU details could not be read',
	'uncorrected ECC errors are reported',
	'XID errors are recorded in the kernel log',
	'some NVLink links are inactive',
	'nvidia_peermem is not loaded',
	'no RDMA device is visible in the container',
	'the RDMA verbs library is unavailable',
	'the RDMA verbs library lists no device',
	'no RDMA user verbs device is visible',
	'HCA port states are unreadable',
	'no RDMA port is active',
	'the RDMA stack is incomplete',
	'RDMA fabric check passed',
	'one or more nodes did not report within the preflight time limit',
	'one or more nodes did not report',
	'the interconnect preflight could not finish',
	'a required interconnect capability is unavailable',
	'the interconnect preflight reported a warning'
];

function node(overrides: Partial<InterconnectNode> = {}): InterconnectNode {
	return {
		node: 0,
		hostname: 'gpu-01',
		status: 'PASS',
		reason: 'all applicable checks passed',
		started_at: null,
		finished_at: null,
		devices: ['uverbs0'],
		hcas: [
			{
				name: 'mlx5_0',
				ports: [{ port: '1', state: '4: ACTIVE', link_layer: 'InfiniBand', rate: '200 Gb/s' }]
			}
		],
		verbs: { loaded: true, devices: ['mlx5_0'] },
		interfaces: [],
		node_gpus: 2,
		gpu: {
			requested: 2,
			visible: ['0', '1'],
			expected: 2,
			count: 2,
			driver: '570.86.15',
			cuda: '13.2',
			models: ['NVIDIA H100 80GB HBM3'],
			names: ['NVIDIA H100 80GB HBM3']
		},
		ecc: { readable: true, uncorrected: 0, corrected: 3 },
		xid: { readable: true, errors: 0, codes: [] },
		nvlink: { readable: true, links: 18, active: 18, topology: ['GPU0\tNV18\tGPU1'] },
		peermem: { readable: true, loaded: true },
		checks: { gpu_visibility: 'PASS', gpu_details: 'PASS' },
		libraries: {
			'libibverbs.so.1': { loaded: true, version: '55.0', providers: ['mlx5'] },
			'libnccl.so.2': { loaded: true, version: '2.21.5' },
			'libucp.so.0': { loaded: true, version: '1.17.0' },
			'libmpi.so.40': { loaded: false }
		},
		nccl_env: { NCCL_IB_DISABLE: '0' },
		...overrides
	};
}

function report(overrides: Partial<InterconnectReport> = {}): InterconnectReport {
	return {
		status: 'PASS',
		reason: 'all applicable checks passed',
		mode: 'warn',
		node_count: 1,
		recorded_at: '2026-12-27T10:00:00+00:00',
		started_at: null,
		finished_at: null,
		platform_id: 'nano',
		slurm_job_id: '12',
		image: null,
		image_sha256: null,
		nodes: [node()],
		...overrides
	};
}

describe('InterconnectPreflight', () => {
	it('is left out for older attempts and executions without a report', () => {
		for (const attempts of [
			[],
			[{ attempt: 1, interconnect: null }],
			[{ attempt: 1, interconnect: undefined }]
		]) {
			const view = render(InterconnectPreflight, { attempts });
			expect(view.container.textContent?.trim()).toBe('');
			view.unmount();
		}
	});

	it('shows a compact badge that expands to the per-node details', async () => {
		const view = render(InterconnectPreflight, {
			attempts: [{ attempt: 1, interconnect: report() }]
		});
		await expect.element(view.getByText('Interconnect preflight')).toBeInTheDocument();
		await expect.element(view.getByText('PASS', { exact: true }).first()).toBeInTheDocument();
		await expect
			.element(view.getByTestId('interconnect-reason'))
			.toHaveTextContent('all applicable checks passed');
		const details = view.container.querySelector('details') as HTMLDetailsElement;
		expect(details.open).toBe(false);
		details.querySelector('summary')?.click();
		expect(details.open).toBe(true);
		const text = view.container.textContent ?? '';
		for (const expected of [
			'Node 0 · gpu-01',
			'NVIDIA H100 80GB HBM3',
			'CUDA devices 2 · Visible 0, 1 · Assigned 2 · Requested 2',
			'570.86.15',
			'13.2',
			'Uncorrected 0 · Corrected 3',
			'Errors recorded 0',
			'18 of 18 links active',
			'GPU0\tNV18\tGPU1',
			'uverbs0',
			'mlx5_0 port 1: 4: ACTIVE · InfiniBand · 200 Gb/s',
			'NCCL',
			'2.21.5',
			'UCX',
			'1.17.0',
			'MPI',
			'Not loaded',
			'NCCL_IB_DISABLE=0'
		]) {
			expect(text).toContain(expected);
		}
		expect(view.container.querySelectorAll('[data-testid="interconnect-node"]')).toHaveLength(1);
	});

	it('shows every attempt that has a report, under its attempt number', () => {
		const view = render(InterconnectPreflight, {
			attempts: [
				{ attempt: 1, interconnect: null },
				{
					attempt: 2,
					interconnect: report({
						status: 'WARN',
						reason: 'nvidia_peermem is not loaded',
						nodes: [node({ status: 'WARN', reason: 'nvidia_peermem is not loaded' })]
					})
				},
				{ attempt: 3, interconnect: null }
			]
		});
		const text = view.container.textContent ?? '';
		expect(text).toContain('Attempt 2');
		expect(text).not.toContain('Attempt 1');
		expect(text).not.toContain('Attempt 3');
		expect(view.container.querySelectorAll('details')).toHaveLength(1);
		expect(text).toContain('WARN');
	});

	it('shows a skipped check without invented node details', () => {
		const view = render(InterconnectPreflight, {
			attempts: [
				{
					attempt: 1,
					interconnect: report({
						status: 'SKIPPED',
						reason: 'CPU-only call',
						mode: null,
						node_count: 0,
						nodes: []
					})
				}
			]
		});
		const text = view.container.textContent ?? '';
		expect(text).toContain('Interconnect preflight');
		expect(text).toContain('SKIPPED');
		expect(text).toContain('CPU-only call');
		expect(view.container.querySelector('details')).toBeNull();
		expect(text).not.toContain('No per-node details were recorded.');
	});

	it('says every stored reason in the page language, leaving unknown phrases as sent', () => {
		page('zh-TW', 'en zh-TW');
		for (const phrase of REASON_PHRASES) {
			const shown = interconnectReason(phrase);
			expect(shown, phrase).not.toBe(phrase);
			expect(shown, phrase).toMatch(/[\u4e00-\u9fff]/);
		}
		expect(interconnectReason('a phrase from a newer Controller')).toBe(
			'a phrase from a newer Controller'
		);
		const view = render(InterconnectPreflight, {
			attempts: [
				{
					attempt: 1,
					interconnect: report({
						status: 'SKIPPED',
						reason: 'CPU-only call',
						mode: null,
						node_count: 0,
						nodes: []
					})
				}
			]
		});
		const text = view.container.textContent ?? '';
		expect(text).toContain('僅 CPU 的呼叫');
		expect(text).not.toContain('CPU-only call');
	});

	it('says plainly when a report has no per-node details', () => {
		const view = render(InterconnectPreflight, {
			attempts: [{ attempt: 1, interconnect: report({ nodes: [] }) }]
		});
		const text = view.container.textContent ?? '';
		expect(text).toContain('PASS');
		expect(text).toContain('No per-node details were recorded.');
		expect(view.container.querySelector('details')).toBeNull();
	});
});
