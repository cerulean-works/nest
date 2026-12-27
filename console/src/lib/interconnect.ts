/**
 * An attempt's stored interconnect preflight report, as the execution detail API sends it
 * (`interconnect.InterconnectPreflightReport`, migration 0056). Values are already validated and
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
	/** How many retained text values were dropped because they did not fit their field's format. */
	dropped_values: number;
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
	gpu_scope_unattributed: m.interconnect_reason_gpu_scope_unattributed,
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
	"ECC and NVLink are information only because the GPUs on the node cannot be told apart from this job's GPUs":
		'gpu_scope_unattributed',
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

/** A non-negative integer, `null`, or `undefined` when it is neither. */
const nullableCount = (value: unknown): number | null | undefined =>
	value === null ? null : isCount(value) ? value : undefined;

// The retained-text formats from `interconnect.TEXT_FORMATS`: values that do not fit
// are dropped from the parsed report (and counted), never rendered.
// eslint-disable-next-line no-control-regex -- control characters are rejected
const CONTROL = /[\u0000-\u001f\u007f]/;
const NAME = /^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$/;
const VERSION = /^[0-9]{1,6}(?:\.[0-9]{1,6}){0,3}$/;
const RATE = /^[0-9]{1,4}(?:\.[0-9]{1,2})? Gb\/sec \([0-9]{1,2}X(?: [A-Za-z0-9_.+-]{1,24})?\)$/;
const GPU_MODEL = /^[A-Za-z0-9][A-Za-z0-9 ()._+-]{0,127}$/;
const PORT = /^[0-9]{1,3}$/;
const PCI = /^(?:PCI:)?(?:[0-9A-Fa-f]{4,8}:)?[0-9A-Fa-f]{2}:[0-9A-Fa-f]{2}\.[0-9]$/;
const MIG_GPU =
	/^MIG-GPU-[0-9A-Fa-f]{8}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{12}\/[0-9]{1,3}\/[0-9]{1,3}$/;
const PLATFORM = /^[a-z0-9_-]{1,64}$/;
const SLURM = /^[0-9]{1,20}$/;
const SHA = /^[0-9A-Fa-f]{64}$/;
const NCCL = /^NCCL_[A-Za-z0-9_]{1,59}$/;
const REASON_CODE = /^[a-z][a-z0-9_]{0,63}$/;
const TIME = /^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?(?:Z|[+-]\d{2}:\d{2})$/;
const PORT_STATES = new Set(['NOP', 'DOWN', 'INIT', 'ARMED', 'ACTIVE', 'ACTIVE_DEFER']);
// i18n-ignore: link_layer values from the report format table, not display text
const LINK_LAYERS = new Set(['InfiniBand', 'Ethernet', 'Unspecified']);
const CHECK_NAMES = new Set([
	'gpu_visibility',
	'gpu_details',
	'ecc',
	'xid',
	'nvlink',
	'peermem',
	'fabric'
]);
const LIBRARY_NAMES = new Set(['libibverbs.so.1', 'libnccl.so.2', 'libucp.so.0', 'libmpi.so.40']);

interface Drops {
	count: number;
}

const drop = (drops: Drops) => {
	drops.count += 1;
};

const matches = (value: string, pattern: RegExp): boolean =>
	!CONTROL.test(value) && pattern.test(value);

const validName = (value: string) => matches(value, NAME);
const validVersion = (value: string) => matches(value, VERSION);
const validRate = (value: string) => matches(value, RATE);
const validGpuModel = (value: string) => matches(value, GPU_MODEL);
const validPort = (value: string) => matches(value, PORT);
const validVisible = (value: string) =>
	matches(value, NAME) || matches(value, PCI) || matches(value, MIG_GPU);
const validTime = (value: string) => matches(value, TIME);
const validPlatform = (value: string) => matches(value, PLATFORM);
const validSlurm = (value: string) => matches(value, SLURM);
const validSha = (value: string) => matches(value, SHA);
const validReasonCode = (value: string) => matches(value, REASON_CODE);

function cleanOptionalString(
	value: unknown,
	valid: (value: string) => boolean,
	drops: Drops
): string | null | undefined {
	if (value === null) return null;
	if (typeof value !== 'string') return undefined;
	if (!valid(value)) {
		drop(drops);
		return null;
	}
	return value;
}

function cleanStringList(
	value: unknown,
	valid: (value: string) => boolean,
	drops: Drops
): string[] | null {
	if (!Array.isArray(value)) return null;
	const out: string[] = [];
	for (const item of value) {
		if (typeof item !== 'string') return null;
		if (!valid(item)) {
			drop(drops);
			continue;
		}
		out.push(item);
	}
	return out;
}

/** An optional closed reason code: missing or null both become null. */
const reasonCode = (value: unknown, drops: Drops): string | null | undefined => {
	if (value === undefined || value === null) return null;
	if (typeof value !== 'string') return undefined;
	if (!validReasonCode(value)) {
		drop(drops);
		return null;
	}
	return value;
};

/**
 * A stored reason code; when it is missing or null, the closed code for the constant phrase.
 * An unknown non-null code stays as it is (and is shown generically), never replaced by a
 * lookup of the phrase.
 */
function resolvedReasonCode(
	code: unknown,
	phrase: string,
	drops: Drops
): string | null | undefined {
	const parsed = reasonCode(code, drops);
	if (parsed === undefined || parsed !== null) return parsed;
	return Object.hasOwn(REASON_CODES, phrase) ? REASON_CODES[phrase] : null;
}

/** Keep a stored reason phrase only when it is one of the Controller's constant phrases. */
function cleanReason(value: string, drops: Drops): string {
	if (Object.hasOwn(REASON_CODES, value)) return value;
	drop(drops);
	return '';
}

const INTERCONNECT_STATUSES = new Set<string>([
	'PASS',
	'WARN',
	'UNSUPPORTED',
	'INCONCLUSIVE',
	'SKIPPED'
]);

const NODE_STATUSES = new Set<string>(['PASS', 'WARN', 'UNSUPPORTED', 'INCONCLUSIVE']);

function parsePort(value: unknown, drops: Drops): InterconnectPort | null {
	if (!isRecord(value) || typeof value.port !== 'string') return null;
	const port = validPort(value.port);
	const state = cleanOptionalString(value.state, (candidate) => PORT_STATES.has(candidate), drops);
	const link_layer = cleanOptionalString(
		value.link_layer,
		(candidate) => LINK_LAYERS.has(candidate),
		drops
	);
	const rate = cleanOptionalString(value.rate, validRate, drops);
	if (state === undefined || link_layer === undefined || rate === undefined) return null;
	if (!port) {
		drop(drops);
		return null;
	}
	return { port: value.port, state, link_layer, rate };
}

function parseHca(value: unknown, drops: Drops): InterconnectHca | null {
	if (!isRecord(value) || typeof value.name !== 'string' || !Array.isArray(value.ports))
		return null;
	const name = validName(value.name);
	const ports: InterconnectPort[] = [];
	for (const item of value.ports) {
		const port = parsePort(item, drops);
		if (port) ports.push(port);
	}
	if (!name) {
		drop(drops);
		return null;
	}
	return { name: value.name, ports };
}

function parseGpu(value: unknown, drops: Drops): InterconnectGpu | null {
	if (!isRecord(value)) return null;
	const requested = nullableCount(value.requested);
	const expected = nullableCount(value.expected);
	const count = nullableCount(value.count);
	const driver = cleanOptionalString(value.driver, validVersion, drops);
	const cuda = cleanOptionalString(value.cuda, validVersion, drops);
	const visible =
		value.visible === null ? null : cleanStringList(value.visible, validVisible, drops);
	const models = cleanStringList(value.models, validGpuModel, drops);
	const names = cleanStringList(value.names, validGpuModel, drops);
	if (
		requested === undefined ||
		expected === undefined ||
		count === undefined ||
		driver === undefined ||
		cuda === undefined ||
		visible === undefined ||
		!models ||
		!names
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
		models,
		names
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

function parseVerbs(value: unknown, drops: Drops): InterconnectVerbs | null {
	if (!isRecord(value) || typeof value.loaded !== 'boolean') return null;
	const devices = cleanStringList(value.devices, validName, drops);
	if (!devices) return null;
	return { loaded: value.loaded, devices };
}

function parseLibraries(value: unknown, drops: Drops): Record<string, InterconnectLibrary> | null {
	if (!isRecord(value)) return null;
	const libraries: Record<string, InterconnectLibrary> = {};
	for (const [name, entry] of Object.entries(value)) {
		if (!LIBRARY_NAMES.has(name)) {
			drop(drops);
			continue;
		}
		if (!isRecord(entry) || typeof entry.loaded !== 'boolean') return null;
		const library: InterconnectLibrary = { loaded: entry.loaded };
		if (entry.version !== undefined) {
			if (entry.version === null) {
				library.version = null;
			} else if (typeof entry.version === 'string') {
				if (validVersion(entry.version)) library.version = entry.version;
				else {
					drop(drops);
					library.version = null;
				}
			} else return null;
		}
		if (entry.providers !== undefined) {
			const providers = cleanStringList(entry.providers, validName, drops);
			if (!providers) return null;
			library.providers = providers;
		}
		libraries[name] = library;
	}
	return libraries;
}

function parseChecks(value: unknown, drops: Drops): Record<string, string> | null {
	if (!isRecord(value)) return null;
	const checks: Record<string, string> = {};
	for (const [name, status] of Object.entries(value)) {
		if (typeof status !== 'string') return null;
		const nameOk = CHECK_NAMES.has(name);
		const statusOk = NODE_STATUSES.has(status);
		if (!nameOk) drop(drops);
		if (!statusOk) drop(drops);
		if (nameOk && statusOk) checks[name] = status;
	}
	return checks;
}

function parseNcclEnv(value: unknown, drops: Drops): string[] | null {
	if (!Array.isArray(value) || value.length > 64) return null;
	const out: string[] = [];
	for (const name of value) {
		if (typeof name !== 'string') return null;
		if (!matches(name, NCCL)) {
			drop(drops);
			continue;
		}
		out.push(name);
	}
	return out;
}

function parseNode(value: unknown, drops: Drops): InterconnectNode | null {
	if (!isRecord(value)) return null;
	if (!isCount(value.node) || typeof value.status !== 'string' || !NODE_STATUSES.has(value.status))
		return null;
	if (typeof value.reason !== 'string') return null;
	const reason = cleanReason(value.reason, drops);
	const code = resolvedReasonCode(value.reason_code, value.reason, drops);
	const started_at = cleanOptionalString(value.started_at, validTime, drops);
	const finished_at = cleanOptionalString(value.finished_at, validTime, drops);
	const node_gpus = nullableCount(value.node_gpus);
	const devices = cleanStringList(value.devices, validName, drops);
	if (
		code === undefined ||
		started_at === undefined ||
		finished_at === undefined ||
		node_gpus === undefined ||
		!devices ||
		!Array.isArray(value.hcas)
	) {
		return null;
	}
	const hcas: InterconnectHca[] = [];
	for (const item of value.hcas) {
		const hca = parseHca(item, drops);
		if (hca) hcas.push(hca);
	}
	const verbs = parseVerbs(value.verbs, drops);
	const gpu = parseGpu(value.gpu, drops);
	const ecc = parseEcc(value.ecc);
	const xid = parseXid(value.xid);
	const nvlink = parseNvlink(value.nvlink);
	const peermem = parsePeermem(value.peermem);
	const checks = parseChecks(value.checks, drops);
	const libraries = parseLibraries(value.libraries, drops);
	const nccl_env = parseNcclEnv(value.nccl_env, drops);
	if (!verbs || !gpu || !ecc || !xid || !nvlink || !peermem || !checks || !libraries || !nccl_env)
		return null;
	return {
		node: value.node,
		status: value.status as InterconnectNodeStatus,
		reason,
		reason_code: code,
		started_at,
		finished_at,
		devices,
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
 * Values that do not fit their retained-text format are dropped and counted in
 * `dropped_values`; extra fields are left out, so the API can grow and legacy sensitive
 * fields never reach the page.
 */
export function parseInterconnectReport(value: unknown): InterconnectReport | null {
	if (!isRecord(value)) return null;
	if (typeof value.status !== 'string' || !INTERCONNECT_STATUSES.has(value.status)) return null;
	if (typeof value.reason !== 'string') return null;
	const drops: Drops = { count: isCount(value.dropped_values) ? value.dropped_values : 0 };
	const reason = cleanReason(value.reason, drops);
	const code = resolvedReasonCode(value.reason_code, value.reason, drops);
	const mode =
		value.mode === undefined || value.mode === null
			? null
			: typeof value.mode === 'string' && ['warn', 'fail', 'off'].includes(value.mode)
				? (value.mode as 'warn' | 'fail' | 'off')
				: typeof value.mode === 'string'
					? (drop(drops), null)
					: undefined;
	const node_count = isCount(value.node_count) ? value.node_count : undefined;
	const recorded_at =
		typeof value.recorded_at !== 'string'
			? undefined
			: validTime(value.recorded_at)
				? value.recorded_at
				: (drop(drops), '');
	if (
		code === undefined ||
		mode === undefined ||
		node_count === undefined ||
		recorded_at === undefined ||
		!Array.isArray(value.nodes) ||
		value.nodes.length > 256
	) {
		return null;
	}
	const started_at = cleanOptionalString(value.started_at, validTime, drops);
	const finished_at = cleanOptionalString(value.finished_at, validTime, drops);
	const platform_id = cleanOptionalString(value.platform_id, validPlatform, drops);
	const slurm_job_id = cleanOptionalString(value.slurm_job_id, validSlurm, drops);
	const image_sha256 = cleanOptionalString(value.image_sha256, validSha, drops);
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
		const node = parseNode(item, drops);
		if (!node) return null;
		nodes.push(node);
	}
	return {
		status: value.status as InterconnectStatus,
		reason,
		reason_code: code,
		mode,
		node_count,
		recorded_at,
		started_at,
		finished_at,
		platform_id,
		slurm_job_id,
		image_sha256,
		nodes,
		dropped_values: drops.count
	};
}
