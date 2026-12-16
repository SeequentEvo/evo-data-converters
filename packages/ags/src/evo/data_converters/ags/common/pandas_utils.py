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

import numpy as np
import pandas as pd


def coerce_to_object_int(series: pd.Series) -> pd.Series:
    """Convert string series to object dtype with int and pd.NA values."""
    numeric = pd.to_numeric(series, errors="coerce")

    arr = np.empty(len(numeric), dtype=object)

    # create a mask of where integers will live
    mask = numeric.notna()

    # fill non-integers with NaNs
    arr[~mask] = pd.NA

    # Direct array assignment avoids pandas indexing overhead
    arr[mask] = numeric[mask].astype(int).to_numpy()

    return pd.Series(arr, index=series.index, dtype=object)
