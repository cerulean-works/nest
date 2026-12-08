# Explicit GPU types

GPU type validation against a Platform's capability inventory, and its lowering to
`sbatch` flags. See
[Explicit GPU types and runtime-compatible placement](../gpu-types) for the contract.

[[autodoc]] gpu_types.resolve_gpu_type

[[autodoc]] gpu_types.ResolvedGpuType

[[autodoc]] gpu_types.PlatformCapabilities

[[autodoc]] gpu_types.PartitionCapability

[[autodoc]] gpu_types.GpuTypeEnforcement

[[autodoc]] gpu_types.RuntimeArtifact

[[autodoc]] gpu_types.GpuTypeEntitlement

[[autodoc]] gpu_types.parse_gpu_type

[[autodoc]] gpu_types.requested_digest_gpu_type

[[autodoc]] gpu_types.observed_gpu_type

[[autodoc]] gpu_types.GpuTypeError
