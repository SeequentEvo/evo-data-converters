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

import math
import re
from dataclasses import dataclass, field
from functools import cache
from io import StringIO
from pathlib import Path
from typing import Final, Literal, NamedTuple, TypedDict

import numpy as np
import pandas as pd
from evo_schemas.elements.unit_length import UnitLength_V1_0_1_UnitCategories
from pyproj import CRS
from pyproj.exceptions import CRSError
from python_ags4 import AGS4
from python_ags4.AGS4 import AGS4Error

import evo.logging

from ..diagnostics import AgsCode, AgsDiagnostic, AgsSource
from .pandas_utils import coerce_to_object_int

logger = evo.logging.getLogger("data_converters")

# AGS group name constants
LOCA = "LOCA"
SCPG = "SCPG"
SCPT = "SCPT"
SCPP = "SCPP"
GEOL = "GEOL"
PROJ = "PROJ"
UNIT = "UNIT"
HORN = "HORN"

CoordinateFamily = Literal["national", "local", "geographic"]
# A CRS resolved from an AGS file: an EPSG code, or "unspecified" for a local grid, the only CRS string Evo accepts
ResolvedCrs = int | Literal["unspecified"]
UNSPECIFIED_CRS: Final = "unspecified"


class CoordinateColumns(NamedTuple):
    """The LOCA columns of a coordinate family."""

    x: str
    y: str
    reference: str
    elevation: str

    @property
    def pair(self) -> tuple[str, str]:
        """The x and y columns."""
        return self.x, self.y


CRS_COLUMNS: tuple[str, ...] = ("LOCA_GREF", "LOCA_LLZ")
# The LOCA columns of each coordinate family, in order of preference when tied
COORDINATE_COLUMNS: dict[CoordinateFamily, CoordinateColumns] = {
    "geographic": CoordinateColumns(x="LOCA_LON", y="LOCA_LAT", reference="LOCA_LLZ", elevation="LOCA_GL"),
    "national": CoordinateColumns(x="LOCA_NATE", y="LOCA_NATN", reference="LOCA_GREF", elevation="LOCA_GL"),
    "local": CoordinateColumns(x="LOCA_LOCX", y="LOCA_LOCY", reference="LOCA_LREF", elevation="LOCA_LOCZ"),
}


@dataclass(frozen=True)
class CoordinateResolution:
    """The coordinate pair and CRS that position the imported locations of an AGS file.

    :param family: The LOCA coordinate family used by all the locations, or None when no location has a complete pair.
    :param crs: The EPSG code, "unspecified" for a local grid, or None when no CRS is declared.
    :param ignored: Why the other coordinate pairs present for every location could not be used, to report them.
    """

    family: CoordinateFamily | None = None
    crs: ResolvedCrs | None = None
    ignored: tuple[str, ...] = field(default=(), compare=False)


@dataclass(frozen=True)
class _FamilyCandidate:
    """How well one coordinate family can position the imported locations."""

    family: CoordinateFamily
    x_column: str
    y_column: str
    covered_locations: frozenset[str]
    crs: ResolvedCrs | None = None
    problem: "AgsFileInvalidException | None" = None

    @property
    def tier(self) -> int:
        """Rank of the CRS: an EPSG code first, then a local grid, then no CRS."""
        if isinstance(self.crs, int):
            return 0
        return 1 if self.crs is not None else 2


# CRS names used in AGS files that pyproj does not recognise, keyed in upper case without spaces, "_" or "-"
CRS_NAME_ALIASES: dict[str, ResolvedCrs] = {
    # AGS standard grid references
    "OSGB": 27700,
    "OSI": 29902,
    "ITM": 2157,
    "LOCAL": "unspecified",
    # Other national grids
    "BNG": 27700,
    "NZTM": 2193,
    "NZTM2000": 2193,
    "RD": 28992,
    "RDNEW": 28992,
    "RDOLD": 28991,
    "LAMBERT93": 2154,
    "BELG72": 31370,
    "ETRS89LAEA": 3035,
    "ETRS89LCC": 3034,
    "HGRS87": 2100,
    "PTTM06": 3763,
}
# Zoned grids, such as "UTM 33N" for WGS 84 / UTM zone 33N and "MGA55" for GDA94 / MGA zone 55
_UTM_ZONE_PATTERN = re.compile(r"UTM(?:ZONE)?(?P<zone>\d{1,2})(?P<hemisphere>[NS])")
_MGA_ZONE_PATTERN = re.compile(r"MGA(?:ZONE)?(?P<zone>\d{2})")
_ETRS89_UTM_ZONE_PATTERN = re.compile(r"ETRS89UTM(?P<zone>\d{2})N")

PARSE_FAILURE_REASON = "The AGS contents could not be parsed. Check the file format and required groups."

# python-ags4 rows that describe the validation run rather than a rule broken by the file
VALIDATOR_PROCESS_KEYS: tuple[str, ...] = ("General", "Validator Process Error")

# Unit of the DMS columns once converted to decimal degrees, as AGS abbreviates it
DMS_UNIT = "deg"
GEOGRAPHIC_UNITS = {
    "deg": "dega",
    "dega": "dega",
    "degree": "dega",
    "degrees": "dega",
    "rad": "rad",
    "radian": "rad",
    "radians": "rad",
}
EVO_LENGTH_UNITS = frozenset(unit.value for unit in UnitLength_V1_0_1_UnitCategories)
_HEMISPHERES = ("N", "S", "E", "W")
_DMS_PATTERN = re.compile(
    r"(?P<sign>[+-])?"
    r"(?:(?P<degrees>\d+):(?P<minutes>\d+(?:\.\d+)?)(?::(?P<seconds>\d+(?:\.\d+)?))?"
    r"|(?P<decimal>\d+(?:\.\d*)?|\.\d+))"
)


def parse_dms(value: object) -> float:
    """Convert an AGS DMS value, such as "51:28:52.498", to decimal degrees.

    Accepts degrees:minutes:seconds and degrees:minutes with an optional sign, or an optional N, S, E or W hemisphere
    before or after the value, where S and W are negative. Values in decimal degrees are returned as they are.

    :param value: The DMS value.
    :return: The value in decimal degrees, or NaN when it is missing or cannot be read.
    """
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    if not isinstance(value, str):
        return math.nan

    text = value.strip().upper()
    hemisphere = None
    if text and text[0] in _HEMISPHERES:
        hemisphere, text = text[0], text[1:].strip()
    elif text and text[-1] in _HEMISPHERES:
        hemisphere, text = text[-1], text[:-1].strip()

    match = _DMS_PATTERN.fullmatch(text)
    if match is None or (hemisphere is not None and match["sign"] is not None):
        return math.nan

    if match["decimal"] is not None:
        magnitude = float(match["decimal"])
    else:
        # The non-decimal alternative of _DMS_PATTERN always matches degrees and minutes
        minutes = float(match["minutes"])
        seconds = float(match["seconds"] or 0)
        if minutes >= 60 or seconds >= 60 or (match["seconds"] is not None and "." in match["minutes"]):
            return math.nan
        magnitude = int(match["degrees"]) + minutes / 60 + seconds / 3600

    negative = match["sign"] == "-" or hemisphere in ("S", "W")
    return -magnitude if negative else magnitude


def dms_to_degrees(series: pd.Series, column: str) -> pd.Series:
    """Convert a column of AGS DMS values to decimal degrees, with a warning for the values that cannot be read.

    :param series: The DMS values.
    :param column: The name of the column, for log messages.
    :return: The values in decimal degrees, NaN where they are missing or cannot be read.
    """
    degrees = series.map(parse_dms).astype("float64")
    unread = _populated(series) & degrees.isna()
    if unread.any():
        logger.warning(
            f"Could not read {unread.sum()} values of {column} as degrees, minutes and seconds; treating them as missing"
        )
    return degrees


def _populated(series: pd.Series) -> pd.Series:
    """Return which values are present and not blank."""
    populated: pd.Series = series.notna() & series.astype(str).str.strip().ne("")
    return populated


def _finite(table: pd.DataFrame, column: str) -> pd.Series:
    """Return which values of a column are finite numbers, False for all the rows when the column is missing."""
    if column not in table:
        return pd.Series(False, index=table.index)
    values = pd.to_numeric(table[column], errors="coerce").astype(float)
    return pd.Series(np.isfinite(values.to_numpy()), index=table.index)


def _describe_unit(unit: str | None) -> str:
    return f"'{unit}'" if unit else "no unit"


def _unit_problem(unit: str | None) -> str:
    return f"unsupported unit '{unit}'" if unit else "no unit"


def _normalize_crs_value(value: object) -> str | None:
    if pd.isna(value) or not str(value).strip():
        return None
    return str(value).upper().strip()


def _defined_epsg(code: int) -> int | None:
    try:
        CRS.from_epsg(code)
    except CRSError:
        return None
    return code


@cache
def resolve_crs_name(value: str) -> ResolvedCrs | None:
    """Resolve the CRS named in LOCA_GREF or LOCA_LLZ to an EPSG code.

    Accepts the AGS grid references and the other grid names of `CRS_NAME_ALIASES`, any name or code pyproj
    recognises, such as "EPSG:2193" or "WGS 84", and zoned grids such as "UTM33N", "UTM55S", "MGA55" and
    "ETRS89_UTM32N".

    :param value: The normalized CRS name, in upper case.
    :return: The EPSG code, "unspecified" for a local grid, or None when the CRS cannot be resolved to an EPSG code.
    """
    compact = re.sub(r"[\s_-]", "", value)
    if compact in CRS_NAME_ALIASES:
        return CRS_NAME_ALIASES[compact]

    for candidate in (value, "".join(value.split())):
        try:
            crs = CRS.from_user_input(candidate)
        except CRSError:
            continue
        return crs.to_epsg()

    if utm := _UTM_ZONE_PATTERN.fullmatch(compact):
        zone = int(utm["zone"])
        return (32600 if utm["hemisphere"] == "N" else 32700) + zone if 1 <= zone <= 60 else None
    if mga := _MGA_ZONE_PATTERN.fullmatch(compact):
        return _defined_epsg(28300 + int(mga["zone"]))
    if etrs89_utm := _ETRS89_UTM_ZONE_PATTERN.fullmatch(compact):
        zone = int(etrs89_utm["zone"])
        return 25800 + zone if 28 <= zone <= 38 else None
    return None


class AgsFileInvalidException(Exception):
    """Raised when an AGS file is invalid.

    This can be due to IO errors, corruption, file not conforming to
    specification, or missing importable groups.

    The keyword-only fields describe the failure for diagnostics. ``reason`` is the user-facing remedy and defaults
    to the first positional argument. ``diagnostics`` holds one entry per validator row when the file breaks AGS rules.
    """

    def __init__(
        self,
        *args: object,
        code: AgsCode = "invalid_file_format",
        reason: str | None = None,
        rule: str | None = None,
        group: str | None = None,
        line: int | None = None,
        diagnostics: tuple[AgsDiagnostic, ...] = (),
    ) -> None:
        super().__init__(*args)
        self.code = code
        self.reason = reason or (str(args[0]) if args else PARSE_FAILURE_REASON)
        self.rule = rule
        self.group = group
        self.line = line
        self.diagnostics = diagnostics


class AgsIncompatibleMergeError(ValueError):
    """Raised when AGS contexts cannot be merged due to project, CRS or unit metadata."""

    def __init__(
        self,
        message: str,
        *,
        group: str | None = None,
        reason: str = "Files with the same PROJ_ID must have compatible coordinate reference systems, "
        "project metadata and column units.",
    ) -> None:
        super().__init__(message)
        self.group = group
        self.reason = reason


class AgsValidationRow(TypedDict):
    line: str | int
    group: str
    desc: str


class AgsContext:
    """In-memory context for working with AGS data.

    Provides parsing, validation, table access, and serialization utilities for AGS4 files.
    Handles type conversions, metadata extraction, and merging of multiple AGS contexts.
    """

    _tables: dict[str, pd.DataFrame]
    _headings: dict[str, list[str]]
    _units: dict[str, dict[str, str]]
    _filename: str | None
    sources: tuple[AgsSource, ...]

    # Groups required to import an AGS file as a DownholeCollection
    REQUIRED_GROUPS: tuple[str, ...] = (LOCA, SCPG, SCPT)
    # Non-measurement groups to retain for metadata/geometry
    RETAINED_GROUPS: tuple[str, ...] = (PROJ, UNIT, HORN)
    # Groups that contain measurement data
    MEASUREMENT_GROUPS: tuple[str, ...] = (SCPT, SCPP, GEOL)
    # Depth column of the measurement groups taken at a distance down the hole
    DISTANCE_COLUMNS: dict[str, str] = {SCPT: "SCPT_DPTH"}
    # Top and base depth columns of the measurement groups taken over an interval of the hole
    INTERVAL_COLUMNS: dict[str, tuple[str, str]] = {SCPP: ("SCPP_TOP", "SCPP_BASE"), GEOL: ("GEOL_TOP", "GEOL_BASE")}
    # Groups whose rows are combined when merging contexts, the other groups are kept from the first context
    MERGED_GROUPS: tuple[str, ...] = (LOCA, SCPG, HORN, *MEASUREMENT_GROUPS)
    # Columns identifying a row of a merged group, rows of the other merged groups are compared on all columns
    MERGE_KEYS: dict[str, tuple[str, ...]] = {LOCA: ("LOCA_ID",), SCPG: ("LOCA_ID", "SCPG_TESN")}

    # AGS validation rules that are ignored during file checks
    IGNORED_RULES: tuple[str, ...] = (
        # 2a: Each line should be terminated by CR and LF characters
        # Files from various sources use Unix line endings (LF only)
        # This is a formatting issue that doesn't affect data integrity
        "AGS Format Rule 2a",
        # 8: Data values shall match their specified data types
        # We handle type conversions ourselves and allow lenient parsing
        "AGS Format Rule 8",
        # 10b: Required fields must not be empty
        # Some TYPE entries may have empty values for legacy compatibility
        "AGS Format Rule 10b",
        # 16: Each data file shall contain the ABBR GROUP when abbreviations have been included in the data file.
        # Abbreviations are not always defined, and sometime erroneously detected.
        "AGS Format Rule 16",
    )

    # AGS type codes mapped to the kind of value they are converted to
    TYPE_VALUE_KIND: dict[str, str] = {
        # integers
        "0DP": "int",
        # floats
        "1DP": "float",
        "2DP": "float",
        "3DP": "float",
        "4DP": "float",
        "5DP": "float",
        "MC": "float",  # Moisture content
        # scientific notation - treat as float
        "0SCI": "float",
        "1SCI": "float",
        "2SCI": "float",
        "3SCI": "float",
        "4SCI": "float",
        # significant figures - treat as float
        "1SF": "float",
        "2SF": "float",
        "3SF": "float",
        "4SF": "float",
        # datetime
        "DT": "datetime",
        # timedelta (elapsed time)
        "T": "timedelta",
        # boolean
        "YN": "bool",
        # degrees:minutes:seconds - converted to decimal degrees
        "DMS": "dms",
        # Note: ID, PA, PT, PU, RL, U, X, XN types fall back to string (default)
    }
    # Value kinds whose UNIT row entry is only used during the conversion, so it does not describe the converted values
    UNITLESS_VALUE_KINDS: tuple[str, ...] = ("datetime", "timedelta", "bool")
    # Python date formats of the AGS datetime units
    DATETIME_FORMATS: dict[str, str] = {
        "yyyy-mm-ddThh:mm": "%Y-%m-%dT%H:%M",
        "yyyy-mm-dd": "%Y-%m-%d",
        "dd/mm/yyyy": "%d/%m/%Y",
        "dd-mm-yyyy": "%d-%m-%Y",
        "day": "%d",
        "month": "%m",
        "yr": "%Y",
        "hhmm": "%H%M",
        "hhmmss": "%H%M%S",
    }
    # pandas timedelta units of the AGS elapsed time units
    TIMEDELTA_UNITS: dict[str, str] = {"s": "s", "min": "min", "hr": "h"}

    LINEAR_COLUMNS: dict[str, tuple[str, ...]] = {
        LOCA: (
            *COORDINATE_COLUMNS["national"].pair,
            *COORDINATE_COLUMNS["local"].pair,
            COORDINATE_COLUMNS["national"].elevation,
            COORDINATE_COLUMNS["local"].elevation,
        ),
        SCPT: (DISTANCE_COLUMNS[SCPT],),
        **INTERVAL_COLUMNS,
        HORN: ("HORN_TOP", "HORN_BASE"),
    }
    # Angles that orient the hole paths, in degrees or radians
    ANGULAR_COLUMNS: dict[str, tuple[str, ...]] = {HORN: ("HORN_INCL", "HORN_ORNT")}
    # Groups read to build the downhole collection: collars, measurements and hole orientation
    GEOMETRY_GROUPS: tuple[str, ...] = (LOCA, *MEASUREMENT_GROUPS, HORN)
    # LOCA columns that can position locations, used only when they have a usable unit
    GEOMETRY_COLUMNS: tuple[str, ...] = (*LINEAR_COLUMNS[LOCA], *COORDINATE_COLUMNS["geographic"].pair)

    def __init__(self) -> None:
        self._tables = dict()
        self._headings = dict()
        self._units = dict()
        self._filename = None
        self.sources = ()

    @property
    def filename(self) -> str:
        """Gets the filename of the AGS file, if available.

        Fallback (e.g. StringIO): combine PROJ_NAME and PROJ_ID from PROJ table.

        :returns: filename or combined project identifier
        :raises ValueError: if neither filename or project identifiers are available
        """
        if self._filename is not None:
            return self._filename
        elif PROJ in self._tables:
            row = self._tables[PROJ].iloc[0]
            name = row.get("PROJ_NAME")
            proj_id = row.get("PROJ_ID")
            parts = [str(p).strip() for p in (name, proj_id) if isinstance(p, str) and p.strip()]
            if parts:
                return " - ".join(parts)
        raise ValueError("Filename not available and PROJ_NAME/PROJ_ID not found in PROJ table")

    def parse_ags(self, filepath: Path | str | StringIO) -> None:
        """Parses an AGS file to dataframes for each table.

        Table and Headings are available through the `tables` and `headings` properties,
        or getters for specific groups.

        :param filepath: path or buffer to the AGS file
        :raises FileNotFoundError: file not found at path
        :raises AgsFileInvalidException: in-memory AGS file is invalid, error while parsing, missing required groups,
            or the imported locations cannot share one coordinate pair and coordinate reference system
        """
        try:
            self.check_ags_file(filepath)
            if isinstance(filepath, (Path, str)):
                self._filename = Path(filepath).stem
            tables, headings = AGS4.AGS4_to_dataframe(filepath, get_line_numbers=False)
            self.set_tables_and_headings(tables, headings)
        except AGS4Error as e:
            logger.warning(f"python-ags4 could not read the AGS file: {e}")
            raise AgsFileInvalidException("Failed to parse AGS file", reason=PARSE_FAILURE_REASON) from e

        # Validate whether we can import these dataframes to a Downhole Collection
        if errors := self._validate_groups():
            reason = " ".join(errors)
            raise AgsFileInvalidException(f"AGS file is invalid: {reason}", reason=reason)

        # Skip the file early when its imported locations cannot share one coordinate pair and CRS
        self.resolve_coordinates()

    def check_ags_file(self, filepath: Path | str | StringIO) -> None:
        """Checks an AGS file to validate conformity to AGS spec.

        Some rules are ignored, defined in this class.

        :param filepath: Path to the AGS file.
        :raises AgsFileInvalidException: if file doesn't conform
        """
        ags_parse_errors: dict[str, list[AgsValidationRow]] = AGS4.check_file(filepath)
        for rule_key in list(ags_parse_errors.keys()):
            # Remove non-error entries
            if rule_key in ("Summary of data", "Metadata"):
                ags_parse_errors.pop(rule_key)
            # Remove FYI's (warnings)
            if rule_key.startswith("FYI"):
                ags_parse_errors.pop(rule_key)
            # Remove ignored rules
            if rule_key in self.IGNORED_RULES:
                ags_parse_errors.pop(rule_key)

        if ags_parse_errors:
            logger.warning("AGS validation failed:%s", ags4_errors_to_str(ags_parse_errors))
            diagnostics = ags4_errors_to_diagnostics(ags_parse_errors)
            raise AgsFileInvalidException(
                "AGS file is invalid: "
                + "; ".join(f"{issue.rule}: {issue.reason}" if issue.rule else issue.reason for issue in diagnostics),
                diagnostics=diagnostics,
            )

    def set_tables_and_headings(self, tables: dict[str, pd.DataFrame], headings: dict[str, list[str]]) -> None:
        """Sets the private `_tables` and `_headings` attributes.

        The dataframe already contains the first three rows:

        * row 0 - column names (HEADING)
        * row 1 - units (UNIT)
        * row 2 - type codes (TYPE)

        For each relevant table we:

        1. Read the units from row 1 and the type codes from row 2.
        2. Convert the remaining rows (row 3+) to the appropriate dtype.
        3. Drop the first two metadata rows.
        4. Store the cleaned dataframe, the units of its columns and the original headings list.

        All other tables are discarded.
        """
        processed_tables: dict[str, pd.DataFrame] = {}
        processed_units: dict[str, dict[str, str]] = {}

        for group, df in tables.items():
            if group not in self.REQUIRED_GROUPS + self.MEASUREMENT_GROUPS + self.RETAINED_GROUPS:
                # discard non-relevant groups
                continue

            # Row 1 (index 0) holds the units each column is in
            unit_row: pd.Series = df.iloc[0]
            # Row 2 (index 1) holds the type codes for each column
            type_codes: list[str] = df.iloc[1].astype(str).tolist()
            processed_units[group] = self._column_units(unit_row, type_codes)

            # Drop the first two rows (UNIT/TYPE) before conversion
            df: pd.DataFrame = df.iloc[2:].reset_index(drop=True)
            if df.empty:
                logger.warning(f"Table {group!r} has no data rows; skipping type conversion.")
                processed_tables[group] = df
                continue

            # Convert each column by the kind of value of its AGS type code
            for col, typ in zip(df.columns, type_codes):
                value_kind = self.TYPE_VALUE_KIND.get(typ)
                if value_kind == "int":
                    # Convert to an object dtype with integers and pd.NA's, can be inferred as integer type.
                    df[col] = coerce_to_object_int(df[col])
                elif value_kind == "float":
                    df[col] = pd.to_numeric(df[col], errors="coerce")
                elif value_kind == "datetime":
                    # Check if a datetime format is specified in the UNIT row (index 0)
                    unit_format = str(unit_row[col])
                    if fmt := self.DATETIME_FORMATS.get(unit_format):
                        df[col] = pd.to_datetime(df[col], format=fmt, errors="coerce")
                    else:
                        # Fallback: let pandas infer the format
                        df[col] = pd.to_datetime(df[col], errors="coerce")
                elif value_kind == "timedelta":
                    # Check if a time unit is specified in the UNIT row (index 0), default to seconds
                    unit = str(unit_row[col]).lower().strip()
                    pd_unit = self.TIMEDELTA_UNITS.get(unit, "s")
                    # Convert numeric values to timedelta
                    df[col] = pd.to_timedelta(pd.to_numeric(df[col], errors="coerce"), unit=pd_unit)
                elif value_kind == "bool":
                    # Convert Y/N to boolean
                    df[col] = df[col].map({"Y": True, "N": False})
                elif value_kind == "dms":
                    declared = unit_row[col]
                    if (
                        isinstance(declared, str)
                        and declared.strip() not in ("", "deg", "dega", "DMS")
                        and _populated(df[col]).any()
                    ):
                        raise AgsFileInvalidException(
                            f"{col} has DMS values but declares unit {declared!r}. Use degrees for DMS coordinates.",
                            code="invalid_coordinates",
                            group=group,
                        )
                    df[col] = dms_to_degrees(df[col], f"{group}.{col}")
                else:
                    # Default: keep as string, preserve missing values
                    df[col] = df[col].astype(str)

            # Convert all NaN-like values (NaT, None, NaN) to pd.NA
            df = df.mask(df.isna(), pd.NA)

            # Validate the depth and angle units of the measurement and HORN groups now, raising before the file is used;
            # the returned units are only needed when building the geometry, see ags_to_downhole_collection
            self.geometry_units(group, df, processed_units[group])
            processed_tables[group] = df

        # Store the processed tables and keep the original headings dict
        self._tables = processed_tables
        self._headings = {group: headings[group] for group in processed_tables.keys()}
        self._units = processed_units

    @classmethod
    def geometry_units(cls, group: str, table: pd.DataFrame, units: dict[str, str]) -> dict[str, str]:
        """Return the source units of the geometry columns, keeping the original units on the source attributes.

        LOCA columns without a usable unit are left out; they are only rejected when a hole needs them to be
        positioned, see resolve_coordinates. The depth and angle columns of the other groups are checked here.
        """
        if group != LOCA:
            return {**cls.linear_units(group, table, units), **cls.angular_units(group, table, units)}
        return {
            column: unit
            for column in cls.GEOMETRY_COLUMNS
            if column in table and (unit := cls.usable_geometry_unit(column, units.get(column))) is not None
        }

    @classmethod
    def usable_geometry_unit(cls, column: str, unit: str | None) -> str | None:
        """Return the unit that positions locations from a LOCA geometry column, or None when it cannot be used."""
        if column in COORDINATE_COLUMNS["geographic"].pair:
            return GEOGRAPHIC_UNITS.get(unit or "")
        return unit if unit in EVO_LENGTH_UNITS else None

    @classmethod
    def _unusable_unit_hint(cls, group: str, column: str) -> str:
        if column in COORDINATE_COLUMNS["geographic"].pair or column in cls.ANGULAR_COLUMNS.get(group, ()):
            return f"Specify degrees or radians in the {group} UNIT row."
        return f"Specify an Evo length unit in the {group} UNIT row."

    def unusable_geometry_columns(self) -> dict[str, str]:
        """Return the populated LOCA geometry columns whose unit cannot be used, with the problem of each unit."""
        loca = self.get_table(LOCA)
        units = self.get_units(LOCA)
        return {
            column: _unit_problem(units.get(column))
            for column in self.GEOMETRY_COLUMNS
            if column in loca
            and self.usable_geometry_unit(column, units.get(column)) is None
            and _populated(loca[column]).any()
        }

    @classmethod
    def linear_units(cls, group: str, table: pd.DataFrame, units: dict[str, str]) -> dict[str, str]:
        """Check source geometry units without changing values. A populated column cannot borrow another file's unit."""
        declared: dict[str, str] = {}
        for column in cls.LINEAR_COLUMNS.get(group, ()):
            if column not in table:
                continue
            unit = units.get(column, "")
            if unit in EVO_LENGTH_UNITS:
                declared[column] = unit
            elif _populated(table[column]).any():
                raise AgsFileInvalidException(
                    f"{column} has {_unit_problem(unit)}. {cls._unusable_unit_hint(group, column)}",
                    code="invalid_coordinates",
                    group=group,
                )
        return declared

    @classmethod
    def angular_units(cls, group: str, table: pd.DataFrame, units: dict[str, str]) -> dict[str, str]:
        """Return "dega" or "rad" for the angle columns of a group, rejecting a populated column in any other unit."""
        declared: dict[str, str] = {}
        for column in cls.ANGULAR_COLUMNS.get(group, ()):
            if column not in table:
                continue
            unit = units.get(column, "")
            if (angular_unit := GEOGRAPHIC_UNITS.get(unit)) is not None:
                declared[column] = angular_unit
            elif _populated(table[column]).any():
                raise AgsFileInvalidException(
                    f"{column} has {_unit_problem(unit)}. {cls._unusable_unit_hint(group, column)}",
                    code="invalid_coordinates",
                    group=group,
                )
        return declared

    @classmethod
    def _column_units(cls, unit_row: pd.Series, type_codes: list[str]) -> dict[str, str]:
        """Read the units of the columns of a group from its UNIT row.

        Columns without a unit are left out, as are columns where the UNIT
        entry is only used during the conversion (for example, a date format).
        DMS columns are in decimal degrees once converted.

        :param unit_row: The UNIT row of the group.
        :param type_codes: The type codes of the columns of the group, in the same order as the UNIT row.
        :return: The unit of each column that has one, as written in the AGS file.
        """
        units: dict[str, str] = {}
        for (col, unit), typ in zip(unit_row.items(), type_codes):
            value_kind = cls.TYPE_VALUE_KIND.get(typ)
            if col == "HEADING" or value_kind in cls.UNITLESS_VALUE_KINDS:
                continue
            if value_kind == "dms":
                units[str(col)] = DMS_UNIT
            elif isinstance(unit, str) and unit.strip():
                units[str(col)] = unit.strip()
        return units

    def _validate_groups(self) -> list[str]:
        # The required groups include SCPT, so a file with all of them always has a measurement group
        return [f"Missing required group: {group}." for group in self.REQUIRED_GROUPS if group not in self.headings]

    @property
    def tables(self) -> dict[str, pd.DataFrame]:
        """A dictionary containing all downhole collection tables present in the AGS file, keyed by group.

        :returns: dictionary of [GROUP, table] from AGS file
        :rtype: dict[str, pd.DataFrame]
        """
        return self._tables

    @property
    def headings(self) -> dict[str, list[str]]:
        """A dictionary containing all table headings present in each group, keyed by group.

        :returns: dictionary of headers for each group
        :rtype: dict[str, list[str]]
        """
        return self._headings

    @property
    def units(self) -> dict[str, dict[str, str]]:
        """Source units keyed by group and column, except for DMS values parsed as decimal degrees.

        Columns without a unit are left out.

        :returns: dictionary of column units for each group
        """
        return self._units

    @property
    def proj_id(self) -> str:
        """Gets the PROJ_ID from the PROJ table.

        :returns: PROJ_ID string
        :rtype: str
        :raises AgsFileInvalidException: if the PROJ table, its PROJ_ID column or its first row is missing
        """
        try:
            proj_id = self.get_table(PROJ).at[0, "PROJ_ID"]
        except KeyError as e:
            raise AgsFileInvalidException(
                "PROJ_ID not found in PROJ table",
                reason="Add a PROJ group containing a PROJ_ID.",
            ) from e
        return str(proj_id)

    def resolve_coordinates(self) -> CoordinateResolution:
        """Choose the coordinate pair and CRS that position all the imported locations of the file.

        Only the first LOCA row of each location with SCPG or GEOL data is considered, as the other rows are not
        imported. A coordinate family, LOCA_LON/LOCA_LAT with LOCA_LLZ, LOCA_NATE/LOCA_NATN with LOCA_GREF or
        LOCA_LOCX/LOCA_LOCY with LOCA_LREF, can be used when:

        - every location with a complete, finite coordinate pair has a complete, finite pair of this family,
        - the explicit references agree, by resolved CRS or by name if unresolved; only blank references adopt
          the shared CRS, which must match the pair,
        - the pair, and the elevation used with it, have a usable unit.

        Among the families that can be used, one with an EPSG CRS is preferred, then one with a local grid, then one
        without a CRS. Ties are broken in the order of COORDINATE_COLUMNS.

        Nothing is logged or cached, as the tables can change after parsing.

        :returns: The family and CRS shared by the locations, both None when no imported location has a complete pair.
        :raises AgsFileInvalidException: when no coordinate family can position all the imported locations.
        """
        locations = self._imported_locations()
        candidates = [
            self._evaluate_family(locations, family, columns) for family, columns in COORDINATE_COLUMNS.items()
        ]
        locations_with_coordinates = frozenset(
            loca_id for candidate in candidates for loca_id in candidate.covered_locations
        )
        if not locations_with_coordinates:
            return CoordinateResolution()

        complete = [candidate for candidate in candidates if candidate.covered_locations == locations_with_coordinates]
        usable = [candidate for candidate in complete if candidate.problem is None]
        if usable:
            # min keeps the first of the candidates sharing the lowest tier
            chosen = min(usable, key=lambda candidate: candidate.tier)
            ignored = tuple(
                f"{candidate.x_column}/{candidate.y_column}: {candidate.problem}"
                for candidate in complete
                if candidate.problem is not None
            )
            return CoordinateResolution(chosen.family, chosen.crs, ignored)
        raise self._unresolvable_coordinates(candidates, locations_with_coordinates)

    def _imported_locations(self) -> pd.DataFrame:
        """Return the first LOCA row of each location with SCPG or GEOL data, the locations that can be imported."""
        loca = self.get_table(LOCA)
        if "LOCA_ID" not in loca:
            return pd.DataFrame(columns=["LOCA_ID"])  # No locations found, returning dataframe without rows
        imported: set[str] = set()
        for group in (SCPG, GEOL):
            table = self.get_table(group)
            if "LOCA_ID" in table:
                imported.update(table["LOCA_ID"].astype(str))
        loca_ids = loca["LOCA_ID"].astype(str)
        return loca[loca_ids.isin(imported) & ~loca_ids.duplicated()]

    def _evaluate_family(
        self, locations: pd.DataFrame, family: CoordinateFamily, columns: CoordinateColumns
    ) -> _FamilyCandidate:
        """Find the locations a coordinate family positions, their shared CRS, and why the family cannot be used."""
        x_column, y_column, reference_column, elevation_column = columns
        rows = locations[_finite(locations, x_column) & _finite(locations, y_column)]
        loca_ids = rows["LOCA_ID"].astype(str).tolist()
        covered_locations = frozenset(loca_ids)
        if not loca_ids:
            return _FamilyCandidate(family, x_column, y_column, covered_locations)

        units = self.get_units(LOCA)
        for column in (x_column, y_column):
            if self.usable_geometry_unit(column, units.get(column)) is None:
                problem = self._unusable_geometry_unit(column, loca_ids[0])
                return _FamilyCandidate(family, x_column, y_column, covered_locations, problem=problem)

        references = [
            _normalize_crs_value(rows[reference_column].iloc[i]) if reference_column in rows else None
            for i in range(len(rows))
        ]
        crs_by_location = [resolve_crs_name(reference) if reference is not None else None for reference in references]
        # Unresolved declarations still identify a grid; unlike blanks, they cannot borrow another grid's CRS.
        declared = {
            crs if crs is not None else reference
            for reference, crs in zip(references, crs_by_location, strict=True)
            if reference is not None
        }
        if len(declared) > 1:
            reference_locations: dict[str, list[str]] = {}
            for loca_id, reference in zip(loca_ids, references, strict=True):
                if reference is not None:
                    reference_locations.setdefault(reference, []).append(loca_id)
            declarations = "; ".join(
                f"{reference!r} for LOCA_IDs {ids}" for reference, ids in reference_locations.items()
            )
            problem = AgsFileInvalidException(
                f"LOCA rows declare different coordinate reference systems in {reference_column}: {declarations}. "
                "A downhole collection only supports a single coordinate reference system.",
                code="invalid_coordinates",
                reason=f"LOCA rows declare different coordinate reference systems in {reference_column} "
                f"for LOCA_IDs {loca_ids}. Use one coordinate reference system for this pair.",
                group=LOCA,
            )
            return _FamilyCandidate(family, x_column, y_column, covered_locations, problem=problem)

        crs: ResolvedCrs | None = next((crs for crs in crs_by_location if crs is not None), None)
        if crs is not None:
            index = crs_by_location.index(crs)
            mismatch = self._crs_family_mismatch(loca_ids[index], family, reference_column, references[index], crs)
            if mismatch is not None:
                return _FamilyCandidate(family, x_column, y_column, covered_locations, crs, mismatch)
        elif family == "local" and declared:
            crs = UNSPECIFIED_CRS

        if (
            elevation_column in rows
            and self.usable_geometry_unit(elevation_column, units.get(elevation_column)) is None
        ):
            elevated = rows.loc[_populated(rows[elevation_column]), "LOCA_ID"]
            if not elevated.empty:
                problem = self._unusable_geometry_unit(elevation_column, str(elevated.iloc[0]))
                return _FamilyCandidate(family, x_column, y_column, covered_locations, crs, problem)
        return _FamilyCandidate(family, x_column, y_column, covered_locations, crs)

    def _unusable_geometry_unit(self, column: str, loca_id: str) -> AgsFileInvalidException:
        problem = _unit_problem(self.get_units(LOCA).get(column))
        return AgsFileInvalidException(
            f"{column} has {problem}, so LOCA_ID '{loca_id}' cannot be positioned. "
            f"{self._unusable_unit_hint(LOCA, column)}",
            code="invalid_coordinates",
            group=LOCA,
        )

    @staticmethod
    def _crs_family_mismatch(
        loca_id: str,
        family: CoordinateFamily,
        reference_column: str,
        reference: str | None,
        crs: ResolvedCrs,
    ) -> AgsFileInvalidException | None:
        """Return the error when a CRS does not match its coordinate pair, such as a projected CRS in LOCA_LLZ."""
        if crs == UNSPECIFIED_CRS:
            return None
        parsed_crs = CRS.from_user_input(crs)
        crs_matches_family = parsed_crs.is_geographic if family == "geographic" else parsed_crs.is_projected
        if crs_matches_family:
            return None
        expected = "geographic" if family == "geographic" else "projected"
        actual = "geographic" if parsed_crs.is_geographic else "projected or geocentric"
        x_column, y_column = COORDINATE_COLUMNS[family].pair
        return AgsFileInvalidException(
            f"{reference_column} value '{reference or crs}' for LOCA_ID '{loca_id}' identifies a {actual} CRS, "
            f"but {x_column}/{y_column} are {expected} coordinates.",
            code="invalid_coordinates",
            reason=f"The declared CRS does not match {x_column}/{y_column} for LOCA_ID '{loca_id}'. "
            f"Use a {expected} CRS in {reference_column}.",
            group=LOCA,
        )

    @staticmethod
    def _unresolvable_coordinates(
        candidates: list[_FamilyCandidate], locations_with_coordinates: frozenset[str]
    ) -> AgsFileInvalidException:
        """Explain why no coordinate family can position all the imported locations."""
        details = []
        remedies = []
        for candidate in candidates:
            pair = f"{candidate.x_column}/{candidate.y_column}"
            if missing := sorted(locations_with_coordinates - candidate.covered_locations):
                missing_pair = f"{pair} is missing for LOCA_IDs {missing}."
                details.append(missing_pair)
                remedies.append(missing_pair)
            if candidate.problem is not None:
                details.append(f"{pair}: {candidate.problem}")
                remedies.append(f"{pair}: {candidate.problem.reason}")
        summary = "No coordinate pair can position all the imported locations."
        return AgsFileInvalidException(
            " ".join([summary, *details]),
            code="invalid_coordinates",
            reason=" ".join(
                [
                    summary,
                    *remedies,
                    "Use the same coordinate pair and CRS for all imported locations with coordinates, "
                    "and ensure the units are usable.",
                ]
            ),
            group=LOCA,
        )

    def get_table(self, group: str) -> pd.DataFrame:
        """Gets a table by group name.

        A missing group returns a new empty DataFrame that is not stored, use set_table to add one.

        :param group: Group name to retrieve the DataFrame for
        :return: DataFrame containing the table data, or an empty DataFrame if not present
        """
        return self.tables.get(group, pd.DataFrame())

    def get_headings(self, group: str) -> list[str]:
        """Gets the list of headings for a group, by group name.

        A missing group returns a new empty list that is not stored, use set_heading to add one.

        :param group: Group name to retrieve the list of headings for
        :return: List of heading strings, or an empty list if not present
        """
        return self.headings.get(group, list())

    def get_units(self, group: str) -> dict[str, str]:
        """Gets the units of the columns of a group, by group name.

        A missing group returns a new empty dict that is not stored, use set_units to add one.

        :param group: Group name to retrieve the units for
        :return: Mapping of column name to unit, or an empty dict if the group has no units
        """
        return self.units.get(group, dict())

    def set_table(self, group: str, df: pd.DataFrame) -> None:
        """Add or overwrite a table for a specific group.

        :param group: Group name to store the DataFrame under
        :param df: The DataFrame containing the table data
        """
        self._tables[group] = df

    def set_heading(self, group: str, headings: list[str]) -> None:
        """Add or overwrite the headings list for a specific group.

        :param group: Group name to store the headings list under
        :param headings: List of heading strings
        """
        self._headings[group] = headings

    def set_units(self, group: str, units: dict[str, str]) -> None:
        """Add or overwrite the units of the columns of a specific group.

        :param group: Group name to store the units under
        :param units: Mapping of column name to unit
        """
        self._units[group] = units

    def unresolved_crs(self) -> list[tuple[str, str]]:
        """Gets the CRS names declared in LOCA_GREF or LOCA_LLZ that cannot be resolved to an EPSG code.

        Only the LOCA rows of the imported locations are checked, as in resolve_coordinates.

        :returns: The distinct (column, value) pairs in order of appearance, with the values normalized to upper case.
        """
        locations = self._imported_locations()
        return [
            (column, value)
            for column in CRS_COLUMNS
            if column in locations
            for value in dict.fromkeys(map(_normalize_crs_value, locations[column]))
            if value is not None and resolve_crs_name(value) is None
        ]

    def validate_merge(self, other: "AgsContext", raise_on_error: bool = True) -> list[str]:
        """Validate whether another AgsContext can be merged into this one.

        Checks PROJ_ID and column unit compatibility, then whether the merged imported locations can share one
        coordinate pair and CRS, returning a list of incompatibility issues found.

        :param other: The AgsContext to validate for merging
        :param raise_on_error: If True, raises AgsIncompatibleMergeError on first incompatibility found
        :returns: List of incompatibility warning messages (empty if compatible)
        :raises AgsIncompatibleMergeError: If raise_on_error=True and contexts are incompatible
        """
        issues: list[str] = []

        # Check PROJ_ID compatibility
        if self.proj_id != other.proj_id:
            msg = (
                f"Incompatible PROJ_ID: first has '{self.proj_id}', second has '{other.proj_id}'. "
                f"Rows from first context will be kept for duplicate LOCA_IDs and (LOCA_ID, SCPG_TESN) pairs."
            )
            if raise_on_error:
                raise AgsIncompatibleMergeError(f"Cannot merge AgsContext instances: {msg}")
            issues.append(msg)

        # Check the columns are in the same units, as merged rows share one unit per column
        for group in self.MERGED_GROUPS:
            self_units = self.get_units(group)
            other_units = other.get_units(group)
            columns = self_units.keys() & other_units.keys()
            if group == LOCA:
                # A populated geometry column without a unit cannot share the other file's unit
                columns |= self.populated_columns(LOCA, self.GEOMETRY_COLUMNS) & other.populated_columns(
                    LOCA, self.GEOMETRY_COLUMNS
                )
            for column in sorted(columns):
                self_unit, other_unit = self_units.get(column), other_units.get(column)
                if self_unit != other_unit:
                    msg = (
                        f"Incompatible units for {group}.{column}: first has {_describe_unit(self_unit)}, "
                        f"second has {_describe_unit(other_unit)}."
                    )
                    if raise_on_error:
                        raise AgsIncompatibleMergeError(
                            f"Cannot merge AgsContext instances: {msg}",
                            group=group,
                            reason=f"{msg} Import the files separately or use the same unit.",
                        )
                    merged_as = f"as if they are in '{self_unit}'" if self_unit and other_unit else "without a unit"
                    issues.append(f"{msg} Values will be merged {merged_as}.")

        # Check the merged locations can still be positioned with one coordinate pair and CRS
        if problem := self._incompatible_coordinates(other):
            if raise_on_error:
                raise AgsIncompatibleMergeError(
                    f"Cannot merge AgsContext instances: {problem}",
                    group=LOCA,
                    reason=f"{problem} Import the files separately or use a compatible coordinate pair and CRS.",
                )
            issues.append(problem)

        return issues

    def _incompatible_coordinates(self, other: "AgsContext") -> str | None:
        """Describe why the imported locations of both contexts cannot share one coordinate pair and CRS, if any."""
        try:
            self._merged_locations(other).resolve_coordinates()
        except AgsFileInvalidException as e:
            crs = []
            for context in (self, other):
                try:
                    crs.append(context.resolve_coordinates().crs)
                except AgsFileInvalidException:
                    crs.append(None)
            if None not in crs and crs[0] != crs[1]:
                return f"Incompatible CRS: first has '{crs[0]}', second has '{crs[1]}'. {e.reason}"
            return f"Incompatible coordinates: {e.reason}"
        return None

    def _merged_locations(self, other: "AgsContext") -> "AgsContext":
        """Return a context with the LOCA rows, units and imported LOCA_IDs the merged contexts would have."""
        merged = AgsContext()
        loca = pd.concat([self.get_table(LOCA), other.get_table(LOCA)], ignore_index=True)
        if "LOCA_ID" in loca:
            loca = loca.drop_duplicates(subset=["LOCA_ID"], keep="first", ignore_index=True)
        merged.set_table(LOCA, loca)
        merged.set_units(LOCA, self._merged_units(other, LOCA))
        for group in (SCPG, GEOL):
            loca_ids = [
                table["LOCA_ID"] for table in (self.get_table(group), other.get_table(group)) if "LOCA_ID" in table
            ]
            merged.set_table(
                group, pd.DataFrame({"LOCA_ID": pd.concat(loca_ids, ignore_index=True) if loca_ids else []})
            )
        return merged

    def _merged_units(self, other: "AgsContext", group: str) -> dict[str, str]:
        """Combine the units of a group per column, keeping the unit from self.

        A populated LOCA geometry column without a unit in either context stays without a unit, so it is not used to
        position holes.
        """
        units = {**other.get_units(group), **self.get_units(group)}
        if group == LOCA:
            unitless_geometry = self._unitless_geometry_columns() | other._unitless_geometry_columns()
            units = {column: unit for column, unit in units.items() if column not in unitless_geometry}
        return units

    def populated_columns(self, group: str, columns: tuple[str, ...]) -> set[str]:
        """Return which of the columns have at least one value in the group."""
        table = self.get_table(group)
        return {column for column in columns if column in table and _populated(table[column]).any()}

    def _unitless_geometry_columns(self) -> set[str]:
        units = self.get_units(LOCA)
        return {column for column in self.populated_columns(LOCA, self.GEOMETRY_COLUMNS) if not units.get(column)}

    def merge(self, other: "AgsContext", validate_compatibility: bool = True) -> None:
        """Merge another AgsContext into this one (in-place).

        Concatenates measurement and location tables while validating metadata
        compatibility. Modifies self and leaves other unchanged.
        If no longer needed, consider freeing memory by deleting other.

        Merging strategy:
        - Metadata-like tables (e.g., PROJ, UNIT): Keep from self
        - LOCA: Concatenate, dropping rows with a duplicate LOCA_ID
        - SCPG: Concatenate, dropping rows with a duplicate (LOCA_ID, SCPG_TESN) pair
        - HORN and measurement tables (SCPT, SCPP, GEOL): Concatenate, dropping duplicate rows
        - Duplicates are dropped with a warning, keeping the rows from self
        - Units of the merged groups: Combine per column, keeping the unit from self. A populated LOCA geometry
          column without a unit stays without a unit, so it is not used to position holes.

        :param other: The AgsContext to merge into this one
        :param validate_compatibility: If True, raises error on incompatibility; if False, logs warnings
        :raises AgsIncompatibleMergeError: If contexts are incompatible and validation is enabled
        """
        # Check compatibility and handle based on validate_compatibility flag
        issues = self.validate_merge(other, raise_on_error=validate_compatibility)
        merged_units = {
            group: self._merged_units(other, group)
            for group in self.MERGED_GROUPS
            if group in self.units or group in other.units
        }

        # Log any issues as warnings when validation is disabled
        for issue in issues:
            logger.warning(f"Merging AgsContext instances: {issue}")

        # Tables: concatenate rows of the merged groups, dropping duplicates
        for group in self.MERGED_GROUPS:
            self._merge_group(group, other, self.MERGE_KEYS.get(group))

        # Units: a column may only have a unit declared in one of the contexts
        for group, units in merged_units.items():
            self.set_units(group, units)

    def _merge_group(self, group: str, other: "AgsContext", keys: tuple[str, ...] | None = None) -> None:
        """Merge the table and headings of a group from another AgsContext into this one.

        Rows of both tables are concatenated. A row duplicating an earlier row is dropped with a warning, so the
        rows from self are kept. Rows are compared on the key columns if given, otherwise on all columns.

        :param group: The group to merge (e.g., LOCA, SCPT)
        :param other: The AgsContext to merge the group from
        :param keys: Columns identifying a row, or None to compare whole rows
        """
        if group not in other.tables:
            return
        if group not in self.tables:
            self.set_table(group, other.get_table(group).copy())
            self.set_heading(group, list(other.get_headings(group)))
            return

        merged = pd.concat([self.get_table(group), other.get_table(group)], ignore_index=True)
        duplicated = merged.duplicated(subset=list(keys) if keys else None, keep="first")
        duplicate_count = int(duplicated.sum())
        if duplicate_count:
            if not keys:
                logger.warning(
                    f"Found {duplicate_count} duplicate {group} rows when merging contexts. Keeping one of each."
                )
            else:
                if len(keys) == 1:
                    description = f"{keys[0]} values"
                    duplicate_ids = merged.loc[duplicated, keys[0]].tolist()
                else:
                    description = f"({', '.join(keys)}) pairs"
                    duplicate_ids = list(merged.loc[duplicated, list(keys)].itertuples(index=False, name=None))
                logger.warning(
                    f"Found {duplicate_count} duplicate {description} when merging contexts. "
                    f"Keeping rows from first context. Duplicate IDs: {duplicate_ids}"
                )

        self.set_table(group, merged.loc[~duplicated].reset_index(drop=True))
        self.set_heading(group, list(dict.fromkeys(self.get_headings(group) + other.get_headings(group))))


def ags4_errors_to_str(errors: dict[str, list[AgsValidationRow]]) -> str:
    """Render raw validator rows for logs and legacy callers, not user-facing conversion feedback."""
    parts: list[str] = []
    for rule, rows in errors.items():
        parts.append(f"\n{rule}:\n")
        for row in rows:
            parts.append(f"  L{row['line']}, Group {row['group'] or 'NULL'}: {row['desc']}\n")
    return "".join(parts)


def ags4_errors_to_diagnostics(errors: dict[str, list[AgsValidationRow]]) -> tuple[AgsDiagnostic, ...]:
    """Normalize python-ags4 validation rows to diagnostics without exposing raw row values.

    Notes and failures of the validation run itself only produce a generic diagnostic when no AGS rule was reported.
    """
    diagnostics = tuple(
        _validator_row_to_diagnostic(rule, row)
        for rule, rows in errors.items()
        if rule not in VALIDATOR_PROCESS_KEYS
        for row in rows
    )
    return diagnostics or (
        AgsDiagnostic(
            code="invalid_file_format",
            severity="error",
            sources=(),
            reason="The file could not be validated as AGS4. Check that it is a valid AGS4 file.",
        ),
    )


def _validator_row_to_diagnostic(rule: str, row: AgsValidationRow) -> AgsDiagnostic:
    raw_line = str(row["line"])
    line = int(raw_line) if raw_line.isdecimal() and int(raw_line) > 0 else None
    if rule == "AGS Format Rule 3":
        if "AGS3" in row["desc"]:
            reason = "AGS3 files are not supported. Convert the file to AGS4."
        else:
            reason = "A line does not start with a valid AGS data descriptor."
    elif rule == "AGS Format Rule 5":
        reason = "Enclose every AGS field in double quotes."
    elif rule == "AGS Format Rule 15":
        if "UNIT group not found" in row["desc"]:
            reason = "Add a UNIT group that lists every unit used in the file."
        else:
            reason = "List every unit used in the file in the UNIT group."
    else:
        reason = f"Correct the AGS file to comply with {rule}."
    return AgsDiagnostic(
        code="invalid_file_format",
        severity="error",
        sources=(),
        reason=reason,
        rule=rule,
        group=row["group"].strip() or None,
        line=line,
    )
