"""Purchasing requests: submit, list, detail, attachments, and admin actions."""
import csv
import io
import json
import logging
import uuid
from datetime import datetime, timezone

from fastapi import APIRouter, BackgroundTasks, Depends, File, Form, HTTPException, Query, UploadFile, status
from fastapi.responses import Response, StreamingResponse
from pydantic import ValidationError
from sqlalchemy import func, select
from sqlalchemy.orm import Session, selectinload

from ..auth import User, get_current_user, require_admin
from ..config import get_settings
from ..db import SessionLocal, get_db
from ..models import NOT_LISTED_APPROVER, SEND_BACK_STATUSES, STATUSES, Attachment, PurchaseRequest, StatusHistory, utcnow
from ..schemas import NotesUpdate, RequestDetail, RequestIn, RequestSummary, StatusUpdate
from ..services import email, lookups, recipients, storage

log = logging.getLogger(__name__)
router = APIRouter(prefix="/api/requests", tags=["requests"])


def _next_number(db: Session) -> str:
    prefix = f"PR-{datetime.now(timezone.utc).year}-"
    last = db.scalar(select(func.max(PurchaseRequest.request_number)).where(PurchaseRequest.request_number.like(f"{prefix}%")))
    seq = int(last.rsplit("-", 1)[1]) + 1 if last else 1
    return f"{prefix}{seq:04d}"


def _get_visible(db: Session, number: str, user: User) -> PurchaseRequest:
    r = db.scalar(
        select(PurchaseRequest)
        .where(PurchaseRequest.request_number == number)
        .options(selectinload(PurchaseRequest.attachments), selectinload(PurchaseRequest.history))
    )
    # Same 404 for "missing" and "not yours", so request numbers can't be probed.
    if not r or (not user.is_admin and r.requester_email != user.email):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Request not found")
    return r


def _send_email(db: Session, r: PurchaseRequest) -> None:
    try:
        email.send_submission_email(r, *recipients.resolve(db, r.amount))
        r.email_status, r.email_error, r.email_sent_at = "Sent", None, utcnow()
    except Exception as exc:
        log.exception("Email failed for %s", r.request_number)
        r.email_status, r.email_error = "Failed", str(exc)[:1000]
    db.commit()


def _send_po_email(db: Session, r: PurchaseRequest, note: str | None = None) -> None:
    try:
        email.send_po_email(r, note)
        r.po_email_status, r.po_email_error, r.po_email_sent_at = "Sent", None, utcnow()
    except Exception as exc:
        log.exception("PO email failed for %s", r.request_number)
        r.po_email_status, r.po_email_error = "Failed", str(exc)[:1000]
    db.commit()


def _email_in_background(request_id: int, po_note: str | None = None, po: bool = False) -> None:
    """Runs after the response is sent, so the requester isn't kept waiting on Graph (often 5-15 s).
    Status stays "Pending" until this finishes; a failure is recorded for admin resend as before."""
    with SessionLocal() as db:
        r = db.get(PurchaseRequest, request_id)
        if r:
            _send_po_email(db, r, po_note) if po else _send_email(db, r)


def _sent_back_in_background(history_id: int) -> None:
    """Info Needed / Rejected email to the requester. The result shows on that timeline entry."""
    with SessionLocal() as db:
        h = db.get(StatusHistory, history_id)
        if not h:
            return
        try:
            email.send_sent_back_email(h.request, h.new_status, h.note or "")
            h.email_status = "Sent"
        except Exception:
            log.exception("%s email failed for %s", h.new_status, h.request.request_number)
            h.email_status = "Failed"
        db.commit()


def _parse_payload(payload: str) -> RequestIn:
    try:
        return RequestIn.model_validate(json.loads(payload))
    except ValidationError as exc:
        msgs = "; ".join(f"{'.'.join(map(str, e['loc'])) or 'form'}: {e['msg']}" for e in exc.errors())
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, msgs) from exc
    except json.JSONDecodeError as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "Invalid form data") from exc


def _approver_name(db: Session, data: RequestIn) -> str:
    if data.approver_not_listed:
        return NOT_LISTED_APPROVER
    approver = lookups.find(db, "approvers", data.approver_email)
    if not approver:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "Approver is not on the approvers list")
    return approver.label


def _check_purchase_category(db: Session, data: RequestIn) -> None:
    """Must be on the Purchase Categories list; stored with the list's spelling."""
    found = lookups.find(db, "purchase_categories", data.purchase_category)
    if not found:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "Purchase category is not on the list")
    data.purchase_category = found.code


def _store(r: PurchaseRequest, category: str, uploads: list[tuple[str, bytes]]) -> None:
    for name, content in uploads:
        path = f"{r.request_number}/{uuid.uuid4().hex}{storage.extension(name)}"
        storage.put(get_settings().blob_attachments_container, path, content, storage.content_type(name))
        r.attachments.append(Attachment(file_name=name, blob_path=path, size_bytes=len(content), category=category))


def _check_documents(data: RequestIn, agreement: int, supporting: int) -> None:
    """Counts include files already on the request when it's being edited."""
    s = get_settings()
    if agreement > s.max_agreement_files:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, f"Fully Executed Agreement: attach at most {s.max_agreement_files} files")
    if supporting > s.max_supporting_files:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, f"Supporting Documents: attach at most {s.max_supporting_files} files")
    if data.agreement_signed and not agreement:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "Attach the fully executed agreement")
    if not agreement and not supporting:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "Attach at least one document")


# Fields logged in the edit history, in form order, with the label shown to people.
TRACKED = {
    "approver_email": "Approver", "po_recipients": "Additional PO recipients", "supplier_name": "Supplier",
    "purchase_category": "Purchase category",
    "start_date": "Service start", "end_date": "Service end", "agreement_signed": "Agreement signed",
    "signature_date": "Date of signature", "amount": "Total value", "legal_review": "Legal / procurement review",
    "is_po_extension": "PO extension / add-on", "previous_po": "Previous PO", "is_capital_project": "Capital project",
    "capital_project_number": "Capital project number", "capital_cost_center": "Capital task / cost center", "ip_number": "IP number",
    "project_number": "Project / OPEX number", "cost_center": "Task / cost center", "is_urgent": "Urgent",
    "urgent_reason": "Urgent reason", "description": "Description / notes",
}
FILE_LABELS = {"agreement": "Fully executed agreement", "supporting": "Supporting documents"}


def _shown(r: PurchaseRequest) -> dict[str, str | None]:
    """Tracked fields as display text, for comparing before and after an edit."""
    def text(field: str, v) -> str | None:
        if v is None or v == "":
            return None
        if isinstance(v, bool):
            return "Yes" if v else "No"
        if field == "amount":
            return email.money(v)
        if field == "approver_email":
            return f"{r.approver_name} <{v}>"
        return str(v)
    return {f: text(f, getattr(r, f)) for f in TRACKED}


async def _read_files(files: list[UploadFile], label: str, limit: int) -> list[tuple[str, bytes]]:
    s = get_settings()
    if len(files) > limit:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, f"{label}: attach at most {limit} files")
    out = []
    for f in files:
        data = await f.read()
        name = (f.filename or "attachment").replace("\\", "/").rsplit("/", 1)[-1][:255]
        kind = storage.FILE_TYPES.get(storage.extension(name))
        if not kind:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, f"'{name}': only PDF, Word or Excel files are allowed")
        if not data.startswith(kind[1]):
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, f"'{name}' doesn't match its file type")
        if len(data) > s.max_file_mb * 1024 * 1024:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, f"'{name}' is larger than {s.max_file_mb} MB")
        out.append((name, data))
    return out


@router.post("", response_model=RequestDetail, status_code=status.HTTP_201_CREATED)
async def submit_request(
    payload: str = Form(...),
    agreement_files: list[UploadFile] = File(default=[]),
    supporting_files: list[UploadFile] = File(default=[]),
    background: BackgroundTasks = BackgroundTasks(),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    data = _parse_payload(payload)
    s = get_settings()
    agreement = await _read_files(agreement_files, "Fully Executed Agreement", s.max_agreement_files)
    supporting = await _read_files(supporting_files, "Supporting Documents", s.max_supporting_files)
    _check_documents(data, len(agreement), len(supporting))
    approver_name = _approver_name(db, data)
    _check_purchase_category(db, data)

    r = PurchaseRequest(
        **data.model_dump(exclude={"po_recipients", "approver_not_listed"}),
        po_recipients=", ".join(data.po_recipients) or None,
        approver_name=approver_name,
        request_number=_next_number(db),
        requester_email=user.email,
        requester_name=user.name,
    )
    _store(r, "agreement", agreement)
    _store(r, "supporting", supporting)
    r.history.append(StatusHistory(old_status=None, new_status="Pending Review", changed_by=user.email))
    db.add(r)
    db.commit()
    log.info("Request %s submitted by %s", r.request_number, user.email)

    background.add_task(_email_in_background, r.id)  # saved first; email_status stays "Pending" until sent
    return r


@router.get("", response_model=list[RequestSummary])
def list_requests(
    scope: str = Query("mine", pattern="^(mine|all)$"),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    q = select(PurchaseRequest).order_by(PurchaseRequest.submitted_at.desc())
    if scope == "mine" or not user.is_admin:
        q = q.where(PurchaseRequest.requester_email == user.email)
    return db.scalars(q).all()


@router.get("/export.csv")
def export_csv(_: User = Depends(require_admin), db: Session = Depends(get_db)):
    cols = [c.name for c in PurchaseRequest.__table__.columns if c.name != "id"]
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(cols)
    for r in db.scalars(select(PurchaseRequest).order_by(PurchaseRequest.submitted_at)):
        w.writerow([getattr(r, c) for c in cols])
    name = f"purchasing_requests_{datetime.now(timezone.utc):%Y%m%d}.csv"
    return Response(buf.getvalue(), media_type="text/csv", headers={"Content-Disposition": f'attachment; filename="{name}"'})


@router.get("/{number}", response_model=RequestDetail)
def get_request(number: str, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    return _get_visible(db, number, user)


@router.get("/{number}/attachments/{attachment_id}")
def download_attachment(number: str, attachment_id: int, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    r = _get_visible(db, number, user)
    a = next((a for a in r.attachments if a.id == attachment_id), None)
    if not a:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Attachment not found")
    data = storage.get(get_settings().blob_attachments_container, a.blob_path)
    safe = a.file_name.replace('"', "")
    # PDFs open in the browser; Word/Excel files download.
    disposition = "inline" if storage.extension(a.file_name) == ".pdf" else "attachment"
    return StreamingResponse(io.BytesIO(data), media_type=storage.content_type(a.file_name),
                             headers={"Content-Disposition": f'{disposition}; filename="{safe}"'})


@router.patch("/{number}/status", response_model=RequestDetail)
def update_status(number: str, body: StatusUpdate, background: BackgroundTasks = BackgroundTasks(),
                  admin: User = Depends(require_admin), db: Session = Depends(get_db)):
    if body.status not in STATUSES:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, f"Status must be one of {STATUSES}")
    r = _get_visible(db, number, admin)
    if body.status == "PO Issued" and not r.po_number:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "Use 'Issue final PO' to upload the PO first")
    if body.status == "Resubmitted" and r.status != "Resubmitted":
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "Resubmitted is set when the requester edits the request")
    note = (body.note or "").strip() or None
    send_back = body.status in SEND_BACK_STATUSES
    if send_back and not note:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT,
                            f"Add a note for the requester. It's emailed to them with '{body.status}'")
    if body.status != r.status or note:
        h = StatusHistory(old_status=r.status, new_status=body.status, changed_by=admin.email, note=note,
                          email_status="Pending" if send_back else None)
        r.history.append(h)
        r.status = body.status
        db.commit()
        if send_back:
            background.add_task(_sent_back_in_background, h.id)  # result shows on the timeline entry
    return r


@router.put("/{number}", response_model=RequestDetail)
async def resubmit_request(
    number: str,
    payload: str = Form(...),
    note: str | None = Form(default=None, max_length=2000),
    remove_attachment_ids: str = Form(default="[]"),
    agreement_files: list[UploadFile] = File(default=[]),
    supporting_files: list[UploadFile] = File(default=[]),
    background: BackgroundTasks = BackgroundTasks(),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """The requester edits a request Purchasing sent back (Info Needed / Rejected) and resubmits it.
    Every changed field and file is logged in the history; removed files are kept, not deleted."""
    r = _get_visible(db, number, user)
    if r.requester_email != user.email:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Only the requester can edit this request")
    if r.status not in SEND_BACK_STATUSES:
        raise HTTPException(status.HTTP_409_CONFLICT, "A request can be edited only after Purchasing sends it back (Info Needed or Rejected)")
    data = _parse_payload(payload)
    try:
        remove_ids = {int(i) for i in json.loads(remove_attachment_ids)}
    except (ValueError, TypeError) as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "Invalid list of files to remove") from exc
    live = [a for a in r.attachments if a.removed_at is None and a.category != "po"]
    if not remove_ids <= {a.id for a in live}:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "A file to remove isn't on this request")
    s = get_settings()
    agreement = await _read_files(agreement_files, "Fully Executed Agreement", s.max_agreement_files)
    supporting = await _read_files(supporting_files, "Supporting Documents", s.max_supporting_files)
    kept = [a for a in live if a.id not in remove_ids]
    _check_documents(data, len(agreement) + sum(a.category == "agreement" for a in kept),
                     len(supporting) + sum(a.category == "supporting" for a in kept))
    approver_name = _approver_name(db, data)
    _check_purchase_category(db, data)

    before = _shown(r)
    for field, value in data.model_dump(exclude={"po_recipients", "approver_not_listed"}).items():
        setattr(r, field, value)
    r.po_recipients = ", ".join(data.po_recipients) or None
    r.approver_name = approver_name
    after = _shown(r)
    changes = [{"field": TRACKED[f], "old": before[f], "new": after[f]} for f in TRACKED if before[f] != after[f]]

    now = utcnow()
    for a in live:
        if a.id in remove_ids:
            a.removed_at = now
            changes.append({"field": FILE_LABELS[a.category], "old": a.file_name, "new": None})
    for category, uploads in (("agreement", agreement), ("supporting", supporting)):
        _store(r, category, uploads)
        changes += [{"field": FILE_LABELS[category], "old": None, "new": name} for name, _ in uploads]

    r.history.append(StatusHistory(old_status=r.status, new_status="Resubmitted", changed_by=user.email,
                                   note=(note or "").strip() or None, changes=json.dumps(changes)))
    r.status, r.email_status, r.email_error = "Resubmitted", "Pending", None
    db.commit()
    log.info("Request %s resubmitted by %s (%d changes)", number, user.email, len(changes))
    background.add_task(_email_in_background, r.id)  # same recipients as a new submission, marked RESUBMITTED
    return r


@router.put("/{number}/notes", response_model=RequestDetail)
def update_notes(number: str, body: NotesUpdate, admin: User = Depends(require_admin), db: Session = Depends(get_db)):
    r = _get_visible(db, number, admin)
    r.admin_notes = body.admin_notes
    db.commit()
    return r


@router.post("/{number}/resend-email", response_model=RequestDetail)
def resend_email(number: str, admin: User = Depends(require_admin), db: Session = Depends(get_db)):
    r = _get_visible(db, number, admin)
    log.info("Email resend for %s by %s", number, admin.email)
    _send_email(db, r)
    return r


@router.post("/{number}/po", response_model=RequestDetail)
async def issue_po(
    number: str,
    po_number: str = Form(..., min_length=1, max_length=50),
    note: str | None = Form(default=None, max_length=2000),
    file: UploadFile = File(...),
    background: BackgroundTasks = BackgroundTasks(),
    admin: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    """Purchasing uploads the final PO: stored, status -> PO Issued, emailed to the requester + PO recipients."""
    r = _get_visible(db, number, admin)
    if r.po_number:
        raise HTTPException(status.HTTP_409_CONFLICT, f"PO {r.po_number} was already issued for this requisition")
    (name, content), = await _read_files([file], "Final PO", 1)
    if storage.extension(name) != ".pdf":
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "The final PO must be a PDF")
    path = f"{r.request_number}/{uuid.uuid4().hex}.pdf"
    storage.put(get_settings().blob_attachments_container, path, content, storage.content_type(name))
    r.attachments.append(Attachment(file_name=name, blob_path=path, size_bytes=len(content), category="po"))
    note = (note or "").strip() or None
    r.po_number, r.po_issued_at, r.po_issued_by = po_number.strip(), utcnow(), admin.email
    r.history.append(StatusHistory(old_status=r.status, new_status="PO Issued", changed_by=admin.email,
                                   note=f"PO {r.po_number} issued" + (f"\n{note}" if note else "")))
    r.status, r.po_email_status = "PO Issued", "Pending"
    db.commit()
    log.info("PO %s issued for %s by %s", r.po_number, number, admin.email)
    background.add_task(_email_in_background, r.id, note, po=True)  # PO is saved; a failed email can be resent
    return r


@router.post("/{number}/po/resend-email", response_model=RequestDetail)
def resend_po_email(number: str, admin: User = Depends(require_admin), db: Session = Depends(get_db)):
    r = _get_visible(db, number, admin)
    if not r.po_number:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "No PO has been issued for this requisition")
    log.info("PO email resend for %s by %s", number, admin.email)
    _send_po_email(db, r)
    return r
