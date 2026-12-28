"""Prompt-fragment storage: bundled defaults, optional user copies, Agent scopes.

A :class:`PromptFragmentStore` resolves the system-prompt fragment default texts.
The bundled resource under ``resources/prompts/`` is the normal source; a
hand-created copy in ``<data_dir>/prompts/`` overrides it (nothing seeds or writes
those copies anymore — user prompt edits live in the block override store, see
``prompt_blocks.py``). Agent scopes under ``<data_dir>/agents/<agent_id>/prompts``
are seeded once when an Agent's custom prompt scope is enabled.
``StorageManager`` owns one instance and delegates its prompt methods here.
"""

from __future__ import annotations

from collections.abc import Callable
from functools import lru_cache
from pathlib import Path

from core.settings import is_valid_agent_id
from core.storage.errors import StorageError
from core.storage.prompt_reads import missing_prompt_file, read_prompt_text
from core.utils.atomic import atomic_write_bytes
from core.utils.file_status import exists_strict

PROMPT_FRAGMENT_NAMES = frozenset(
    {
        "identity_runtime.md",
        "runtime.md",
        "working_project.md",
        "tools.md",
        "system_reminders.md",
        "subagent_role.md",
        "tools_list.md",
        "channels.md",
        "skills.md",
        "skill_maintenance.md",
        "compaction.md",
        "compaction-continuation.md",
        "compaction-continuation-manual.md",
        "handoff.md",
        "init.md",
        # Learning-Run and Librarian brief fragments, composed by ``core/prompts/briefs.py``.
        "learn-intro.md",
        "learn-method.md",
        "learning-routing.md",
        "librarian.md",
        "review-closing.md",
        "review-intro-combined.md",
        "review-intro-memory.md",
        "review-intro-skill.md",
        "review-memory.md",
        "review-routing-memory-only.md",
        "review-routing-skill-only.md",
        "review-signals-end.md",
        "review-signals-lead.md",
        "review-signals-memory.md",
        "review-signals-skill.md",
        "review-skill-limits.md",
        "review-skip.md",
        "skill-ladder.md",
        "skill-read-current.md",
        "skill-shape.md",
    }
)
AGENT_PROMPT_FRAGMENT_NAMES = frozenset(
    {
        "identity_runtime.md",
        "runtime.md",
        "tools.md",
        "tools_list.md",
        "channels.md",
        "skills.md",
        "skill_maintenance.md",
    }
)


@lru_cache(maxsize=128)
def _bundled_fragment(path: Path) -> str:
    return path.read_text(encoding="utf-8")


class PromptFragmentStore:
    """Owns prompt-fragment resolution and atomic writes for the data directory."""

    def __init__(
        self,
        *,
        data_dir: Path,
        resources_dir: Path,
        ensure_directories: Callable[[], None],
    ) -> None:
        self._data_dir = data_dir
        self._resources_dir = resources_dir
        self._ensure_directories = ensure_directories

    @property
    def prompts_dir(self) -> Path:
        """Path to user-copy prompt fragments in the data directory."""

        return self._data_dir / "prompts"

    @property
    def resource_prompts_dir(self) -> Path:
        """Path to bundled default prompt fragments."""

        return self._resources_dir / "prompts"

    def prepare_agent_copies(self, agent_id: str, *, overwrite: bool = False) -> dict[Path, bytes]:
        """Read all required defaults before publishing any part of the scope.

        Existing Agent copies are preserved unless ``overwrite`` is true. Only
        normal editable system-prompt fragments are copied; backend-only prompt
        fragments such as ``compaction.md`` are never Agent-scoped.
        """

        safe_agent_id = self._validate_agent_id(agent_id)
        self._ensure_directories()
        target_dir = self.agent_prompts_dir(safe_agent_id)
        target_dir.mkdir(parents=True, exist_ok=True)

        copies: dict[Path, bytes] = {}
        for fragment_name in sorted(AGENT_PROMPT_FRAGMENT_NAMES):
            target_path = target_dir / fragment_name
            try:
                preserve = not overwrite and exists_strict(target_path, follow_symlinks=False)
            except OSError as exc:
                raise StorageError(
                    f"Cannot inspect Agent prompt fragment {fragment_name}: {exc}"
                ) from exc
            if preserve:
                continue

            copies[target_path] = self.read_prompt_fragment(fragment_name).encode("utf-8")
        return copies

    def publish_agent_copies(
        self, copies: dict[Path, bytes], *, overwrite: bool = False
    ) -> list[Path]:
        """Preserve existing files, including ones created during preparation."""
        written_paths: list[Path] = []
        for target_path, content in copies.items():
            try:
                atomic_write_bytes(
                    target_path,
                    content,
                    data_dir=self._data_dir,
                    replace_existing=overwrite,
                )
            except OSError as exc:
                if (
                    not overwrite
                    and isinstance(exc, FileExistsError)
                    and exc.filename2 == str(target_path)
                ):
                    # Another writer published this Agent's copy during staging.
                    continue
                raise StorageError(
                    f"Cannot copy Agent prompt fragment {target_path.name}: {exc}"
                ) from exc
            written_paths.append(target_path)
        return written_paths

    def agent_prompts_dir(self, agent_id: str) -> Path:
        """Return the prompt-fragment directory for one Agent."""

        safe_agent_id = self._validate_agent_id(agent_id)
        return self._data_dir / "agents" / safe_agent_id / "prompts"

    def read_agent_prompt_fragment(self, agent_id: str, fragment_name: str) -> str:
        """Read an Agent prompt fragment, returning an empty string when absent."""

        safe_name = self._validate_agent_prompt_fragment_name(fragment_name)
        prompt_path = self.agent_prompts_dir(agent_id) / safe_name
        try:
            if missing_prompt_file(prompt_path):
                return ""
            return read_prompt_text(prompt_path) or ""
        except (OSError, UnicodeError) as exc:
            raise StorageError(f"Cannot read Agent prompt fragment {safe_name}: {exc}") from exc

    def read_prompt_fragment(self, fragment_name: str) -> str:
        """Read a prompt fragment, preferring a hand-created data-dir copy.

        The bundled resource is the normal source; a copy the user placed in
        ``<data_dir>/prompts/`` overrides it (nothing seeds those copies).
        """

        safe_name = self._validate_prompt_fragment_name(fragment_name)
        data_path = self.prompts_dir / safe_name
        resource_path = self.resource_prompts_dir / safe_name
        try:
            if not missing_prompt_file(data_path):
                text = read_prompt_text(data_path)
                if text is not None:
                    return text
            return _bundled_fragment(resource_path)
        except (OSError, UnicodeError) as exc:
            raise StorageError(f"Cannot read prompt fragment {safe_name}: {exc}") from exc

    @staticmethod
    def _validate_prompt_fragment_name(fragment_name: str) -> str:
        path = Path(fragment_name)
        if path.name != fragment_name or path.is_absolute():
            raise StorageError(f"Unsafe prompt fragment name: {fragment_name}")
        if fragment_name not in PROMPT_FRAGMENT_NAMES:
            raise StorageError(f"Unknown prompt fragment: {fragment_name}")
        return fragment_name

    @staticmethod
    def _validate_agent_id(agent_id: str) -> str:
        if not is_valid_agent_id(agent_id):
            raise StorageError(f"Unsafe agent id: {agent_id}")
        return agent_id

    @staticmethod
    def _validate_agent_prompt_fragment_name(fragment_name: str) -> str:
        path = Path(fragment_name)
        if path.name != fragment_name or path.is_absolute():
            raise StorageError(f"Unsafe Agent prompt fragment name: {fragment_name}")
        if fragment_name not in AGENT_PROMPT_FRAGMENT_NAMES:
            raise StorageError(f"Unknown Agent prompt fragment: {fragment_name}")
        return fragment_name
