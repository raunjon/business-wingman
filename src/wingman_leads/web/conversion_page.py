"""Mark converted on the Desk (BW-82): for a confirmation sent some other way. Once per lead and
offering: marking a lead that already converted for its offering changes nothing. Needs a
logged-in session."""

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import RedirectResponse, Response

from wingman_leads.core import conversions, template_sends
from wingman_leads.web.auth import require_login

router = APIRouter(dependencies=[Depends(require_login)])


@router.post("/leads/{lead_id}/conversions")
def mark_converted(request: Request, lead_id: int) -> Response:
    # A plain def: FastAPI runs it in the thread pool, off the event loop.
    deps = request.app.state.deps
    with deps.session_factory() as session:
        lead = template_sends.lock_lead(session, lead_id)
        if lead is None:
            raise HTTPException(404, "No such lead")
        conversions.mark(session, lead, deps.holder.current, "desk", deps.clock())
        session.commit()
    return RedirectResponse(f"/leads/{lead_id}", status_code=303)
