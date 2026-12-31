"""Own readiness, rebuilds and watcher shutdown for one vault activation."""

import logging
import threading

from . import generations

log = logging.getLogger(__name__)


class IndexGate:
    """Report startup readiness and allow a manual rebuild to clear a failure."""

    def __init__(self):
        self._ready = threading.Event()
        self._error: str | None = None

    @property
    def is_ready(self) -> bool:
        return self._ready.is_set() and self._error is None

    @property
    def error(self) -> str | None:
        return self._error

    def set_ready(self):
        self._ready.set()

    def set_failed(self, error: str):
        self._error = error
        self._ready.set()

    def reset_to_ready(self):
        """Clear a prior failure so a manual vault_reindex can recover without a restart."""
        self._error = None
        self._ready.set()


class IndexLifecycle:
    def __init__(self, runtime, gate=None):
        self.runtime = runtime
        self.gate = gate or IndexGate()
        if runtime.policy is None and gate is None and (runtime.provider is not None or not runtime.config.excluded_tags):
            self.gate.set_ready()
        self.worker = self.watcher = None
        self._lock = threading.Lock()
        self.closed = False

    def start(self, force=False):
        runtime = self.runtime
        if self.closed or self.worker or runtime.navigation_only or not runtime.features["semantic_search"]:
            return
        if runtime.policy is None:
            self._start_local(force)
        else:
            self.worker = threading.Thread(target=self._start_shared, args=(force,), daemon=True)
        self.worker.start()

    def _start_local(self, force):
        from ..core.watcher import start_watcher
        from ..core.indexer import full_index, incremental_index

        config, provider, gate = self.runtime.config, self.runtime.provider, self.gate
        generations.cleanup_inactive_generations(config.db_path)

        db = generations._get_db(config.db_path)
        if not force:
            try:
                generations._check_dimension_mismatch(db, provider.dimensions)
            except RuntimeError as e:
                log.error(str(e))
                raise SystemExit(1) from None

        table = generations._get_table(db)
        index_options = {"verify_root": config.active.lock.verify}
        if config.excluded_tags:
            index_options["shared_config"] = config
        needs_full_index = table is None or not generations.has_compatible_index(
            config.db_path, provider, shared=bool(config.excluded_tags))
        if not needs_full_index and generations.check_and_maybe_migrate(db, config.db_path):
            log.warning("Index schema is outdated — rebuilding from scratch (one-time reindex).")
            needs_full_index = True
        if force:
            log.info("--reindex-force: rebuilding the index from scratch.")
            needs_full_index = True

        # Capture changes before any scan. Full publication is refused if capture
        # cannot start, because a scan/cutover gap would otherwise lose changes.
        self.watcher = watcher = start_watcher(
            config.vault_path, config.db_path, provider, buffering=True,
            index_options=dict(index_options, single_vault_config=config))

        def _background_index():
            try:
                with config.active.lock.single_vault(config):
                    _build()
            except Exception as exc:
                gate.set_failed(str(exc))

        def _build():
            try:
                if needs_full_index:
                    if watcher is None:
                        raise RuntimeError("filesystem watcher capture is unavailable; refusing full index publication")
                    log.info("Background full_index started (server is accepting connections)...")
                    result = full_index(config.vault_path, config.db_path, provider, watcher=watcher, **index_options)
                    log.info(f"Full index complete: {result}")
                else:
                    log.info("Background incremental_index started (server is accepting connections)...")
                    result = incremental_index(config.vault_path, config.db_path, provider, startup=True, **index_options)
                    log.info(f"Incremental index complete: {result}")
                gate.set_ready()
            except Exception as e:
                if watcher is not None:
                    watcher.abort_cutover()
                log.error(f"Background indexing failed: {e}")
                # A compatible published generation remains usable when a staged
                # rebuild fails. Keep search available in degraded mode; only fail
                # closed when there is no valid table to serve.
                if not generations.has_compatible_index(config.db_path, provider, shared=bool(config.excluded_tags)):
                    gate.set_failed(str(e))
                else:
                    gate.set_ready()

        self.worker = threading.Thread(target=_background_index, daemon=True, name="background-indexer")

    def _start_shared(self, force):
        from ..core.watcher import start_watcher

        runtime = self.runtime
        cfg = runtime.config
        try:
            if runtime.provider is None:
                raise ValueError("Embedding provider unavailable")
            self.watcher = start_watcher(cfg.vault_path, cfg.db_path, runtime.provider, buffering=True,
                                         index_options=self._index_options())
            if not self.watcher:
                raise ValueError("Watcher unavailable")
            rebuild = force or not generations.has_compatible_index(cfg.db_path, runtime.provider, shared=True)
            self.reindex(startup=True, rebuild=rebuild)
        except Exception:
            log.exception("Index startup failed for %s", runtime.vault)
            self.gate.set_failed("Index unavailable")

    def _index_options(self):
        runtime = self.runtime
        activation = runtime.activation
        return dict(verify_root=lambda: activation == runtime.activation and runtime.valid(),
                    shared_config=runtime.config)

    def reindex(self, ctx=None, path=None, *, startup=False, rebuild=True):
        from ..core.indexer import full_index, incremental_index
        from ..core.watcher import get_watcher

        runtime = self.runtime
        if ctx is not None and ctx.single_vault and not self.gate.is_ready and not self.gate.error:
            raise ValueError("INDEX_BUSY")
        # A missing basename can scan the vault. Keep the rebuild lock free for startup.
        if path is not None and not ctx.unfiltered_local:
            path = ctx.resolve(path)
        # Startup must reconcile buffered events even if an early manual request holds the lock.
        if not self._lock.acquire(blocking=startup):
            raise ValueError("INDEX_BUSY")
        try:
            if self.closed or runtime.closed:
                raise ValueError("INDEX_UNAVAILABLE")
            if ctx is not None and ctx.unfiltered_local:
                return self._reindex_local(ctx, path)
            cfg = runtime.config
            watcher = self.watcher or (get_watcher(cfg.db_path) if runtime.policy is None else None)
            if not runtime.valid() or not watcher or not runtime.features["semantic_search"]:
                raise ValueError("INDEX_UNAVAILABLE")
            args = (cfg.vault_path, cfg.db_path, runtime.provider)
            if rebuild and (not path or watcher.is_buffering):
                full_index(*args, watcher=watcher, **self._index_options())
            else:
                incremental_index(*args, only_files={path} if path else None,
                                  startup=startup, **self._index_options())
            if not runtime.valid():
                raise ValueError("INDEX_UNAVAILABLE")
            self.gate.reset_to_ready()
        finally:
            self._lock.release()

    def _reindex_local(self, ctx, path):
        from ..vault.paths import AmbiguousNoteError
        from ..tools.index import vault_reindex

        cfg = ctx.config
        if not ctx.provider or not cfg.db_path:
            raise ValueError("INDEX_UNAVAILABLE")
        with ctx.guard():
            ctx.ensure_available()
            try:
                vault_reindex(ctx.root, cfg.db_path, ctx.provider, single_file=path,
                              verify_root=cfg.active.lock.verify if cfg.active.lock else None)
            except AmbiguousNoteError:
                raise
            except Exception as exc:
                if not generations.has_compatible_index(cfg.db_path, ctx.provider):
                    ctx.gate.set_failed(str(exc))
                raise ValueError("INDEX_UNAVAILABLE") from exc
            ctx.gate.reset_to_ready()

    def status(self, ctx):
        if not ctx.features["semantic_search"]:
            return {"search": "exact_only"}
        if not ctx.gate.is_ready:
            return {"search": "unavailable" if ctx.gate.error else "indexing"}
        if ctx.excluded_tags:
            return {"search": "ready"}
        if ctx.unfiltered_local:
            from ..core.indexer import get_index_status
            if (ctx.provider is None or not ctx.config.db_path
                    or not generations.has_compatible_index(ctx.config.db_path, ctx.provider)):
                return {"search": "unavailable"}
            status = get_index_status(ctx.root, ctx.config.db_path, ctx.provider.dimensions)
            return {"search": "ready", "files": status["total_files"], "chunks": status["total_chunks"],
                    "pending": status["pending_reindex"], "degraded": status["serving_degraded"]}
        from ..core.indexer import get_shared_index_status
        return get_shared_index_status(ctx.config, ctx.provider)

    def close(self):
        if self.closed:
            return
        self.closed = True
        if self.runtime.lock or self.runtime.policy is None:
            from .query import drain_search
            drain_search(self.runtime.config.vault_path)
        if self.worker and self.worker.ident is not None:
            self.worker.join()
            self.worker = None
        # Cancellation can leave a manual rebuild running on another thread.
        with self._lock:
            if self.watcher:
                self.watcher.stop()
                self.watcher = None
