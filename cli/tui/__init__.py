"""Full-screen, server-backed terminal conversation accessor.

Imported only by the interactive command, so ordinary CLI commands do not load
Textual or its terminal drivers.
"""

from __future__ import annotations

import sys
from contextlib import closing
from typing import TYPE_CHECKING

from cli.formatting import inline_text

if TYPE_CHECKING:
    from cli.server_management import ServerInstance


async def run_tui(
    *,
    target: ServerInstance,
    agent_id: str | None = None,
    session_id: str | None = None,
    project_id: str | None = None,
    ssh_directory: dict[str, str] | None = None,
) -> int:
    """Run until the operator detaches; server Runs keep their own lifetime."""
    from cli.tui.app import ConversationApp
    from cli.tui.drafts import DraftStore
    from cli.tui.transport import TerminalClient
    from core.config_validation import JsonConfigValidationError

    with closing(DraftStore(target.url)) as store:
        draft_error = None
        try:
            restored = await store.load_async()
        except (JsonConfigValidationError, OSError) as exc:
            restored = {}
            draft_error = (
                "Local drafts could not be loaded. Restore access to the draft file "
                f"before saving drafts or sending messages. {exc}"
            )
        async with TerminalClient(target) as client:
            app = ConversationApp(
                client,
                agent_id=agent_id,
                session_id=session_id,
                project_id=project_id,
                ssh_directory=ssh_directory,
                draft_store=store,
                restored_drafts=restored,
                draft_error=draft_error,
                setup_state={},
            )
            try:
                return await app.run_async() or 0
            finally:
                try:
                    await app.submissions.persist()
                except (JsonConfigValidationError, OSError) as exc:
                    # Ctrl+Q stays open on save failure. A terminal closed by
                    # other means can only report drafts that did not persist.
                    print(
                        f"Warning: Local drafts could not be saved. {inline_text(exc)}",
                        file=sys.stderr,
                    )
