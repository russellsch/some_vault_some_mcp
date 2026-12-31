"""Exercise raw LanceDB ranking before compact scores are clamped and rounded."""

from unittest.mock import Mock

import pandas as pd
import pytest

from some_vault_some_mcp.search.local import _rank_table
from some_vault_some_mcp.search.ranking import _score_int


@pytest.mark.parametrize("hybrid", [False, True])
def test_ranked_scores(hybrid):
    table = Mock()
    table.search.return_value.metric.return_value.limit.return_value.to_pandas.return_value = pd.DataFrame({
        "file_path": ["both", "partial", "vector", "zero", "perfect"],
        "chunk_index": 0,
        "_distance": [0, 0.5, 0.2, 1.5, 0],
    })
    table.search.return_value.limit.return_value.to_pandas.return_value = pd.DataFrame({
        "file_path": ["both", "partial", "keyword"],
        "chunk_index": 0,
        "_score": [10, 5, 8],
    })
    ranked = _rank_table(table, "query", [1.0], 10, None, None, hybrid)
    if hybrid:
        # The boost can exceed 1.0. Only the wire conversion caps the score.
        expected = {"both": 1.2, "perfect": 0.7, "partial": 0.6, "vector": 0.56, "keyword": 0.24, "zero": 0}
    else:
        expected = {"both": 1, "perfect": 1, "vector": 0.8, "partial": 0.5, "zero": 0}
    assert [row["file_path"] for _, row in ranked] == list(expected)
    assert [score for score, _ in ranked] == pytest.approx(list(expected.values()))
    assert _score_int(ranked[0][0]) == 100
