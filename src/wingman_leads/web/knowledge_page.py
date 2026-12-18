"""The knowledge page: what Wingman knows right now, read-only.

Shows the live version and every entry with the id drafts cite (`offering:ev1`), so an owner
can check a draft's citations against it. Editing stays in the files, followed by Reload on the
Settings page. Needs a logged-in session, like every dashboard page; nothing here is logged.
"""

from fastapi import APIRouter, Depends, Request
from fastapi.responses import Response

from wingman_leads.knowledge.models import Knowledge, Offering
from wingman_leads.web.auth import require_login

router = APIRouter(dependencies=[Depends(require_login)])


@router.get("/knowledge")
def knowledge_page(request: Request) -> Response:
    k: Knowledge = request.app.state.deps.holder.current
    zone = k.settings.zone
    return request.app.state.templates.TemplateResponse(
        request,
        "knowledge.html",
        {
            "k": k,
            "business": [(f"business:{s.id}", s) for s in k.business],
            "offerings": [(f"offering:{o.id}", o, _when(o, zone)) for o in k.offerings],
            "faqs": [(f"faq:{f.id}", f) for f in k.faqs],
            "policies": [(f"policy:{s.id}", s) for s in k.policies],
        },
    )


def _when(offering: Offering, zone) -> str:
    if offering.starts_at is None:
        return ""
    return offering.starts_at.astimezone(zone).strftime("%a %d %b %Y, %H:%M")
