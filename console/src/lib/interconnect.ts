/**
 * An attempt's stored interconnect preflight report, as the execution detail API sends it
 * (`interconnect.InterconnectPreflightReport`, migration 0054). Values are already validated and
 * bounded by the Controller; these helpers only say them plainly.
 */
import type { StateTone } from '@cerulean-works/ui';
import { m } from './paraglide/messages.js';

export type InterconnectStatus = 'PASS' | 'WARN' | 'UNSUPPORTED' | 'INCONCLUSIVE' | 'SKIPPED';
export type InterconnectNodeStatus = Exclude<InterconnectStatus, 'SKIPPED'>;

export interface InterconnectGpu {
	requested: number | null;
	visible: string[] | null;
	expected: number | null;
	count: number | null;
	driver: string | null;
	cuda: string | null;
	models: string[];
	names: string[];
}

export interface InterconnectEcc {
	readable: boolean;
	uncorrected: number | null;
	corrected: number | null;
}

export interface InterconnectXid {
	readable: boolean;
	errors: number | null;
	codes: number[];
}

export interface InterconnectNvlink {
	readable: boolean;
	links: number | null;
	active: number | null;
	topology: string[];
}

export interface InterconnectPeermem {
	readable: boolean;
	loaded: boolean | null;
}

export interface InterconnectPort {
	port: string;
	state: string | null;
	link_layer: string | null;
	rate: string | null;
}

export interface InterconnectHca {
	name: string;
	ports: InterconnectPort[];
}

export interface InterconnectVerbs {
	loaded: boolean;
	devices: string[];
}

export interface InterconnectInterface {
	name: string;
	kind: string | null;
	state: string | null;
}

export interface InterconnectLibrary {
	loaded: boolean;
	version?: string | null;
	providers?: string[];
}

export interface InterconnectNode {
	node: number;
	hostname: string;
	status: InterconnectNodeStatus;
	reason: string;
	started_at: string | null;
	finished_at: string | null;
	devices: string[];
	hcas: InterconnectHca[];
	verbs: InterconnectVerbs;
	interfaces: InterconnectInterface[];
	node_gpus: number | null;
	gpu: InterconnectGpu;
	ecc: InterconnectEcc;
	xid: InterconnectXid;
	nvlink: InterconnectNvlink;
	peermem: InterconnectPeermem;
	checks: Record<string, string>;
	libraries: Record<string, InterconnectLibrary>;
	nccl_env: Record<string, string>;
}

export interface InterconnectReport {
	status: InterconnectStatus;
	reason: string;
	mode: 'warn' | 'fail' | 'off' | null;
	node_count: number;
	recorded_at: string;
	started_at: string | null;
	finished_at: string | null;
	platform_id: string | null;
	slurm_job_id: string | null;
	image: string | null;
	image_sha256: string | null;
	nodes: InterconnectNode[];
}

/**
 * The Controller's constant preflight reason phrases, said in the page's language. The server
 * stores only these phrases (never free text); one this Console doesn't know stays as sent.
 */
const REASONS: Record<string, () => string> = {
	'all applicable checks passed': m.interconnect_reason_all_passed,
	'disabled by the Platform': m.interconnect_reason_skipped_off,
	'CPU-only call': m.interconnect_reason_skipped_cpu_only,
	'preflight skipped': m.interconnect_reason_skipped_other,
	'no usable GPU is visible in the container': m.interconnect_reason_gpu_not_visible,
	'the NVIDIA driver library libcuda.so.1 is not available':
		m.interconnect_reason_gpu_driver_missing,
	'the CUDA driver reported an error': m.interconnect_reason_gpu_driver_error,
	'the GPUs visible to CUDA do not match the Slurm allocation':
		m.interconnect_reason_gpu_count_mismatch,
	'GPU model and driver details could not be read': m.interconnect_reason_gpu_details_unreadable,
	'some GPU details could not be read': m.interconnect_reason_gpu_details_partial,
	'uncorrected ECC errors are reported': m.interconnect_reason_ecc_uncorrected,
	'XID errors are recorded in the kernel log': m.interconnect_reason_xid_errors,
	'some NVLink links are inactive': m.interconnect_reason_nvlink_inactive,
	'nvidia_peermem is not loaded': m.interconnect_reason_peermem_missing,
	'no RDMA device is visible in the container': m.interconnect_reason_no_rdma,
	'the RDMA verbs library is unavailable': m.interconnect_reason_verbs_unavailable,
	'the RDMA verbs library lists no device': m.interconnect_reason_verbs_no_device,
	'no RDMA user verbs device is visible': m.interconnect_reason_no_uverbs,
	'HCA port states are unreadable': m.interconnect_reason_ports_unreadable,
	'no RDMA port is active': m.interconnect_reason_no_active_port,
	'the RDMA stack is incomplete': m.interconnect_reason_fabric_warn,
	'RDMA fabric check passed': m.interconnect_reason_rdma_passed,
	'one or more nodes did not report within the preflight time limit':
		m.interconnect_reason_nodes_missing_timeout,
	'one or more nodes did not report': m.interconnect_reason_nodes_missing,
	'the interconnect preflight could not finish': m.interconnect_reason_inconclusive_generic,
	'a required interconnect capability is unavailable': m.interconnect_reason_unsupported_generic,
	'the interconnect preflight reported a warning': m.interconnect_reason_warning_generic
};

/** A stored preflight reason in words; a phrase this Console doesn't know stays as sent. */
export function interconnectReason(reason: string): string {
	return Object.hasOwn(REASONS, reason) ? REASONS[reason]() : reason;
}

/** The status dot and colour: pass finished, warning amber, unsupported failed, else quiet. */
export function interconnectTone(status: string): StateTone {
	if (status === 'PASS') return 'finished';
	if (status === 'WARN') return 'preempting';
	if (status === 'UNSUPPORTED') return 'failed';
	return 'idle';
}

/** A GPU's models, then what the container sees beside the Slurm assignment. */
export function interconnectGpuLines(gpu: InterconnectGpu): [string, string] {
	const models = gpu.models.length ? gpu.models.join(' · ') : m.interconnect_not_recorded();
	const parts: string[] = [];
	if (gpu.count !== null) {
		parts.push(m.interconnect_gpu_count({ count: String(gpu.count) }));
	}
	if (gpu.visible === null) {
		parts.push(m.interconnect_gpu_unset());
	} else {
		parts.push(
			m.interconnect_gpu_visible({
				visible: gpu.visible.length ? gpu.visible.join(', ') : m.interconnect_none()
			})
		);
	}
	if (gpu.expected !== null) {
		parts.push(m.interconnect_gpu_assigned({ expected: String(gpu.expected) }));
	}
	if (gpu.requested !== null) {
		parts.push(m.interconnect_gpu_requested({ requested: String(gpu.requested) }));
	}
	return [models, parts.join(' · ')];
}

export function interconnectEccValue(ecc: InterconnectEcc): string {
	if (!ecc.readable) return m.interconnect_unreadable();
	if (ecc.uncorrected === null || ecc.corrected === null) return m.interconnect_not_recorded();
	return m.interconnect_ecc_value({
		uncorrected: String(ecc.uncorrected),
		corrected: String(ecc.corrected)
	});
}

export function interconnectXidValue(xid: InterconnectXid): string {
	if (!xid.readable) return m.interconnect_unreadable();
	if (xid.errors === null) return m.interconnect_not_recorded();
	const errors = m.interconnect_xid_value({ errors: String(xid.errors) });
	if (!xid.codes.length) return errors;
	return `${errors} · ${m.interconnect_xid_codes({ codes: xid.codes.join(', ') })}`;
}

export function interconnectNvlinkValue(nvlink: InterconnectNvlink): string {
	if (!nvlink.readable) return m.interconnect_unreadable();
	if (nvlink.active === null || nvlink.links === null) return m.interconnect_not_recorded();
	return m.interconnect_nvlink_value({
		active: String(nvlink.active),
		links: String(nvlink.links)
	});
}

export function interconnectPeermemValue(peermem: InterconnectPeermem): string {
	if (!peermem.readable || peermem.loaded === null) return m.interconnect_unreadable();
	return peermem.loaded ? m.interconnect_loaded() : m.interconnect_not_loaded();
}

export function interconnectDevicesValue(devices: string[]): string {
	return devices.length ? devices.join(', ') : m.interconnect_none();
}

export function interconnectVerbsValue(verbs: InterconnectVerbs): string {
	if (!verbs.loaded) return m.interconnect_not_loaded();
	return verbs.devices.length ? verbs.devices.join(', ') : m.interconnect_no_devices();
}

export function interconnectHcaLines(hcas: InterconnectHca[]): string[] {
	if (!hcas.length) return [m.interconnect_none()];
	return hcas.flatMap((hca) => {
		if (!hca.ports.length) return [m.interconnect_hca_no_ports({ name: hca.name })];
		return hca.ports.map((port) => {
			const details =
				[port.state, port.link_layer, port.rate]
					.filter((part): part is string => Boolean(part))
					.join(' · ') || m.interconnect_not_recorded();
			return m.interconnect_hca_port({ name: hca.name, port: port.port, details });
		});
	});
}

/** A communication library's name in words; an unknown key stays as the report names it. */
export function interconnectLibraryName(key: string): string {
	const names: Record<string, () => string> = {
		'libibverbs.so.1': m.interconnect_lib_verbs,
		'libnccl.so.2': m.interconnect_lib_nccl,
		'libucp.so.0': m.interconnect_lib_ucx,
		'libmpi.so.40': m.interconnect_lib_mpi
	};
	return Object.hasOwn(names, key) ? names[key]() : key;
}

export function interconnectLibraryValue(library: InterconnectLibrary): string {
	if (!library.loaded) return m.interconnect_not_loaded();
	return library.version || m.interconnect_loaded();
}

export function interconnectNcclEnv(env: Record<string, string>): string[] {
	const entries = Object.entries(env);
	if (!entries.length) return [m.interconnect_nccl_env_none()];
	return entries.map(([key, value]) => `${key}=${value}`);
}
