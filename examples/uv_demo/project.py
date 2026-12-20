import nest
from nest.client import discover_source


@nest.remote(gpu=1, cpu=4)
def compute(x):
    """
    Returns twice the input value.

    Args:
        x (`int`): Value to double in this example.

    Returns:
        `int`: Twice `x`.
    """
    return x * 2


if __name__ == "__main__":
    # Remote calls send the source root's pyproject.toml and uv.lock: here, this directory.
    found = discover_source(compute.func, compute.source)
    print("Source root: ", found.root if found else None)
    print("Resources: ", compute.resources)
    print("Result: ", compute.local(21))

    assert found is not None
    assert (found.root / "pyproject.toml").is_file()
    assert (found.root / "uv.lock").is_file()
