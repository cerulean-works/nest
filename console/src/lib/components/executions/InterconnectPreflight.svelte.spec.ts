import { afterEach, describe, expect, it } from 'vitest';
import { render } from 'vitest-browser-svelte';
import '#lib/i18n.ts';
import {
	interconnectReason,
	parseInterconnectReport,
	type InterconnectNode,
	type InterconnectReport
} from '#lib/interconnect.ts';
import InterconnectPreflight from './InterconnectPreflight.svelte';

function page(lang: string, locales: string) {
	document.documentElement.lang = lang;
	document.documentElement.dataset.locales = locales;
}

afterEach(() => page('en', 'en'));

const REASONS: [string, string][] = [
	['all_passed', 'all applicable checks passed'],
	['skipped_off', 'disabled by the Platform'],
	['skipped_cpu_only', 'CPU-only call'],
	['skipped_other', 'preflight skipped'],
	['gpu_not_visible', 'no usable GPU is visible in the container'],
	['gpu_driver_missing', 'the NVIDIA driver library libcuda.so.1 is not available'],
	['gpu_driver_error', 'the CUDA driver reported an error'],
	['gpu_count_mismatch', 'the GPUs visible to CUDA do not match the Slurm allocation'],
	['gpu_details_unreadable', 'GPU model and driver details could not be read'],
	['gpu_details_partial', 'some GPU details could not be read'],
	['ecc_uncorrected', 'uncorrected ECC errors are reported'],
	['xid_errors', 'XID errors are recorded in the kernel log'],
	['nvlink_inactive', 'some NVLink links are inactive'],
	[
		'gpu_scope_unattributed',
		"ECC and NVLink are information only because the GPUs on the node cannot be told apart from this job's GPUs"
	],
	['peermem_missing', 'nvidia_peermem is not loaded'],
	['no_rdma', 'no RDMA device is visible in the container'],
	['verbs_unavailable', 'the RDMA verbs library is unavailable'],
	['verbs_no_device', 'the RDMA verbs library lists no device'],
	['no_uverbs', 'no RDMA user verbs device is visible'],
	['ports_unreadable', 'HCA port states are unreadable'],
	['no_active_port', 'no RDMA port is active'],
	['fabric_warn', 'the RDMA stack is incomplete'],
	['rdma_passed', 'RDMA fabric check passed'],
	['nodes_missing_timeout', 'one or more nodes did not report within the preflight time limit'],
	['nodes_missing', 'one or more nodes did not report'],
	['inconclusive_generic', 'the interconnect preflight could not finish'],
	['unsupported_generic', 'a required interconnect capability is unavailable'],
	['warning_generic', 'the interconnect preflight reported a warning']
];
const SKIPPED_CODES = new Set(['skipped_off', 'skipped_cpu_only', 'skipped_other']);

function node(overrides: Partial<InterconnectNode> = {}): InterconnectNode {
	return {
		node: 0,
		status: 'PASS',
		reason: 'all applicable checks passed',
		reason_code: 'all_passed',
		started_at: null,
		finished_at: null,
		devices: ['uverbs0'],
		hcas: [
			{
				name: 'mlx5_0',
				ports: [
					{ port: '1', state: 'ACTIVE', link_layer: 'InfiniBand', rate: '400 Gb/sec (4X NDR)' }
				]
			}
		],
		verbs: { loaded: true, devices: ['mlx5_0'] },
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
		nvlink: { readable: true, links: 18, active: 18 },
		peermem: { readable: true, loaded: true },
		checks: { gpu_visibility: 'PASS', gpu_details: 'PASS' },
		libraries: {
			'libibverbs.so.1': { loaded: true, version: '55.0', providers: ['libmlx5-rdmav34.so'] },
			'libnccl.so.2': { loaded: true, version: '2.21.5' },
			'libucp.so.0': { loaded: true, version: '1.17.0' },
			'libmpi.so.40': { loaded: false }
		},
		nccl_env: ['NCCL_IB_DISABLE'],
		...overrides
	};
}

function report(overrides: Partial<InterconnectReport> = {}): InterconnectReport {
	return {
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
		image_sha256: null,
		dropped_values: 0,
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
			'Node 0',
			'NVIDIA H100 80GB HBM3',
			'CUDA devices 2 · Visible 0, 1 · Assigned 2 · Requested 2',
			'570.86.15',
			'13.2',
			'Uncorrected 0 · Corrected 3',
			'Errors recorded 0',
			'18 of 18 links active',
			'uverbs0',
			'mlx5_0 port 1: ACTIVE · InfiniBand · 400 Gb/sec (4X NDR)',
			'NCCL',
			'2.21.5',
			'UCX',
			'1.17.0',
			'MPI',
			'Not loaded',
			'NCCL_IB_DISABLE'
		]) {
			expect(text).toContain(expected);
		}
		expect(text).not.toContain('NCCL_IB_DISABLE=0');
		expect(view.container.querySelectorAll('[data-testid="interconnect-node"]')).toHaveLength(1);
	});

	it('never shows hostnames, image paths, interface names, topology lines or NCCL values', () => {
		const raw = {
			...report(),
			image: '/CANARY/IMAGE.sif',
			nodes: [
				{
					...node(),
					hostname: 'CANARY_HOST',
					interfaces: [{ name: 'CANARY_IFACE', kind: 'ethernet', state: 'up' }],
					nvlink: { readable: true, links: 18, active: 18, topology: ['CANARY_TOPO'] },
					nccl_env: { NCCL_DEBUG: 'CANARY_VALUE' }
				}
			]
		};
		expect(parseInterconnectReport(raw)).toBeNull();
		const parsed = parseInterconnectReport({
			...raw,
			nodes: [{ ...raw.nodes[0], nccl_env: ['NCCL_DEBUG'] }]
		});
		expect(parsed).not.toBeNull();
		const view = render(InterconnectPreflight, {
			attempts: [{ attempt: 1, interconnect: parsed }]
		});
		const text = view.container.textContent ?? '';
		expect(text).toContain('Node 0');
		expect(text).toContain('NCCL_DEBUG');
		for (const canary of [
			'CANARY_HOST',
			'CANARY/IMAGE',
			'CANARY_IFACE',
			'CANARY_TOPO',
			'CANARY_VALUE'
		])
			expect(text).not.toContain(canary);
		// A malformed report is left out, never half-rendered.
		const malformed = render(InterconnectPreflight, {
			attempts: [{ attempt: 1, interconnect: parseInterconnectReport({ ...raw, nodes: null }) }]
		});
		expect(malformed.container.textContent?.trim()).toBe('');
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
						reason_code: 'peermem_missing',
						nodes: [
							node({
								status: 'WARN',
								reason: 'nvidia_peermem is not loaded',
								reason_code: 'peermem_missing'
							})
						]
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
						reason_code: 'skipped_cpu_only',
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

	it('says every reason code in the page language on the summary and every node', () => {
		page('zh-TW', 'en zh-TW');
		const attempts = REASONS.map(([code, phrase], i) => {
			const skipped = SKIPPED_CODES.has(code);
			const reason_node = node({ status: 'PASS', reason: phrase, reason_code: code });
			return {
				attempt: i + 1,
				interconnect: report({
					status: skipped ? 'SKIPPED' : 'PASS',
					reason: phrase,
					reason_code: code,
					mode: skipped ? null : 'warn',
					node_count: skipped ? 0 : 1,
					nodes: skipped ? [] : [reason_node]
				})
			};
		});
		const view = render(InterconnectPreflight, { attempts });
		const text = view.container.textContent ?? '';
		for (const [code, phrase] of REASONS) {
			const shown = interconnectReason(code);
			expect(interconnectReason(phrase), code).toBe(shown);
			expect(shown, code).not.toBe(phrase);
			expect(shown, code).toMatch(/[\u4e00-\u9fff]/);
			expect(text, code).toContain(shown);
			expect(text, code).not.toContain(phrase);
		}
	});

	it('localizes a report stored without a reason code by its constant phrase', () => {
		page('zh-TW', 'en zh-TW');
		const legacy = parseInterconnectReport(
			JSON.parse(
				JSON.stringify({
					...report(),
					status: 'WARN',
					reason: 'no RDMA port is active',
					reason_code: null,
					nodes: [
						node({
							status: 'WARN',
							reason: 'no RDMA port is active',
							reason_code: null
						})
					]
				})
			)
		);
		expect(legacy?.reason_code).toBe('no_active_port');
		const view = render(InterconnectPreflight, {
			attempts: [{ attempt: 1, interconnect: legacy }]
		});
		const text = view.container.textContent ?? '';
		expect(text).toContain('沒有作用中的 RDMA 連接埠');
		expect(text).not.toContain('no RDMA port is active');
	});

	it('shows a generic localized reason for an unknown code instead of the stored phrase', () => {
		page('zh-TW', 'en zh-TW');
		expect(interconnectReason('a code from a newer Controller')).toBe('未提供可辨識的原因。');
		const view = render(InterconnectPreflight, {
			attempts: [
				{
					attempt: 1,
					interconnect: report({
						status: 'SKIPPED',
						reason: 'CPU-only call',
						reason_code: 'a code from a newer Controller',
						mode: null,
						node_count: 0,
						nodes: []
					})
				}
			]
		});
		const text = view.container.textContent ?? '';
		expect(text).toContain('未提供可辨識的原因。');
		expect(text).not.toContain('CPU-only call');
		expect(text).not.toContain('a code from a newer Controller');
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
