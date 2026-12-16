#  Copyright © 2025 Bentley Systems, Incorporated
#  Licensed under the Apache License, Version 2.0 (the "License");
#  you may not use this file except in compliance with the License.
#  You may obtain a copy of the License at
#      http://www.apache.org/licenses/LICENSE-2.0
#  Unless required by applicable law or agreed to in writing, software
#  distributed under the License is distributed on an "AS IS" BASIS,
#  WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
#  See the License for the specific language governing permissions and
#  limitations under the License.

from collections.abc import Callable, Iterable, Mapping
from heapq import heappop, heappush
from math import isclose

import numpy as np
import pandas as pd
from evo_schemas.elements.unit import is_unit_v1_0_1
from pyproj import CRS

import evo.logging
from evo.data_converters.ags.common import AgsContext, AgsFileInvalidException
from evo.data_converters.ags.common.ags_context import (
    COORDINATE_COLUMNS,
    GEOGRAPHIC_UNITS,
    GEOL,
    HORN,
    LOCA,
    SCPG,
    SCPT,
    UNSPECIFIED_CRS,
    CoordinateFamily,
    CoordinateResolution,
    ResolvedCrs,
)
from evo.data_converters.ags.diagnostics import AgsCode, AgsDiagnostic
from evo.objects.typed import (
    AttributeDescription,
    DistanceCollection,
    DownholeCollectionData,
    EpsgCode,
    IntervalCollection,
)

logger = evo.logging.getLogger("data_converters")

# Orientation of a vertical hole, used where the AGS file gives none
DEFAULT_DIP = 90.0
DEFAULT_AZIMUTH = 0.0
METRES_PER_UNIT = {"m": 1.0, "cm": 0.01, "mm": 0.001, "km": 1000.0, "ft": 0.3048, "ft[US]": 1200 / 3937, "in": 0.0254}

# AGS abbreviations of units that Evo spells differently, other AGS units are used as they are when Evo knows them
EVO_UNIT_ALIASES: dict[str, str] = {
    **GEOGRAPHIC_UNITS,
    "DegC": "degC",
    "MN/m2": "MPa",
    "counts/s": "1/s",
    "kNm": "kN.m",
    "Ohm": "ohm",
    "l/min": "L/min",
    "l/s": "L/s",
    "ml": "mL",
    "mg/l": "mg/L",
}

# Standard collar columns, the other columns of the collars are kept as attributes
COLLAR_COLUMNS = ["hole_index", "hole_id", "x", "y", "z", "final_depth"]
HORN_COLUMNS = ("HORN_TOP", "HORN_BASE", "HORN_INCL", "HORN_ORNT")
HORN_DTYPES = {
    "hole_index": "int64",
    "HORN_TOP": "float64",
    "HORN_BASE": "float64",
    "dip": "float64",
    "azimuth": "float64",
}
OnCollarWarning = Callable[[AgsCode, str, str | None], None]


def create_from_parsed_ags(
    ags_context: AgsContext,
    tags: dict[str, str] | None = None,
    *,
    diagnostics: list[AgsDiagnostic] | None = None,
) -> DownholeCollectionData:
    """Converts the in-memory dataframes of AgsContext to the data of an Evo Downhole Collection.

    Each location gets a single collar, identified by its LOCA_ID, which is also its hole_id. The collar is shared by
    all the groups holding data of the location, such as SCPG and GEOL.

    Multiple CPT pushes per location are not supported. Only the first push of each LOCA_ID in the SCPG table is
    imported, and the rows of the other pushes are excluded from all the groups keyed by SCPG_TESN, with a warning.

    Every measurement group with data (SCPT, SCPP, GEOL) becomes a collection named after the group, with its rows
    linked to the collars by hole_index. SCPT is a distance collection, SCPP and GEOL are interval collections.

    The hole paths are made of the measured depths of the first distance table (SCPT). A hole without measured depths,
    such as one that only has GEOL data, gets a station at its final depth, or no station when that is unknown. The
    HORN table orients the holes: the top and base of each interval are added as stations, and the interval gives its
    HORN_INCL as the dip and its HORN_ORNT as the azimuth of the path between them, see build_path. The holes are
    vertical outside of the HORN intervals.

    :param ags_context: The context containing the AGS file as dataframes.
    :param tags: Optional dict of tags to add to the DownholeCollection.
    :param diagnostics: Optional list extended with coordinate and collar warnings after successful construction.
    :return: The data of the DownholeCollection, to create in Evo with DownholeCollection.create.
    """

    resolution = ags_context.resolve_coordinates()
    scpg_df, skipped_pushes = select_first_pushes(ags_context.get_table(SCPG))
    source = {group: ags_context.get_table(group) for group in AgsContext.GEOMETRY_GROUPS}
    geometry_units = {
        group: AgsContext.geometry_units(group, source[group], ags_context.get_units(group))
        for group in AgsContext.GEOMETRY_GROUPS
    }
    for column, value in ags_context.unresolved_crs():
        logger.warning(f"Could not determine CRS from {column}: {value}")
    for reason in resolution.ignored:
        logger.warning(f"Not using coordinate pair {reason}")
    tables = {group: exclude_pushes(source[group], skipped_pushes, group) for group in AgsContext.MEASUREMENT_GROUPS}
    collar_warnings: list[AgsDiagnostic] = []

    def record_warning(code: AgsCode, reason: str, hole_id: str | None) -> None:
        collar_warnings.append(AgsDiagnostic(code, "warning", ags_context.sources, reason, hole_id=hole_id, group=LOCA))

    collars_df, distance_unit = build_collars(
        source[LOCA],
        scpg_df,
        tables,
        resolution,
        geometry_units,
        record_warning=record_warning if diagnostics is not None else None,
    )

    collections: list[DistanceCollection | IntervalCollection] = []
    stations: pd.DataFrame | None = None
    for group in AgsContext.MEASUREMENT_GROUPS:
        if group in AgsContext.DISTANCE_COLUMNS:
            depth_columns = {"distance": AgsContext.DISTANCE_COLUMNS[group]}
        else:
            from_column, to_column = AgsContext.INTERVAL_COLUMNS[group]
            depth_columns = {"from": from_column, "to": to_column}

        measurements = prepare_measurements(tables[group], group, depth_columns, collars_df)
        if measurements is None:
            continue

        group_units = geometry_units[group]
        # A distance table keeps its own unit; an interval table shares one unit between its endpoints.
        collection_unit = next((group_units[col] for col in depth_columns.values() if col in group_units), None)
        collection_depths = depths_in_unit(measurements, depth_columns.values(), group_units, collection_unit)
        collection_class = DistanceCollection if "distance" in depth_columns else IntervalCollection
        collections.append(
            collection_class(
                name=group,
                holes=hole_chunks(measurements["hole_index"]),
                table=collection_table(collection_depths, group, depth_columns, ags_context.get_units(group)),
                unit=collection_unit,
            )
        )

        # Only the first distance table is used when building the hole path geometry
        if stations is None and "distance" in depth_columns:
            depth = depth_columns["distance"]
            stations = path_stations(measurements, depth)
            stations["distance"] = scale_lengths(stations["distance"], depth, group_units, distance_unit)

    horn = prepare_horn(source[HORN], geometry_units[HORN], collars_df, distance_unit)
    path, holes = build_path(collars_df, stations, horn)

    properties = collars_df[["hole_index", "hole_id", "x", "y", "z"]].copy()
    properties["hole_id"] = properties["hole_id"].astype(str)
    properties["final"] = properties["target"] = properties["current"] = collars_df["final_depth"]

    collar_attributes = attribute_frame(collars_df.drop(columns=COLLAR_COLUMNS), "collars")
    describe_units(collar_attributes, {**ags_context.get_units(SCPG), **ags_context.get_units(LOCA)}, "collars")

    result = DownholeCollectionData(
        name=ags_context.filename,
        tags=tags,
        coordinate_reference_system=to_evo_crs(resolution.crs),
        path=path,
        holes=holes,
        properties=properties,
        attributes=None if collar_attributes.empty else collar_attributes,
        collections=collections,
        distance_unit=distance_unit,
        desurvey=None,
    )
    if diagnostics is not None:
        diagnostics.extend(
            AgsDiagnostic(
                code="unresolved_crs",
                severity="warning",
                sources=ags_context.sources,
                reason=(
                    f"{column} value '{value}' is not a recognised coordinate reference system, so it was ignored. "
                    "Use an EPSG code, such as 'EPSG:2193'."
                ),
                group=LOCA,
            )
            for column, value in ags_context.unresolved_crs()
        )
        diagnostics.extend(
            AgsDiagnostic(
                code="coordinates_ignored",
                severity="warning",
                sources=ags_context.sources,
                reason=f"{column} has {problem}, so it was kept as data but not used to position holes.",
                group=LOCA,
            )
            for column, problem in ags_context.unusable_geometry_columns().items()
        )
        diagnostics.extend(collar_warnings)
    return result


def to_evo_crs(crs_definition: int | str | None) -> EpsgCode | str | None:
    """Convert the coordinate reference system of an AGS file to the form used by a Downhole Collection.

    :param crs_definition: An EPSG code, "unspecified" or None when the AGS file has no coordinate reference system.
    :return: The EPSG code, or None when unspecified. A CRS given as a string without an EPSG code is returned as WKT.
    """
    if crs_definition is None or crs_definition == "unspecified":
        return None
    if isinstance(crs_definition, int):
        return EpsgCode(crs_definition)

    crs = CRS.from_user_input(crs_definition)
    epsg_code = crs.to_epsg()
    return EpsgCode(epsg_code) if epsg_code is not None else crs.to_wkt()


def prepare_measurements(
    table: pd.DataFrame,
    group: str,
    depth_columns: dict[str, str],
    collars_df: pd.DataFrame,
) -> pd.DataFrame | None:
    """Link the rows of a measurement table to their collars and order them by hole and depth.

    Tables with SCPG_TESN are matched to the collars on LOCA_ID and the SCPG_TESN of the imported push, so that rows of
    other pushes are never linked to a collar. Rows with a missing SCPG_TESN don't fall back to matching by LOCA_ID
    only, so they are dropped. Location-level tables (e.g. GEOL) are matched on LOCA_ID only. Rows without a matching
    collar are dropped. The table itself is left unchanged.

    :param table: The measurement table of an AGS group.
    :param group: The AGS group of the table.
    :param depth_columns: The depth columns of the group, keyed by the name they have in the Downhole Collection.
    :param collars_df: The collars, with their hole_index.
    :return: A copy of the table with a hole_index column and float depth columns, sorted by hole_index and the first
        depth column. None when there are no rows to convert.
    """
    if table.empty:
        logger.debug(f"AGS group {group} has no rows, skipping")
        return None

    missing_columns = [column for column in depth_columns.values() if column not in table.columns]
    if missing_columns:
        logger.warning(f"Skipping AGS group {group}, it has no {quoted_list(missing_columns)} column")
        return None

    measurements = table.assign(hole_index=collar_hole_index(table, collars_df))

    unmatched = measurements["hole_index"].isna()
    if unmatched.any():
        logger.warning(f"Dropping {unmatched.sum()} rows with unmatched collar key in measurement table {group}")
        measurements = measurements[~unmatched]
        if measurements.empty:
            logger.debug(f"AGS group {group} has no rows linked to a collar, skipping")
            return None

    depths = {
        column: pd.to_numeric(measurements[column], errors="coerce").astype("float64")
        for column in depth_columns.values()
    }
    first_depth_column = next(iter(depths))
    return (
        measurements.assign(hole_index=measurements["hole_index"].astype("int64"), **depths)
        .sort_values(["hole_index", first_depth_column])
        .reset_index(drop=True)
    )


def collar_hole_index(table: pd.DataFrame, collars_df: pd.DataFrame) -> np.ndarray:
    """Find the hole_index of the collar of each row of a measurement table.

    Tables with SCPG_TESN are matched on LOCA_ID and SCPG_TESN, others on LOCA_ID only. Rows with a missing key never
    match, as pandas would otherwise match them to collars with a missing key, such as GEOL-only ones.

    :param table: The measurement table of an AGS group.
    :param collars_df: The collars, with their LOCA_ID, SCPG_TESN and hole_index.
    :return: The float hole_index of each row, in the order of the table, NaN for the rows without a matching collar.
    """
    keys = ["LOCA_ID", "SCPG_TESN"] if "SCPG_TESN" in table.columns else ["LOCA_ID"]
    hole_index = np.full(len(table), np.nan)
    if not set(keys).issubset(collars_df.columns):
        return hole_index
    lookup = collars_df[[*keys, "hole_index"]].dropna(subset=keys).drop_duplicates(subset=keys, keep="first")
    keyed = table[keys].notna().all(axis=1).to_numpy()
    # A left merge on unique lookup keys keeps the rows and order of the table
    hole_index[keyed] = table.loc[keyed, keys].merge(lookup, on=keys, how="left")["hole_index"].to_numpy(dtype=float)
    return hole_index


def collection_table(
    measurements: pd.DataFrame,
    group: str,
    depth_columns: dict[str, str],
    units: Mapping[str, str] | None = None,
) -> pd.DataFrame:
    """Build the table of a collection from prepared measurements.

    The depth columns come first, named as the Downhole Collection expects them. All the other columns, including the
    LOCA_ID and SCPG_TESN keys, follow as attributes, described with their units when Evo knows them.

    :param measurements: The measurements of an AGS group, from prepare_measurements.
    :param group: The AGS group of the measurements.
    :param depth_columns: The depth columns of the group, keyed by the name they have in the Downhole Collection.
    :param units: The AGS units of the columns of the group, keyed by column.
    """
    evo_names = {column: name for name, column in depth_columns.items()}
    depths = measurements[list(evo_names)].rename(columns=evo_names)
    attributes = attribute_frame(measurements.drop(columns=["hole_index", *evo_names]), group)
    table = pd.concat([depths, attributes], axis=1)
    # Call describe_units after concat, as it sets unit metadata in table.attrs, which pandas can drop during concat
    describe_units(table, units or {}, group)
    return table


def to_evo_unit(ags_unit: str | None) -> str | None:
    """Find the Evo unit of an AGS unit.

    :param ags_unit: The unit as written in the AGS UNIT row.
    :return: The Evo unit, or None when there is no unit or Evo does not know it.
    """
    if ags_unit is None or not ags_unit.strip():
        return None
    unit = ags_unit.strip()
    unit = EVO_UNIT_ALIASES.get(unit, unit)
    return unit if is_unit_v1_0_1(unit) else None


def describe_units(attributes: pd.DataFrame, units: Mapping[str, str], source: str) -> None:
    """Describe the numeric attributes with their units, in the attrs the Evo SDK reads when uploading attributes.

    Units that Evo does not know are left out, with a warning.

    :param attributes: The attributes, updated in place.
    :param units: The AGS units of the columns, keyed by column.
    :param source: What the attributes belong to, for log messages.
    """
    descriptions: dict[str, AttributeDescription] = {}
    for name in attributes.columns:
        ags_unit = units.get(name)
        if not (ags_unit and ags_unit.strip()) or not is_numeric_attribute(attributes[name]):
            continue
        if (evo_unit := to_evo_unit(ags_unit)) is not None:
            descriptions[name] = AttributeDescription(unit=evo_unit)
        else:
            logger.warning(
                f"Unit {ags_unit!r} of attribute {name!r} of {source} is not an Evo unit; importing it without a unit"
            )
    if descriptions:
        attributes.attrs["attribute_descriptions"] = descriptions


def is_numeric_attribute(series: pd.Series) -> bool:
    """Whether a column is uploaded as a numeric attribute, the only kind of attribute with a unit."""
    return pd.api.types.is_numeric_dtype(series) and not pd.api.types.is_bool_dtype(series)


def hole_chunks(hole_index: pd.Series, holes: pd.Series | None = None) -> pd.DataFrame:
    """Locate the rows of each hole in a table that is sorted by hole_index.

    The offsets assume that the rows of each hole are contiguous and in increasing hole_index order.

    :param hole_index: The hole_index of each row of the table, sorted in increasing order.
    :param holes: When given, every one of these holes gets a chunk, with a count of zero when it has no rows.
        Otherwise only the holes with rows do.
    :return: The hole_index, offset and count of each chunk, with the data types of the Downhole Collection tables.
    :raises ValueError: If hole_index is not sorted.
    """
    if not hole_index.is_monotonic_increasing:
        raise ValueError("hole_index must be sorted in increasing order to locate the rows of each hole")
    counts = hole_index.value_counts()
    if holes is not None:
        counts = counts.reindex(holes.to_numpy(), fill_value=0)
    counts = counts.sort_index()

    return pd.DataFrame(
        {
            "hole_index": counts.index.to_numpy(dtype="int32"),
            "offset": (counts.cumsum() - counts).to_numpy(dtype="uint64"),
            "count": counts.to_numpy(dtype="uint64"),
        }
    )


def path_stations(measurements: pd.DataFrame, depth_column: str) -> pd.DataFrame:
    """Return the measured depths of a distance table as the stations of the hole paths.

    :param measurements: The measurements of a distance group, from prepare_measurements.
    :param depth_column: The depth column of the measurements.
    :return: The hole_index and distance of each measured depth, in the order of the measurements.
    """
    stations = measurements[["hole_index", depth_column]].dropna(subset=[depth_column])
    return stations.rename(columns={depth_column: "distance"}).reset_index(drop=True)


def prepare_horn(
    horn_df: pd.DataFrame, units: dict[str, str], collars_df: pd.DataFrame, distance_unit: str
) -> pd.DataFrame:
    """Link the HORN intervals to their collars, with their depths in the distance unit and their angles in degrees.

    Rows are dropped:

    - with a warning, when any of HORN_TOP, HORN_BASE, HORN_INCL or HORN_ORNT is not a finite number;
    - with a warning, when HORN_TOP is not above HORN_BASE, i.e. its depth is greater than or equal to HORN_BASE;
    - when they have no matching collar.

    :param horn_df: The HORN table, empty when the AGS file has none.
    :param units: The geometry units of the HORN table, from AgsContext.geometry_units.
    :param collars_df: The collars, with their LOCA_ID and hole_index.
    :param distance_unit: The distance unit of the hole paths.
    :return: The hole_index, HORN_TOP, HORN_BASE, dip and azimuth of each interval, ordered by hole and HORN_TOP.
    """
    empty = pd.DataFrame({column: pd.Series(dtype=dtype) for column, dtype in HORN_DTYPES.items()})
    if horn_df.empty:
        return empty
    missing_columns = [column for column in ("LOCA_ID", *HORN_COLUMNS) if column not in horn_df.columns]
    if missing_columns:
        logger.warning(f"Ignoring AGS group HORN, it has no {quoted_list(missing_columns)} column")
        return empty

    scaled = depths_in_unit(horn_df, ("HORN_TOP", "HORN_BASE"), units, distance_unit)
    values = {column: pd.to_numeric(scaled[column], errors="coerce").astype("float64") for column in HORN_COLUMNS}
    for column in ("HORN_INCL", "HORN_ORNT"):
        if units.get(column) == "rad":
            values[column] = values[column] * (180.0 / np.pi)
    horn = pd.DataFrame({"LOCA_ID": horn_df["LOCA_ID"], **values})

    valid = np.isfinite(horn[list(HORN_COLUMNS)].to_numpy()).all(axis=1) & (horn["HORN_TOP"] < horn["HORN_BASE"])
    if not valid.all():
        logger.warning(
            f"Ignoring {(~valid).sum()} HORN rows with a non-finite HORN_TOP, HORN_BASE, HORN_INCL or HORN_ORNT, "
            "or with HORN_TOP not above HORN_BASE"
        )
        horn = horn[valid]

    lookup = collars_df[["LOCA_ID", "hole_index"]].dropna(subset=["LOCA_ID"]).drop_duplicates(subset=["LOCA_ID"])
    linked = horn.merge(lookup, on="LOCA_ID", how="inner")
    if len(linked) < len(horn):
        logger.debug(f"Ignoring {len(horn) - len(linked)} HORN rows with unmatched LOCA_ID")

    linked = linked.rename(columns={"HORN_INCL": "dip", "HORN_ORNT": "azimuth"})
    return linked.sort_values(["hole_index", "HORN_TOP"]).reset_index(drop=True)[list(HORN_DTYPES)].astype(HORN_DTYPES)


def build_path(
    collars_df: pd.DataFrame, stations: pd.DataFrame | None, horn: pd.DataFrame | None = None
) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Build the path of the Downhole Collection and the chunks locating the stations of every hole in it.

    A hole whose final depth is below its deepest station, or that has no stations, gets a station at its final depth,
    so that the path covers all the measurements of the hole, such as GEOL intervals below the CPT readings. The top and
    base of the HORN intervals are added as stations, unless they are at or above the collar, so that each interval
    orients the part of the path between them, see orient_stations. The stations are ordered by depth in each hole.

    :param collars_df: The collars, with their hole_index and final_depth.
    :param stations: The hole_index and distance of the measured depths, from path_stations. None when there are none.
    :param horn: The HORN intervals, from prepare_horn. None or empty when the holes are vertical.
    :return: The path, with distance, dip and azimuth columns, and the chunks of all the holes.
    """
    distance_dtypes = {"hole_index": "int64", "distance": "float64"}
    if stations is None:
        stations = pd.DataFrame({column: pd.Series(dtype=dtype) for column, dtype in distance_dtypes.items()})
    stations = stations[list(distance_dtypes)].astype(distance_dtypes)

    final_depth = collars_df["final_depth"]
    deepest_station = collars_df["hole_index"].map(stations.groupby("hole_index")["distance"].max())
    needs_station = np.isfinite(final_depth) & (final_depth > 0) & ~(deepest_station >= final_depth)
    final_stations = pd.DataFrame(
        {"hole_index": collars_df.loc[needs_station, "hole_index"], "distance": final_depth[needs_station]}
    ).astype(distance_dtypes)
    stations = pd.concat([stations, final_stations], ignore_index=True)

    if horn is not None and not horn.empty:
        boundaries = pd.DataFrame(
            {
                "hole_index": np.concatenate([horn["hole_index"], horn["hole_index"]]),
                "distance": np.concatenate([horn["HORN_TOP"], horn["HORN_BASE"]]),
            }
        ).astype(distance_dtypes)
        boundaries = boundaries[boundaries["distance"] > 0].drop_duplicates()
        known = boundaries.merge(stations.drop_duplicates(), how="left", indicator=True)["_merge"].to_numpy() == "both"
        stations = pd.concat([stations, boundaries[~known]], ignore_index=True)

    stations = stations.sort_values(["hole_index", "distance"], kind="stable").reset_index(drop=True)
    path = orient_stations(stations, horn)
    return path[["distance", "dip", "azimuth"]], hole_chunks(path["hole_index"], collars_df["hole_index"])


def orient_stations(stations: pd.DataFrame, horn: pd.DataFrame | None) -> pd.DataFrame:
    """Add the dip and azimuth of each station, the orientation of the step of the path that ends at the station.

    A station takes the dip and azimuth of the HORN interval of its hole with HORN_TOP < distance <= HORN_BASE, the
    one with the deepest top when the intervals overlap. A station outside of all the intervals is vertical. A station
    that adds no length to the path, at the collar or at the depth of the previous station, takes the orientation of
    the next station of its hole, or of the previous one when there is no next station.

    :param stations: The hole_index and distance of the stations, ordered by depth in each hole.
    :param horn: The HORN intervals, from prepare_horn. None or empty when the holes are vertical.
    :return: The stations with float dip and azimuth columns, with a default index.
    """
    oriented = stations.reset_index(drop=True).astype({"hole_index": "int64", "distance": "float64"})
    previous = oriented.groupby("hole_index")["distance"].shift(1).fillna(0.0)
    no_length = (oriented["distance"] == previous).to_numpy()
    matched = np.zeros(len(oriented), dtype=bool)
    dip = np.full(len(oriented), DEFAULT_DIP)
    azimuth = np.full(len(oriented), DEFAULT_AZIMUTH)

    if horn is not None and not horn.empty:
        horn_by_hole = {hole_index: intervals for hole_index, intervals in horn.groupby("hole_index", sort=False)}
        all_distances = oriented["distance"].to_numpy(dtype=float)
        for hole_index, hole_stations in oriented.groupby("hole_index", sort=False):
            intervals = horn_by_hole.get(hole_index)
            if intervals is None:
                continue

            tops = intervals["HORN_TOP"].to_numpy(dtype=float)
            bases = intervals["HORN_BASE"].to_numpy(dtype=float)
            dips = intervals["dip"].to_numpy(dtype=float)
            azimuths = intervals["azimuth"].to_numpy(dtype=float)
            valid = ~np.isnan(tops) & ~np.isnan(bases) & (tops < bases)
            interval_order = np.flatnonzero(valid)[np.argsort(tops[valid], kind="stable")]
            station_rows = hole_stations.index.to_numpy()
            station_order = station_rows[np.argsort(all_distances[station_rows], kind="stable")]

            active = np.zeros(len(intervals), dtype=bool)
            highest_top: list[tuple[float, int, int]] = []
            earliest_base: list[tuple[float, int]] = []
            next_interval = 0
            for row in station_order:
                distance = all_distances[row]
                if not np.isfinite(distance):
                    continue
                while next_interval < len(interval_order) and tops[interval_order[next_interval]] < distance:
                    interval = interval_order[next_interval]
                    if bases[interval] >= distance:
                        active[interval] = True
                        heappush(highest_top, (-tops[interval], -interval, interval))
                        heappush(earliest_base, (bases[interval], interval))
                    next_interval += 1
                while earliest_base and earliest_base[0][0] < distance:
                    _, interval = heappop(earliest_base)
                    active[interval] = False
                while highest_top and not active[highest_top[0][2]]:
                    heappop(highest_top)
                if highest_top:
                    interval = highest_top[0][2]
                    matched[row] = True
                    dip[row] = dips[interval]
                    azimuth[row] = azimuths[interval]
        if outside := int((~matched & ~no_length).sum()):
            logger.info(f"{outside} path stations outside HORN intervals, assuming vertical")

    for column, values, default in (("dip", dip, DEFAULT_DIP), ("azimuth", azimuth, DEFAULT_AZIMUTH)):
        values[no_length] = np.nan
        filled = pd.Series(values, index=oriented.index).groupby(oriented["hole_index"]).bfill()
        oriented[column] = filled.groupby(oriented["hole_index"]).ffill().fillna(default).astype("float64")
    return oriented


def attribute_frame(df: pd.DataFrame, source: str) -> pd.DataFrame:
    """Convert the columns of a dataframe to data types that can be uploaded as attributes.

    Columns that cannot be represented as an attribute are dropped, with a warning when they hold unsupported data.

    :param df: The dataframe with the attribute columns.
    :param source: What the columns belong to, for log messages.
    """
    columns = {}
    for name in df.columns:
        series = attribute_series(df[name], source)
        if series is not None:
            columns[name] = series
    return pd.DataFrame(columns, index=df.index)


def attribute_series(series: pd.Series, source: str) -> pd.Series | None:
    """Convert a column to a data type that can be uploaded as an attribute.

    The data type is inferred from the values, ignoring missing ones, since AGS columns are often of object dtype
    holding values and pd.NA. Integers, floats, booleans, strings and datetimes are supported.

    :param series: The column to convert.
    :param source: What the column belongs to, for log messages.
    :return: The converted column, or None if it has no values or they are of an unsupported type.
    """
    kind = pd.api.types.infer_dtype(series, skipna=True)

    if kind == "integer":
        return series.astype("Int64")
    if kind in ("floating", "mixed-integer-float", "decimal"):
        return pd.to_numeric(series, errors="coerce").astype("float64")
    if kind == "boolean":
        return series.astype("boolean")
    if kind == "string":
        return series.astype("string")
    if kind in ("datetime64", "datetime", "date"):
        return pd.to_datetime(series, errors="coerce")

    if kind == "empty":
        logger.debug(f"Skipping attribute {series.name!r} of {source}, it has no values")
    else:
        logger.warning(f"Skipping attribute {series.name!r} of {source}, unsupported data type {kind!r}")
    return None


def select_first_pushes(scpg_df: pd.DataFrame) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Select the CPT push to import for each location.

    Multiple CPT pushes per location are not supported. Only the first push of each LOCA_ID in the order of the AGS
    data is imported. The SCPG_TESN values are not sorted, as they need not be numeric. A warning names the pushes of
    each location that are not imported.

    :param scpg_df: The SCPG table.
    :return: The SCPG rows of the imported pushes, one per LOCA_ID in the order of the AGS data, and the LOCA_ID and
        SCPG_TESN of the pushes that are not imported.
    """
    keys = ["LOCA_ID", "SCPG_TESN"]
    if scpg_df.empty or not set(keys).issubset(scpg_df.columns):
        return scpg_df.copy(), pd.DataFrame(columns=keys)

    imported = scpg_df[~scpg_df.duplicated(subset="LOCA_ID", keep="first")].reset_index(drop=True)

    pushes = scpg_df[keys].drop_duplicates()
    skipped = pushes[pushes.duplicated(subset="LOCA_ID", keep="first")].reset_index(drop=True)

    imported_tesn = dict(zip(imported["LOCA_ID"], imported["SCPG_TESN"]))
    for loca_id, skipped_tesn in skipped.groupby("LOCA_ID", sort=False)["SCPG_TESN"]:
        if len(skipped_tesn) == 1:
            not_imported = f"Push {quoted_list(skipped_tesn)} was"
        else:
            not_imported = f"Pushes {quoted_list(skipped_tesn)} were"
        logger.warning(
            f"Multiple CPT pushes found for LOCA_ID '{loca_id}'. "
            f"Only the first push ('{imported_tesn[loca_id]}') was imported. "
            f"{not_imported} not imported because multiple pushes per location are not currently supported."
        )

    return imported, skipped


def quoted_list(values: Iterable[object]) -> str:
    """Join values in quotes for a log message, e.g. "'2', '3' and '4'"."""
    quoted = [f"'{value}'" for value in values]
    if len(quoted) == 1:
        return quoted[0]
    return f"{', '.join(quoted[:-1])} and {quoted[-1]}"


def exclude_pushes(table: pd.DataFrame, pushes: pd.DataFrame, group: str) -> pd.DataFrame:
    """Remove the rows of the given CPT pushes from a table keyed by SCPG_TESN.

    This keeps the data of the pushes that are not imported out of every CPT group, such as SCPT and SCPP, so it is
    never merged with the data of the imported push. Tables without SCPG_TESN, such as GEOL, are returned unchanged.
    The table itself is left unchanged.

    :param table: The table of an AGS group.
    :param pushes: The LOCA_ID and SCPG_TESN of the pushes to remove, from select_first_pushes.
    :param group: The AGS group of the table.
    :return: The rows of the table that do not belong to the pushes.
    """
    keys = ["LOCA_ID", "SCPG_TESN"]
    if pushes.empty or table.empty or not set(keys).issubset(table.columns):
        return table

    matches = table[keys].merge(pushes[keys].drop_duplicates(), on=keys, how="left", indicator=True)
    excluded = (matches["_merge"] == "both").to_numpy()
    if not excluded.any():
        return table

    logger.debug(f"Excluding {excluded.sum()} rows of CPT pushes that are not imported from AGS group {group}")
    return table[~excluded]


def scale_lengths(values: pd.Series, column: str, units: dict[str, str], target_unit: str) -> pd.Series:
    """Scale derived geometry only; matching units need no conversion factor."""
    source_unit = units.get(column)
    if source_unit is None or source_unit == target_unit:
        return values
    if source_unit not in METRES_PER_UNIT or target_unit not in METRES_PER_UNIT:
        if values.isna().all():
            return values
        raise AgsFileInvalidException(
            f"Cannot convert {column} from {source_unit!r} to {target_unit!r} for shared geometry. "
            "Use matching units or a supported conversion.",
            code="invalid_coordinates",
            group=column.partition("_")[0],
        )
    converted: pd.Series = values * (METRES_PER_UNIT[source_unit] / METRES_PER_UNIT[target_unit])
    return converted


def depths_in_unit(
    table: pd.DataFrame, columns: Iterable[str], units: dict[str, str], target: str | None
) -> pd.DataFrame:
    """Return a table with only the mismatched depth columns rescaled, never changing the source."""
    if target is None:
        return table
    changed = {
        col: scale_lengths(pd.to_numeric(table[col], errors="coerce").astype("float64"), col, units, target)
        for col in columns
        if col in units and units[col] != target
    }
    return table.assign(**changed) if changed else table


def final_depths(
    collars_df: pd.DataFrame, tables: dict[str, pd.DataFrame], units: dict[str, dict[str, str]], distance_unit: str
) -> pd.Series:
    """Find the final depth of each collar.

    The rows are linked to the collars as in prepare_measurements, see collar_hole_index, so only the depths of the
    rows that are imported count.

    :param collars_df: The collars, with their LOCA_ID, SCPG_TESN and hole_index.
    :param tables: The measurement tables, keyed by AGS group.
    :param units: The source units of the geometry columns, keyed by group and column.
    :param distance_unit: The unit of the final depths.
    :return: The deepest SCPT_DPTH of the imported push or GEOL_BASE, in the distance unit, indexed by hole_index.
    """
    depths: list[pd.Series] = []
    for group, column in ((SCPT, "SCPT_DPTH"), (GEOL, "GEOL_BASE")):
        table = tables.get(group, pd.DataFrame())
        if not {"LOCA_ID", column}.issubset(table.columns):
            continue
        deepest = pd.to_numeric(table[column], errors="coerce").groupby(collar_hole_index(table, collars_df)).max()
        depths.append(scale_lengths(deepest, column, units[group], distance_unit))

    if not depths:
        return pd.Series(dtype="float64")
    return pd.concat(depths, axis=1).max(axis=1)


def build_collars(
    loca_df: pd.DataFrame,
    scpg_df: pd.DataFrame,
    tables: dict[str, pd.DataFrame],
    resolution: CoordinateResolution,
    units: dict[str, dict[str, str]],
    record_warning: OnCollarWarning | None = None,
) -> tuple[pd.DataFrame, str]:
    """Builds the collars, one per location, with the LOCA_ID as hole_id.

    A location gets a collar when it has an imported CPT push in SCPG, or GEOL data and a LOCA row. The measurements
    of all its groups are linked to this collar through its hole_index. The collars of the CPT locations come first,
    in the order of the SCPG table, followed by the GEOL-only locations in the order of the LOCA table.

    The final depth of a collar is the deepest SCPT_DPTH of its imported push or GEOL_BASE of its location.

    :param loca_df: The LOCA table.
    :param scpg_df: The SCPG rows of the imported pushes, one per LOCA_ID, from select_first_pushes.
    :param tables: The measurement tables, keyed by AGS group, without the rows of the pushes that are not imported.
    :param resolution: The coordinate pair and CRS shared by the imported locations, from resolve_coordinates.
    :param units: The source units of the geometry columns, keyed by group and column.
    :param record_warning: Optional callback for problems with dropped or imported collars.
    :return: A DataFrame with a row per collar. The standard columns (hole_index, hole_id, x, y, z, final_depth) come
        first, followed by the LOCA_ID and the SCPG_TESN of the imported push, and the other LOCA and SCPG columns;
        also returns the unit of the depths, elevations and linear x/y. Longitude and latitude stay in degrees.
    """
    collars = []
    cpt_loca_ids = pd.Series(dtype="object")
    if not scpg_df.empty and "LOCA_ID" in scpg_df.columns:
        collars.append(scpg_df.merge(loca_df, on="LOCA_ID", how="left"))
        cpt_loca_ids = scpg_df["LOCA_ID"]

    geol_df = tables.get(GEOL, pd.DataFrame())
    if "LOCA_ID" in geol_df.columns and "LOCA_ID" in loca_df.columns:
        geol_only = loca_df["LOCA_ID"].isin(geol_df["LOCA_ID"]) & ~loca_df["LOCA_ID"].isin(cpt_loca_ids)
        collars.append(loca_df[geol_only].assign(SCPG_TESN=pd.NA))

    collars = [df for df in collars if not df.empty]
    collars_df = pd.concat(collars, ignore_index=True) if collars else loca_df.iloc[0:0].copy()
    if "LOCA_ID" not in collars_df.columns:
        collars_df["LOCA_ID"] = pd.Series(dtype="object")
    if "SCPG_TESN" not in collars_df.columns:
        collars_df["SCPG_TESN"] = pd.Series(dtype="object")

    duplicates = collars_df["LOCA_ID"].duplicated(keep="first")
    if duplicates.any():
        logger.error(
            f"Dropping {duplicates.sum()} duplicate collar entries with the same LOCA_ID, keeping first occurrence"
        )
        collars_df = collars_df[~duplicates].reset_index(drop=True)

    collars_df["hole_index"] = range(1, len(collars_df) + 1)
    collars_df["hole_id"] = collars_df["LOCA_ID"].astype(str)
    crs_unit = assign_coordinates(collars_df, resolution)
    family = resolution.family
    collars_df = exclude_unlocated_collars(collars_df, family, record_warning)
    # exclude_unlocated_collars rejects the file when no hole has a coordinate pair
    assert family is not None
    report_missing_crs(collars_df, family, resolution.crs, record_warning)
    loca_units = units[LOCA]
    if family == "geographic":
        for axis, column in zip(("x", "y"), COORDINATE_COLUMNS[family].pair, strict=True):
            if loca_units[column] == "rad":
                collars_df[axis] = np.rad2deg(collars_df[axis])
        distance_unit = measured_depth_unit(units)
    else:
        x_col, y_col = COORDINATE_COLUMNS[family].pair
        distance_unit = crs_unit or loca_units[x_col]
        collars_df["x"] = scale_lengths(collars_df["x"], x_col, loca_units, distance_unit)
        collars_df["y"] = scale_lengths(collars_df["y"], y_col, loca_units, distance_unit)
    assign_elevations(collars_df, family, loca_units, distance_unit, record_warning)
    assign_vertical_datum(collars_df, family)
    depths = final_depths(collars_df, tables, units, distance_unit)
    collars_df["final_depth"] = collars_df["hole_index"].map(depths).astype("float64")

    key_cols = ["LOCA_ID", "SCPG_TESN"]
    other_cols = collars_df.columns.difference(COLLAR_COLUMNS + key_cols, sort=False).tolist()
    return collars_df[COLLAR_COLUMNS + key_cols + other_cols], distance_unit


def report_missing_crs(
    collars: pd.DataFrame,
    family: CoordinateFamily,
    shared_crs: ResolvedCrs | None,
    warn: OnCollarWarning | None = None,
) -> None:
    """Warn for the retained collars without a reference for their coordinate pair.

    Unrecognised references are reported once per value by create_from_parsed_ags instead.
    """
    column = COORDINATE_COLUMNS[family].reference
    values = collars.get(column, pd.Series("", index=collars.index)).astype("string").fillna("").str.strip()
    missing = collars.loc[values.eq(""), "hole_id"].tolist()
    if not missing:
        return
    if shared_crs is not None:
        logger.warning(f"No CRS declared for LOCA_IDs: {missing}, assuming {shared_crs}")
    if warn is None:
        return
    if shared_crs is None:
        reason = f"No {column} reference was supplied. The coordinates were imported without a CRS."
        if len(missing) == len(collars):
            warn("missing_crs", reason, None)
            return
    else:
        reason = f"No {column} reference was supplied. The collection's CRS ({shared_crs}) was assumed."
    for hole in missing:
        warn("missing_crs", reason, hole)


def measured_depth_unit(units: dict[str, dict[str, str]]) -> str:
    """Return the unit of the first measured depths, else of LOCA_GL, else metres."""
    for group in AgsContext.MEASUREMENT_GROUPS:
        if group in AgsContext.DISTANCE_COLUMNS:
            columns: tuple[str, ...] = (AgsContext.DISTANCE_COLUMNS[group],)
        else:
            columns = AgsContext.INTERVAL_COLUMNS[group]
        group_units = units.get(group, {})
        unit = next((group_units[column] for column in columns if column in group_units), None)
        if unit is not None:
            return unit
    return units.get(LOCA, {}).get(COORDINATE_COLUMNS["geographic"].elevation, "m")


def assign_coordinates(collars_df: pd.DataFrame, resolution: CoordinateResolution) -> str | None:
    """Assign the x and y of the collars from the coordinate pair shared by the imported locations.

    :return: The linear unit of the projected CRS axes, or None for a geographic, local or missing CRS.
    """
    if resolution.crs is None:
        logger.warning("CRS is unavailable; coordinate columns cannot be verified.")
    elif resolution.crs == UNSPECIFIED_CRS:
        logger.warning("CRS is local or unspecified; using local grid coordinates.")

    if resolution.family is None:
        collars_df["x"] = collars_df["y"] = pd.Series(np.nan, index=collars_df.index, dtype="float64")
    else:
        x_column, y_column = COORDINATE_COLUMNS[resolution.family].pair
        collars_df["x"] = numeric_column(collars_df, x_column)
        collars_df["y"] = numeric_column(collars_df, y_column)
    return coordinate_axis_unit(resolution.crs)


def exclude_unlocated_collars(
    collars_df: pd.DataFrame,
    family: CoordinateFamily | None,
    record_warning: OnCollarWarning | None = None,
) -> pd.DataFrame:
    """Drop the collars without finite x and y, renumber the rest, and fail when no collar is located.

    :param family: The coordinate family the x and y were assigned from, None when no hole has a coordinate pair.
    :param record_warning: Optional callback for each dropped collar while others remain.
    """
    located = np.isfinite(collars_df["x"]) & np.isfinite(collars_df["y"])
    holes = collars_df.loc[~located, "hole_id"].tolist()
    if holes:
        logger.warning(f"Excluding collars and measurements without complete finite coordinates for holes: {holes}")
    if not located.any():
        expected = expected_coordinate_columns(family)
        raise AgsFileInvalidException(
            f"No holes have a complete finite coordinate pair in the LOCA table; expected {expected}.",
            code="invalid_coordinates",
            reason=f"No holes have a complete finite coordinate pair. Fill in {expected}.",
        )
    if record_warning is not None:
        for hole_id in holes:
            record_warning(
                "hole_dropped",
                "The hole has no complete finite coordinate pair; its collar and measurements were not imported.",
                str(hole_id),
            )

    collars_df = collars_df.loc[located].reset_index(drop=True)
    collars_df["hole_index"] = range(1, len(collars_df) + 1)
    return collars_df


def expected_coordinate_columns(family: CoordinateFamily | None) -> str:
    """Describe the coordinate column pairs searched for the collars, all of them when no family was chosen."""
    searched = [family] if family is not None else list(COORDINATE_COLUMNS)
    return " or ".join("/".join(COORDINATE_COLUMNS[candidate].pair) for candidate in searched)


def numeric_column(collars_df: pd.DataFrame, column: str) -> pd.Series:
    """Return a column as floats, with NaN where the column or its values are missing."""
    if column not in collars_df:
        return pd.Series(np.nan, index=collars_df.index, dtype=float)
    return pd.to_numeric(collars_df[column], errors="coerce").astype(float)


def assign_elevations(
    collars_df: pd.DataFrame,
    family: CoordinateFamily,
    units: dict[str, str],
    distance_unit: str,
    record_warning: OnCollarWarning | None = None,
) -> None:
    """Assign the elevation field associated with the selected coordinate family."""
    column = COORDINATE_COLUMNS[family].elevation
    elevation = scale_lengths(numeric_column(collars_df, column), column, units, distance_unit)

    invalid = ~np.isfinite(elevation)
    if invalid.any():
        holes = collars_df.loc[invalid, "hole_id"].tolist()
        logger.warning(f"No valid z coordinate data found in {column} for holes: {holes}, defaulting to 0.0")
        if record_warning is not None:
            for hole in holes:
                record_warning(
                    "ground_level_defaulted", f"{column} is missing or invalid; ground level was set to zero.", hole
                )
    collars_df["z"] = elevation.mask(invalid, 0.0)


def assign_vertical_datum(collars_df: pd.DataFrame, family: CoordinateFamily) -> None:
    """Preserve LOCA_DATM and warn when LOCA_GL has no declared vertical datum."""
    datum = collars_df.get("LOCA_DATM", pd.Series(pd.NA, index=collars_df.index))
    datum = datum.astype("string").str.strip()
    missing = datum.isna() | datum.eq("")

    if COORDINATE_COLUMNS[family].elevation == "LOCA_GL" and missing.any():
        holes = collars_df.loc[missing, "hole_id"].tolist()
        logger.warning(f"LOCA_GL used without a declared vertical datum (LOCA_DATM) for holes: {holes}")

    collars_df["LOCA_DATM"] = datum.mask(missing, "undeclared")


def coordinate_axis_unit(crs_definition: ResolvedCrs | None) -> str | None:
    """Return a projected CRS axis unit, rejecting unsupported or non-horizontal CRSs."""
    if crs_definition is None or crs_definition == UNSPECIFIED_CRS:
        return None
    crs = CRS.from_user_input(crs_definition)
    if crs.is_projected:
        axes = crs.axis_info
        for unit, metres in METRES_PER_UNIT.items():
            if axes and all(isclose(axis.unit_conversion_factor, metres, rel_tol=1e-12) for axis in axes):
                return unit
        raise AgsFileInvalidException(
            "The projected CRS axes must share one supported linear unit for downhole geometry.",
            code="invalid_coordinates",
            group=LOCA,
        )
    if crs.is_geographic:
        return None
    raise AgsFileInvalidException(
        f"CRS {crs_definition} is neither projected nor geographic.",
        code="invalid_coordinates",
        reason="The declared CRS cannot be used to select the AGS coordinate columns.",
    )
