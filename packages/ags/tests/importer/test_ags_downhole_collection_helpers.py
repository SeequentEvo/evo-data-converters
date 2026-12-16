#  Copyright © 2025 Bentley Systems, Incorporated
#  Licensed under the Apache License, Version 2.0 (the "License");
#  you may not use this file except in compliance with the License.
#  You may obtain a copy of the License at
#      http://www.apache.org/licenses/LICENSE-2.0
#
#  Unless required by applicable law or agreed to in writing, software
#  distributed under the License is distributed on an "AS IS" BASIS,
#  WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
#  See the License for the specific language governing permissions and
#  limitations under the License.

import logging

import numpy as np
import pandas as pd
import pytest
from pyproj import CRS

from evo.data_converters.ags.importer.ags_to_downhole_collection import (
    attribute_frame,
    attribute_series,
    build_path,
    describe_units,
    hole_chunks,
    orient_stations,
    path_stations,
    prepare_horn,
    prepare_measurements,
    to_evo_crs,
    to_evo_unit,
)
from evo.objects.typed import AttributeDescription, EpsgCode


class TestToEvoCrs:
    @pytest.mark.parametrize("crs", [None, "unspecified"])
    def test_unspecified_crs(self, crs):
        assert to_evo_crs(crs) is None

    def test_integer_and_epsg_crs(self):
        assert to_evo_crs(27700) == EpsgCode(27700)
        assert to_evo_crs("EPSG:27700") == EpsgCode(27700)

    def test_custom_crs_is_returned_as_wkt(self):
        crs = "+proj=tmerc +lat_0=1.234 +lon_0=5.678 +k=0.9999 +x_0=111 +y_0=222 +ellps=GRS80 +units=m +no_defs"

        result = to_evo_crs(crs)

        assert isinstance(result, str)
        assert CRS.from_wkt(result).is_projected


class TestAttributeConversion:
    @pytest.mark.parametrize(
        "values, expected_dtype",
        [
            (pd.Series([1, 2, None], dtype="object"), "Int64"),
            ([1.5, 2, None], "float64"),
            ([True, False, None], "boolean"),
            (["a", None, "c"], "string"),
            ([pd.Timestamp("2023-01-01"), None], "datetime64[ns]"),
        ],
    )
    def test_supported_attribute_types(self, values, expected_dtype):
        series = values.rename("value") if isinstance(values, pd.Series) else pd.Series(values, name="value")
        result = attribute_series(series, "test")

        assert result is not None
        assert str(result.dtype) == expected_dtype

    def test_empty_and_timedelta_attributes_are_skipped(self, caplog):
        empty = pd.Series([None, None], name="empty", dtype="object")
        duration = pd.Series(pd.to_timedelta(["1 day", None]), name="duration")

        with caplog.at_level(logging.WARNING):
            assert attribute_series(empty, "test") is None
            assert attribute_series(duration, "test") is None

        assert "duration" in caplog.text
        assert "timedelta64" in caplog.text

    def test_frame_preserves_index_and_omits_empty_columns(self):
        frame = pd.DataFrame(
            {"number": [1, None], "empty": [None, None], "text": ["a", "b"]},
            index=[10, 11],
        )

        result = attribute_frame(frame, "test")

        assert result.index.tolist() == [10, 11]
        assert result.columns.tolist() == ["number", "text"]
        assert result["number"].isna().tolist() == [False, True]


class TestUnits:
    @pytest.mark.parametrize(
        ("ags_unit", "expected"),
        [
            ("m", "m"),
            (" kN/m2 ", "kN/m2"),
            ("%", "%"),
            ("deg", "dega"),
            ("DegC", "degC"),
            ("MN/m2", "MPa"),
            ("mg/l", "mg/L"),
            ("", None),
            ("  ", None),
            (None, None),
            ("blows", None),
        ],
    )
    def test_to_evo_unit(self, ags_unit, expected):
        assert to_evo_unit(ags_unit) == expected

    def test_numeric_attributes_are_described_with_their_units(self, caplog):
        frame = pd.DataFrame(
            {
                "depth": [1.0, 2.0],
                "count": pd.array([1, 2], dtype="Int64"),
                "flag": pd.array([True, False], dtype="boolean"),
                "text": pd.array(["a", "b"], dtype="string"),
                "blows": [3.0, 4.0],
                "unitless": [5.0, 6.0],
            }
        )
        units = {"depth": "m", "count": "%", "flag": "m", "text": "m", "blows": "blows", "unknown": "m"}

        with caplog.at_level(logging.WARNING):
            describe_units(frame, units, "test")

        assert frame.attrs["attribute_descriptions"] == {
            "depth": AttributeDescription(unit="m"),
            "count": AttributeDescription(unit="%"),
        }
        assert "Unit 'blows' of attribute 'blows' of test is not an Evo unit" in caplog.text
        assert "'flag'" not in caplog.text
        assert "'text'" not in caplog.text

    def test_attributes_without_units_are_not_described(self):
        frame = pd.DataFrame({"depth": [1.0, 2.0]})

        describe_units(frame, {}, "test")

        assert "attribute_descriptions" not in frame.attrs


class TestHoleChunks:
    def test_offsets_and_counts_for_non_contiguous_indices(self):
        result = hole_chunks(pd.Series([1, 1, 3, 3, 3, 4]))

        assert result["hole_index"].tolist() == [1, 3, 4]
        assert result["offset"].tolist() == [0, 2, 5]
        assert result["count"].tolist() == [2, 3, 1]

    def test_includes_zero_count_chunks_for_requested_holes(self):
        result = hole_chunks(pd.Series([2, 2, 4]), pd.Series([1, 2, 3, 4]))

        assert result[["hole_index", "offset", "count"]].values.tolist() == [
            [1, 0, 0],
            [2, 0, 2],
            [3, 2, 0],
            [4, 2, 1],
        ]

    def test_empty_rows_can_still_produce_requested_chunks(self):
        result = hole_chunks(pd.Series(dtype="int64"), pd.Series([1, 2]))

        assert result["offset"].tolist() == [0, 0]
        assert result["count"].tolist() == [0, 0]

    def test_unsorted_hole_indices_are_rejected(self):
        with pytest.raises(ValueError, match="hole_index must be sorted in increasing order"):
            hole_chunks(pd.Series([2, 1]))


class TestMeasurements:
    @pytest.fixture
    def collars(self):
        return pd.DataFrame(
            {
                "LOCA_ID": ["BH01", "BH01", "BH02"],
                "SCPG_TESN": ["T01", "T02", "T01"],
                "hole_index": [1, 2, 3],
            }
        )

    def test_matches_sorts_coerces_and_does_not_mutate_input(self, collars):
        table = pd.DataFrame(
            {
                "LOCA_ID": ["BH02", "BH01", "BH01", "BH01"],
                "SCPG_TESN": ["T01", "T02", "T01", "T01"],
                "SCPT_DPTH": ["1", "2", "5", "3"],
            }
        )
        original = table.copy(deep=True)

        result = prepare_measurements(table, "SCPT", {"distance": "SCPT_DPTH"}, collars)

        assert result["hole_index"].tolist() == [1, 1, 2, 3]
        assert result["SCPT_DPTH"].tolist() == [3.0, 5.0, 2.0, 1.0]
        assert result["hole_index"].dtype == "int64"
        assert result["SCPT_DPTH"].dtype == "float64"
        pd.testing.assert_frame_equal(table, original)

    def test_unmatched_rows_are_dropped_with_warning(self, collars, caplog):
        table = pd.DataFrame({"LOCA_ID": ["BH01", "MISSING"], "SCPT_DPTH": [1.0, 2.0]})

        with caplog.at_level(logging.WARNING):
            result = prepare_measurements(table, "SCPT", {"distance": "SCPT_DPTH"}, collars)

        assert result is not None
        assert result["LOCA_ID"].tolist() == ["BH01"]
        assert "Dropping 1 rows with unmatched collar key in measurement table SCPT" in caplog.text

    def test_unmatched_push_key_returns_none_and_logs_the_unmatched_collar_key(self, collars, caplog):
        table = pd.DataFrame({"LOCA_ID": ["BH01"], "SCPG_TESN": ["MISSING"], "SCPT_DPTH": [1.0]})

        with caplog.at_level(logging.WARNING):
            result = prepare_measurements(table, "SCPT", {"distance": "SCPT_DPTH"}, collars)

        assert result is None
        assert "Dropping 1 rows with unmatched collar key in measurement table SCPT" in caplog.text

    def test_empty_or_missing_depth_table_returns_none(self, collars, caplog):
        with caplog.at_level(logging.WARNING):
            assert prepare_measurements(pd.DataFrame(), "SCPT", {"distance": "SCPT_DPTH"}, collars) is None
            assert (
                prepare_measurements(pd.DataFrame({"LOCA_ID": ["BH01"]}), "SCPT", {"distance": "SCPT_DPTH"}, collars)
                is None
            )

        assert "it has no 'SCPT_DPTH' column" in caplog.text

    def test_location_level_group_uses_first_collar(self, collars):
        table = pd.DataFrame({"LOCA_ID": ["BH01"], "GEOL_TOP": [0.0], "GEOL_BASE": [1.0]})

        result = prepare_measurements(table, "GEOL", {"from": "GEOL_TOP", "to": "GEOL_BASE"}, collars)

        assert result is not None
        assert result["hole_index"].tolist() == [1]

    def test_rows_without_push_are_not_linked_to_collar_without_push(self, caplog):
        collars = pd.DataFrame({"LOCA_ID": ["BH01", "BH02"], "SCPG_TESN": ["T01", pd.NA], "hole_index": [1, 2]})
        table = pd.DataFrame({"LOCA_ID": ["BH01", "BH02"], "SCPG_TESN": ["T01", pd.NA], "SCPT_DPTH": [1.0, 2.0]})

        with caplog.at_level(logging.WARNING):
            result = prepare_measurements(table, "SCPT", {"distance": "SCPT_DPTH"}, collars)

        assert result is not None
        assert result["LOCA_ID"].tolist() == ["BH01"]
        assert "Dropping 1 rows with unmatched collar key in measurement table SCPT" in caplog.text


def horn_intervals(*rows: tuple[int, float, float, float, float]) -> pd.DataFrame:
    """Build prepared HORN intervals from (hole_index, top, base, dip, azimuth) rows."""
    columns = ["hole_index", "HORN_TOP", "HORN_BASE", "dip", "azimuth"]
    return pd.DataFrame(list(rows), columns=columns).astype({"hole_index": "int64"})


class TestPathHelpers:
    def test_path_stations_drops_missing_depths(self):
        measurements = pd.DataFrame(
            {"hole_index": [1, 1, 2], "LOCA_ID": ["BH01", "BH01", "BH02"], "SCPT_DPTH": [1.0, np.nan, 2.0]}
        )

        result = path_stations(measurements, "SCPT_DPTH")

        assert result.columns.tolist() == ["hole_index", "distance"]
        assert result.values.tolist() == [[1, 1.0], [2, 2.0]]

    def test_build_path_orders_stations_by_depth_and_adds_vertical_stations_at_final_depth(self):
        collars = pd.DataFrame({"hole_index": [1, 2, 3, 4], "final_depth": [2.0, 8.0, np.nan, 0.0]})
        stations = pd.DataFrame({"hole_index": [1, 1], "distance": [2.0, 1.0]})

        path, holes = build_path(collars, stations)

        assert path[["distance", "dip", "azimuth"]].values.tolist() == [
            [1.0, 90.0, 0.0],
            [2.0, 90.0, 0.0],
            [8.0, 90.0, 0.0],
        ]
        assert holes[["hole_index", "offset", "count"]].values.tolist() == [
            [1, 0, 2],
            [2, 2, 1],
            [3, 3, 0],
            [4, 3, 0],
        ]
        assert path.dtypes.astype(str).tolist() == ["float64", "float64", "float64"]

    def test_build_path_adds_final_depth_below_the_deepest_station(self):
        collars = pd.DataFrame({"hole_index": [1, 2], "final_depth": [30.0, 20.0]})
        stations = pd.DataFrame({"hole_index": [1, 1, 2, 2], "distance": [10.0, 20.0, 10.0, 20.0]})

        path, holes = build_path(collars, stations)

        assert path["distance"].tolist() == [10.0, 20.0, 30.0, 10.0, 20.0]
        assert holes[["hole_index", "offset", "count"]].values.tolist() == [[1, 0, 3], [2, 3, 2]]

    def test_final_depth_station_below_horn_keeps_the_existing_orientation_policy(self):
        collars = pd.DataFrame({"hole_index": [1], "final_depth": [15.0]})
        stations = pd.DataFrame({"hole_index": [1, 1], "distance": [5.0, 10.0]})

        path, _ = build_path(collars, stations, horn_intervals((1, 0.0, 10.0, 70.0, 45.0)))

        assert path.values.tolist() == [[5.0, 70.0, 45.0], [10.0, 70.0, 45.0], [15.0, 90.0, 0.0]]

    def test_build_path_without_stations_returns_empty_path_and_zero_chunks(self):
        collars = pd.DataFrame({"hole_index": [1, 2], "final_depth": [np.nan, 0.0]})

        path, holes = build_path(collars, None)

        assert path.columns.tolist() == ["distance", "dip", "azimuth"]
        assert path.empty
        assert holes["count"].tolist() == [0, 0]


class TestHornOrientation:
    def test_horn_boundaries_become_stations_oriented_by_their_interval(self, caplog):
        collars = pd.DataFrame({"hole_index": [1], "final_depth": [10.0]})
        stations = pd.DataFrame({"hole_index": [1, 1, 1], "distance": [0.0, 4.0, 10.0]})

        with caplog.at_level(logging.INFO):
            path, holes = build_path(collars, stations, horn_intervals((1, 2.0, 6.0, 60.0, 30.0)))

        assert path.values.tolist() == [
            [0.0, 90.0, 0.0],
            [2.0, 90.0, 0.0],
            [4.0, 60.0, 30.0],
            [6.0, 60.0, 30.0],
            [10.0, 90.0, 0.0],
        ]
        assert holes[["hole_index", "offset", "count"]].values.tolist() == [[1, 0, 5]]
        assert "2 path stations outside HORN intervals, assuming vertical" in caplog.text

    def test_last_station_at_horn_base_keeps_the_interval_orientation(self):
        collars = pd.DataFrame({"hole_index": [1], "final_depth": [10.0]})
        stations = pd.DataFrame({"hole_index": [1, 1], "distance": [5.0, 10.0]})

        path, _ = build_path(collars, stations, horn_intervals((1, 0.0, 10.0, 70.0, 45.0)))

        assert path.values.tolist() == [[5.0, 70.0, 45.0], [10.0, 70.0, 45.0]]

    def test_horn_orients_holes_without_stations(self):
        collars = pd.DataFrame({"hole_index": [1, 2], "final_depth": [10.0, np.nan]})
        horn = horn_intervals((1, 0.0, 10.0, 60.0, 90.0), (2, 3.0, 5.0, 50.0, 180.0))

        path, holes = build_path(collars, None, horn)

        assert path.values.tolist() == [[10.0, 60.0, 90.0], [3.0, 90.0, 0.0], [5.0, 50.0, 180.0]]
        assert holes[["hole_index", "offset", "count"]].values.tolist() == [[1, 0, 1], [2, 1, 2]]

    def test_stations_without_length_take_the_orientation_of_a_neighbour(self):
        stations = pd.DataFrame({"hole_index": [1, 1, 1, 1], "distance": [0.0, 3.0, 8.0, 8.0]})
        horn = horn_intervals((1, 0.0, 3.0, 60.0, 30.0), (1, 3.0, 8.0, 70.0, 40.0))

        result = orient_stations(stations, horn)

        assert result[["dip", "azimuth"]].values.tolist() == [[60.0, 30.0], [60.0, 30.0], [70.0, 40.0], [70.0, 40.0]]

    def test_overlapping_intervals_use_the_one_with_the_deepest_top(self):
        collars = pd.DataFrame({"hole_index": [1], "final_depth": [10.0]})
        stations = pd.DataFrame({"hole_index": [1, 1, 1], "distance": [2.0, 5.0, 8.0]})
        horn = horn_intervals((1, 0.0, 10.0, 60.0, 30.0), (1, 4.0, 6.0, 80.0, 90.0))

        path, _ = build_path(collars, stations, horn)

        assert path.values.tolist() == [
            [2.0, 60.0, 30.0],
            [4.0, 60.0, 30.0],
            [5.0, 80.0, 90.0],
            [6.0, 80.0, 90.0],
            [8.0, 60.0, 30.0],
            [10.0, 60.0, 30.0],
        ]

    def test_intervals_only_orient_their_own_hole(self):
        stations = pd.DataFrame({"hole_index": [1, 2], "distance": [5.0, 5.0]})

        result = orient_stations(stations, horn_intervals((2, 0.0, 10.0, 75.0, 180.0)))

        assert result[["hole_index", "dip", "azimuth"]].values.tolist() == [[1, 90.0, 0.0], [2, 75.0, 180.0]]


class TestPrepareHorn:
    collars = pd.DataFrame({"LOCA_ID": ["BH01", "BH02"], "hole_index": [1, 2]})

    def test_scales_depths_to_the_distance_unit_and_converts_radians(self):
        horn = pd.DataFrame(
            {
                "LOCA_ID": ["BH02", "BH01"],
                "HORN_TOP": pd.Series([300, 100], dtype="object"),
                "HORN_BASE": pd.Series([400, 200], dtype="object"),
                "HORN_INCL": [np.pi / 3, np.pi / 2],
                "HORN_ORNT": [np.pi / 2, np.pi],
            }
        )
        units = {"HORN_TOP": "cm", "HORN_BASE": "cm", "HORN_INCL": "rad", "HORN_ORNT": "rad"}

        result = prepare_horn(horn, units, self.collars, "m")

        assert result.columns.tolist() == ["hole_index", "HORN_TOP", "HORN_BASE", "dip", "azimuth"]
        np.testing.assert_allclose(
            result.to_numpy(dtype=float), [[1, 1.0, 2.0, 90.0, 180.0], [2, 3.0, 4.0, 60.0, 90.0]]
        )
        assert result.dtypes.astype(str).tolist() == ["int64", "float64", "float64", "float64", "float64"]

    def test_drops_rows_without_a_usable_interval_or_collar(self, caplog):
        horn = pd.DataFrame(
            {
                "LOCA_ID": ["BH01", "BH01", "BH01", "BH01", "BH03"],
                "HORN_TOP": pd.Series([0.0, pd.NA, 5.0, 1.0, 0.0], dtype="object"),
                "HORN_BASE": [5.0, 10.0, 5.0, 2.0, 5.0],
                "HORN_INCL": pd.Series([60.0, 60.0, 60.0, "steep", 60.0], dtype="object"),
                "HORN_ORNT": [30.0, 30.0, 30.0, 30.0, 30.0],
            }
        )
        units = {"HORN_TOP": "m", "HORN_BASE": "m", "HORN_INCL": "dega", "HORN_ORNT": "dega"}

        with caplog.at_level(logging.WARNING):
            result = prepare_horn(horn, units, self.collars, "m")

        assert result.values.tolist() == [[1, 0.0, 5.0, 60.0, 30.0]]
        assert "Ignoring 3 HORN rows with a non-finite HORN_TOP, HORN_BASE, HORN_INCL or HORN_ORNT" in caplog.text

    def test_missing_columns_ignore_the_group_with_a_warning(self, caplog):
        horn = pd.DataFrame({"LOCA_ID": ["BH01"], "HORN_TOP": [0.0], "HORN_BASE": [5.0], "HORN_INCL": [60.0]})

        with caplog.at_level(logging.WARNING):
            result = prepare_horn(horn, {}, self.collars, "m")

        assert result.empty
        assert result.columns.tolist() == ["hole_index", "HORN_TOP", "HORN_BASE", "dip", "azimuth"]
        assert "Ignoring AGS group HORN, it has no 'HORN_ORNT' column" in caplog.text

    def test_empty_table_has_no_intervals(self):
        result = prepare_horn(pd.DataFrame(), {}, self.collars, "m")

        assert result.empty
        assert result.dtypes.astype(str).tolist() == ["int64", "float64", "float64", "float64", "float64"]
