# Run where compute nodes have no network

Some HPC Platforms give their compute nodes no outbound network: a function there
cannot reach the Internet, a package index, a model hub or an experiment tracker.
This is usually deliberate site policy. Nest tells you when a Platform is like
this, and this page explains what works there and how to prepare your code.

## How you can tell

When your operator marks a Platform as having no compute network:

- The Console's *Connect* page and the page of every run on it say **"Compute
  nodes on this Platform have no internet access."**
- `nest platforms show <slug>` prints `network: none`, and `nest platforms list`
  marks the Platform `[no internet on compute nodes]`.
- The SDK warns once per session, when your first call there is admitted, with a
  `nest.compute_network.NoComputeNetworkWarning`. Filter it like any Python warning
  once you have read it:

  ```python
  import warnings
  from nest.compute_network import NoComputeNetworkWarning

  warnings.simplefilter("ignore", NoComputeNetworkWarning)
  ```

## What works and what doesn't

| Works | Fails |
| --- | --- |
| Your function's own code, sent by Nest | Downloading model weights or datasets at run time |
| Data, weights and caches already on the cluster's shared storage | `pip install`, `uv pip install` or `conda install` inside the function |
| Libraries in offline mode (below) | An experiment tracker in its default online mode |
| An environment whose packages are already in the deployment's cache | An environment build that must download packages |
| Writing results to the shared work directory or your own storage | Uploading results to a cloud bucket or an API from the function |

**Environment builds.** On such a Platform, Nest builds your project environment
(`uv sync`) with the network turned off, from packages already in the deployment's
cache. If that fails, the build stops at once instead of hanging, and your call
fails with:

```text
The environment build failed with the network disabled (a package missing from the deployment's uv cache is the usual cause, not the only one; the build log has uv's error): this Platform's compute nodes have no network; see https://docs.cerulean.works/nest/main/guide/offline-compute
```

A missing package is the usual reason, but an invalid lockfile, a
`requires-python` that excludes the runtime image's Python or a failing build
backend fail the same way: read uv's error in the build log.

Ask your operator which environments are available there; building any
environment on such a Platform is planned. A call that sends no environment (no
`pyproject.toml` and `uv.lock`) uses the runtime image's packages and needs no
build.

**Network errors.** When your function raises a network error there (such as
`requests.exceptions.ConnectionError`, `urllib3.exceptions.MaxRetryError`,
`socket.gaierror` or `huggingface_hub`'s `LocalEntryNotFoundError`), the run page
and the `RemoteExecutionError` from a blocking call add a hint saying the compute
nodes have no internet access. Nest decides this from the type of the exception
your function raised, not from its message or output.

## Pre-stage data and model weights

Put everything your function reads on the cluster's shared storage before you
run, from a machine that has the network (your workstation, or a node the site
allows to download), and read it from there:

```python
import nest

WEIGHTS = "/shared/project/models/my-model"  # a path your site gives you


@nest.remote(gpu=1)
def evaluate(split: str) -> float:
    from transformers import AutoModelForCausalLM, AutoTokenizer

    tokenizer = AutoTokenizer.from_pretrained(WEIGHTS, local_files_only=True)
    model = AutoModelForCausalLM.from_pretrained(WEIGHTS, local_files_only=True)
    ...
```

Copy files with the tools your site supports for its shared storage (for example
`rsync` or `scp` to a login or transfer node). Use the same paths every time, so a
retry finds the same files.

## Use offline modes

Many libraries try the network first even when a local copy exists. Turn that off
inside the function, before the library is imported:

```python
import os

import nest


@nest.remote(gpu=1)
def train() -> None:
    os.environ["HF_HUB_OFFLINE"] = "1"  # Hugging Face Hub: local cache only
    os.environ["HF_DATASETS_OFFLINE"] = "1"  # Hugging Face Datasets
    os.environ["TRANSFORMERS_OFFLINE"] = "1"  # older Transformers releases
    os.environ["HF_HOME"] = "/shared/project/hf-cache"  # the pre-staged cache
    os.environ["WANDB_MODE"] = "offline"  # Weights & Biases: log to local files
    os.environ["WANDB_DIR"] = "/shared/project/wandb"
    os.environ["MLFLOW_TRACKING_URI"] = "file:/shared/project/mlruns"  # MLflow: local store

    import transformers  # noqa: F401  (imported after the settings above)

    ...
```

Check your libraries' own documentation for their offline settings; the names
above are the common ones.

## Sync results afterwards

Write results, checkpoints and tracker files to shared storage, then upload them
from a machine with the network once the run has finished:

```bash
# Weights & Biases: upload the offline runs
wandb sync /shared/project/wandb/offline-run-*

# Copy results back to your workstation
rsync -av <login-node>:/shared/project/results/ ./results/
```

Return small results (metrics, paths) from the function itself: Nest brings the
return value back to your Python process.

## For operators

Mark a Platform with `NEST_PLATFORM_<ID>_COMPUTE_NETWORK=none`; see
[Compute nodes without a network](configuration#compute-nodes-without-a-network)
and [Register HPC Platforms](platforms#compute-nodes-without-a-network).
