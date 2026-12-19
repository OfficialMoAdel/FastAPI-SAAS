"""v1 billing router group (P3.4.2: canonical billing router only; compat sub-routers removed)."""

from fastapi import APIRouter

from src.app.modules.billing.router import router as billing_router

router = APIRouter()
router.include_router(billing_router)
