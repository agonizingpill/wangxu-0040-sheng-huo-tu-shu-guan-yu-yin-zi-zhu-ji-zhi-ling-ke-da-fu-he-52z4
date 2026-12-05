"""Compose kiosk contract and field acceptance APIs."""
from fastapi import APIRouter

from domain import mic_routes, publication_routes, revision_routes, trial_routes

router = APIRouter()
for group in (revision_routes, trial_routes, publication_routes, mic_routes):
    router.include_router(group.router)
