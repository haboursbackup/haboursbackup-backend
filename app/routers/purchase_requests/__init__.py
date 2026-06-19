"""
Phase 7 — Purchase Request router.

Mounted at: /api/v1/purchase-requests
"""
from fastapi import APIRouter

from .admin import router as admin_router
from .agent import router as agent_router
from .buyer import router as buyer_router, submit_purchase_request
from app.deps import BuyerUser, DbConn
from app.schemas.purchase_requests import PurchaseRequestResponse

purchase_requests_router = APIRouter(prefix="/purchase-requests")

# No-slash alias: POST /purchase-requests (without trailing slash).
# Next.js strips trailing slashes from rewrite URLs, so the frontend
# sends /purchase-requests rather than /purchase-requests/. The sub-router
# can only register "/" (not ""), so we add "" directly on the parent router
# which has a non-empty prefix and allows empty route paths.
purchase_requests_router.add_api_route(
    "",
    submit_purchase_request,
    methods=["POST"],
    response_model=PurchaseRequestResponse,
    status_code=201,
    include_in_schema=False,
)

# Order matters: /admin and /agent must be registered before /{request_id}
# so FastAPI matches the literal paths first.
purchase_requests_router.include_router(admin_router)
purchase_requests_router.include_router(agent_router)
purchase_requests_router.include_router(buyer_router)

__all__ = ["purchase_requests_router"]
