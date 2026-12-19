# SPDX-License-Identifier: AGPL-3.0-only
"""Unit tests for multi-format depot export (`depot_export`, MCP_SPEC.md §8)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from maacp.daemon.services import DepotServiceProtocol
from maacp.depot import DepotExporter, export_depot
from maacp.errors import ErrorCode, MaacpError
from maacp.gamedata.items import ItemEntry, ItemIndex
from maacp.paths import Paths
from maacp.store.refs import RefStore


def _sample_item_index() -> ItemIndex:
    return ItemIndex(
        [
            ItemEntry(item_id="30012", name="固源岩", classify_type="MATERIAL", sort_id=100),
            ItemEntry(item_id="30022", name="糖", classify_type="MATERIAL", sort_id=101),
            ItemEntry(item_id="30062", name="装置", classify_type="MATERIAL", sort_id=102),
        ]
    )


def _seed_depot(ref_store: RefStore, *, device_uuid: str = "dev-uuid-1") -> str:
    record = ref_store.put(
        "depot",
        {
            "device_uuid": device_uuid,
            "ts": "2026-12-19T08:00:00Z",
            "items": {"30012": 123, "30022": 45, "30062": 7},
        },
        device_uuid=device_uuid,
        meta={"instance_id": "mumu-16384"},
    )
    return record.ref


def test_depot_exporter_satisfies_protocol(ref_store: RefStore, maacp_paths: Paths) -> None:
    exporter = DepotExporter(ref_store, paths=maacp_paths)
    assert isinstance(exporter, DepotServiceProtocol)


def test_export_all_formats_arkplanner_lolicon_penguin_raw_json_csv(
    ref_store: RefStore,
    maacp_paths: Paths,
) -> None:
    depot_ref = _seed_depot(ref_store)
    item_idx = _sample_item_index()
    exporter = DepotExporter(ref_store, paths=maacp_paths, item_index=item_idx)

    # 1. arkplanner
    r_ap = exporter.export("latest", fmt="arkplanner")
    assert r_ap["ok"] is True
    assert r_ap["format"] == "arkplanner"
    assert r_ap["item_kinds"] == 3
    assert r_ap["content"] == {
        "@type": "@penguin-statistics/depot",
        "items": [
            {"id": "30012", "have": 123, "name": "固源岩"},
            {"id": "30022", "have": 45, "name": "糖"},
            {"id": "30062", "have": 7, "name": "装置"},
        ],
    }

    # 2. lolicon
    r_lo = exporter.export(depot_ref, fmt="lolicon")
    assert r_lo["format"] == "lolicon"
    assert r_lo["content"] == {"30012": 123, "30022": 45, "30062": 7}

    # 3. penguin
    r_pg = exporter.export("latest:mumu-16384", fmt="penguin")
    assert r_pg["format"] == "penguin"
    assert r_pg["content"]["@type"] == "@penguin-statistics/depot"
    assert len(r_pg["content"]["items"]) == 3

    # 4. raw
    r_raw = exporter.export("latest:dev-uuid-1", fmt="raw")
    assert r_raw["format"] == "raw"
    assert r_raw["content"] == {
        "device_uuid": "dev-uuid-1",
        "ts": "2026-12-19T08:00:00Z",
        "items": {"30012": 123, "30022": 45, "30062": 7},
    }

    # 5. json
    r_json = exporter.export("latest", fmt="json")
    assert r_json["format"] == "json"
    assert r_json["content"]["items"][0] == {"id": "30012", "name": "固源岩", "count": 123}

    # 6. csv
    r_csv = exporter.export("latest", fmt="csv")
    assert r_csv["format"] == "csv"
    lines = r_csv["content"].splitlines()
    assert lines[0] == "item_id,name,count"
    assert "30012,固源岩,123" in lines


def test_export_file_output_and_auto_spill_over_inline_limit(
    ref_store: RefStore,
    maacp_paths: Paths,
) -> None:
    _seed_depot(ref_store)
    item_idx = _sample_item_index()

    # Explicit output="file"
    res_file = export_depot(
        ref_store, "latest", fmt="arkplanner", output="file", paths=maacp_paths, item_index=item_idx
    )
    assert "path" in res_file
    assert "content" not in res_file
    out_file = Path(res_file["path"])
    assert out_file.is_file()
    loaded = json.loads(out_file.read_text(encoding="utf-8"))
    assert loaded["@type"] == "@penguin-statistics/depot"

    # Auto-spill when payload exceeds inline_max_bytes
    tiny_exporter = DepotExporter(
        ref_store, paths=maacp_paths, item_index=item_idx, inline_max_bytes=20
    )
    res_spill = tiny_exporter.export("latest", fmt="lolicon", output="inline")
    assert "path" in res_spill
    assert "content" not in res_spill
    assert Path(res_spill["path"]).is_file()


def test_export_errors_for_missing_ref_and_invalid_format(
    ref_store: RefStore,
    maacp_paths: Paths,
) -> None:
    exporter = DepotExporter(ref_store, paths=maacp_paths)

    with pytest.raises(MaacpError) as exc_missing:
        exporter.export("latest", fmt="arkplanner")
    assert exc_missing.value.code == ErrorCode.REF_NOT_FOUND

    _seed_depot(ref_store)
    with pytest.raises(MaacpError) as exc_fmt:
        exporter.export("latest", fmt="xml")
    assert exc_fmt.value.code == ErrorCode.SCHEMA_INVALID

    with pytest.raises(MaacpError) as exc_out:
        exporter.export("latest", fmt="raw", output="stream")
    assert exc_out.value.code == ErrorCode.SCHEMA_INVALID
