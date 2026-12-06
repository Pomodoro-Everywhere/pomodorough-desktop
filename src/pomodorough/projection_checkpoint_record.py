"""R55-D10: the stored form of a :class:`ProjectionCheckpoint`.

The row names folded and kept rows by ID only; the pending tables still hold
the rows. A SHA-256 over their content proves at load time that the named
rows are the ones Core folded. The digest is local to this profile and is not
a wire contract.

The digest covers only those rows. The two bases are not hashed: ``decode``
checks the stored base's shape, and a base that Core still rejects is caught
when it is projected (see ``storage_projection_checkpoint``).
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from typing import Any

from .projection_checkpoint import (
    FOLDABLE_DOMAINS,
    PendingQueues,
    ProjectionCheckpoint,
)
from .shared_core import SharedCoreABIError, validated_projection_base


@dataclass(frozen=True)
class ProjectionCheckpointRow:
    source_base: str
    checkpoint_base: str
    item_ids: str
    items_sha256: str


def encode(checkpoint: ProjectionCheckpoint) -> ProjectionCheckpointRow:
    return ProjectionCheckpointRow(
        source_base=_json(checkpoint.source),
        checkpoint_base=_json(checkpoint.base),
        item_ids=_json({"folded": _ids(checkpoint.folded), "kept": _ids(checkpoint.kept)}),
        items_sha256=digest(checkpoint.folded, checkpoint.kept),
    )


def decode(row: ProjectionCheckpointRow, pending: PendingQueues) -> ProjectionCheckpoint | None:
    """The checkpoint a row describes over the loaded ``pending`` rows.

    Returns None when a named row is missing or its content changed. A row
    that does not decode raises ``ValueError``, so the caller can report it.
    """
    ids = json.loads(row.item_ids)
    if not isinstance(ids, dict) or set(ids) != {"folded", "kept"}:
        raise ValueError("projection checkpoint item IDs are malformed")
    folded = _pick_all(pending, ids["folded"])
    kept = _pick_all(pending, ids["kept"])
    if folded is None or kept is None or digest(folded, kept) != row.items_sha256:
        return None
    source = json.loads(row.source_base)
    if not isinstance(source, dict):
        raise ValueError("projection checkpoint source base is malformed")
    try:
        base = validated_projection_base(
            json.loads(row.checkpoint_base), "checkpoint", source="stored checkpoint base")
    except SharedCoreABIError as error:
        raise ValueError("projection checkpoint base is malformed") from error
    return ProjectionCheckpoint(source=source, base=base, folded=folded, kept=kept)


def digest(folded: PendingQueues, kept: PendingQueues) -> str:
    lines: list[str] = []
    for name, queues in (("folded", folded), ("kept", kept)):
        lines.append(name)
        for domain in FOLDABLE_DOMAINS:
            lines.append(str(len(queues[domain])))
            for item in queues[domain]:
                value = {key: item[key] for key in item if key != "deviceId"}
                lines.extend((str(item.get("deviceId")), _json(value)))
    text = "".join(f"{line}\n" for line in lines)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _ids(queues: PendingQueues) -> dict[str, list[str]]:
    return {domain: [item["id"] for item in queues[domain]] for domain in FOLDABLE_DOMAINS}


def _pick_all(pending: PendingQueues, ids: Any) -> PendingQueues | None:
    if not isinstance(ids, dict) or set(ids) != set(FOLDABLE_DOMAINS):
        raise ValueError("projection checkpoint item IDs are malformed")
    picked: PendingQueues = {}
    for domain in FOLDABLE_DOMAINS:
        by_id = {item.get("id"): item for item in pending.get(domain, [])}
        names = ids[domain]
        if not isinstance(names, list) or not all(isinstance(name, str) for name in names):
            raise ValueError("projection checkpoint item IDs are malformed")
        if any(name not in by_id for name in names):
            return None
        picked[domain] = [by_id[name] for name in names]
    return picked


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True)
