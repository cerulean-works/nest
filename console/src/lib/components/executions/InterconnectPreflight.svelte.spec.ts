import { describe, expect, it } from 'vitest';
import { render } from 'vitest-browser-svelte';
import type { InterconnectNode, InterconnectReport } from '#lib/interconnect.ts';
import InterconnectPreflight from './InterconnectPreflight.svelte';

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
