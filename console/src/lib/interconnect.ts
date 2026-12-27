/**
 * An attempt's stored interconnect preflight report, as the execution detail API sends it
 * (`interconnect.InterconnectPreflightReport`, migration 0054). Values are already validated and
 * bounded by the Controller; these helpers shape-check what the page reads and say it plainly.
 * Reports identify nodes by number only and `NCCL_*` variables by name only.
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

export interface InterconnectLibrary {
	loaded: boolean;
	version?: string | null;
	providers?: string[];
}

export interface InterconnectNode {
	node: number;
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
	node_gpus: number | null;
	gpu: InterconnectGpu;
	ecc: InterconnectEcc;
	xid: InterconnectXid;
	nvlink: InterconnectNvlink;
	peermem: InterconnectPeermem;
	checks: Record<string, string>;
	libraries: Record<string, InterconnectLibrary>;
	/** The names of the `NCCL_*` variables set for the ranks, never their values. */
	nccl_env: string[];
}

export interface InterconnectReport {
	status: InterconnectStatus;
	/** Constant API-safe phrase kept for callers that need the stored text. */
	reason: string;
	/** Closed reason code used to choose localized Console text; filled from the phrase if absent. */
	reason_code?: string | null;
	mode: 'warn' | 'fail' | 'off' | null;
	node_count: number;
	recorded_at: string;
	started_at: string | null;
	finished_at: string | null;
	platform_id: string | null;
	slurm_job_id: string | null;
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

/**
 * Constant API-safe reason phrases, matching `interconnect.REASON_PHRASES` on the Controller.
 * Used only to find a closed code for a stored report that carries the phrase but no code (a
 * report stored before codes were recorded); an unknown phrase never reaches the page. The
 * Platform route sends the closed `reason_code` directly.
 */
const REASON_CODES: Record<string, string> = {
	'all applicable checks passed': 'all_passed',
	'disabled by the Platform': 'skipped_off',
	'CPU-only call': 'skipped_cpu_only',
	'preflight skipped': 'skipped_other',
	'no usable GPU is visible in the container': 'gpu_not_visible',
	'the NVIDIA driver library libcuda.so.1 is not available': 'gpu_driver_missing',
	'the CUDA driver reported an error': 'gpu_driver_error',
	'the GPUs visible to CUDA do not match the Slurm allocation': 'gpu_count_mismatch',
	'GPU model and driver details could not be read': 'gpu_details_unreadable',
	'some GPU details could not be read': 'gpu_details_partial',
	'uncorrected ECC errors are reported': 'ecc_uncorrected',
	'XID errors are recorded in the kernel log': 'xid_errors',
	'some NVLink links are inactive': 'nvlink_inactive',
	'nvidia_peermem is not loaded': 'peermem_missing',
	'no RDMA device is visible in the container': 'no_rdma',
	'the RDMA verbs library is unavailable': 'verbs_unavailable',
	'the RDMA verbs library lists no device': 'verbs_no_device',
	'no RDMA user verbs device is visible': 'no_uverbs',
	'HCA port states are unreadable': 'ports_unreadable',
	'no RDMA port is active': 'no_active_port',
	'the RDMA stack is incomplete': 'fabric_warn',
	'RDMA fabric check passed': 'rdma_passed',
	'one or more nodes did not report within the preflight time limit': 'nodes_missing_timeout',
	'one or more nodes did not report': 'nodes_missing',
	'the interconnect preflight could not finish': 'inconclusive_generic',
	'a required interconnect capability is unavailable': 'unsupported_generic',
	'the interconnect preflight reported a warning': 'warning_generic'
};

/** A reason code or constant phrase in the page's language; anything else gets a generic sentence. */
export function interconnectReason(value: string | null | undefined): string {
	if (!value) return m.interconnect_reason_unknown();
	if (Object.hasOwn(REASONS, value)) return REASONS[value]();
	if (Object.hasOwn(REASON_CODES, value)) return REASONS[REASON_CODES[value]]();
	return m.interconnect_reason_unknown();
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

export function interconnectNcclEnv(env: string[]): string[] {
	if (!env.length) return [m.interconnect_nccl_env_none()];
	return [...env];
}

const isRecord = (value: unknown): value is Record<string, unknown> =>
	typeof value === 'object' && value !== null && !Array.isArray(value);

const isCount = (value: unknown): value is number =>
	typeof value === 'number' && Number.isInteger(value) && value >= 0;

const isStringArray = (value: unknown): value is string[] =>
	Array.isArray(value) && value.every((item) => typeof item === 'string');

/** A required string, `null`, or `undefined` when it is neither. */
const nullableString = (value: unknown): string | null | undefined =>
	value === null || typeof value === 'string' ? value : undefined;

/** A non-negative integer, `null`, or `undefined` when it is neither. */
const nullableCount = (value: unknown): number | null | undefined =>
	value === null ? null : isCount(value) ? value : undefined;

/** An optional closed reason code: missing or null both become null. */
const reasonCode = (value: unknown): string | null | undefined =>
	value === undefined || value === null ? null : typeof value === 'string' ? value : undefined;

/**
 * A stored reason code; when it is missing or null, the closed code for the constant phrase.
 * An unknown non-null code stays as it is (and is shown generically), never replaced by a
 * lookup of the phrase.
 */
function resolvedReasonCode(code: unknown, phrase: string): string | null | undefined {
	const parsed = reasonCode(code);
	if (parsed === undefined || parsed !== null) return parsed;
	return Object.hasOwn(REASON_CODES, phrase) ? REASON_CODES[phrase] : null;
}

const INTERCONNECT_STATUSES = new Set<string>([
	'PASS',
	'WARN',
	'UNSUPPORTED',
	'INCONCLUSIVE',
	'SKIPPED'
]);

const NODE_STATUSES = new Set<string>(['PASS', 'WARN', 'UNSUPPORTED', 'INCONCLUSIVE']);

function parsePort(value: unknown): InterconnectPort | null {
	if (!isRecord(value) || typeof value.port !== 'string') return null;
	const state = nullableString(value.state);
	const link_layer = nullableString(value.link_layer);
	const rate = nullableString(value.rate);
	if (state === undefined || link_layer === undefined || rate === undefined) return null;
	return { port: value.port, state, link_layer, rate };
}

function parseHca(value: unknown): InterconnectHca | null {
	if (!isRecord(value) || typeof value.name !== 'string' || !Array.isArray(value.ports))
		return null;
	const ports: InterconnectPort[] = [];
	for (const item of value.ports) {
		const port = parsePort(item);
		if (!port) return null;
		ports.push(port);
	}
	return { name: value.name, ports };
}

function parseGpu(value: unknown): InterconnectGpu | null {
	if (!isRecord(value)) return null;
	const requested = nullableCount(value.requested);
	const expected = nullableCount(value.expected);
	const count = nullableCount(value.count);
	const driver = nullableString(value.driver);
	const cuda = nullableString(value.cuda);
	const visible =
		value.visible === null ? null : isStringArray(value.visible) ? [...value.visible] : undefined;
	if (
		requested === undefined ||
		expected === undefined ||
		count === undefined ||
		driver === undefined ||
		cuda === undefined ||
		visible === undefined ||
		!isStringArray(value.models) ||
		!isStringArray(value.names)
	) {
		return null;
	}
	return {
		requested,
		visible,
		expected,
		count,
		driver,
		cuda,
		models: [...value.models],
		names: [...value.names]
	};
}

function parseEcc(value: unknown): InterconnectEcc | null {
	if (!isRecord(value) || typeof value.readable !== 'boolean') return null;
	const uncorrected = nullableCount(value.uncorrected);
	const corrected = nullableCount(value.corrected);
	if (uncorrected === undefined || corrected === undefined) return null;
	return { readable: value.readable, uncorrected, corrected };
}

function parseXid(value: unknown): InterconnectXid | null {
	if (!isRecord(value) || typeof value.readable !== 'boolean') return null;
	const errors = nullableCount(value.errors);
	if (errors === undefined || !isNumberArray(value.codes)) return null;
	return { readable: value.readable, errors, codes: [...value.codes] };
}

function isNumberArray(value: unknown): value is number[] {
	return Array.isArray(value) && value.every((item) => isCount(item));
}

function parseNvlink(value: unknown): InterconnectNvlink | null {
	if (!isRecord(value) || typeof value.readable !== 'boolean') return null;
	const links = nullableCount(value.links);
	const active = nullableCount(value.active);
	if (links === undefined || active === undefined) return null;
	return { readable: value.readable, links, active };
}

function parsePeermem(value: unknown): InterconnectPeermem | null {
	if (!isRecord(value) || typeof value.readable !== 'boolean') return null;
	const loaded = value.loaded;
	if (loaded !== null && typeof loaded !== 'boolean') return null;
	return { readable: value.readable, loaded };
}

function parseVerbs(value: unknown): InterconnectVerbs | null {
	if (!isRecord(value) || typeof value.loaded !== 'boolean' || !isStringArray(value.devices))
		return null;
	return { loaded: value.loaded, devices: [...value.devices] };
}

function parseLibraries(value: unknown): Record<string, InterconnectLibrary> | null {
	if (!isRecord(value)) return null;
	const libraries: Record<string, InterconnectLibrary> = {};
	for (const [name, entry] of Object.entries(value)) {
		if (!isRecord(entry) || typeof entry.loaded !== 'boolean') return null;
		const library: InterconnectLibrary = { loaded: entry.loaded };
		if (entry.version !== undefined) {
			const version = nullableString(entry.version);
			if (version === undefined) return null;
			library.version = version;
		}
		if (entry.providers !== undefined) {
			if (!isStringArray(entry.providers)) return null;
			library.providers = [...entry.providers];
		}
		libraries[name] = library;
	}
	return libraries;
}

function parseChecks(value: unknown): Record<string, string> | null {
	if (!isRecord(value)) return null;
	const checks: Record<string, string> = {};
	for (const [name, status] of Object.entries(value)) {
		if (typeof status !== 'string') return null;
		checks[name] = status;
	}
	return checks;
}

function parseNcclEnv(value: unknown): string[] | null {
	if (!isStringArray(value) || value.length > 64) return null;
	if (!value.every((name) => name.startsWith('NCCL_') && name.length <= 64)) return null;
	return [...value];
}

function parseNode(value: unknown): InterconnectNode | null {
	if (!isRecord(value)) return null;
	if (!isCount(value.node) || typeof value.status !== 'string' || !NODE_STATUSES.has(value.status))
		return null;
	if (typeof value.reason !== 'string') return null;
	const code = resolvedReasonCode(value.reason_code, value.reason);
	const started_at = nullableString(value.started_at);
	const finished_at = nullableString(value.finished_at);
	const node_gpus = nullableCount(value.node_gpus);
	if (
		code === undefined ||
		started_at === undefined ||
		finished_at === undefined ||
		node_gpus === undefined ||
		!isStringArray(value.devices) ||
		!Array.isArray(value.hcas)
	) {
		return null;
	}
	const hcas: InterconnectHca[] = [];
	for (const item of value.hcas) {
		const hca = parseHca(item);
		if (!hca) return null;
		hcas.push(hca);
	}
	const verbs = parseVerbs(value.verbs);
	const gpu = parseGpu(value.gpu);
	const ecc = parseEcc(value.ecc);
	const xid = parseXid(value.xid);
	const nvlink = parseNvlink(value.nvlink);
	const peermem = parsePeermem(value.peermem);
	const checks = parseChecks(value.checks);
	const libraries = parseLibraries(value.libraries);
	const nccl_env = parseNcclEnv(value.nccl_env);
	if (!verbs || !gpu || !ecc || !xid || !nvlink || !peermem || !checks || !libraries || !nccl_env)
		return null;
	return {
		node: value.node,
		status: value.status as InterconnectNodeStatus,
		reason: value.reason,
		reason_code: code,
		started_at,
		finished_at,
		devices: [...value.devices],
		hcas,
		verbs,
		node_gpus,
		gpu,
		ecc,
		xid,
		nvlink,
		peermem,
		checks,
		libraries,
		nccl_env
	};
}

/**
 * Reads an interconnect preflight report's fields, or null when the answer is malformed.
 * Extra fields are left out, so the API can grow and legacy sensitive fields never reach the
 * page.
 */
export function parseInterconnectReport(value: unknown): InterconnectReport | null {
	if (!isRecord(value)) return null;
	if (typeof value.status !== 'string' || !INTERCONNECT_STATUSES.has(value.status)) return null;
	if (typeof value.reason !== 'string') return null;
	const code = resolvedReasonCode(value.reason_code, value.reason);
	const mode =
		value.mode === undefined || value.mode === null
			? null
			: value.mode === 'warn' || value.mode === 'fail' || value.mode === 'off'
				? value.mode
				: undefined;
	const node_count = isCount(value.node_count) ? value.node_count : undefined;
	if (
		code === undefined ||
		mode === undefined ||
		node_count === undefined ||
		typeof value.recorded_at !== 'string' ||
		!Array.isArray(value.nodes) ||
		value.nodes.length > 256
	) {
		return null;
	}
	const started_at = nullableString(value.started_at);
	const finished_at = nullableString(value.finished_at);
	const platform_id = nullableString(value.platform_id);
	const slurm_job_id = nullableString(value.slurm_job_id);
	const image_sha256 = nullableString(value.image_sha256);
	if (
		started_at === undefined ||
		finished_at === undefined ||
		platform_id === undefined ||
		slurm_job_id === undefined ||
		image_sha256 === undefined
	) {
		return null;
	}
	const nodes: InterconnectNode[] = [];
	for (const item of value.nodes) {
		const node = parseNode(item);
		if (!node) return null;
		nodes.push(node);
	}
	return {
		status: value.status as InterconnectStatus,
		reason: value.reason,
		reason_code: code,
		mode,
		node_count,
		recorded_at: value.recorded_at,
		started_at,
		finished_at,
		platform_id,
		slurm_job_id,
		image_sha256,
		nodes
	};
}
