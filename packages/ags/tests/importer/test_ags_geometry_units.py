#  Copyright © 2026 Bentley Systems, Incorporated
#  Licensed under the Apache License, Version 2.0 (the "License");
#  you may not use this file except in compliance with the License.
#  You may obtain a copy of the License at
#      http://www.apache.org/licenses/LICENSE-2.0
#  Unless required by applicable law or agreed to in writing, software
#  distributed under the License is distributed on an "AS IS" BASIS,
#  WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
#  See the License for the specific language governing permissions and
#  limitations under the License.

import csv
from math import degrees
from pathlib import Path

import pytest

from evo.data_converters.ags import AgsDiagnostic, AgsParsingError, AgsSource, convert_ags
from evo.data_converters.ags.common import AgsContext, AgsFileInvalidException
from evo.data_converters.ags.importer import create_from_parsed_ags
from evo.data_converters.common import EvoWorkspaceMetadata
from evo.objects.typed import DownholeCollectionData


def with_units(source: str, destination: Path, **units: str) -> Path:
    """Copy a fixture, changing only the specified headings' UNIT entries and listing them in the UNIT group."""
    with Path(source).open(newline="") as src, destination.open("w", newline="") as dst:
        writer = csv.writer(dst, quoting=csv.QUOTE_ALL)
        headings: list[str] = []
        for row in csv.reader(src):
            if row and row[0] == "HEADING":
                headings = row
            elif row and row[0] == "UNIT":
                row = [units.get(heading, value) for heading, value in zip(headings, row, strict=True)]
            writer.writerow(row)
    list_units(destination, *units.values())
    return destination


def list_units(filepath: Path, *units: str) -> None:
    """Add units to the file's UNIT group, which must list every unit used (AGS Format Rule 15)."""
    with filepath.open(newline="") as src:
        rows = list(csv.reader(src))

    group = ""
    listed: set[str] = set()
    end: int | None = None
    for index, row in enumerate(rows):
        if not row:
            continue
        if row[0] == "GROUP":
            group = row[1]
        elif group == "UNIT":
            end = index + 1
            if row[0] == "DATA":
                listed.add(row[1])
    assert end is not None, f"{filepath.name} has no UNIT group"

    rows[end:end] = [["DATA", unit, unit] for unit in dict.fromkeys(units) if unit and unit not in listed]
    with filepath.open("w", newline="") as dst:
        csv.writer(dst, quoting=csv.QUOTE_ALL).writerows(rows)


def set_loca_reference(filepath: Path, column: str, value: str) -> None:
    """Set one LOCA reference and clear the reference for the other horizontal family."""
    with filepath.open(newline="") as src:
        rows = list(csv.reader(src))

    group = ""
    loca_headings: list[str] = []
    for row in rows:
        if not row:
            continue
        if row[0] == "GROUP":
            group = row[1]
        elif group == "LOCA" and row[0] == "HEADING":
            loca_headings = row
        elif group == "LOCA" and row[0] == "DATA":
            row[loca_headings.index("LOCA_GREF")] = "" if column == "LOCA_LLZ" else value
            row[loca_headings.index("LOCA_LLZ")] = value if column == "LOCA_LLZ" else ""

    with filepath.open("w", newline="") as dst:
        csv.writer(dst, quoting=csv.QUOTE_ALL).writerows(rows)


def blank_loca_columns(source: str, destination: Path, *columns: str) -> Path:
    """Copy a fixture, clearing the values of the specified LOCA columns in every DATA row."""
    with Path(source).open(newline="") as src:
        rows = list(csv.reader(src))

    group = ""
    loca_headings: list[str] = []
    for row in rows:
        if not row:
            continue
        if row[0] == "GROUP":
            group = row[1]
        elif group == "LOCA" and row[0] == "HEADING":
            loca_headings = row
        elif group == "LOCA" and row[0] == "DATA":
            for column in columns:
                row[loca_headings.index(column)] = ""

    with destination.open("w", newline="") as dst:
        csv.writer(dst, quoting=csv.QUOTE_ALL).writerows(rows)
    return destination


def test_local_xyz_uses_each_columns_unit_without_mutating_the_source(
    test_coordinate_columns_ags_path: str, tmp_path: Path
) -> None:
    path = blank_loca_columns(
        test_coordinate_columns_ags_path, tmp_path / "local.ags", "LOCA_NATE", "LOCA_NATN", "LOCA_LON", "LOCA_LAT"
    )
    ctx = AgsContext()
    ctx.parse_ags(path)
    ctx.get_table("LOCA")["LOCA_LREF"] = "SITE"
    ctx.set_units("LOCA", {**ctx.get_units("LOCA"), "LOCA_LOCX": "ft", "LOCA_LOCY": "cm", "LOCA_LOCZ": "mm"})

    dhc = create_from_parsed_ags(ctx)

    assert dhc.properties["hole_id"].tolist() == ["BH02", "BH04"]
    assert dhc.distance_unit == "ft"
    assert dhc.properties["x"].tolist() == [300.0, 700.0]
    assert dhc.properties["y"].tolist() == pytest.approx([4.0 / 0.3048, 8.0 / 0.3048])
    assert dhc.properties["z"].tolist() == pytest.approx([0.010 / 0.3048, 0.015 / 0.3048])
    assert dhc.attributes is not None
    assert dhc.attributes["LOCA_LOCY"].tolist() == [400.0, 800.0]
    assert dhc.attributes.attrs["attribute_descriptions"]["LOCA_LOCY"].unit == "cm"
    assert ctx.get_units("LOCA")["LOCA_LOCZ"] == "mm"
    assert ctx.get_table("LOCA")["LOCA_LOCZ"].dropna().tolist() == [10.0, 15.0]


@pytest.mark.asyncio
async def test_collections_keep_source_units_while_path_and_final_depths_use_the_crs_unit(
    evo_metadata: EvoWorkspaceMetadata, multiple_pushes_ags_path: str, tmp_path: Path
) -> None:
    path = with_units(
        multiple_pushes_ags_path,
        tmp_path / "mixed.ags",
        LOCA_NATE="cm",
        LOCA_NATN="mm",
        LOCA_FDEP="ft",
        SCPT_DPTH="cm",
        SCPP_TOP="mm",
        SCPP_BASE="cm",
        GEOL_TOP="mm",
        GEOL_BASE="cm",
    )
    with path.open("a") as out:
        out.write(
            '\n"GROUP","HORN"\n"HEADING","LOCA_ID","HORN_TOP","HORN_BASE","HORN_ORNT","HORN_INCL"\n'
            '"UNIT","","mm","cm","deg","deg"\n"TYPE","ID","2DP","2DP","0DP","0DP"\n'
            '"DATA","CPT-14","10.00","2.00","135","45"\n'
        )
    list_units(path, "deg")
    (dhc,) = await convert_ags([str(path)], evo_workspace_metadata=evo_metadata, publish_objects=False)
    assert isinstance(dhc, DownholeCollectionData)
    assert dhc.distance_unit == "m"
    assert dhc.properties[["x", "y"]].values.tolist() == [[1.0, 1.0], [2.0, 2.0]]
    assert dhc.attributes is not None
    assert dhc.attributes["LOCA_FDEP"].tolist() == [3.5, 1.0]
    assert dhc.attributes.attrs["attribute_descriptions"]["LOCA_FDEP"].unit == "ft"
    assert dhc.attributes["LOCA_NATE"].tolist() == [100.0, 200.0]
    assert dhc.attributes.attrs["attribute_descriptions"]["LOCA_NATE"].unit == "cm"
    assert dhc.properties["final"].tolist() == pytest.approx([0.03, 0.01])
    assert dhc.properties["target"].equals(dhc.properties["final"])
    assert dhc.properties["current"].equals(dhc.properties["final"])

    scpt, scpp, geol = dhc.collections
    assert [scpt.unit, scpp.unit, geol.unit] == ["cm", "mm", "mm"]
    assert scpt.table["distance"].tolist() == [0, 1, 2, 0, 1]
    assert scpt.table["SCPT_RES"].iloc[1] == 0.020  # Pressure readings are not scaled.
    assert scpp.table["from"].tolist() == [0, 1]
    assert scpp.table["to"].tolist() == pytest.approx([10, 20])
    assert geol.table["from"].tolist() == [0, 1.5]
    assert geol.table["to"].tolist() == pytest.approx([15, 30])
    assert dhc.path["distance"].tolist() == pytest.approx([0, 0.01, 0.02, 0.03, 0, 0.01])
    # The HORN interval from 10 mm to 2 cm orients the step of the path that ends at 0.02 m.
    # The final station at the 3 cm GEOL base is below the HORN interval, so it is vertical.
    assert dhc.path["dip"].tolist() == [90, 90, 45, 90, 90, 90]
    assert dhc.path["azimuth"].tolist() == [0, 0, 135, 0, 0, 0]


def append_horn(filepath: Path, angle_unit: str, *rows: str) -> Path:
    with filepath.open("a") as out:
        out.write(
            '\n"GROUP","HORN"\n"HEADING","LOCA_ID","HORN_TOP","HORN_BASE","HORN_ORNT","HORN_INCL"\n'
            f'"UNIT","","m","m","{angle_unit}","{angle_unit}"\n"TYPE","ID","2DP","2DP","2DP","2DP"\n'
        )
        out.writelines(f"{row}\n" for row in rows)
    list_units(filepath, angle_unit)
    return filepath


@pytest.mark.asyncio
async def test_horn_in_radians_orients_cpt_and_geol_only_holes(
    evo_metadata: EvoWorkspaceMetadata, valid_ags_with_geol_path: str, tmp_path: Path
) -> None:
    path = tmp_path / "horn.ags"
    path.write_text(Path(valid_ags_with_geol_path).read_text())
    append_horn(
        path,
        "rad",
        '"DATA","BH01","0.00","10.00","1.50","1.00"',
        '"DATA","BH03","0.00","10.00","3.00","0.50"',
    )

    (dhc,) = await convert_ags([str(path)], evo_workspace_metadata=evo_metadata, publish_objects=False)

    assert isinstance(dhc, DownholeCollectionData)
    assert dhc.properties["hole_id"].tolist() == ["BH01", "BH02", "BH03"]
    bh01, bh02, bh03 = (dhc.path.iloc[start : start + count] for start, count in dhc.holes[["offset", "count"]].values)
    # BH01 is oriented to the HORN_BASE at 10 m; the collar station has no length, so it takes the step below it.
    assert bh01["distance"].tolist() == [0, 5, 10, 15, 20]
    assert bh01["dip"].tolist() == pytest.approx([degrees(1.0)] * 3 + [90, 90])
    assert bh01["azimuth"].tolist() == pytest.approx([degrees(1.5)] * 3 + [0, 0])
    assert bh02[["dip", "azimuth"]].drop_duplicates().values.tolist() == [[90, 0]]
    # BH03 only has GEOL, so its path is the final depth, oriented by HORN.
    assert bh03.values.tolist()[0] == pytest.approx([10, degrees(0.5), degrees(3.0)])
    assert len(bh03) == 1


@pytest.mark.parametrize("unit", ["", "s"])
@pytest.mark.asyncio
async def test_horn_angles_without_an_angular_unit_reject_only_their_source(
    evo_metadata: EvoWorkspaceMetadata, multiple_pushes_ags_path: str, tmp_path: Path, unit: str
) -> None:
    bad = tmp_path / "bad.ags"
    bad.write_text(Path(multiple_pushes_ags_path).read_text())
    append_horn(bad, unit, '"DATA","CPT-14","0.00","0.02","1.00","1.00"')
    issues: list[AgsDiagnostic] = []
    (dhc,) = await convert_ags(
        [str(bad), multiple_pushes_ags_path],
        evo_workspace_metadata=evo_metadata,
        publish_objects=False,
        diagnostics=issues,
    )
    assert dhc.name == "multiple_pushes"
    (issue,) = issues
    assert (issue.code, issue.severity, issue.group) == ("invalid_coordinates", "error", "HORN")
    assert issue.sources == (AgsSource(0, bad.name),)
    assert "HORN_INCL" in issue.reason and "degrees or radians" in issue.reason
    assert (repr(unit) if unit else "no unit") in issue.reason


@pytest.mark.asyncio
async def test_centimetre_collars_and_metre_readings_keep_their_units(
    evo_metadata: EvoWorkspaceMetadata, valid_ags_1b_path: str, tmp_path: Path
) -> None:
    cm = with_units(valid_ags_1b_path, tmp_path / "cm.ags", LOCA_NATE="cm", LOCA_NATN="cm", LOCA_GL="cm")
    cm.write_text(cm.read_text().replace('"150000.00","250000.00","OSGB",""', '"569311","5784327","","-478"'))
    (dhc,) = await convert_ags([str(cm)], evo_workspace_metadata=evo_metadata, publish_objects=False)
    assert isinstance(dhc, DownholeCollectionData)
    assert dhc.distance_unit == "cm"
    assert dhc.properties[["x", "y", "z"]].to_numpy().tolist() == [[569311, 5784327, -478]]
    assert dhc.properties[["final", "target", "current"]].to_numpy().tolist() == [[12, 12, 12]]
    assert dhc.path["distance"].tolist() == pytest.approx([0, 2, 4, 6, 8, 10, 12])
    assert dhc.compute_bounding_box().min_z == pytest.approx(-490)
    (scpt,) = dhc.collections
    assert scpt.unit == "m"
    assert scpt.table["distance"].tolist() == [0, 0.02, 0.04, 0.06, 0.08, 0.10, 0.12]


@pytest.mark.parametrize(("group", "column"), [("LOCA", "LOCA_NATE"), ("SCPT", "SCPT_DPTH")])
@pytest.mark.asyncio
async def test_merge_rejects_different_source_units_even_if_convertible(
    evo_metadata: EvoWorkspaceMetadata,
    valid_ags_1a_path: str,
    valid_ags_1b_path: str,
    tmp_path: Path,
    group: str,
    column: str,
) -> None:
    cm = with_units(valid_ags_1b_path, tmp_path / "cm.ags", **{column: "cm"})
    inputs = [valid_ags_1a_path, str(cm)]
    issues: list[AgsDiagnostic] = []
    (first,) = await convert_ags(inputs, evo_workspace_metadata=evo_metadata, publish_objects=False, diagnostics=issues)
    assert isinstance(first, DownholeCollectionData)
    assert first.properties["hole_id"].tolist() == ["EXAMPLE-1-CPT1"]
    defaulted, issue = issues
    assert (defaulted.code, defaulted.hole_id, defaulted.sources) == (
        "ground_level_defaulted",
        "EXAMPLE-1-CPT1",
        (AgsSource(0, Path(valid_ags_1a_path).name),),
    )
    assert (issue.code, issue.severity, issue.group, issue.sources) == (
        "incompatible_merge",
        "error",
        group,
        (AgsSource(1, cm.name),),
    )
    assert column in issue.reason and "'m'" in issue.reason and "'cm'" in issue.reason

    separate = await convert_ags(inputs, evo_workspace_metadata=evo_metadata, publish_objects=False, merge_files=False)
    assert [obj.name for obj in separate] == ["valid_ags_1a", "cm"]


@pytest.mark.asyncio
async def test_matching_source_units_can_merge_without_a_conversion_factor(
    evo_metadata: EvoWorkspaceMetadata, valid_ags_1a_path: str, valid_ags_1b_path: str, tmp_path: Path
) -> None:
    unit = "ft[Br65]"
    inputs = []
    for source in (valid_ags_1a_path, valid_ags_1b_path):
        path = with_units(source, tmp_path / Path(source).name, LOCA_NATE=unit, LOCA_NATN=unit, SCPT_DPTH=unit)
        path.write_text(path.read_text().replace('"OSGB"', '""'))
        inputs.append(str(path))

    (dhc,) = await convert_ags(inputs, evo_workspace_metadata=evo_metadata, publish_objects=False)
    assert isinstance(dhc, DownholeCollectionData)
    assert dhc.distance_unit == dhc.collections[0].unit == unit
    assert dhc.properties["hole_id"].tolist() == ["EXAMPLE-1-CPT1", "EXAMPLE-1-CPT2"]
    assert dhc.properties["final"].tolist() == [0.12, 0.12]
    assert dhc.path["distance"].tolist() == dhc.collections[0].table["distance"].tolist()

    mixed = with_units(inputs[0], tmp_path / "mixed.ags", SCPT_DPTH="m")
    with pytest.raises(AgsParsingError) as error:
        await convert_ags([str(mixed)], evo_workspace_metadata=evo_metadata, publish_objects=False)
    (issue,) = error.value.diagnostics
    assert (issue.code, issue.group, issue.sources) == ("invalid_coordinates", "SCPT", (AgsSource(0, mixed.name),))
    assert "SCPT_DPTH" in issue.reason and unit in issue.reason


@pytest.mark.parametrize(
    ("group", "column", "unit"), [("LOCA", "LOCA_NATE", "dega"), ("SCPT", "SCPT_DPTH", ""), ("GEOL", "GEOL_BASE", "s")]
)
@pytest.mark.asyncio
async def test_unusable_linear_unit_rejects_only_its_source(
    evo_metadata: EvoWorkspaceMetadata,
    multiple_pushes_ags_path: str,
    tmp_path: Path,
    group: str,
    column: str,
    unit: str,
) -> None:
    bad = with_units(multiple_pushes_ags_path, tmp_path / "bad.ags", **{column: unit})
    issues: list[AgsDiagnostic] = []
    (dhc,) = await convert_ags(
        [str(bad), multiple_pushes_ags_path],
        evo_workspace_metadata=evo_metadata,
        publish_objects=False,
        diagnostics=issues,
    )
    assert dhc.name == "multiple_pushes"
    (issue,) = issues
    assert (issue.code, issue.severity, issue.group) == ("invalid_coordinates", "error", group)
    assert issue.sources == (AgsSource(0, bad.name),)
    assert column in issue.reason
    assert (repr(unit) if unit else "no unit") in issue.reason


@pytest.mark.parametrize(
    ("remove", "reason"),
    [
        ('"DATA","m","metre"\n', "List every unit used in the file in the UNIT group."),
        ("UNIT group", "Add a UNIT group that lists every unit used in the file."),
    ],
)
@pytest.mark.asyncio
async def test_units_missing_from_the_unit_group_reject_only_their_source(
    evo_metadata: EvoWorkspaceMetadata, multiple_pushes_ags_path: str, tmp_path: Path, remove: str, reason: str
) -> None:
    # AGS Format Rule 15: no unit is assumed, so a file that does not list its units is not imported.
    text = Path(multiple_pushes_ags_path).read_text()
    if remove == "UNIT group":
        text = text[: text.index('"GROUP","UNIT"')]
    else:
        assert remove in text
        text = text.replace(remove, "")
    bad = tmp_path / "bad.ags"
    bad.write_text(text)

    issues: list[AgsDiagnostic] = []
    (dhc,) = await convert_ags(
        [str(bad), multiple_pushes_ags_path],
        evo_workspace_metadata=evo_metadata,
        publish_objects=False,
        diagnostics=issues,
    )
    assert dhc.name == "multiple_pushes"
    assert issues
    assert {(issue.code, issue.severity, issue.rule, issue.group, issue.reason) for issue in issues} == {
        ("invalid_file_format", "error", "AGS Format Rule 15", "UNIT", reason)
    }
    assert all(issue.sources == (AgsSource(0, bad.name),) for issue in issues)


@pytest.mark.asyncio
async def test_dms_is_an_attribute_and_positions_holes_under_a_geographic_crs(
    evo_metadata: EvoWorkspaceMetadata, valid_ags_1a_path: str, tmp_path: Path
) -> None:
    path = tmp_path / "angular.ags"
    text = (
        Path(valid_ags_1a_path)
        .read_text()
        .replace(
            '"12.00","2025-01-15","","","","","","",""', '"12.00","2025-01-15","","","","","51:30:00N","0:15:00W",""'
        )
    )
    path.write_text(text)
    (dhc,) = await convert_ags([str(path)], evo_workspace_metadata=evo_metadata, publish_objects=False)
    assert isinstance(dhc, DownholeCollectionData)
    assert dhc.attributes is not None
    assert dhc.attributes[["LOCA_LON", "LOCA_LAT"]].to_numpy().tolist() == [[-0.25, 51.5]]
    assert dhc.attributes.attrs["attribute_descriptions"]["LOCA_LON"].unit == "dega"

    # Under a geographic CRS, longitude and latitude stay in degrees; only the depths share one linear unit.
    geographic = with_units(str(path), tmp_path / "geographic.ags", SCPT_DPTH="cm")
    set_loca_reference(geographic, "LOCA_LLZ", "WGS84")
    (dhc,) = await convert_ags([str(geographic)], evo_workspace_metadata=evo_metadata, publish_objects=False)
    assert isinstance(dhc, DownholeCollectionData)
    assert dhc.coordinate_reference_system == 4326
    assert dhc.distance_unit == "cm"
    assert dhc.properties[["x", "y"]].to_numpy().tolist() == [[-0.25, 51.5]]
    assert dhc.collections[0].unit == "cm"
    assert dhc.path["distance"].max() == pytest.approx(dhc.properties["final"].iloc[0])

    # Without national coordinates to fall back to, an unusable latitude unit rejects the file
    path.write_text(text.replace('"150000.00","250000.00"', '"",""'))
    set_loca_reference(path, "LOCA_LLZ", "WGS84")
    conflict = with_units(str(path), tmp_path / "conflict.ags", LOCA_LAT="cm")
    with pytest.raises(AgsParsingError) as error:
        await convert_ags([str(conflict)], evo_workspace_metadata=evo_metadata, publish_objects=False)
    (issue,) = error.value.diagnostics
    assert (issue.code, issue.group, issue.sources) == ("invalid_coordinates", "LOCA", (AgsSource(0, conflict.name),))
    assert "LOCA_LAT" in issue.reason and "'cm'" in issue.reason


@pytest.fixture
def decimal_loca_path(valid_ags_1a_path: str, tmp_path: Path) -> Path:
    path = tmp_path / "decimal.ags"
    path.write_text(
        Path(valid_ags_1a_path)
        .read_text()
        .replace('"DMS","DMS","X"', '"4DP","4DP","X"')
        .replace('"12.00","2025-01-15","","","","","","",""', '"12.00","2025-01-15","","","","","-0.5","1.2","WGS84"')
    )
    return path


@pytest.mark.parametrize(("lon_unit", "lat_unit"), [("rad", "rad"), ("deg", "rad"), ("rad", "dega")])
@pytest.mark.asyncio
async def test_decimal_angles_scale_only_collar_geometry(
    decimal_loca_path: Path, evo_metadata: EvoWorkspaceMetadata, tmp_path: Path, lon_unit: str, lat_unit: str
) -> None:
    path = with_units(str(decimal_loca_path), tmp_path / "angles.ags", LOCA_LON=lon_unit, LOCA_LAT=lat_unit)
    (dhc,) = await convert_ags([str(path)], evo_workspace_metadata=evo_metadata, publish_objects=False)
    assert isinstance(dhc, DownholeCollectionData)
    assert dhc.coordinate_reference_system == 4326
    assert dhc.properties[["x", "y"]].to_numpy()[0].tolist() == pytest.approx(
        [degrees(1.2) if lon_unit == "rad" else 1.2, degrees(-0.5) if lat_unit == "rad" else -0.5]
    )
    assert dhc.attributes is not None
    assert dhc.attributes[["LOCA_LON", "LOCA_LAT"]].to_numpy().tolist() == [[1.2, -0.5]]
    units = dhc.attributes.attrs["attribute_descriptions"]
    assert (units["LOCA_LON"].unit, units["LOCA_LAT"].unit) == ("dega" if lon_unit == "deg" else lon_unit, lat_unit)


@pytest.mark.parametrize(("unit", "problem"), [("", "no unit"), ("m", "unsupported unit 'm'")])
@pytest.mark.asyncio
async def test_decimal_angles_without_an_angular_unit_reject_only_holes_that_need_them(
    decimal_loca_path: Path, evo_metadata: EvoWorkspaceMetadata, tmp_path: Path, unit: str, problem: str
) -> None:
    path = with_units(str(decimal_loca_path), tmp_path / "bad.ags", LOCA_LON=unit, LOCA_LAT="rad")
    issues: list[AgsDiagnostic] = []
    (dhc,) = await convert_ags(
        [str(path)], evo_workspace_metadata=evo_metadata, publish_objects=False, diagnostics=issues
    )
    assert isinstance(dhc, DownholeCollectionData)
    assert dhc.coordinate_reference_system == 27700
    assert dhc.properties[["x", "y"]].to_numpy().tolist() == [[150000.0, 250000.0]]
    (ignored,) = [issue for issue in issues if issue.code == "coordinates_ignored"]
    assert (ignored.severity, ignored.group, ignored.sources) == ("warning", "LOCA", (AgsSource(0, path.name),))
    assert ignored.reason.startswith(f"LOCA_LON has {problem}")

    unpositioned = tmp_path / "unpositioned.ags"
    unpositioned.write_text(path.read_text().replace('"150000.00","250000.00","OSGB"', '"","",""'))
    with pytest.raises(AgsParsingError) as error:
        await convert_ags([str(unpositioned)], evo_workspace_metadata=evo_metadata, publish_objects=False)
    (issue,) = error.value.diagnostics
    assert (issue.code, issue.group, issue.sources) == (
        "invalid_coordinates",
        "LOCA",
        (AgsSource(0, unpositioned.name),),
    )
    assert f"LOCA_LON has {problem}, so LOCA_ID 'EXAMPLE-1-CPT1' cannot be positioned." in issue.reason
    assert "LOCA_NATE/LOCA_NATN is missing" in issue.reason
    assert "LOCA_LOCX/LOCA_LOCY is missing" in issue.reason


@pytest.mark.parametrize(("gref", "crs"), [("EPSG:32631", 32631), ("", None)])
@pytest.mark.asyncio
async def test_unit_less_angles_are_kept_as_data_when_projected_coordinates_position_holes(
    decimal_loca_path: Path, evo_metadata: EvoWorkspaceMetadata, tmp_path: Path, gref: str, crs: int | None
) -> None:
    path = tmp_path / "projected.ags"
    path.write_text(decimal_loca_path.read_text().replace('"OSGB"', f'"{gref}"').replace('"WGS84"', '""'))
    issues: list[AgsDiagnostic] = []
    (dhc,) = await convert_ags(
        [str(path)], evo_workspace_metadata=evo_metadata, publish_objects=False, diagnostics=issues
    )
    assert isinstance(dhc, DownholeCollectionData)
    assert dhc.coordinate_reference_system == crs
    assert dhc.properties[["x", "y"]].to_numpy().tolist() == [[150000.0, 250000.0]]
    assert dhc.attributes is not None
    assert dhc.attributes[["LOCA_LON", "LOCA_LAT"]].to_numpy().tolist() == [[1.2, -0.5]]
    assert not {"LOCA_LON", "LOCA_LAT"} & dhc.attributes.attrs["attribute_descriptions"].keys()
    ignored = [issue for issue in issues if issue.code == "coordinates_ignored"]
    assert [issue.reason.split(" ", 1)[0] for issue in ignored] == ["LOCA_LON", "LOCA_LAT"]
    assert all(issue.severity == "warning" and issue.hole_id is None for issue in ignored)

    # The same angles with a unit import unchanged and without a warning
    declared = with_units(str(path), tmp_path / "declared.ags", LOCA_LON="deg", LOCA_LAT="deg")
    issues.clear()
    await convert_ags([str(declared)], evo_workspace_metadata=evo_metadata, publish_objects=False, diagnostics=issues)
    assert "coordinates_ignored" not in {issue.code for issue in issues}


def test_unusable_elevation_rejects_only_when_the_selected_coordinates_use_it(
    test_coordinate_columns_ags_path: str, tmp_path: Path
) -> None:
    path = blank_loca_columns(
        test_coordinate_columns_ags_path, tmp_path / "national.ags", "LOCA_LOCX", "LOCA_LOCY", "LOCA_LON", "LOCA_LAT"
    )
    ctx = AgsContext()
    ctx.parse_ags(path)
    units = ctx.get_units("LOCA")
    ctx.set_units("LOCA", {column: unit for column, unit in units.items() if column != "LOCA_LOCZ"})

    issues: list[AgsDiagnostic] = []
    dhc = create_from_parsed_ags(ctx, diagnostics=issues)
    assert dhc.properties["hole_id"].tolist() == ["BH01", "BH04"]
    assert dhc.properties["z"].tolist() == [5.0, 0.0]
    assert dhc.attributes is not None
    assert dhc.attributes["LOCA_LOCZ"].dropna().tolist() == [15.0]
    ignored = [issue for issue in issues if issue.code == "coordinates_ignored"]
    assert [issue.reason for issue in ignored] == [
        "LOCA_LOCZ has no unit, so it was kept as data but not used to position holes."
    ]

    ctx.set_units("LOCA", {column: unit for column, unit in units.items() if column != "LOCA_GL"})
    with pytest.raises(AgsFileInvalidException) as error:
        create_from_parsed_ags(ctx)
    assert (error.value.code, error.value.group) == ("invalid_coordinates", "LOCA")
    assert "LOCA_GL has no unit, so LOCA_ID 'BH01' cannot be positioned." in error.value.reason


@pytest.mark.parametrize("populated", [True, False])
@pytest.mark.asyncio
async def test_merge_keeps_unit_less_angles_without_a_unit(
    decimal_loca_path: Path,
    valid_ags_1b_path: str,
    evo_metadata: EvoWorkspaceMetadata,
    tmp_path: Path,
    populated: bool,
) -> None:
    first = tmp_path / "first.ags"
    first.write_text(decimal_loca_path.read_text().replace('"WGS84"', '""'))
    # The second file declares a unit; it conflicts only when its own angles are populated
    second = with_units(valid_ags_1b_path, tmp_path / "second.ags", LOCA_LON="deg", LOCA_LAT="deg")
    second.write_text(second.read_text().replace('"DMS","DMS","X"', '"4DP","4DP","X"'))
    if populated:
        second.write_text(
            second.read_text().replace(
                '"12.00","2025-01-15","","","","","","",""', '"12.00","2025-01-15","","","","","-0.5","1.2",""'
            )
        )
    issues: list[AgsDiagnostic] = []
    results = await convert_ags(
        [str(first), str(second)], evo_workspace_metadata=evo_metadata, publish_objects=False, diagnostics=issues
    )
    if not populated:
        (dhc,) = results
        assert isinstance(dhc, DownholeCollectionData)
        assert dhc.properties["hole_id"].tolist() == ["EXAMPLE-1-CPT1", "EXAMPLE-1-CPT2"]
        assert dhc.attributes is not None
        assert "LOCA_LON" not in dhc.attributes.attrs["attribute_descriptions"]
        assert "incompatible_merge" not in {issue.code for issue in issues}
    else:
        (incompatible,) = [issue for issue in issues if issue.code == "incompatible_merge"]
        assert incompatible.sources == (AgsSource(1, second.name),)
        assert "LOCA.LOCA_LAT: first has no unit, second has 'deg'" in incompatible.reason
