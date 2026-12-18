"""The live knowledge a running Wingman uses, reloadable without a restart.

A reload replaces the live version only when the new files both load and pass
``check_knowledge``. A broken edit is reported and the last good version keeps
serving, so a typo can never take the assistant down.

Readers take ``holder.current`` once and use that object for the whole draft. The
swap is a single reference assignment and ``Knowledge`` objects are not changed
after loading, so a draft in progress keeps one consistent version even if a reload
lands halfway through.
"""

import threading
from dataclasses import dataclass, field
from pathlib import Path

from wingman_leads.knowledge.check import check_knowledge
from wingman_leads.knowledge.loader import load_knowledge
from wingman_leads.knowledge.models import Knowledge, KnowledgeError


@dataclass(frozen=True)
class ReloadResult:
    ok: bool
    version: str  # the live version after the reload: the new one, or the kept one
    errors: list[str] = field(default_factory=list)


def _load_checked(folder: Path) -> Knowledge:
    knowledge = load_knowledge(folder)
    problems = check_knowledge(knowledge)
    if problems:
        raise KnowledgeError(problems)
    return knowledge


class KnowledgeHolder:
    def __init__(self, folder: Path):
        self.folder = Path(folder)
        self._lock = threading.Lock()
        self._current = _load_checked(self.folder)

    @property
    def current(self) -> Knowledge:
        return self._current

    def reload(self) -> ReloadResult:
        # The lock serialises reloads, so a slow reload of older files can never swap in
        # after a newer one. Readers never take it.
        with self._lock:
            try:
                knowledge = _load_checked(self.folder)
            except KnowledgeError as exc:
                return ReloadResult(ok=False, version=self._current.version, errors=exc.errors)
            self._current = knowledge
            return ReloadResult(ok=True, version=knowledge.version)
