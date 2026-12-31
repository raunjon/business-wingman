"""The knowledge on the messaging API (BW-88): read and change the business's knowledge files
with the same safety as the dashboard's editor.

Every change goes through the `KnowledgeHolder`, as the editor's does: a save is checked with
the whole folder before anything is written, refused when the file changed since the revision it
was based on, kept as a version and live at once. Versions, Restore, Reload and the template
refresh are the dashboard's own. Each new version that goes live, from here or the dashboard,
is sent as one `knowledge.changed` event (`knowledge.versions`). Offerings held at
`offerings_url` live in the business's own system and can't be saved here.

With `KNOWLEDGE_REPO` set (BW-113), saves and restores go into the draft instead (a branch in the
repo, `knowledge/drafts.py`), checked the same way; `GET /draft` shows it and `DELETE /draft`
discards it. Leads keep the live knowledge until the draft is published and merged.

Everything here is the calling key's workspace's own (BW-122): its folder or repo, versions, draft
and pull requests. While its knowledge doesn't load or pass its checks every route here answers
`409 knowledge_not_ready` with the problems; `POST /reload` tries it again at once.

Auth and error shape are the messaging API's (`web/api.py`).
"""

from datetime import datetime
from decimal import Decimal
from typing import Annotated, Literal

from fastapi import APIRouter, Path, Query, Request
from fastapi.responses import Response
from pydantic import BaseModel, ConfigDict, Field

from wingman_leads.assistant.claude import BUDGET_REACHED
from wingman_leads.channels.whatsapp_templates import FETCH_FAILURES
from wingman_leads.core import draft_try
from wingman_leads.knowledge import drafts
from wingman_leads.knowledge.drafts import NOT_SYNCED
from wingman_leads.knowledge.github import commit_url
from wingman_leads.knowledge.holder import (
    CHANGED_ON_DISK,
    CHANGED_SINCE_OPENED,
    OFFERINGS_FROM_API,
    OFFERINGS_SENT,
    ReloadResult,
    RepoStatus,
)
from wingman_leads.knowledge.loader import FILES, OFFERINGS_FILE
from wingman_leads.knowledge.templates_refresh import refresh_holder
from wingman_leads.knowledge.versions import SavedVersion, VersionLog
from wingman_leads.web.api import (
    MAX_TEXT,
    PREFIX,
    ApiError,
    ErrorBody,
    holder_of,
    needs,
    workspace_of,
)
from wingman_leads.web.knowledge_page import NO_TEMPLATE_CREDENTIALS

router = APIRouter(prefix=f"{PREFIX}/knowledge", dependencies=[needs("knowledge")])

_AUTH = {401: {"model": ErrorBody, "description": "Missing or wrong API key."}}
_FILE = Annotated[str, Path(description=f"One of: {', '.join(FILES)}.")]
# A knowledge file is bigger than a message; this still keeps a request's body bounded.
MAX_FILE = 50 * MAX_TEXT


class FileInfo(BaseModel):
    name: str
    exists: bool = Field(description="False for an optional file the folder doesn't have.")
    revision: str = Field(
        description="The file as it is on disk now (in repo mode, as the draft has it); pass it "
        "back when saving it, so a save made by someone else since isn't overwritten."
    )
    draft: bool = Field(
        default=False,
        description="In repo mode: the draft changes this file, and `revision` (and `text`) are "
        "the draft's, not the live file's.",
    )
    from_api: bool = Field(
        description="offerings.yaml when the offerings come from `offerings_url` or your system "
        "sends them (`PUT /api/offerings`): change them in your own system."
    )


class RepoOut(BaseModel):
    repo: str = Field(description="The GitHub repo the knowledge follows, as `owner/name`.")
    branch: str = Field(description="Its base branch: what is live.")
    path: str = Field(description="The folder in the repo that holds the knowledge files.")
    live_commit: str | None = Field(
        description="The commit whose files are live; null when Wingman started on its folder "
        "because GitHub couldn't be read."
    )
    commit_url: str | None = Field(description="That commit on GitHub.")
    checked_at: datetime | None = Field(description="When GitHub was last asked.")
    synced_at: datetime | None = Field(
        description="When the live commit was last confirmed as the newest on the branch."
    )
    problems: list[str] = Field(
        description="What went wrong in the last sync (checks that failed, or what GitHub "
        "answered); empty when it went well."
    )


class KnowledgeOut(BaseModel):
    version: str = Field(description="The live knowledge version id, as drafts record it.")
    files: list[FileInfo]
    repo: RepoOut | None = Field(
        default=None,
        description="With `KNOWLEDGE_REPO` set (BW-111), where the knowledge comes from and how "
        "the last sync went; null when the knowledge folder alone is the knowledge.",
    )


class FileText(FileInfo):
    text: str | None = Field(description="Null when the file doesn't exist.")


class Entry(BaseModel):
    id: str = Field(description="The id drafts cite, e.g. `offering:ev1`.")
    title: str
    text: str


class OfferingEntry(BaseModel):
    id: str = Field(description="The id drafts cite, e.g. `offering:ev1`.")
    name: str
    status: Literal["current", "upcoming", "past"]
    starts_at: datetime | None
    location: str | None
    price: Decimal | None
    payment_link: str | None
    details: str


class Entries(BaseModel):
    version: str
    business: list[Entry]
    offerings: list[OfferingEntry]
    faqs: list[Entry] = Field(description="`title` is the question, `text` the answer.")
    policies: list[Entry]


class SaveBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    text: str = Field(max_length=MAX_FILE, description="The whole new file.")
    revision: str = Field(description="The `revision` the edit was based on.")


class Changed(BaseModel):
    version: str = Field(
        description="The live knowledge version after the change; with `draft` true, the "
        "draft's version (the live one doesn't change)."
    )
    draft: bool = Field(
        default=False,
        description="True when the change went into the draft (repo mode), not live.",
    )


class DraftFileOut(BaseModel):
    name: str
    text: str | None = Field(description="The draft's text; null when the draft deletes it.")
    diff: str = Field(description="A unified diff from the live file to the draft's.")
    conflict: bool = Field(
        description="The live file changed too since the draft started: save it again to keep "
        "the draft's version."
    )


class PullOut(BaseModel):
    number: int | None = Field(description="The PR's number; null while `opening`.")
    url: str | None = Field(description="The PR on GitHub; null while `opening`.")
    state: Literal["opening", "open", "merged", "closed"] = Field(
        description="`opening`: GitHub didn't answer when it was opened, and Wingman is "
        "looking it up by branch; `closed`: closed without merging."
    )
    title: str
    branch: str
    head_commit: str | None
    merge_commit: str | None = Field(description="For `merged`: the commit on the base.")
    created_at: datetime
    updated_at: datetime


class PublishBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: str | None = Field(
        default=None,
        max_length=200,
        description='The PR title; by default "Knowledge: " and the changed files.',
    )


class ListedPullOut(PullOut):
    kind: str = Field(
        description="What it changes: `draft` (the owner's edits, published), "
        "`templates_refresh`, `setup_templates`, `setup_path` or `template_submission` "
        "(Wingman's own changes)."
    )


class PullList(BaseModel):
    repo: str | None = Field(
        description="The knowledge repo (`owner/name`); null when the knowledge doesn't follow "
        "a GitHub repo, and then `pulls` is empty."
    )
    pulls: list[ListedPullOut] = Field(description="Newest first.")


class DraftOut(BaseModel):
    branch: str = Field(description="The draft branch in the repo.")
    base_commit: str = Field(description="The live commit the draft is built on.")
    head_commit: str = Field(description="The draft branch's newest commit.")
    head_url: str = Field(description="That commit on GitHub.")
    state: Literal["open", "conflict"]
    version: str | None = Field(
        description="The knowledge version the draft would go live as; null when it no longer "
        "passes the checks."
    )
    problems: list[str] = Field(description="Why the draft no longer passes the checks.")
    files: list[DraftFileOut] = Field(description="The files the draft changes.")
    conflicts: list[str]
    pull: PullOut | None = Field(
        default=None,
        description="The draft's pull request once published: the open one, or the newest "
        "closed without merging.",
    )
    created_at: datetime
    updated_at: datetime


class VersionSummary(BaseModel):
    id: int
    version: str = Field(description="The knowledge version id it went live as.")
    went_live_at: datetime
    how: str = Field(description="`start`, `save`, `reload`, `restore` or `sync`.")
    commit: str | None = Field(
        default=None, description="For `sync`: the repo commit the files came from."
    )
    changed: list[str] = Field(description="The files that changed from the version before.")
    live: bool = Field(description="Its files are the live ones (the newest such version).")


class VersionList(BaseModel):
    versions: list[VersionSummary] = Field(description="Newest first.")


class VersionDetail(VersionSummary):
    files: dict[str, str] = Field(description="Each file's text, by name.")


class RefreshResult(Changed):
    total: int = Field(description="Templates WhatsApp listed.")
    added: list[str]
    changed: list[str]
    gone: list[str] = Field(description="In the file but no longer on the account: `missing`.")
    skipped: list[str] = Field(description="On the account, but Wingman couldn't read them.")
    incomplete: bool = Field(description="WhatsApp's list stopped early; none marked missing.")
    summary: list[str] = Field(description="What it did, a line per kind of change.")
    pull: PullOut | None = Field(
        default=None,
        description="With `KNOWLEDGE_REPO` set: the pull request the refresh opened (or, while "
        "one is open, added a commit to). `version` is then the unchanged live version: the "
        "refresh goes live when the PR is merged.",
    )


_REFUSED = {
    409: {
        "model": ErrorBody,
        "description": "`changed_since`: saved by someone else since that revision; "
        "`offerings_from_api`: the offerings come from `offerings_url`; `offerings_sent`: your "
        "system sends them (`PUT /api/offerings`); `from_repo`: the "
        "knowledge follows a GitHub repo and edits can't be taken now; `not_synced`: repo "
        "mode, and no commit has been synced to edit on; `pr_merged`: the draft's pull "
        "request merged during the save (read the file again: the edit then starts a new "
        "draft); `published`: the draft is published as a pull request and is changed on "
        "GitHub until it merges or closes; `settings_changed`: the knowledge's settings were "
        "changed meanwhile (try again). Nothing written.",
    },
    422: {
        "model": ErrorBody,
        "description": "`invalid_knowledge`: the knowledge wouldn't pass its checks "
        "(`error.problems`). Nothing written.",
    },
    502: {
        "model": ErrorBody,
        "description": "`github_failed`: repo mode, and GitHub refused the commit or didn't "
        "answer; nothing was recorded.",
    },
}


@router.get(
    "",
    response_model=KnowledgeOut,
    responses=_AUTH,
    summary="The live version and each file's revision",
)
def knowledge(request: Request) -> KnowledgeOut:
    holder = holder_of(request)
    return KnowledgeOut(
        version=holder.current.version,
        files=[_info(holder, name) for name in FILES],
        repo=repo_out(holder.repo_status),
    )


def repo_out(status: RepoStatus | None) -> RepoOut | None:
    if status is None:
        return None
    return RepoOut(
        repo=status.repo,
        branch=status.branch,
        path=status.path,
        live_commit=status.live_commit,
        commit_url=commit_url(status.repo, status.live_commit),
        checked_at=status.checked_at,
        synced_at=status.synced_at,
        problems=status.problems,
    )


@router.get(
    "/files/{name}",
    response_model=FileText,
    responses={**_AUTH, 404: {"model": ErrorBody, "description": "`unknown_file`."}},
    summary="One knowledge file as text",
)
def read_file(request: Request, name: _FILE) -> FileText:
    holder = holder_of(request)
    _known(name)
    content, revision, draft = holder.read_for_edit(name)
    return FileText(
        **_info(holder, name, content, revision, draft).model_dump(),
        text=content.decode("utf-8", errors="replace") if content is not None else None,
    )


@router.put(
    "/files/{name}",
    response_model=Changed,
    responses={**_AUTH, 404: {"model": ErrorBody, "description": "`unknown_file`."}, **_REFUSED},
    summary="Save a knowledge file",
    description="As the editor's Check & save: the folder with the new file must pass the same "
    "checks as Reload before anything is written; then it is kept as a version and live at "
    "once, and `knowledge.changed` is sent. With `KNOWLEDGE_REPO` set, the file is committed to "
    "the draft branch instead (`draft` true) and `knowledge.draft_changed` is sent.",
)
def save_file(request: Request, name: _FILE, body: SaveBody) -> Changed:
    _known(name)
    holder = holder_of(request)
    text = body.text.replace("\r\n", "\n")
    return _changed(holder.edit(name, text.encode("utf-8"), body.revision), _drafting(holder))


@router.get(
    "/entries",
    response_model=Entries,
    responses=_AUTH,
    summary="The entries drafts cite",
    description='As "View the knowledge base" shows them, with the ids drafts cite.',
)
def entries(request: Request) -> Entries:
    k = holder_of(request).current
    return Entries(
        version=k.version,
        business=[Entry(id=f"business:{s.id}", title=s.title, text=s.body) for s in k.business],
        offerings=[
            OfferingEntry(
                id=f"offering:{o.id}",
                name=o.name,
                status=o.status,
                starts_at=o.starts_at,
                location=o.location,
                price=o.price,
                payment_link=o.payment_link,
                details=o.details,
            )
            for o in k.offerings
        ],
        faqs=[Entry(id=f"faq:{f.id}", title=f.question, text=f.answer) for f in k.faqs],
        policies=[Entry(id=f"policy:{s.id}", title=s.title, text=s.body) for s in k.policies],
    )


@router.get(
    "/versions",
    response_model=VersionList,
    responses=_AUTH,
    summary="The versions kept, newest first",
)
def versions(request: Request) -> VersionList:
    every, live_id = _versions(request)
    return VersionList(versions=[_summary(v, live_id) for v in every])


@router.get(
    "/versions/{version_id}",
    response_model=VersionDetail,
    responses={**_AUTH, 404: {"model": ErrorBody, "description": "`unknown_version`."}},
    summary="One version, with its files",
)
def version(request: Request, version_id: int) -> VersionDetail:
    kept = _kept(request, version_id)
    _, live_id = _versions(request)
    return VersionDetail(**_summary(kept, live_id).model_dump(), files=dict(kept.files))


@router.post(
    "/versions/{version_id}/restore",
    response_model=Changed,
    responses={
        **_AUTH,
        404: {"model": ErrorBody, "description": "`unknown_version`."},
        409: {
            "model": ErrorBody,
            "description": "`changed_on_disk`: a file was edited in the folder since the live "
            "version was loaded. Nothing restored.",
        },
        422: _REFUSED[422],
        502: _REFUSED[502],
    },
    summary="Restore a version",
    description="Its files are checked as a save is, then written and live as a new version. "
    "With `KNOWLEDGE_REPO` set, they go into the draft as one commit instead.",
)
def restore(request: Request, version_id: int) -> Changed:
    kept = _kept(request, version_id)
    holder = holder_of(request)
    return _changed(holder.edit_restore(kept.files), _drafting(holder))


class TryBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    lead_id: int | None = Field(
        default=None, description="Draft a reply to this lead's conversation."
    )
    message: str | None = Field(
        default=None,
        max_length=draft_try.MAX_MESSAGE,
        description="Or a message from a new lead (used when `lead_id` is not given).",
    )


class TrySide(BaseModel):
    version: str = Field(description="The knowledge version this side was drafted from.")
    reply: str | None = Field(description="The drafted reply; null when none was drafted.")
    citations: list[str] = Field(description="The entry ids the reply cites.")
    needs_person: bool = Field(
        description="A person would have to answer: the model said so, or a check failed."
    )
    reasons: list[str] = Field(description="Why a person would have to answer.")
    error: str | None = Field(description="Why no reply was drafted.")
    model: str


class TryOut(BaseModel):
    live: TrySide
    draft: TrySide


_NO_DRAFT = {
    404: {
        "model": ErrorBody,
        "description": "`no_draft`: there is no draft (repo mode); `not_from_repo`: the "
        "knowledge doesn't follow a GitHub repo, so edits go live at once.",
    }
}


@router.get(
    "/draft",
    response_model=DraftOut,
    responses={**_AUTH, **_NO_DRAFT},
    summary="The draft: the edits not live yet",
)
def draft(request: Request) -> DraftOut:
    holder = holder_of(request)
    view = _draft_store(holder).view()
    if view is None:
        raise ApiError(404, "no_draft", "There is no draft: the files are as they are live.")
    return DraftOut(
        branch=view.branch,
        base_commit=view.base_commit,
        head_commit=view.head_commit,
        head_url=commit_url(holder.repo.name, view.head_commit),
        state=view.state,
        version=view.version,
        problems=view.problems,
        files=[
            DraftFileOut(name=f.name, text=f.draft, diff=f.diff, conflict=f.conflict)
            for f in view.files
        ],
        conflicts=view.conflicts,
        pull=_pull_out(_draft_store(holder).pull()),
        created_at=view.created_at,
        updated_at=view.updated_at,
    )


def _pull_out(pull) -> PullOut | None:
    if pull is None:
        return None
    return PullOut(
        number=pull.number,
        url=pull.url,
        state=pull.state,
        title=pull.title,
        branch=pull.branch,
        head_commit=pull.head_commit,
        merge_commit=pull.merge_commit,
        created_at=pull.created_at,
        updated_at=pull.updated_at,
    )


@router.get(
    "/pulls",
    response_model=PullList,
    responses={**_AUTH, 422: {"model": ErrorBody, "description": "`state` is not valid."}},
    summary="The knowledge pull requests Wingman opened",
    description="The owner's published draft and Wingman's own changes (a templates refresh, "
    "the setup agent, Meta's decisions), as Wingman last saw them on GitHub: the webhook and "
    "the sync keep them current, so this asks GitHub nothing. Open and opening ones; "
    "`state=all` adds the merged and closed ones.",
)
def pulls(
    request: Request,
    state: Annotated[
        Literal["open", "all"], Query(description="`open` (and opening), or `all`.")
    ] = "open",
) -> PullList:
    holder = holder_of(request)
    if not _drafting(holder):
        return PullList(repo=None, pulls=[])
    return PullList(
        repo=holder.repo.name,
        pulls=[
            ListedPullOut(kind=v.kind, **_pull_out(v).model_dump())
            for v in holder.drafts.pulls(every=state == "all")
        ],
    )


@router.post(
    "/draft/publish",
    response_model=PullOut,
    status_code=201,
    responses={
        **_AUTH,
        200: {"model": PullOut, "description": "The draft already has an open PR: that one."},
        404: {"model": ErrorBody, "description": "`no_draft` or `not_from_repo`."},
        409: {
            "model": ErrorBody,
            "description": "`draft_failing` (`error.problems`), `conflict`, `settings_changed` "
            "(where the knowledge comes from changed while this ran), or `pending`: an "
            "earlier publish got no answer from GitHub and Wingman is still looking it up.",
        },
        502: {
            "model": ErrorBody,
            "description": "`github_failed`: GitHub refused, or the draft couldn't be rebased; "
            "`github_unknown`: GitHub didn't answer, so the PR may exist (Wingman looks it up "
            "by branch; don't retry at once).",
        },
    },
    summary="Publish the draft as a pull request",
    description="Syncs first, rebasing the draft if the base moved, then opens a pull request "
    "from the draft branch into the base branch, with the changed files, the check result and "
    "the version in its body and `KNOWLEDGE_PR_LABELS` as labels. It goes live when it is "
    "merged on GitHub (Wingman never merges): Wingman then syncs, clears the draft and sends "
    "`knowledge.published`. Saves after publishing update the same PR.",
)
def publish_draft(request: Request, response: Response, body: PublishBody | None = None) -> PullOut:
    result = _draft_store(holder_of(request)).publish(body.title if body else None)
    if not result.ok:
        if result.code == "no_draft":
            raise ApiError(404, "no_draft", result.errors[0])
        if result.code == "github":
            unknown = result.errors == [drafts.PUBLISH_UNKNOWN]
            code = "github_unknown" if unknown else "github_failed"
            raise ApiError(502, code, " ".join(result.errors))
        if result.code == "retired":
            raise ApiError(409, "settings_changed", result.errors[0])
        extra = {"problems": result.errors} if result.code == "draft_failing" else None
        raise ApiError(409, result.code or "refused", result.errors[0], extra=extra)
    if not result.created:
        response.status_code = 200
    return _pull_out(result.pull)


@router.delete(
    "/draft",
    status_code=204,
    responses={
        **_AUTH,
        404: _NO_DRAFT[404],
        409: {
            "model": ErrorBody,
            "description": "`settings_changed`: where the knowledge comes from changed while "
            "this ran; nothing was discarded.",
        },
        502: _REFUSED[502],
    },
    summary="Discard the draft",
    description="Deletes the draft branch, then the draft; `knowledge.draft_changed` is sent "
    "with state `discarded`. When GitHub fails, both are kept.",
)
def discard_draft(request: Request) -> Response:
    store = _draft_store(holder_of(request))
    if store.view() is None:
        raise ApiError(404, "no_draft", "There is no draft: the files are as they are live.")
    result = store.discard()
    if result.code == "retired":
        raise ApiError(409, "settings_changed", result.errors[0])
    if not result.ok:
        raise ApiError(502, "github_failed", result.errors[0])
    return Response(status_code=204)


@router.post(
    "/draft/try",
    dependencies=[needs("knowledge")],
    response_model=TryOut,
    responses={
        **_AUTH,
        404: {
            "model": ErrorBody,
            "description": "`no_draft`, `not_from_repo`, or `unknown_lead`.",
        },
        409: {
            "model": ErrorBody,
            "description": "`draft_failing`: the draft doesn't pass the checks (`error.problems`). "
            "`budget_reached`: this month's budget on the host's Claude key is spent.",
        },
        422: {
            "model": ErrorBody,
            "description": "`no_input`: neither `lead_id` nor `message`; `empty_lead`: the "
            "lead has no messages.",
        },
    },
    summary="Try the draft: its reply beside the live one",
    description="Drafts a reply to a lead's conversation, or to one message, from the live "
    "knowledge and from the draft, with the same drafter and inputs a real draft gets. "
    "Nothing is sent or saved; the two Claude calls are counted against this key.",
)
def try_the_draft(request: Request, body: TryBody) -> TryOut:
    deps = request.app.state.deps
    holder = holder_of(request)
    _draft_store(holder)
    try:
        result = draft_try.try_draft(
            holder,
            deps.session_factory,
            deps.drafter_for(workspace_of(request)),
            deps.clock(),
            lead_id=body.lead_id,
            message=body.message if body.lead_id is None else None,
            api_key_id=request.state.api_key.id,
            workspace_id=workspace_of(request),
        )
    except draft_try.TryRefused as refused:
        status = {
            "draft_failing": 409,
            BUDGET_REACHED: 409,
            "no_input": 422,
            "empty_lead": 422,
        }.get(refused.code, 404)
        extra = {"problems": refused.problems} if refused.problems else None
        raise ApiError(status, refused.code, refused.message, extra=extra) from None
    return TryOut(
        live=TrySide(**vars(result.live)),
        draft=TrySide(**vars(result.draft)),
    )


def _drafting(holder) -> bool:
    return holder.repo is not None and holder.drafts is not None


def _draft_store(holder):
    if not _drafting(holder):
        raise ApiError(
            404,
            "not_from_repo",
            "The knowledge doesn't follow a GitHub repo, so there are no drafts: edits go live.",
        )
    return holder.drafts


@router.post(
    "/reload",
    response_model=Changed,
    responses={
        **_AUTH,
        422: _REFUSED[422],
        502: {"model": ErrorBody, "description": "`github_failed`: GitHub couldn't be read."},
    },
    summary="Read the knowledge folder again",
    description="As Reload on the Settings page, for files changed on disk. When they don't "
    "pass, the live version stays and the problems are returned. With `KNOWLEDGE_REPO` set, it "
    "syncs from the repo's base branch instead.",
)
def reload(request: Request) -> Changed:
    return _changed(holder_of(request).reload())


@router.post(
    "/templates/refresh",
    response_model=RefreshResult,
    responses={
        **_AUTH,
        409: {
            "model": ErrorBody,
            "description": "`no_credentials`: Wingman has no WhatsApp credentials to read the "
            "templates with; `changed_since`, `pending`, `conflict` (repo mode): the refresh's "
            "open PR moved meanwhile, is still being opened, or conflicts with what went live "
            "(merge or close it on GitHub).",
        },
        422: _REFUSED[422],
        502: {
            "model": ErrorBody,
            "description": "`fetch_failed`: WhatsApp didn't list them; `github_failed`: "
            "(repo mode) GitHub refused or didn't answer.",
        },
    },
    summary="Read the templates from WhatsApp into templates.yaml",
    description="With a knowledge folder the merged file is saved and live at once. With "
    "`KNOWLEDGE_REPO` set it opens its own pull request (kind `templates_refresh`), or adds a "
    "commit to the one still open, and goes live when that is merged.",
)
def refresh_templates(request: Request) -> RefreshResult:
    deps = request.app.state.deps
    source = deps.templates_source_for(workspace_of(request))
    if source is None:
        raise ApiError(409, "no_credentials", NO_TEMPLATE_CREDENTIALS)
    holder = holder_of(request)
    outcome = refresh_holder(holder, source)
    if not outcome.ok:
        if any(e in FETCH_FAILURES.values() for e in outcome.errors):
            raise ApiError(502, "fetch_failed", " ".join(outcome.errors))
        if outcome.code == "github":
            raise ApiError(502, "github_failed", " ".join(outcome.errors))
        if outcome.code in ("pending", "conflict"):
            raise ApiError(409, outcome.code, outcome.errors[0])
        if outcome.errors == [CHANGED_SINCE_OPENED]:
            raise ApiError(409, "changed_since", CHANGED_SINCE_OPENED)
        _invalid(outcome.errors)
    report = outcome.report
    return RefreshResult(
        version=outcome.version or holder.current.version,
        total=report.total,
        added=list(report.added),
        changed=list(report.changed),
        gone=list(report.gone),
        skipped=list(report.skipped),
        incomplete=report.incomplete,
        summary=report.summary(),
        pull=_pull_out(outcome.pull),
    )


def _info(
    holder,
    name: str,
    content: bytes | None = None,
    revision: str | None = None,
    draft: bool = False,
):
    if revision is None:
        content, revision, draft = holder.read_for_edit(name)
    return FileInfo(
        name=name,
        exists=content is not None,
        revision=revision,
        draft=draft,
        from_api=name == OFFERINGS_FILE
        and (holder.edit_offerings_url is not None or holder.offerings_sent is not None),
    )


def _known(name: str) -> None:
    if name not in FILES:
        raise ApiError(404, "unknown_file", f"Not a knowledge file. The files: {', '.join(FILES)}.")


def _changed(result: ReloadResult, draft: bool = False) -> Changed:
    if result.ok:
        return Changed(version=result.version, draft=draft)
    if result.errors == [CHANGED_SINCE_OPENED]:
        raise ApiError(
            409,
            "changed_since",
            "This file was saved since that revision, so nothing was written. Read it again "
            "and reapply the edit.",
        )
    if result.errors == [OFFERINGS_FROM_API]:
        raise ApiError(409, "offerings_from_api", OFFERINGS_FROM_API)
    if result.errors == [OFFERINGS_SENT]:
        raise ApiError(409, "offerings_sent", OFFERINGS_SENT)
    if result.errors == [CHANGED_ON_DISK]:
        raise ApiError(409, "changed_on_disk", CHANGED_ON_DISK)
    if result.errors == [NOT_SYNCED]:
        raise ApiError(409, "not_synced", NOT_SYNCED)
    if result.code == "retired":
        raise ApiError(409, "settings_changed", result.errors[0])
    if result.code == "from_repo":
        raise ApiError(409, "from_repo", result.errors[0])
    if result.code == "pr_merged":
        raise ApiError(409, "pr_merged", result.errors[0])
    if result.code == "published":
        raise ApiError(409, "published", result.errors[0])
    if result.code == "github":
        raise ApiError(502, "github_failed", result.errors[0])
    _invalid(result.errors)


def _invalid(errors: list[str]) -> None:
    raise ApiError(
        422,
        "invalid_knowledge",
        "The knowledge wouldn't pass its checks, so nothing was written.",
        extra={"problems": errors},
    )


def _log(request: Request) -> VersionLog:
    return VersionLog(request.app.state.deps.session_factory, workspace_of(request))


def _versions(request: Request) -> tuple[list[SavedVersion], int | None]:
    from wingman_leads.knowledge.versions import as_text

    every = _log(request).recent()
    live = as_text(holder_of(request).live_files)
    # Restoring repeats old files: only the newest copy of the live files is live.
    return every, next((v.id for v in every if v.files == live), None)


def _kept(request: Request, version_id: int) -> SavedVersion:
    kept = _log(request).get(version_id)
    if kept is None:
        raise ApiError(404, "unknown_version", "There is no kept version with this id.")
    return kept


def _summary(v: SavedVersion, live_id: int | None) -> VersionSummary:
    return VersionSummary(
        id=v.id,
        version=v.version,
        went_live_at=v.went_live_at,
        how=v.how,
        commit=v.commit,
        changed=list(v.changed),
        live=v.id == live_id,
    )
