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

import pandas as pd

from evo.data_converters.ags.common.pandas_utils import coerce_to_object_int


def test_coerce_to_object_int_converts_numeric_strings() -> None:
    result = coerce_to_object_int(pd.Series(["1", "42", "-7"]))

    assert result.dtype == object
    assert result.tolist() == [1, 42, -7]
    assert all(type(value) is int for value in result)


def test_coerce_to_object_int_keeps_ints() -> None:
    result = coerce_to_object_int(pd.Series([3, 0, 12]))

    assert result.tolist() == [3, 0, 12]
    assert all(type(value) is int for value in result)


def test_coerce_to_object_int_replaces_missing_and_non_numeric_values_with_na() -> None:
    result = coerce_to_object_int(pd.Series(["5", None, "", "abc", pd.NA]))

    assert result.iloc[0] == 5
    assert all(value is pd.NA for value in result.iloc[1:])


def test_coerce_to_object_int_keeps_the_index() -> None:
    series = pd.Series(["1", "x"], index=[10, 20])

    result = coerce_to_object_int(series)

    assert result.index.tolist() == [10, 20]
    assert result.loc[10] == 1
    assert result.loc[20] is pd.NA


def test_coerce_to_object_int_handles_empty_series() -> None:
    result = coerce_to_object_int(pd.Series([], dtype=object))

    assert result.empty
    assert result.dtype == object
