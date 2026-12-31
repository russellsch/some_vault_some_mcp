"""Index-backed metadata candidates for list_files."""

import logging

from some_vault_some_mcp.core.filters import escape_string, like_token

logger = logging.getLogger(__name__)


def _list_from_index(
    db_path: str,
    tags: list[str] | None,
    projects: list[str] | None,
    status: str | None,
    area: str | None,
) -> list[str]:
    """Query LanceDB for file paths matching metadata filters (pre-filter)."""
    try:
        from some_vault_some_mcp.search.generations import active_table_reader

        with active_table_reader(db_path) as (_, table, _, _):
            if table is None:
                raise RuntimeError("No active index.")
            if table.count_rows() == 0:
                return []

            conditions = []
            if tags:
                conditions.append(f"({' OR '.join(like_token('tags', t) for t in tags)})")
            if projects:
                conditions.append(f"({' OR '.join(like_token('projects', p) for p in projects)})")
            if status:
                conditions.append(f"status = '{escape_string(status)}'")
            if area:
                conditions.append(f"area = '{escape_string(area)}'")

            where = " AND ".join(conditions)
            df = table.search().where(where).select(["file_path"]).to_pandas()
            return list(df["file_path"].unique())
    except Exception as e:
        logger.warning(f"Index filter failed: {e}")
        raise RuntimeError("Index filter failed. Check vault_index_status or reindex.") from e
