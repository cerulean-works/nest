# GPU types

The operator's Platform capability inventory and how an explicit GPU type resolves
against it, as typed Slurm flags. See
[Explicit GPU types and runtime-compatible placement](../gpu-types) for the contract.

[[autodoc]] gpu_types.PlatformCapabilities

[[autodoc]] gpu_types.PartitionCapability

[[autodoc]] gpu_types.GpuOffer

[[autodoc]] gpu_types.RuntimeImage

[[autodoc]] gpu_types.GpuTypeEntitlement

[[autodoc]] gpu_types.resolve

[[autodoc]] gpu_types.GpuPlacement

[[autodoc]] gpu_types.check_build_compatible

[[autodoc]] gpu_types.parse_gpu_type

[[autodoc]] gpu_types.requested_digest_gpu_type

[[autodoc]] gpu_types.GpuTypeError
