"""Inspect and reconcile pending work without invoking a feature handler."""

from ..core.note_source import EditError
from ..core.split_transaction import STABLE, inspect_journals, recover_note_splits
from .move import move_pending, recover_move


def needs_recovery(config, state_dir, vault=None):
    if move_pending(config):
        return True
    owners = {}
    journals, warning = inspect_journals(config, owners=owners)
    return warning or any(state not in STABLE or (owners.get(key) or [None])[0] !=
                          (vault or state_dir.parent.name)
                          for key, (state, *_) in journals.items())


def recover_shared(config, state_dir, vault=None):
    vault = vault or state_dir.parent.name
    recover_move(config, vault)
    recover_note_splits(config, vault)
    if needs_recovery(config, state_dir, vault):
        raise EditError("NEEDS_ATTENTION", "Inspect vault recovery state locally before enabling this vault.")


def outstanding(config, state_dir):
    journals, warning = inspect_journals(config)
    return bool(journals) or warning or move_pending(config)
