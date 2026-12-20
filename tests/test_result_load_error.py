"""A remote result that cannot be loaded in the client's Python (#320)."""

import pickle

import cloudpickle
import pytest

from nest.client import _decode_remote_result
from nest.errors import RemoteExecutionError, ResultLoadError


def test_a_missing_module_names_it_and_the_local_load_step():
    data = b"\x80\x04cnest_missing_320.version\nTorchVersion\n."
    with pytest.raises(ResultLoadError) as raised:
        _decode_remote_result(data)
    error = raised.value
    assert error.module == "nest_missing_320"
    assert isinstance(error.__cause__, ModuleNotFoundError)
    assert str(error) == (
        "The remote call succeeded, but its result could not be loaded in this Python "
        "(ModuleNotFoundError: No module named 'nest_missing_320'). The result refers to "
        "the module 'nest_missing_320', which this Python cannot import: return plain "
        "Python types (str, int, float, list, dict) from the remote function, or install "
        "the trusted distribution that provides 'nest_missing_320' here (its name may "
        "differ from the module's), at the version the remote environment uses."
    )


def test_a_missing_submodule_suggests_its_package():
    error = ResultLoadError(ModuleNotFoundError("No module named 'pkg.sub'", name="pkg.sub"))
    assert error.module == "pkg.sub"
    assert "provides 'pkg' here" in str(error)


@pytest.mark.parametrize(
    "data",
    [
        b"\x80\x04",  # truncated
        b"\x80\x04cpickle\nNoSuchName_320\n.",  # a name the installed module lacks
    ],
    ids=["truncated", "missing-attribute"],
)
def test_any_unpickling_error_is_a_local_load_error(data):
    with pytest.raises(ResultLoadError) as raised:
        _decode_remote_result(data)
    error = raised.value
    assert error.module is None
    assert isinstance(error.__cause__, (pickle.UnpicklingError, EOFError, AttributeError))
    assert str(error).startswith("The remote call succeeded, but its result could not be loaded")
    assert "install the trusted distributions its result refers to here" in str(error)


def test_values_and_remote_errors_are_unchanged():
    assert _decode_remote_result(cloudpickle.dumps({"version": "2.5.1"})) == {"version": "2.5.1"}
    record = {
        "__nest_remote_error_v1__": True,
        "type": "builtins.ValueError",
        "message": "boom",
        "traceback": "Traceback\n",
    }
    with pytest.raises(RemoteExecutionError):
        _decode_remote_result(cloudpickle.dumps(record))
