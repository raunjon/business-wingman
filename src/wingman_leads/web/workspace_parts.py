"""What Wingman builds from a workspace's settings and keeps (BW-123): its channels (in its own
`MessagingCore`), the reader of its WhatsApp business account's templates, and its alerts.

The default workspace's are on `AppDeps`, as they always were. Another workspace's are built from
its own settings when first used, kept, and dropped when a setting they are built from changes, so
the next use builds them again. Whoever holds the old ones finishes with them.

Read them through `AppDeps.core_for`, `templates_source_for` and `notifier_for`, each time.
"""

import threading
from collections.abc import Callable
from dataclasses import dataclass

from wingman_leads.core.messaging import MessagingCore
from wingman_leads.knowledge.templates_refresh import TemplateSource
from wingman_leads.notify.base import Notifier
from wingman_leads.settings import WorkspaceFields

# The settings the parts are built from. The relay's address is read on each send, not here.
BUILT_FROM = frozenset(n for n in WorkspaceFields.model_fields if n.startswith("whatsapp_")) | {
    "ntfy_topic"
}


@dataclass(frozen=True)
class Parts:
    core: MessagingCore
    # None without a token and a business account.
    templates_source: TemplateSource | None
    notifier: Notifier


class WorkspaceParts:
    def __init__(self, build: Callable[[int], Parts]):
        self._build = build
        self._kept: dict[int, Parts] = {}
        # Held while building too: a change commits before it drops, so parts built from the
        # settings before it can't be kept after it.
        self._lock = threading.Lock()

    def get(self, workspace_id: int) -> Parts:
        with self._lock:
            parts = self._kept.get(workspace_id)
            if parts is None:
                parts = self._kept[workspace_id] = self._build(workspace_id)
            return parts

    def changed(self, workspace_id: int, names: frozenset[str]) -> None:
        """A `WorkspaceSettings.on_change` listener."""
        if names & BUILT_FROM:
            with self._lock:
                self._kept.pop(workspace_id, None)


class TaggedNotifier:
    """Alerts of a workspace without a topic of its own, on the host's: the title says whose."""

    def __init__(self, notifier: Notifier, workspace: str):
        self._notifier = notifier
        self._workspace = workspace

    def notify(self, title: str, body: str, url: str) -> None:
        self._notifier.notify(f"[{self._workspace}] {title}", body, url)
