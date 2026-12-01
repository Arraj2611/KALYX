"""Config manifest and trial ledger.

The manifest says what a run was made of: the pod config, every prompt file, and the model ids. Its hash is
stored on every run record, so a config, prompt or model change shows up as a different hash. A manifest
change resets the paper-trading clock unless a golden replay shows no decision changed.

The trial ledger is append-only: every scored run gets a row, so the number of things tried is always known
(a result is only worth as much as the count of attempts behind it).
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Optional, Sequence

from sqlalchemy import JSON, DateTime, Integer, String, func, select
from sqlalchemy.orm import Mapped, Session, mapped_column

from harness.store import Base  # shared with the event store, so make_session_factory creates harness_trial too

if TYPE_CHECKING:  # replay imports this module, so the record type is only needed for annotations
    from harness.replay import RunRecord


@dataclass(frozen=True)
class Manifest:
    parts: dict[str, str]
    hash: str


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _hash_prompts(prompts_dir: Path) -> str:
    """Hash every ``*.md`` under ``prompts_dir``: relative path (POSIX form) and bytes, in sorted path order.

    CRLF line endings are hashed as LF so a Windows checkout and a Linux deploy give the same manifest.
    """
    root = Path(prompts_dir)
    digest = hashlib.sha256()
    for path in sorted(root.rglob("*.md"), key=lambda p: p.relative_to(root).as_posix()):
        name = path.relative_to(root).as_posix()
        digest.update(hashlib.sha256(name.encode("utf-8")).digest())
        content = path.read_bytes().replace(b"\r\n", b"\n")
        digest.update(hashlib.sha256(content).digest())
    return digest.hexdigest()


def config_manifest(*, pod_config: dict, prompts_dir: Path, model_ids: Sequence[str]) -> Manifest:
    parts = {
        "config": _sha256_text(json.dumps(pod_config, sort_keys=True, separators=(",", ":"))),
        "prompts": _hash_prompts(prompts_dir),
        "models": _sha256_text(json.dumps(sorted(model_ids), separators=(",", ":"))),
    }
    return Manifest(parts=parts, hash=_sha256_text(json.dumps(parts, sort_keys=True, separators=(",", ":"))))


def paper_clock_reset_needed(previous: Manifest, new: Manifest, *, decisions_unchanged: bool = False) -> bool:
    """True when the manifest changed, unless a golden replay showed zero changed decisions."""
    return previous.hash != new.hash and not decisions_unchanged


class Trial(Base):
    __tablename__ = "harness_trial"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    registered_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    level: Mapped[str] = mapped_column(String, nullable=False, index=True)
    label: Mapped[str] = mapped_column(String, nullable=False, default="")
    spec_name: Mapped[str] = mapped_column(String, nullable=False)
    config_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    data_class: Mapped[str] = mapped_column(String, nullable=False)
    run_digest: Mapped[str] = mapped_column(String(64), nullable=False)
    metrics: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)


class TrialLedger:
    def __init__(self, session_factory: Callable[[], Session]) -> None:
        self._session_factory = session_factory
        with session_factory() as session:  # a factory made before this module was imported may lack the table
            Base.metadata.create_all(session.get_bind(), tables=[Trial.__table__])

    def register(self, record: "RunRecord", *, level: str, label: str = "", metrics: Optional[dict] = None) -> int:
        """Append one row and return its id. There is no update or delete."""
        row = Trial(
            level=level,
            label=label,
            spec_name=record.spec_name,
            config_hash=record.config_hash,
            data_class=record.data_class,
            run_digest=record.digest(),
            metrics=dict(metrics or {}),
        )
        with self._session_factory() as session:
            session.add(row)
            session.commit()
            return int(row.id)

    def count(self, level: Optional[str] = None) -> int:
        statement = select(func.count()).select_from(Trial)
        if level is not None:
            statement = statement.where(Trial.level == level)
        with self._session_factory() as session:
            return int(session.execute(statement).scalar_one())

    def rows(self) -> list[dict[str, Any]]:
        with self._session_factory() as session:
            return [
                {
                    "id": r.id,
                    "registered_at": r.registered_at,
                    "level": r.level,
                    "label": r.label,
                    "spec_name": r.spec_name,
                    "config_hash": r.config_hash,
                    "data_class": r.data_class,
                    "run_digest": r.run_digest,
                    "metrics": r.metrics,
                }
                for r in session.execute(select(Trial).order_by(Trial.id)).scalars()
            ]
