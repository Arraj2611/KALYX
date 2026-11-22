"""Recorded model outputs (cassettes) behind the same router interface the agents already call.

A cassette is an append-only JSON-lines file keyed by sha256 of (model, tier, system prompt, prompt).
`CassetteRouter` wraps a real router: `live` always calls it and records, `cassette` only replays and
fails loudly on a miss, `mixed` replays what it has and records what it does not.
"""

from __future__ import annotations

import hashlib
import json
import logging
import time
from pathlib import Path
from typing import Any, Literal

logger = logging.getLogger(__name__)

Mode = Literal["cassette", "live", "mixed"]
NAMED_TIER = "named"


class MissingCassetteEntry(KeyError):
    """A replayed call has no recorded answer, so the prompt or model changed since recording."""

    def __str__(self) -> str:  # KeyError would repr() the message
        return str(self.args[0])


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def cassette_key(*, model: str, tier: str, system_prompt: str, prompt: str) -> str:
    canonical = json.dumps(
        {"model": model, "tier": tier, "system_prompt": system_prompt, "prompt": prompt},
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )
    return _sha(canonical)


class Cassette:
    """JSON lines on disk, loaded once. A later line for the same key wins."""

    def __init__(self, path: Path) -> None:
        self._path = Path(path)
        self._entries: dict[str, dict] = {}
        self._load()

    def _load(self) -> None:
        if not self._path.exists():
            return
        text = self._path.read_bytes().decode("utf-8", errors="replace")
        # Split on "\n" only: str.splitlines() also breaks on U+2028, U+2029 and U+0085, which
        # json.dumps(ensure_ascii=False) writes raw inside a response.
        for number, line in enumerate(text.split("\n"), start=1):
            if not line.strip():
                continue
            try:
                row = json.loads(line)
                self._entries[row["key"]] = {"response": row["response"], "meta": row.get("meta", {})}
            except (ValueError, KeyError, TypeError):
                # A crash mid-write leaves a half line at the end; skipping it only costs a re-record.
                logger.warning("cassette %s: skipping unreadable line %d", self._path, number)

    def get(self, key: str) -> dict | None:
        return self._entries.get(key)

    def put(self, key: str, response: str, meta: dict) -> None:
        self._entries[key] = {"response": response, "meta": meta}
        line = json.dumps({"key": key, "response": response, "meta": meta}, ensure_ascii=False) + "\n"
        self._path.parent.mkdir(parents=True, exist_ok=True)
        # A file that ends mid-line (crash) must not swallow this entry onto the broken line.
        if self._ends_mid_line():
            line = "\n" + line
        with open(self._path, "ab") as handle:
            handle.write(line.encode("utf-8"))
            handle.flush()

    def _ends_mid_line(self) -> bool:
        if not self._path.exists() or self._path.stat().st_size == 0:
            return False
        with open(self._path, "rb") as reader:
            reader.seek(-1, 2)
            return reader.read(1) != b"\n"


class CassetteRouter:
    """Drop-in for LLMRouter: generate, generate_with_model, register_model, aclose."""

    def __init__(
        self,
        cassette: Cassette,
        mode: Mode,
        *,
        quick_model: str,
        deep_model: str,
        inner: Any = None,
    ) -> None:
        if mode not in ("cassette", "live", "mixed"):
            raise ValueError(f"unknown cassette mode {mode!r}")
        if mode != "cassette" and inner is None:
            raise ValueError(f"mode {mode!r} calls a real router: pass inner=")
        self._cassette = cassette
        self._mode = mode
        self._quick_model = quick_model
        self._deep_model = deep_model
        self._inner = inner
        self._named_models: dict[str, str] = {}

    @property
    def quick_model(self) -> str:
        return self._quick_model

    @property
    def deep_model(self) -> str:
        return self._deep_model

    def register_model(self, name: str, model: str) -> None:
        self._named_models[name] = model
        if self._inner is not None:
            self._inner.register_model(name, model)

    async def generate(self, prompt: str, system_prompt: str = "", tier: str = "quick") -> str:
        model = self._deep_model if tier == "deep" else self._quick_model
        return await self._answer(
            model, tier, prompt, system_prompt,
            lambda: self._inner.generate(prompt, system_prompt, tier),
        )

    async def generate_with_model(self, prompt: str, system_prompt: str, model_name: str) -> str:
        if model_name not in self._named_models:
            raise KeyError(
                f"Model name '{model_name}' is not registered. "
                f"Call register_model('{model_name}', '<ollama-model>') first."
            )
        return await self._answer(
            self._named_models[model_name], NAMED_TIER, prompt, system_prompt,
            lambda: self._inner.generate_with_model(prompt, system_prompt, model_name),
        )

    async def aclose(self) -> None:
        if self._inner is not None:
            await self._inner.aclose()

    async def _answer(self, model: str, tier: str, prompt: str, system_prompt: str, call_inner) -> str:
        key = cassette_key(model=model, tier=tier, system_prompt=system_prompt, prompt=prompt)
        if self._mode != "live":
            hit = self._cassette.get(key)
            if hit is not None:
                return hit["response"]
            if self._mode == "cassette":
                raise MissingCassetteEntry(
                    f"no recorded answer for model={model!r} tier={tier!r} "
                    f"system_prompt={_sha(system_prompt)[:12]} prompt={_sha(prompt)[:12]}: "
                    "the prompt or model changed since the cassette was recorded"
                )
        started = time.monotonic()
        response = await call_inner()
        latency_ms = round((time.monotonic() - started) * 1000, 1)
        self._cassette.put(key, response, {"model": model, "tier": tier, "latency_ms": latency_ms})
        return response
