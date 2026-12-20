import json
import shlex

import pytest

from nest.slurm_options import (
    NATIVE_PROFILE,
    SlurmEntitlement,
    SlurmOptionError,
    SlurmOptions,
    SlurmProfile,
    requested_digest_options,
    resolve,
)

# Two contrasting Platform Profiles: a CPU-heavy site that binds to cores and keeps
# memory local, and a GPU site that pins distribution and lets callers set only
# memory binding.
CPU_SITE = SlurmProfile(
    "cpu-site",
    3,
    defaults=SlurmOptions.parse({"srun": {"cpu_bind": "cores", "mem_bind": "local"}}),
)
GPU_SITE = SlurmProfile(
    "gpu-site",
    7,
    defaults=SlurmOptions.parse(
        {"srun": {"distribution": "block:block", "gpu_bind": "none", "hint": "nomultithread"}}
    ),
    overridable=frozenset({"srun.mem_bind", "sbatch.qos"}),
)


def option(resolved, section, name):
    found = resolved.get(section, name)
    assert found is not None, (section, name)
    return found


def refused(code, value, **kwargs):
    with pytest.raises(SlurmOptionError) as caught:
        resolve(value, **kwargs)
    assert caught.value.code == code, caught.value
    return caught.value


# Default regression ------------------------------------------------------------


@pytest.mark.parametrize("distributed", [False, True])
@pytest.mark.parametrize("value", [None, {}, {"srun": {}}, {"sbatch": {}, "srun": {}}])
def test_no_options_under_native_profile_add_no_flags(value, distributed):
    resolved = resolve(value, distributed=distributed)

    assert resolved.sbatch_args() == ()
    assert resolved.srun_args() == ()
    assert resolved.record() == {
        "requested": {},
        "resolved": {},
        "profile": {"id": "native", "version": 0},
    }


def test_digest_of_a_request_without_options_is_unchanged():
    assert requested_digest_options(SlurmOptions.parse(None)) == {}
    assert requested_digest_options(SlurmOptions.parse({"srun": {}})) == {}


# Explicit overrides and argv ------------------------------------------------------


def test_explicit_step_options_lower_to_exact_srun_flags():
    resolved = resolve(
        {
            "srun": {
                "cpu_bind": "cores",
                "gpu_bind": "none",
                "distribution": "block:block",
                "mem_bind": "local",
            }
        },
        distributed=True,
    )

    assert resolved.srun_args() == (
        "--cpu-bind=cores",
        "--distribution=block:block",
        "--gpu-bind=none",
        "--mem-bind=local",
    )
    assert resolved.sbatch_args() == ()
    # The worker would splice these after its managed flags; each is one safe word.
    argv = [
        "srun",
        "--kill-on-bad-exit=1",
        "--ntasks-per-node=8",
        "--cpus-per-task=4",
        *resolved.srun_args(),
    ]
    assert shlex.split(shlex.join(argv)) == argv
    assert all(shlex.quote(arg) == arg for arg in resolved.srun_args())


def test_dash_spelling_is_accepted():
    resolved = resolve({"srun": {"cpu-bind": "threads"}}, distributed=True)

    assert resolved.srun_args() == ("--cpu-bind=threads",)
    assert resolved.requested.to_dict() == {"srun": {"cpu_bind": "threads"}}


def test_request_overrides_profile_and_records_origins():
    resolved = resolve({"srun": {"cpu_bind": "sockets"}}, distributed=True, profile=CPU_SITE)

    assert resolved.srun_args() == ("--cpu-bind=sockets", "--mem-bind=local")
    assert resolved.record() == {
        "requested": {"srun": {"cpu_bind": "sockets"}},
        "resolved": {
            "srun": {
                "cpu_bind": {"value": "sockets", "origin": "request"},
                "mem_bind": {"value": "local", "origin": "profile"},
            }
        },
        "profile": {"id": "cpu-site", "version": 3},
    }


def test_project_default_sits_between_request_and_profile():
    project = SlurmOptions.parse({"srun": {"mem_bind": "none", "cpu_bind": "threads"}})

    resolved = resolve(
        {"srun": {"cpu_bind": "cores"}}, distributed=True, profile=CPU_SITE, project=project
    )

    assert option(resolved, "srun", "cpu_bind").origin == "request"
    assert option(resolved, "srun", "mem_bind").value == "none"
    assert option(resolved, "srun", "mem_bind").origin == "project"


def test_two_contrasting_profiles_resolve_the_same_request_differently():
    cpu = resolve(None, distributed=True, profile=CPU_SITE)
    gpu = resolve(None, distributed=True, profile=GPU_SITE)

    assert cpu.srun_args() == ("--cpu-bind=cores", "--mem-bind=local")
    assert gpu.srun_args() == (
        "--distribution=block:block",
        "--gpu-bind=none",
        "--hint=nomultithread",
    )
    assert gpu.record()["profile"] == {"id": "gpu-site", "version": 7}


def test_record_json_is_canonical():
    first = resolve({"srun": {"mem_bind": "local", "cpu_bind": "cores"}}, distributed=True)
    second = resolve({"srun": {"cpu_bind": "cores", "mem_bind": "local"}}, distributed=True)

    assert first.record_json() == second.record_json()
    assert json.loads(first.record_json()) == first.record()


def test_digest_options_depend_only_on_the_request():
    request = {"srun": {"cpu_bind": "cores"}}

    assert requested_digest_options(SlurmOptions.parse(request)) == {"slurm": request}
    assert (
        resolve(request, distributed=True, profile=CPU_SITE).requested
        == resolve(request, distributed=True).requested
    )
    assert requested_digest_options(SlurmOptions.parse({"srun": {"cpu_bind": "threads"}})) != (
        requested_digest_options(SlurmOptions.parse(request))
    )


# Single-process calls ----------------------------------------------------------


def test_step_option_on_a_single_process_call_is_refused_not_dropped():
    error = refused("no_step", {"srun": {"cpu_bind": "cores"}}, distributed=False)

    assert error.option == "srun.cpu_bind"


def test_step_defaults_do_not_apply_to_a_single_process_call():
    project = SlurmOptions.parse({"srun": {"cpu_bind": "threads"}})

    resolved = resolve(None, distributed=False, profile=CPU_SITE, project=project)

    assert resolved.srun_args() == ()


# Unknown, unsupported, duplicate and unsafe ---------------------------------------


@pytest.mark.parametrize(
    ("value", "code"),
    [
        ({"salloc": {}}, "unknown"),
        ({"srun": {"cpu_freq": "high"}}, "unknown"),
        ({"sbatch": {"cpu_bind": "cores"}}, "unknown"),
        ({"srun": {"qos": "normal"}}, "unknown"),
        ({"srun": {"gpus_per_task": "1"}}, "unsupported"),
        # Allocation options are refused unless the profile lists them (native doesn't).
        ({"sbatch": {"exclusive": "true"}}, "not_permitted"),
        ({"sbatch": {"account": "chem"}}, "not_permitted"),
        ({"sbatch": {"partition": "gpu"}}, "portable"),
        ({"srun": {"partition": "gpu"}}, "portable"),
        ({"sbatch": {"gres": "gpu:8"}}, "unsupported"),
        ({"sbatch": {"gpus": "8"}}, "portable"),
        ({"sbatch": {"mem": "100G"}}, "portable"),
        ({"sbatch": {"time": "1:00:00"}}, "portable"),
        ({"sbatch": {"nodes": "2"}}, "portable"),
        ({"srun": {"cpus_per_task": "4"}}, "portable"),
        ({"sbatch": {"dependency": "afterok:1"}}, "managed"),
        ({"sbatch": {"requeue": "yes"}}, "managed"),
        ({"sbatch": {"output": "/tmp/x"}}, "managed"),
        ({"sbatch": {"chdir": "/"}}, "managed"),
        ({"srun": {"export": "ALL"}}, "managed"),
        ({"srun": {"ntasks_per_node": "1"}}, "managed"),
        ({"srun": {"kill_on_bad_exit": "0"}}, "managed"),
        ({"srun": {"cpu_bind": "cores", "cpu-bind": "threads"}}, "duplicate"),
        ({"srun": {"--cpu-bind": "cores"}}, "invalid"),
        ({"srun": {"cpu_bind=cores": "cores"}}, "invalid"),
        ({"srun": {"cpu_bind": 1}}, "invalid"),
        ({"srun": {"cpu_bind": None}}, "invalid"),
        ({"srun": {"cpu_bind": "Cores"}}, "invalid"),
        ({"srun": {"cpu_bind": "map_cpu:0,1"}}, "invalid"),
        ({"srun": ["cpu_bind"]}, "invalid"),
        (["srun"], "invalid"),
        ("--cpu-bind=cores", "invalid"),
    ],
)
def test_refused_options(value, code):
    refused(code, value, distributed=True)


@pytest.mark.parametrize(
    "value",
    [
        "cores; touch /tmp/pwned",
        "cores --export=ALL",
        "cores\n--chdir=/",
        "$(id)",
        "`id`",
        "none'",
        "",
    ],
)
def test_injection_attempts_are_refused(value):
    refused("invalid", {"srun": {"cpu_bind": value}}, distributed=True)
    refused("invalid", {"srun": {"distribution": value}}, distributed=True)


@pytest.mark.parametrize("value", ["normal; id", "-normal", "a b", "x" * 65, "q\x00"])
def test_unsafe_qos_names_are_refused(value):
    refused(
        "invalid",
        {"sbatch": {"qos": value}},
        distributed=True,
        profile=GPU_SITE,
        entitlement=SlurmEntitlement(qos=frozenset({value})),
    )


# Rank contract (#157) -------------------------------------------------------------


@pytest.mark.parametrize("value", ["closest", "single:1", "map_gpu:0,1", "per_task:1"])
def test_gpu_binding_that_narrows_visibility_is_refused(value):
    refused("invalid", {"srun": {"gpu_bind": value}}, distributed=True)


@pytest.mark.parametrize("value", ["cyclic", "cyclic:block", "fcyclic", "plane=4", "arbitrary"])
def test_distribution_that_reorders_ranks_across_nodes_is_refused(value):
    error = pytest.raises(
        SlurmOptionError, resolve, {"srun": {"distribution": value}}, distributed=True
    )

    assert error.value.code in ("incompatible", "invalid")


@pytest.mark.parametrize("value", ["block", "*", "block:cyclic", "block:block:fcyclic", "*:cyclic"])
def test_block_node_distribution_is_accepted(value):
    resolved = resolve({"srun": {"distribution": value}}, distributed=True)

    assert resolved.srun_args() == (f"--distribution={value}",)


# Conflicts between allocation and step settings -----------------------------------


def test_hint_and_cpu_bind_in_one_layer_conflict():
    refused("conflict", {"srun": {"cpu_bind": "cores", "hint": "compute_bound"}}, distributed=True)


def test_hint_and_cpu_bind_in_project_defaults_conflict():
    project = SlurmOptions.parse({"srun": {"cpu_bind": "cores", "hint": "multithread"}})

    refused("conflict", None, distributed=True, project=project)


def test_profile_with_conflicting_defaults_is_rejected():
    with pytest.raises(SlurmOptionError):
        SlurmProfile(
            "bad",
            1,
            defaults=SlurmOptions.parse({"srun": {"cpu_bind": "cores", "hint": "nomultithread"}}),
        )


def test_request_hint_supersedes_profile_cpu_bind():
    resolved = resolve({"srun": {"hint": "nomultithread"}}, distributed=True, profile=CPU_SITE)

    assert resolved.srun_args() == ("--hint=nomultithread", "--mem-bind=local")
    assert resolved.get("srun", "cpu_bind") is None


def test_request_cpu_bind_supersedes_profile_hint():
    profile = SlurmProfile(
        "hinted", 1, defaults=SlurmOptions.parse({"srun": {"hint": "nomultithread"}})
    )

    resolved = resolve({"srun": {"cpu_bind": "cores"}}, distributed=True, profile=profile)

    assert resolved.srun_args() == ("--cpu-bind=cores",)


def test_project_cpu_bind_supersedes_profile_hint():
    project = SlurmOptions.parse({"srun": {"cpu_bind": "threads"}})
    profile = SlurmProfile(
        "hinted", 1, defaults=SlurmOptions.parse({"srun": {"hint": "nomultithread"}})
    )

    resolved = resolve(None, distributed=True, profile=profile, project=project)

    assert resolved.srun_args() == ("--cpu-bind=threads",)
    assert option(resolved, "srun", "cpu_bind").origin == "project"


# Permission and entitlement --------------------------------------------------------


def test_option_the_profile_does_not_permit_is_refused():
    error = refused(
        "not_permitted", {"srun": {"cpu_bind": "cores"}}, distributed=True, profile=GPU_SITE
    )

    assert "gpu-site v7" in str(error)


def test_project_default_the_profile_does_not_permit_is_refused():
    project = SlurmOptions.parse({"srun": {"cpu_bind": "cores"}})

    refused("not_permitted", None, distributed=True, profile=GPU_SITE, project=project)


def test_qos_is_not_permitted_by_the_native_profile():
    refused(
        "not_permitted",
        {"sbatch": {"qos": "high"}},
        distributed=False,
        entitlement=SlurmEntitlement(qos=frozenset({"high"})),
    )


def test_qos_requires_a_platform_entitlement():
    refused("not_entitled", {"sbatch": {"qos": "high"}}, distributed=False, profile=GPU_SITE)
    refused(
        "not_entitled",
        {"sbatch": {"qos": "high"}},
        distributed=False,
        profile=GPU_SITE,
        entitlement=SlurmEntitlement(qos=frozenset({"normal"})),
    )


def test_entitled_qos_lowers_to_sbatch():
    resolved = resolve(
        {"sbatch": {"qos": "high"}},
        distributed=False,
        profile=GPU_SITE,
        entitlement=SlurmEntitlement(qos=frozenset({"high"})),
    )

    assert resolved.sbatch_args() == ("--qos=high",)
    assert resolved.srun_args() == ()
    assert option(resolved, "sbatch", "qos").origin == "request"


def test_project_default_qos_also_requires_an_entitlement():
    project = SlurmOptions.parse({"sbatch": {"qos": "high"}})

    refused("not_entitled", None, distributed=False, profile=GPU_SITE, project=project)


QOS_DEFAULT_SITE = SlurmProfile(
    "qos-site", 1, defaults=SlurmOptions.parse({"sbatch": {"qos": "high"}})
)


@pytest.mark.parametrize("distributed", [False, True])
def test_profile_default_qos_requires_an_entitlement(distributed):
    # A Platform default does not grant the QoS to every Project on the Platform.
    error = refused("not_entitled", None, distributed=distributed, profile=QOS_DEFAULT_SITE)

    assert "from the profile options" in str(error)
    refused(
        "not_entitled",
        None,
        distributed=distributed,
        profile=QOS_DEFAULT_SITE,
        entitlement=SlurmEntitlement(qos=frozenset({"normal"})),
    )


def test_entitled_profile_default_qos_lowers_to_sbatch():
    # The profile default need not be overridable, only granted.
    assert "sbatch.qos" not in QOS_DEFAULT_SITE.overridable
    resolved = resolve(
        None,
        distributed=False,
        profile=QOS_DEFAULT_SITE,
        entitlement=SlurmEntitlement(qos=frozenset({"high"})),
    )

    assert resolved.sbatch_args() == ("--qos=high",)
    assert option(resolved, "sbatch", "qos").origin == "profile"


# Profile validation ---------------------------------------------------------------


def test_native_profile_permits_every_step_option_and_no_allocation_option():
    assert NATIVE_PROFILE.overridable == {
        "srun.cpu_bind",
        "srun.gpu_bind",
        "srun.mem_bind",
        "srun.distribution",
        "srun.hint",
    }
    assert NATIVE_PROFILE.defaults == SlurmOptions()


@pytest.mark.parametrize(
    "kwargs",
    [
        {"id": "Bad id", "version": 1},
        {"id": "ok", "version": -1},
        {"id": "ok", "version": 1, "overridable": frozenset({"srun.export"})},
        {"id": "ok", "version": 1, "overridable": frozenset({"sbatch.exclusive"})},
    ],
)
def test_invalid_profiles_are_rejected(kwargs):
    with pytest.raises(ValueError):
        SlurmProfile(**kwargs)


def test_parse_is_idempotent_and_order_independent():
    first = SlurmOptions.parse({"srun": {"mem_bind": "local", "cpu_bind": "cores"}})

    assert SlurmOptions.parse(first) is first
    assert first == SlurmOptions.parse({"srun": {"cpu_bind": "cores", "mem_bind": "local"}})
    assert hash(first) == hash(SlurmOptions.parse(first.to_dict()))


# Direct construction is validated like a mapping -----------------------------------


@pytest.mark.parametrize(
    ("srun", "code"),
    [
        ((("cpu_bind", "map_cpu:0,1"),), "invalid"),
        ((("cpu_bind", "--export=ALL"),), "invalid"),
        ((("gpu_bind", "single:1"),), "invalid"),
        ((("distribution", "cyclic"),), "incompatible"),
        ((("cpu_freq", "high"),), "unknown"),
        ((("export", "ALL"),), "managed"),
        ((("cpu_bind", 1),), "invalid"),
        ((("cpu_bind", "cores"), ("cpu-bind", "threads")), "duplicate"),
        ((("cpu_bind", "cores"), ("cpu_bind", "cores")), "duplicate"),
        ((("cpu_bind",),), "invalid"),
        ("cpu_bind=cores", "invalid"),
        (((["cpu_bind"], "cores"),), "invalid"),
        (((1, "cores"),), "invalid"),
    ],
)
def test_direct_construction_is_validated(srun, code):
    with pytest.raises(SlurmOptionError) as caught:
        SlurmOptions(srun=srun)

    assert caught.value.code == code


def test_direct_construction_is_canonical():
    built = SlurmOptions(srun=(("mem_bind", "local"), ("cpu-bind", "cores")))

    assert built == SlurmOptions.parse({"srun": {"cpu_bind": "cores", "mem_bind": "local"}})
    assert built.srun == (("cpu_bind", "cores"), ("mem_bind", "local"))


@pytest.mark.parametrize(
    "layer",
    [
        lambda bad: {"requested": bad},
        lambda bad: {"requested": None, "project": bad},
        lambda bad: {"requested": None, "profile": SlurmProfile("x", 1, defaults=bad)},
    ],
)
@pytest.mark.parametrize(
    "srun",
    [
        (("cpu_bind", "map_cpu:0,1"),),
        (("distribution", "cyclic"),),
        (("gpu_bind", "single:1"),),
        (("cpu_freq", "high"),),
    ],
)
def test_no_layer_can_lower_an_unvetted_value(layer, srun):
    # The instance never exists, so none of request, project or profile can carry it.
    with pytest.raises(SlurmOptionError):
        kwargs = layer(SlurmOptions(srun=srun))
        resolve(kwargs.pop("requested"), distributed=True, **kwargs)


def test_project_mapping_is_validated_like_a_request():
    resolved = resolve(None, distributed=True, project={"srun": {"cpu_bind": "cores"}})

    assert resolved.srun_args() == ("--cpu-bind=cores",)
    assert resolved.record()["resolved"]["srun"]["cpu_bind"]["origin"] == "project"
    with pytest.raises(SlurmOptionError) as caught:
        resolve(None, distributed=True, project={"srun": {"cpu_bind": "--export=ALL"}})
    assert caught.value.code == "invalid"


def test_profile_defaults_must_be_slurm_options():
    with pytest.raises(SlurmOptionError) as caught:
        SlurmProfile("x", 1, defaults={"srun": {"gpu_bind": "single:1"}})  # ty: ignore[invalid-argument-type]

    assert caught.value.code == "invalid"


@pytest.mark.parametrize(
    "value", ["plane", "plane=4", "plane=4:block", "arbitrary", "fcyclic:block", "cyclic"]
)
def test_node_level_reordering_distributions_are_incompatible(value):
    error = refused("incompatible", {"srun": {"distribution": value}}, distributed=True)

    assert "blocks per node" in str(error)


@pytest.mark.parametrize("value", ["plane=x", "planes", "block:block:block:block", "block:plane"])
def test_malformed_distributions_are_invalid(value):
    refused("invalid", {"srun": {"distribution": value}}, distributed=True)


def test_account_refusal_names_no_nonexistent_parameter():
    error = refused("not_permitted", {"sbatch": {"account": "x"}}, distributed=False)

    assert "may not be set on this Platform" in str(error)
    assert "account=" not in str(error)


def test_partition_has_one_spelling():
    # #191: the partition is the portable `partition=` argument, never a second
    # spelling inside slurm=, so there is one resolution path.
    error = refused("portable", {"sbatch": {"partition": "16gpus"}}, distributed=False)

    assert "partition=" in str(error)
