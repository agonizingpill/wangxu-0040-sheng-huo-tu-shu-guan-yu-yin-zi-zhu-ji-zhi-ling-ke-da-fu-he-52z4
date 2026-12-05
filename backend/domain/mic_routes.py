"""分麦（指向麦分配）API：场次、候选、试读记录、收回、收益估计与幂等安排。"""
from fastapi import APIRouter, Depends
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse

from core.access import allow
from core.db import transaction
from domain import mic_allocation, mic_models, mic_records

router = APIRouter(tags=["Mic allocation"])


@router.post("/mic-sessions", status_code=201)
def create_session(body: mic_models.SessionIn, actor=Depends(allow("operator", "admin"))):
    with transaction() as conn:
        return mic_allocation.create_session(conn, body, actor["username"])


@router.get("/mic-sessions")
def list_sessions(_actor=Depends(allow())):
    with transaction() as conn:
        return mic_allocation.list_sessions(conn)


@router.get("/mic-sessions/{code}")
def get_session(code: str, _actor=Depends(allow())):
    with transaction() as conn:
        return mic_records.get_session(conn, code)


@router.post("/mic-sessions/{code}/candidates", status_code=201)
def add_candidates(code: str, body: mic_models.CandidateBatch,
                   _actor=Depends(allow("operator", "admin"))):
    with transaction() as conn:
        return mic_allocation.add_candidates(conn, code, body)


@router.get("/mic-sessions/{code}/candidates")
def list_candidates(code: str, _actor=Depends(allow())):
    with transaction() as conn:
        return mic_allocation.list_candidates(conn, code)


@router.post("/mic-sessions/{code}/records", status_code=201)
def add_record(code: str, body: mic_models.MicRecordIn,
               _actor=Depends(allow("operator", "admin"))):
    with transaction() as conn:
        return mic_records.ingest(conn, code, body)


@router.get("/mic-sessions/{code}/records")
def list_records(code: str, eligible_only: bool = False, _actor=Depends(allow())):
    with transaction() as conn:
        return mic_records.list_records(conn, code, eligible_only=eligible_only)


@router.post("/mic-sessions/{code}/records/recover")
def recover_session_records(code: str, body: mic_models.RecoverBatchIn | None = None,
                            actor=Depends(allow("operator", "admin"))):
    refs = body.refs if body is not None else None
    with transaction() as conn:
        return mic_records.recover_session(conn, code, refs, actor["username"])


@router.post("/mic-records/{ref}/recover")
def recover_record(ref: str, actor=Depends(allow("operator", "admin"))):
    with transaction() as conn:
        return mic_records.recover_one(conn, ref, actor["username"])


@router.get("/mic-uplift")
def uplift(locale: str | None = None, _actor=Depends(allow())):
    with transaction() as conn:
        return mic_allocation.uplift_report(conn, locale)


@router.post("/mic-sessions/{code}/arrangement")
def apply_arrangement(code: str, actor=Depends(allow("operator", "admin"))):
    with transaction() as conn:
        payload, reused = mic_allocation.apply_arrangement(conn, code, actor["username"])
    return JSONResponse(status_code=200 if reused else 201,
                        content=jsonable_encoder(payload))


@router.get("/mic-sessions/{code}/arrangement")
def get_arrangement(code: str, _actor=Depends(allow())):
    with transaction() as conn:
        return mic_allocation.get_arrangement(conn, code)


@router.get("/mic-sessions/{code}/probabilities")
def probabilities(code: str, _actor=Depends(allow())):
    with transaction() as conn:
        return mic_allocation.get_probabilities(conn, code)


@router.get("/mic-sessions/{code}/applications")
def applications(code: str, _actor=Depends(allow())):
    with transaction() as conn:
        return mic_allocation.list_applications(conn, code)
