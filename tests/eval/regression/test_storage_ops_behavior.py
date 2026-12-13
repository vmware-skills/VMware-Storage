"""Behavioral (mocked-pyVmomi) unit tests for the storage ops modules.

踩坑 #9: the ops modules previously had only static/AST conformance checks —
nothing exercised their actual branching. These tests drive the real ops code
against SimpleNamespace stand-ins for pyVmomi managed objects and assert
behavior: idempotency, validation, error paths, the #10 enable poll, the vSAN
missing-datastore path, and the datastore-browser query/path handling.
"""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest
from pyVmomi import vim
from vmware_policy import paginated

from vmware_storage.ops import datastore_browser as dsb
from vmware_storage.ops import inventory, iscsi_config, vsan

# ── helpers ────────────────────────────────────────────────────────────────


def _send_target(address: str, port: int) -> SimpleNamespace:
    return SimpleNamespace(address=address, port=port)


def _fake_hba(targets=None, device="vmhba64", iqn="iqn.1998-01.com.vmware:host"):
    """A software iSCSI HBA double that satisfies isinstance + isSoftwareBased."""
    hba = SimpleNamespace(
        device=device,
        iScsiName=iqn,
        isSoftwareBased=True,
        configuredSendTarget=list(targets or []),
    )
    # add_iscsi_target uses isinstance(hba, vim.host.InternetScsiHba); rather
    # than build a real pyVmomi object, patch _get_iscsi_hba directly in tests.
    return hba


def _fake_storage_system():
    calls: list[tuple] = []

    def _record(name):
        def _fn(**kwargs):
            calls.append((name, kwargs))

        return _fn

    ss = SimpleNamespace(
        calls=calls,
        UpdateSoftwareInternetScsiEnabled=_record("UpdateSoftwareInternetScsiEnabled"),
        AddInternetScsiSendTargets=_record("AddInternetScsiSendTargets"),
        RemoveInternetScsiSendTargets=_record("RemoveInternetScsiSendTargets"),
        RescanAllHba=_record("RescanAllHba"),
        RescanVmfs=_record("RescanVmfs"),
    )
    return ss


@pytest.fixture
def patch_host(monkeypatch):
    """Patch _require_host/_get_storage_system to return controllable doubles."""
    host = SimpleNamespace(name="esxi-01")
    ss = _fake_storage_system()
    monkeypatch.setattr(iscsi_config, "_require_host", lambda si, name: host)
    monkeypatch.setattr(iscsi_config, "_get_storage_system", lambda h: ss)
    return SimpleNamespace(host=host, ss=ss)


# ── iscsi_config: validation ───────────────────────────────────────────────


@pytest.mark.unit
def test_add_target_rejects_invalid_ip(patch_host, monkeypatch):
    monkeypatch.setattr(iscsi_config, "_get_iscsi_hba", lambda h: _fake_hba())
    with pytest.raises(iscsi_config.ISCSIError, match="Invalid IP address"):
        iscsi_config.add_iscsi_target(object(), "esxi-01", "not-an-ip")


@pytest.mark.unit
@pytest.mark.parametrize("bad_port", [0, 65536, -1, 99999])
def test_add_target_rejects_out_of_range_port(patch_host, monkeypatch, bad_port):
    monkeypatch.setattr(iscsi_config, "_get_iscsi_hba", lambda h: _fake_hba())
    with pytest.raises(iscsi_config.ISCSIError, match="Port must be 1-65535"):
        iscsi_config.add_iscsi_target(object(), "esxi-01", "10.0.0.1", port=bad_port)


# ── iscsi_config: duplicate-target idempotency ─────────────────────────────


@pytest.mark.unit
def test_add_target_is_idempotent_for_existing_target(patch_host, monkeypatch):
    hba = _fake_hba(targets=[_send_target("10.0.0.1", 3260)])
    monkeypatch.setattr(iscsi_config, "_get_iscsi_hba", lambda h: hba)

    msg = iscsi_config.add_iscsi_target(object(), "esxi-01", "10.0.0.1", port=3260)

    assert "already configured" in msg
    # idempotent path must NOT touch the storage system (no add / no rescan)
    assert patch_host.ss.calls == []


@pytest.mark.unit
def test_add_target_adds_and_rescans_when_new(patch_host, monkeypatch):
    hba = _fake_hba(targets=[_send_target("10.0.0.1", 3260)])
    monkeypatch.setattr(iscsi_config, "_get_iscsi_hba", lambda h: hba)

    msg = iscsi_config.add_iscsi_target(object(), "esxi-01", "10.0.0.2", port=3260)

    assert "added to host" in msg
    op_names = [c[0] for c in patch_host.ss.calls]
    assert op_names == ["AddInternetScsiSendTargets", "RescanAllHba", "RescanVmfs"]


# ── iscsi_config: disabled-HBA error path ──────────────────────────────────


@pytest.mark.unit
def test_add_target_errors_when_hba_disabled(patch_host, monkeypatch):
    monkeypatch.setattr(iscsi_config, "_get_iscsi_hba", lambda h: None)
    with pytest.raises(iscsi_config.ISCSIError, match="not enabled"):
        iscsi_config.add_iscsi_target(object(), "esxi-01", "10.0.0.1")


@pytest.mark.unit
def test_remove_target_errors_when_target_absent(patch_host, monkeypatch):
    hba = _fake_hba(targets=[_send_target("10.0.0.1", 3260)])
    monkeypatch.setattr(iscsi_config, "_get_iscsi_hba", lambda h: hba)
    with pytest.raises(iscsi_config.ISCSIError, match="not found"):
        iscsi_config.remove_iscsi_target(object(), "esxi-01", "10.0.0.9")


# ── iscsi_config: #10 — enable waits for the HBA to materialize ─────────────


@pytest.mark.unit
def test_enable_already_enabled_short_circuits(patch_host, monkeypatch):
    monkeypatch.setattr(iscsi_config, "_get_iscsi_hba", lambda h: _fake_hba())
    msg = iscsi_config.enable_software_iscsi(object(), "esxi-01")
    assert "already enabled" in msg
    assert patch_host.ss.calls == []


@pytest.mark.unit
def test_enable_polls_until_hba_appears(patch_host, monkeypatch):
    # HBA is absent for the first two probes, then materializes — enable must
    # poll rather than returning before the adapter is usable.
    materialized = _fake_hba()
    seq = [None, None, materialized]
    probes = {"n": 0}

    def fake_get(h):
        i = probes["n"]
        probes["n"] += 1
        return seq[i] if i < len(seq) else materialized

    monkeypatch.setattr(iscsi_config, "_get_iscsi_hba", fake_get)
    monkeypatch.setattr(iscsi_config.time, "sleep", lambda s: None)

    msg = iscsi_config.enable_software_iscsi(object(), "esxi-01")

    assert "enabled on host 'esxi-01'" in msg
    assert materialized.device in msg
    # the enable call fired, and we polled past the initial absences
    assert patch_host.ss.calls[0][0] == "UpdateSoftwareInternetScsiEnabled"
    assert probes["n"] >= 3


@pytest.mark.unit
def test_enable_reports_pending_when_hba_never_appears(patch_host, monkeypatch):
    # If the adapter never surfaces within the timeout, report "did not appear"
    # rather than raising — the enable was requested successfully.
    monkeypatch.setattr(iscsi_config, "_get_iscsi_hba", lambda h: None)
    monkeypatch.setattr(iscsi_config.time, "sleep", lambda s: None)
    monkeypatch.setattr(iscsi_config, "_HBA_POLL_TIMEOUT_SEC", 0.0)

    msg = iscsi_config.enable_software_iscsi(object(), "esxi-01")

    assert "did not appear" in msg
    assert patch_host.ss.calls[0][0] == "UpdateSoftwareInternetScsiEnabled"


@pytest.mark.unit
def test_wait_for_iscsi_hba_returns_none_on_timeout(monkeypatch):
    monkeypatch.setattr(iscsi_config.time, "sleep", lambda s: None)
    host = SimpleNamespace(config=SimpleNamespace(storageDevice=None))
    assert iscsi_config._wait_for_iscsi_hba(host, timeout=0.0) is None


# ── vsan: missing-datastore message path ───────────────────────────────────


@pytest.mark.unit
def test_vsan_capacity_missing_datastore_message(monkeypatch):
    fake_cluster = SimpleNamespace(
        configurationEx=SimpleNamespace(vsanConfigInfo=SimpleNamespace(enabled=True)),
        datastore=[
            SimpleNamespace(
                summary=SimpleNamespace(type="VMFS", capacity=1, freeSpace=1),
                name="local-ds",
            )
        ],
    )
    monkeypatch.setattr(vsan, "find_cluster_by_name", lambda si, name: fake_cluster)

    result = vsan.get_vsan_capacity(object(), "prod-cluster")

    assert result["vsan_enabled"] is True
    assert result["datastore_name"] is None
    assert all(result[k] is None for k in ("total_gb", "used_gb", "free_gb", "usage_pct"))
    assert "no vSAN datastore" in result["message"]


@pytest.mark.unit
def test_vsan_capacity_disabled_returns_not_enabled(monkeypatch):
    fake_cluster = SimpleNamespace(
        configurationEx=SimpleNamespace(vsanConfigInfo=SimpleNamespace(enabled=False)),
        datastore=[],
    )
    monkeypatch.setattr(vsan, "find_cluster_by_name", lambda si, name: fake_cluster)

    result = vsan.get_vsan_capacity(object(), "prod-cluster")

    assert result["vsan_enabled"] is False
    assert "not enabled" in result["message"]


# ── datastore_browser: generic FileQuery inclusion + path validation ───────


@pytest.mark.unit
def test_browse_datastore_includes_generic_and_specific_queries(monkeypatch):
    captured: dict = {}

    def fake_search(datastorePath, searchSpec):  # noqa: N803 — pyVmomi API names
        captured["spec"] = searchSpec
        captured["path"] = datastorePath
        return SimpleNamespace(
            info=SimpleNamespace(state=vim.TaskInfo.State.success, result=[], error=None)
        )

    fake_ds = SimpleNamespace(
        browser=SimpleNamespace(SearchDatastoreSubFolders_Task=fake_search)
    )
    monkeypatch.setattr(dsb, "find_datastore_by_name", lambda si, name: fake_ds)

    result = dsb.browse_datastore(object(), "ds1", path="images", pattern="*.ova")

    assert result["items"] == []
    assert captured["path"] == "[ds1] images"
    qtypes = {type(q) for q in captured["spec"].query}
    assert vim.host.DatastoreBrowser.Query in qtypes
    assert vim.host.DatastoreBrowser.IsoImageQuery in qtypes
    assert vim.host.DatastoreBrowser.VmDiskQuery in qtypes
    assert vim.host.DatastoreBrowser.FolderQuery in qtypes


@pytest.mark.unit
@pytest.mark.parametrize("bad_path", ["../escape", "/abs/path", "a/../b", "x\x00y"])
def test_browse_datastore_rejects_traversal_paths(monkeypatch, bad_path):
    fake_ds = SimpleNamespace(
        browser=SimpleNamespace(
            SearchDatastoreSubFolders_Task=lambda **k: pytest.fail(
                "must reject before issuing a browse task"
            )
        )
    )
    monkeypatch.setattr(dsb, "find_datastore_by_name", lambda si, name: fake_ds)

    with pytest.raises(ValueError, match="Invalid datastore path"):
        dsb.browse_datastore(object(), "ds1", path=bad_path)


@pytest.mark.unit
def test_browse_datastore_not_found_raises_with_hint(monkeypatch):
    monkeypatch.setattr(dsb, "find_datastore_by_name", lambda si, name: None)
    monkeypatch.setattr(
        dsb,
        "list_datastores",
        lambda si: paginated([{"name": "ds-1"}, {"name": "ds-2"}], total=2),
    )
    with pytest.raises(ValueError, match="not found"):
        dsb.browse_datastore(object(), "ds-x")


@pytest.mark.unit
def test_browse_datastore_parses_files(monkeypatch):
    file_a = SimpleNamespace(path="app.ova", fileSize=2 * 1024 * 1024, modification="2026-06-01")
    file_b = SimpleNamespace(path="boot.iso", fileSize=None, modification=None)
    folder = SimpleNamespace(folderPath="[ds1] images/", file=[file_a, file_b])

    def fake_search(datastorePath, searchSpec):  # noqa: N803
        return SimpleNamespace(
            info=SimpleNamespace(state=vim.TaskInfo.State.success, result=[folder], error=None)
        )

    fake_ds = SimpleNamespace(
        browser=SimpleNamespace(SearchDatastoreSubFolders_Task=fake_search)
    )
    monkeypatch.setattr(dsb, "find_datastore_by_name", lambda si, name: fake_ds)

    files = dsb.browse_datastore(object(), "ds1", path="images")["items"]

    assert [f["name"] for f in files] == ["app.ova", "boot.iso"]
    by_name = {f["name"]: f for f in files}
    assert by_name["app.ova"]["size_mb"] == 2.0
    assert by_name["boot.iso"]["size_mb"] == 0  # None fileSize → 0, no crash
    assert by_name["app.ova"]["ds_path"] == "[ds1] images/app.ova"


# ── inventory: envelopes, limits, empty results, read failures ─────────────

GB = 1024**3


def _ds_row(name, cap=0, free=0, ds_type="VMFS", accessible=True, url=""):
    return (
        SimpleNamespace(name=name),
        {
            "name": name,
            "summary.type": ds_type,
            "summary.capacity": cap,
            "summary.freeSpace": free,
            "summary.accessible": accessible,
            "summary.url": url,
        },
    )


@pytest.mark.unit
def test_list_datastores_limit_keeps_the_real_total_and_says_it_truncated(monkeypatch):
    rows = [
        _ds_row("ds-c", 10 * GB, 5 * GB),
        _ds_row("ds-a", 10 * GB, 5 * GB),
        _ds_row("ds-b", 10 * GB, 5 * GB),
    ]
    monkeypatch.setattr(inventory, "_collect", lambda si, types, paths: rows)

    result = inventory.list_datastores(object(), limit=2)

    assert [d["name"] for d in result["items"]] == ["ds-a", "ds-b"]
    assert result["returned"] == 2
    assert result["total"] == 3, "the PropertyCollector walk sees every datastore"
    assert result["truncated"] is True
    assert result["limit"] == 2
    assert "Showing 2 of 3" in result["hint"]


@pytest.mark.unit
def test_list_datastores_limit_larger_than_the_inventory_is_not_truncated(monkeypatch):
    monkeypatch.setattr(inventory, "_collect", lambda si, types, paths: [_ds_row("ds-a")])

    result = inventory.list_datastores(object(), limit=10)

    assert result["returned"] == 1
    assert result["total"] == 1
    assert result["truncated"] is False
    assert result["hint"] is None


@pytest.mark.unit
def test_list_datastores_empty_result_is_an_explicit_zero(monkeypatch):
    monkeypatch.setattr(inventory, "_collect", lambda si, types, paths: [])

    result = inventory.list_datastores(object())

    assert result["items"] == []
    assert result["returned"] == 0
    assert result["total"] == 0
    assert result["truncated"] is False


@pytest.mark.unit
def test_list_hosts_states_an_unread_connection_state_as_na(monkeypatch):
    rows = [(SimpleNamespace(name="esxi-01"), {"name": "esxi-01"})]
    monkeypatch.setattr(inventory, "_collect", lambda si, types, paths: rows)

    hosts = inventory.list_hosts(object())

    assert hosts == [{"name": "esxi-01", "connection_state": "N/A"}]


@pytest.mark.unit
def test_find_host_and_cluster_by_name_use_the_batched_reader(monkeypatch):
    host_obj = SimpleNamespace(name="esxi-01")
    cluster_obj = SimpleNamespace(name="prod-cluster")
    rows = {
        vim.HostSystem: [(host_obj, {"name": "esxi-01"})],
        vim.ClusterComputeResource: [(cluster_obj, {"name": "prod-cluster"})],
    }
    monkeypatch.setattr(inventory, "_collect", lambda si, types, paths: rows[types[0]])

    assert inventory.find_host_by_name(object(), "esxi-01") is host_obj
    assert inventory.find_cluster_by_name(object(), "prod-cluster") is cluster_obj
    assert inventory.find_host_by_name(object(), "missing") is None
    assert inventory.find_cluster_by_name(object(), "missing") is None


@pytest.mark.unit
def test_collect_destroys_the_container_view_when_the_read_fails(monkeypatch):
    class _RecordingStub:
        def __init__(self):
            self.calls: list[str] = []

        def InvokeMethod(self, mo, info, args):  # noqa: N802 — pyVmomi contract
            self.calls.append(info.name)
            return None

    stub = _RecordingStub()
    view = vim.view.ContainerView("cv-fake", stub)

    class _ExplodingPropertyCollector:
        def RetrievePropertiesEx(self, filter_specs, options):  # noqa: N802
            raise RuntimeError("property collector unavailable")

    content = SimpleNamespace(
        rootFolder=object(),
        viewManager=SimpleNamespace(CreateContainerView=lambda *a: view),
        propertyCollector=_ExplodingPropertyCollector(),
    )
    si = SimpleNamespace(RetrieveContent=lambda: content)

    with pytest.raises(RuntimeError, match="property collector unavailable"):
        inventory._collect(si, [vim.Datastore], ["name"])

    assert stub.calls == ["Destroy"], "the server-side view must not leak on a read failure"


@pytest.mark.unit
def test_not_found_hint_suggests_the_closest_name():
    hint = inventory.not_found_hint("datastore11", ["datastore1", "datastore1 (1)"])

    assert hint == " Did you mean 'datastore1'?"


@pytest.mark.unit
def test_not_found_hint_truncates_a_long_candidate_list():
    names = [f"ds-{i:02d}" for i in range(12)]

    hint = inventory.not_found_hint("zzz", names)

    assert "ds-09" in hint
    assert "ds-10" not in hint
    assert "(2 more)" in hint


@pytest.mark.unit
def test_not_found_hint_is_empty_when_there_is_nothing_to_offer():
    assert inventory.not_found_hint("zzz", []) == ""


# ── iscsi_config: status, remove, rescan and their error translations ──────

IQN = "iqn.1998-01.com.vmware:host"


def _real_iscsi_hba(*, device="vmhba64", software=True, iqn=IQN, targets=()):
    """A real pyVmomi InternetScsiHba so the isinstance check is exercised."""
    return vim.host.InternetScsiHba(
        device=device,
        isSoftwareBased=software,
        iScsiName=iqn,
        configuredSendTarget=[
            vim.host.InternetScsiHba.SendTarget(address=a, port=p) for a, p in targets
        ],
    )


def _iscsi_host(hbas, *, storage_system=None, name="esxi-01", state="connected"):
    return SimpleNamespace(
        name=name,
        config=SimpleNamespace(storageDevice=SimpleNamespace(hostBusAdapter=list(hbas))),
        configManager=SimpleNamespace(storageSystem=storage_system),
        runtime=SimpleNamespace(connectionState=state),
    )


@pytest.mark.unit
def test_get_iscsi_status_reports_targets_and_strips_control_characters(monkeypatch):
    hba = _real_iscsi_hba(
        iqn=f"{IQN}\x07evil",
        targets=[("10.0.0.1", 3260), ("10.0.0.2", 3261)],
    )
    monkeypatch.setattr(iscsi_config, "_require_host", lambda si, name: _iscsi_host([hba]))

    out = iscsi_config.get_iscsi_status(object(), "esxi-01")

    assert out["enabled"] is True
    assert out["hba_device"] == "vmhba64"
    assert out["iqn"] == f"{IQN}evil"
    assert out["send_targets"] == [
        {"address": "10.0.0.1", "port": 3260},
        {"address": "10.0.0.2", "port": 3261},
    ]


@pytest.mark.unit
def test_get_iscsi_status_ignores_a_non_software_iscsi_hba(monkeypatch):
    hardware = _real_iscsi_hba(device="vmhba32", software=False, iqn="iqn.hardware")
    software = _real_iscsi_hba(device="vmhba64", targets=[("10.0.0.1", 3260)])
    monkeypatch.setattr(
        iscsi_config, "_require_host", lambda si, name: _iscsi_host([hardware, software])
    )

    out = iscsi_config.get_iscsi_status(object(), "esxi-01")

    assert out["enabled"] is True
    assert out["hba_device"] == "vmhba64"


@pytest.mark.unit
def test_get_iscsi_status_on_a_reachable_host_with_no_adapter_is_disabled(monkeypatch):
    monkeypatch.setattr(iscsi_config, "_require_host", lambda si, name: _iscsi_host([]))

    out = iscsi_config.get_iscsi_status(object(), "esxi-01")

    assert out == {
        "host": "esxi-01",
        "enabled": False,
        "hba_device": None,
        "iqn": None,
        "send_targets": [],
    }


@pytest.mark.unit
def test_remove_target_removes_and_rescans(monkeypatch):
    ss = _fake_storage_system()
    hba = _real_iscsi_hba(targets=[("10.0.0.1", 3260)])
    monkeypatch.setattr(
        iscsi_config,
        "_require_host",
        lambda si, name: _iscsi_host([hba], storage_system=ss),
    )

    msg = iscsi_config.remove_iscsi_target(object(), "esxi-01", "10.0.0.1")

    assert "removed from host 'esxi-01'" in msg
    assert [c[0] for c in ss.calls] == [
        "RemoveInternetScsiSendTargets",
        "RescanAllHba",
        "RescanVmfs",
    ]


@pytest.mark.unit
def test_rescan_storage_calls_both_rescan_apis(monkeypatch):
    ss = _fake_storage_system()
    monkeypatch.setattr(
        iscsi_config,
        "_require_host",
        lambda si, name: _iscsi_host([], storage_system=ss),
    )

    msg = iscsi_config.rescan_storage(object(), "esxi-01")

    assert msg == "Storage rescan completed on host 'esxi-01'."
    assert [c[0] for c in ss.calls] == ["RescanAllHba", "RescanVmfs"]


@pytest.mark.unit
def test_add_target_translates_a_missing_storage_manager(monkeypatch):
    host = _iscsi_host([_real_iscsi_hba()], storage_system=None, state="notResponding")
    monkeypatch.setattr(iscsi_config, "_require_host", lambda si, name: host)

    with pytest.raises(
        iscsi_config.ISCSIError, match="Storage system manager not available"
    ) as exc:
        iscsi_config.add_iscsi_target(object(), "esxi-01", "10.0.0.1")

    message = str(exc.value)
    assert "esxi-01" in message
    assert "list_esxi_hosts" in message, "the remedy must name the next command"


@pytest.mark.unit
def test_remove_target_without_an_adapter_teaches_instead_of_indexing(monkeypatch):
    monkeypatch.setattr(iscsi_config, "_require_host", lambda si, name: _iscsi_host([]))

    with pytest.raises(iscsi_config.ISCSIError, match="has no send targets to remove"):
        iscsi_config.remove_iscsi_target(object(), "esxi-01", "10.0.0.1")


@pytest.mark.unit
def test_host_lookup_teaches_with_candidate_names(monkeypatch):
    monkeypatch.setattr(iscsi_config, "find_host_by_name", lambda si, name: None)
    monkeypatch.setattr(iscsi_config, "list_hosts", lambda si: [{"name": "esxi-01"}])

    with pytest.raises(iscsi_config.HostNotFoundError) as exc:
        iscsi_config.get_iscsi_status(object(), "esxi-1")

    message = str(exc.value)
    assert "Did you mean 'esxi-01'?" in message
    assert "vmware-monitor's list_esxi_hosts" in message


# ── vsan: cluster lookup, health gaps and host survey ───────────────────────


@pytest.mark.unit
def test_cluster_lookup_teaches_with_candidate_names(monkeypatch):
    monkeypatch.setattr(vsan, "find_cluster_by_name", lambda si, name: None)
    monkeypatch.setattr(
        vsan,
        "_collect",
        lambda si, types, paths: [(object(), {"name": "vsan-cluster"})],
    )

    with pytest.raises(vsan.ClusterNotFoundError) as exc:
        vsan.get_vsan_capacity(object(), "vsan-clustr")

    message = str(exc.value)
    assert "Did you mean 'vsan-cluster'?" in message
    assert "vmware-monitor's list_all_clusters" in message


@pytest.mark.unit
def test_health_summary_without_overall_health_is_not_a_verdict(monkeypatch):
    cluster = SimpleNamespace(
        host=[],
        datastore=[],
        configurationEx=SimpleNamespace(vsanConfigInfo=SimpleNamespace(enabled=True)),
    )
    monkeypatch.setattr(vsan, "_require_cluster", lambda si, name: cluster)
    monkeypatch.setattr(
        "vmware_storage.ops.vsan_sdk.managed_object",
        lambda si, key: SimpleNamespace(
            QueryClusterHealthSummary=lambda **kwargs: SimpleNamespace(
                overallHealth=None, groups=None, timestamp=None
            )
        ),
    )

    out = vsan.get_vsan_health(object(), "vsan-cl")

    assert out["overall_health"] is None
    assert out["health_queried"] is False
    assert "no overallHealth field" in out["health_not_queried_reason"]
    assert "NOT queried" in out["message"]


@pytest.mark.unit
def test_health_records_a_host_that_exposes_no_vsan_system(monkeypatch):
    host = SimpleNamespace(
        name="esx-gone",
        runtime=SimpleNamespace(connectionState="notResponding"),
        configManager=SimpleNamespace(vsanSystem=None),
    )
    cluster = SimpleNamespace(
        host=[host],
        datastore=[],
        configurationEx=SimpleNamespace(vsanConfigInfo=SimpleNamespace(enabled=True)),
    )
    monkeypatch.setattr(vsan, "_require_cluster", lambda si, name: cluster)
    monkeypatch.setattr(
        vsan,
        "_query_cluster_health",
        lambda si, cluster: vsan._ClusterHealth(queried=True, overall="green"),
    )

    out = vsan.get_vsan_health(object(), "vsan-cl")

    assert out["hosts_read"] == 0
    assert out["hosts_not_read"] == [
        {
            "host": "esx-gone",
            "reason": "host exposes no vsanSystem (connectionState=notResponding)",
        }
    ]
    assert out["disk_groups_complete"] is False
    assert "esx-gone" in out["message"]


@pytest.mark.unit
def test_health_group_names_are_sanitized_and_a_missing_timestamp_is_null(monkeypatch):
    cluster = SimpleNamespace(
        host=[],
        datastore=[],
        configurationEx=SimpleNamespace(vsanConfigInfo=SimpleNamespace(enabled=True)),
    )
    monkeypatch.setattr(vsan, "_require_cluster", lambda si, name: cluster)
    summary = SimpleNamespace(
        overallHealth="green",
        groups=[
            SimpleNamespace(
                groupId="group-1",
                groupName="Net\x01work",
                groupHealth="green",
            )
        ],
        timestamp=None,
    )
    monkeypatch.setattr(
        "vmware_storage.ops.vsan_sdk.managed_object",
        lambda si, key: SimpleNamespace(QueryClusterHealthSummary=lambda **kwargs: summary),
    )

    out = vsan.get_vsan_health(object(), "vsan-cl")

    assert out["health_queried"] is True
    assert out["health_checked_at"] is None
    assert list(out["test_groups"]) == [
        {"group_id": "group-1", "group_name": "Network", "group_health": "green"}
    ]


# ── datastore_browser: task failure, timeout, path joins, cache notes ──────


@pytest.mark.unit
def test_wait_for_task_times_out_with_a_narrower_query(monkeypatch):
    task = SimpleNamespace(
        info=SimpleNamespace(state=vim.TaskInfo.State.running, result=None, error=None)
    )
    times = iter([0.0, 301.0])
    monkeypatch.setattr(dsb.time, "time", lambda: next(times))
    monkeypatch.setattr(dsb.time, "sleep", lambda seconds: None)

    with pytest.raises(TimeoutError) as exc:
        dsb._wait_for_task(task, timeout=300)

    message = str(exc.value)
    assert "narrower sub-path" in message
    assert "do not just retry" in message


@pytest.mark.unit
def test_wait_for_task_caps_the_vcenter_fault_text(monkeypatch):
    fault = SimpleNamespace(msg="x" * 200)
    task = SimpleNamespace(
        info=SimpleNamespace(state=vim.TaskInfo.State.error, result=None, error=fault)
    )

    with pytest.raises(dsb.DatastoreBrowseError) as exc:
        dsb._wait_for_task(task)

    message = str(exc.value)
    assert "x" * 120 in message
    assert "x" * 121 not in message, "the remedy must survive the MCP 300-char cap"
    assert "list_all_datastores" in message


@pytest.mark.unit
@pytest.mark.parametrize(
    ("folder", "expected"),
    [
        ("[ds1]", "[ds1] app.ova"),
        ("[ds1] ", "[ds1] app.ova"),
        ("[ds1] images", "[ds1] images/app.ova"),
        ("[ds1] images/", "[ds1] images/app.ova"),
    ],
)
def test_join_ds_path_handles_both_api_shapes(folder, expected):
    assert dsb._join_ds_path(folder, "app.ova") == expected


@pytest.mark.unit
def test_scan_images_reports_a_cache_write_failure_without_failing_the_scan(monkeypatch):
    def fake_browse(si, ds_name, path="", pattern="*"):
        return paginated(
            [{"name": f"image{pattern.lstrip('*.')}", "ds_path": f"[{ds_name}] {pattern}"}],
            total=1,
        )

    def boom(*args, **kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(dsb, "browse_datastore", fake_browse)
    monkeypatch.setattr(dsb, "_record_scan", boom)

    out = dsb.scan_images(object(), "ds1")

    assert out["returned"] == 4
    assert out["total"] == 4
    assert out["truncated"] is False
    assert "OSError" in out["cache_note"]
    assert "disk full" not in out["cache_note"], "an OSError's text is not ours to forward"


@pytest.mark.unit
def test_scan_images_keeps_the_authored_cache_error_message(monkeypatch):
    def fake_browse(si, ds_name, path="", pattern="*"):
        return paginated([], total=0)

    def refuse(*args, **kwargs):
        raise dsb.DatastoreBrowseError(
            "The local image cache is unreadable. Delete it and re-scan."
        )

    monkeypatch.setattr(dsb, "browse_datastore", fake_browse)
    monkeypatch.setattr(dsb, "_record_scan", refuse)

    out = dsb.scan_images(object(), "ds1")

    assert out["items"] == []
    assert "The local image cache is unreadable" in out["cache_note"]


@pytest.mark.unit
@pytest.mark.parametrize(
    "images",
    [
        [1],
        [{"datastore": "ds1"}],
        [{"datastore": "ds1", "name": 7}],
        [{"datastore": 2, "name": "x.iso"}],
    ],
    ids=["not-an-object", "missing-name", "name-not-str", "datastore-not-str"],
)
def test_list_images_refuses_a_corrupt_cache_row_with_the_way_out(tmp_path, monkeypatch, images):
    cache = tmp_path / "image_registry.json"
    cache.write_text(json.dumps({"images": images, "last_scan": None}), encoding="utf-8")
    monkeypatch.setattr(dsb, "IMAGE_REGISTRY_FILE", cache)

    with pytest.raises(dsb.DatastoreBrowseError) as exc:
        dsb.list_images()

    message = str(exc.value)
    assert "unreadable" in message
    assert "Delete it and run scan_datastore_images again" in message


@pytest.mark.unit
def test_scan_images_turns_a_corrupt_cache_row_into_a_cache_note(tmp_path, monkeypatch):
    cache = tmp_path / "image_registry.json"
    cache.write_text(
        json.dumps({"images": [{"datastore": "ds1"}], "last_scan": None}),
        encoding="utf-8",
    )
    monkeypatch.setattr(dsb, "IMAGE_REGISTRY_FILE", cache)

    def fake_browse(si, ds_name, path="", pattern="*"):
        return paginated([], total=0)

    monkeypatch.setattr(dsb, "browse_datastore", fake_browse)

    out = dsb.scan_images(object(), "ds1")

    assert out["items"] == []
    assert "could not be updated" in out["cache_note"]
    assert "is unreadable" in out["cache_note"]
    assert "not show these images" in out["cache_note"]
