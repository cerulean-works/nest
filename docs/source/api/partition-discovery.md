# Partition discovery

Read-only Slurm partition discovery and GPU-type-aware candidate selection for
opt-in automatic placement (E09). This is the first, library-only slice: the SDK
accepts `partition="auto"` (and `nest partitions use auto`, `NEST_PARTITION=auto`)
but refuses to send it until a Controller lists the `partition_auto` capability,
which none does yet (see [Select a Slurm partition](../partitions#automatic-placement-auto)),
and nothing here submits a job. Candidates come only from the Platform's verified capability inventory,
[`gpu_types.PlatformCapabilities`](gpu-types), the same inventory fixed GPU type
selection uses. Integration into the SDK, protocol, admission and submission
follows the canonical per-call partition contract (#191, #166). Automatic
placement on a real site needs separately approved site acceptance.

[[autodoc]] partition_discovery.discover

[[autodoc]] partition_discovery.select_placement

[[autodoc]] partition_discovery.confirm_placement

[[autodoc]] partition_discovery.PlacementRequest

[[autodoc]] partition_discovery.PartitionObservation

[[autodoc]] partition_discovery.PartitionState

[[autodoc]] partition_discovery.NodeGroup

[[autodoc]] partition_discovery.PlacementDecision

[[autodoc]] partition_discovery.Candidate

[[autodoc]] partition_discovery.Exclusion

[[autodoc]] partition_discovery.build_observation

[[autodoc]] partition_discovery.parse_gres

[[autodoc]] partition_discovery.parse_sinfo

[[autodoc]] partition_discovery.parse_scontrol_partitions

[[autodoc]] partition_discovery.PlacementRefusedError

[[autodoc]] partition_discovery.DiscoveryUnavailableError
