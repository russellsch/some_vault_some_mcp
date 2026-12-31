"""Index and canvas models."""

from pydantic import BaseModel, ConfigDict


class IndexStatus(BaseModel):
    total_chunks: int
    total_files: int
    pending_reindex: int = 0
    db_size_mb: float = 0.0
    rebuild_in_progress: bool = False
    last_rebuild_error: str | None = None
    serving_degraded: bool = False


class ReindexResult(BaseModel):
    files_indexed: int
    chunks_created: int
    files_removed: int
    duration_seconds: float
    files_skipped: int = 0


# ── Canvas models ────────────────────────────────────────────────────────

class CanvasNode(BaseModel):
    # Preserve unknown/future JSON-Canvas fields (background, backgroundStyle,
    # subpath, …) so round-tripping a node never drops data the user didn't touch.
    model_config = ConfigDict(extra="allow")

    id: str
    type: str  # text, file, link, group
    x: int
    y: int
    width: int
    height: int
    color: str | None = None
    text: str | None = None
    file: str | None = None
    url: str | None = None
    label: str | None = None


class CanvasEdge(BaseModel):
    model_config = ConfigDict(extra="allow")

    id: str
    fromNode: str
    toNode: str
    fromSide: str | None = None
    toSide: str | None = None
    fromEnd: str | None = None
    toEnd: str | None = None
    color: str | None = None
    label: str | None = None


class CanvasData(BaseModel):
    nodes: list[CanvasNode] = []
    edges: list[CanvasEdge] = []
    extra: dict = {}
