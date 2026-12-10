# Structured Slurm options

Typed `sbatch` and `srun` options, their resolution against a Platform's Slurm
profile, and their lowering to command-line flags. See
[Structured Slurm options and process binding](../slurm-options) for the contract.

[[autodoc]] slurm_options.SlurmOptions

[[autodoc]] slurm_options.SlurmProfile

[[autodoc]] slurm_options.SlurmEntitlement

[[autodoc]] slurm_options.resolve

[[autodoc]] slurm_options.ResolvedSlurmOptions

[[autodoc]] slurm_options.ResolvedSlurmOption

[[autodoc]] slurm_options.requested_digest_options

[[autodoc]] slurm_options.is_step_flag

[[autodoc]] slurm_options.SlurmOptionError
