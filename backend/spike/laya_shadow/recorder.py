"""Write shadow observations, deduplicated per (symbol, headline hash)."""
import hashlib
import zlib
from datetime import datetime
from typing import Callable

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from laya_shadow.headlines import headline_hash
from laya_shadow.models import TERMS_STATUSES, ShadowInference, StoryText


class ShadowRecorder:
    def __init__(self, session_factory: Callable[[], Session]) -> None:
        self._factory = session_factory

    def record(self, symbol: str, title: str, published_at: datetime, source: str, scored: dict) -> bool:
        """Insert one row. False if (symbol, headline hash) is already stored.

        ``scored["dedupe_key"]`` replaces the title in that hash when titles are not unique, as with filings.
        """
        row = ShadowInference(
            symbol=symbol,
            headline=title,
            headline_hash=headline_hash(scored.get("dedupe_key") or title),
            published_at=published_at,
            source=source,
            model_name=scored.get("model_name"),
            model_version=scored.get("model_version"),
            answers=scored.get("answers"),
            latency_ms=scored.get("latency_ms"),
            finbert_label=scored.get("finbert_label"),
            finbert_score=scored.get("finbert_score"),
            finbert_polarity=scored.get("finbert_polarity"),
            finbert_probs=scored.get("finbert_probs"),
            url=scored.get("url"),
            doc_kind=scored.get("doc_kind"),
            body_status=scored.get("body_status"),
            body_chars=scored.get("body_chars"),
            body_hash=scored.get("body_hash"),
            body_answers=scored.get("body_answers"),
            body_latency_ms=scored.get("body_latency_ms"),
            body_tokens_read=scored.get("body_tokens_read"),
            body_tokens_dropped=scored.get("body_tokens_dropped"),
            facts=scored.get("facts"),
        )
        with self._factory() as session:
            session.add(row)
            try:
                session.commit()
            except IntegrityError:
                session.rollback()
                return False
        return True

    def exists(self, symbol: str, key: str) -> bool:
        with self._factory() as session:
            return (
                session.query(ShadowInference.id)
                .filter_by(symbol=symbol, headline_hash=headline_hash(key))
                .first()
                is not None
            )

    def save_text(self, text: str, url: str | None, source: str, doc_kind: str, published_at: datetime) -> str | None:
        """Keep the full text compressed in ``story_text``. Returns its sha256 hex, or None if it is blank.

        Idempotent on the hash. Unpaired surrogates become replacement characters so the text always encodes.
        """
        if not text.strip():
            return None
        raw = text.encode("utf-8", "replace")
        body_hash = hashlib.sha256(raw).hexdigest()
        row = StoryText(
            body_hash=body_hash,
            url=url,
            source=source,
            doc_kind=doc_kind,
            published_at=published_at,
            chars=len(text),
            text_z=zlib.compress(raw),
        )
        with self._factory() as session:
            if session.get(StoryText, body_hash) is not None:
                return body_hash
            session.add(row)
            try:
                session.commit()
            except IntegrityError:  # a concurrent writer stored the same text first
                session.rollback()
        return body_hash

    def load_text(self, body_hash: str) -> str | None:
        with self._factory() as session:
            row = session.get(StoryText, body_hash)
            return None if row is None else zlib.decompress(row.text_z).decode("utf-8")

    def set_terms_status(self, source: str, status: str) -> int:
        """Set ``terms_status`` on every stored text of a source. Returns how many rows changed."""
        if status not in TERMS_STATUSES:
            raise ValueError(f"terms_status must be one of {TERMS_STATUSES}, got {status!r}")
        with self._factory() as session:
            count = session.query(StoryText).filter_by(source=source).update({"terms_status": status})
            session.commit()
            return count
