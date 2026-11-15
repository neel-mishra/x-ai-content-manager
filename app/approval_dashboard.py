"""Legacy dashboard redirects to the single Content Studio workspace."""
from fastapi import APIRouter
from fastapi.responses import RedirectResponse

router = APIRouter()


@router.get("/dashboard")
def dashboard():
    response = RedirectResponse(url="/operations", status_code=303)
    response.headers["Cache-Control"] = "no-store"
    return response
