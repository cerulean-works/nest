# Partition discovery

Read-only Slurm partition discovery and GPU-type-aware candidate selection for
opt-in automatic placement (E09). This is the first, library-only slice:
`@nest.remote(partition="auto")` is not accepted yet, and nothing here submits a
job. Integration into the SDK, protocol, admission and submission follows the
canonical per-call partition and GPU type contract (#191, #192, #166). Automatic
placement on a real site needs separately approved site acceptance.

[[autodoc]] partition_discovery.discover

[[autodoc]] partition_discovery.select_placement

[[autodoc]] partition_discovery.confirm_placement

[[autodoc]] partition_discovery.PlacementRequest

[[autodoc]] partition_discovery.PlatformInventory

[[autodoc]] partition_discovery.PartitionCapability

[[autodoc]] partition_discovery.GpuTypeCapability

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
