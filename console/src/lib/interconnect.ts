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
	/** Constant API-safe phrase kept for callers that need the stored text. */
	reason: string;
	/** Closed reason code used to choose localized Console text. */
	reason_code?: string | null;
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
	/** Constant API-safe phrase kept for callers that need the stored text. */
	reason: string;
	/** Closed reason code used to choose localized Console text. */
	reason_code?: string | null;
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
 * The Controller's closed preflight reason codes, said in the page's language. The server's
 * stored English phrase is never shown; an unknown code gets a generic localized sentence.
 */
const REASONS: Record<string, () => string> = {
	all_passed: m.interconnect_reason_all_passed,
	skipped_off: m.interconnect_reason_skipped_off,
	skipped_cpu_only: m.interconnect_reason_skipped_cpu_only,
	skipped_other: m.interconnect_reason_skipped_other,
	gpu_not_visible: m.interconnect_reason_gpu_not_visible,
	gpu_driver_missing: m.interconnect_reason_gpu_driver_missing,
	gpu_driver_error: m.interconnect_reason_gpu_driver_error,
	gpu_count_mismatch: m.interconnect_reason_gpu_count_mismatch,
	gpu_details_unreadable: m.interconnect_reason_gpu_details_unreadable,
	gpu_details_partial: m.interconnect_reason_gpu_details_partial,
	ecc_uncorrected: m.interconnect_reason_ecc_uncorrected,
	xid_errors: m.interconnect_reason_xid_errors,
	nvlink_inactive: m.interconnect_reason_nvlink_inactive,
	peermem_missing: m.interconnect_reason_peermem_missing,
	no_rdma: m.interconnect_reason_no_rdma,
	verbs_unavailable: m.interconnect_reason_verbs_unavailable,
	verbs_no_device: m.interconnect_reason_verbs_no_device,
	no_uverbs: m.interconnect_reason_no_uverbs,
	ports_unreadable: m.interconnect_reason_ports_unreadable,
	no_active_port: m.interconnect_reason_no_active_port,
	fabric_warn: m.interconnect_reason_fabric_warn,
	rdma_passed: m.interconnect_reason_rdma_passed,
	nodes_missing_timeout: m.interconnect_reason_nodes_missing_timeout,
	nodes_missing: m.interconnect_reason_nodes_missing,
	inconclusive_generic: m.interconnect_reason_inconclusive_generic,
	unsupported_generic: m.interconnect_reason_unsupported_generic,
	warning_generic: m.interconnect_reason_warning_generic
};

/** A reason code in the page's language; an unknown code gets a generic localized sentence. */
export function interconnectReason(code: string | null | undefined): string {
	return code && Object.hasOwn(REASONS, code) ? REASONS[code]() : m.interconnect_reason_unknown();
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
