"""Purchasing sends a request back (Info Needed / Rejected); the requester edits and resubmits it."""
import json

from conftest import ADMIN, ALICE, BOB, PDF, form, submit


def send_back(client, n, status="Info Needed", note="Need the W-9"):
    return client.patch(f"/api/requests/{n}/status", headers=ADMIN, json={"status": status, "note": note})


def resubmit(client, n, headers=ALICE, files=None, remove=(), note=None, **overrides):
    data = {"payload": json.dumps(form(**overrides)), "remove_attachment_ids": json.dumps(list(remove))}
    if note:
        data["note"] = note
    return client.put(f"/api/requests/{n}", headers=headers, data=data, files=files or [])


def test_send_back_needs_a_note_and_emails_the_requester(client, monkeypatch):
    from app.services import email
    sent = []
    monkeypatch.setattr(email, "send_sent_back_email", lambda r, status, note: sent.append((r.requester_email, status, note)))
    n = submit(client, ALICE).json()["request_number"]
    assert send_back(client, n, note="").status_code == 422
    assert send_back(client, n, status="Rejected", note="  ").status_code == 422
    body = send_back(client, n).json()
    assert body["status"] == "Info Needed" and body["history"][-1]["email_status"] == "Pending"
    assert sent == [("alice@ges.com", "Info Needed", "Need the W-9")]
    assert client.get(f"/api/requests/{n}", headers=ALICE).json()["history"][-1]["email_status"] == "Sent"
    send_back(client, n, status="Rejected", note="Wrong supplier")
    assert sent[-1] == ("alice@ges.com", "Rejected", "Wrong supplier")


def test_send_back_email_failure_shows_on_the_timeline(client, monkeypatch):
    from app.services import email
    def boom(*a):
        raise RuntimeError("Graph down")
    monkeypatch.setattr(email, "send_sent_back_email", boom)
    n = submit(client, ALICE).json()["request_number"]
    send_back(client, n)
    assert client.get(f"/api/requests/{n}", headers=ALICE).json()["history"][-1]["email_status"] == "Failed"


def test_only_the_requester_edits_and_only_when_sent_back(client):
    n = submit(client, ALICE).json()["request_number"]
    assert resubmit(client, n).status_code == 409  # Pending Review: not sent back yet
    send_back(client, n)
    assert resubmit(client, n, headers=BOB).status_code == 404  # not Bob's
    assert resubmit(client, n, headers=ADMIN).status_code == 403  # admins don't edit for the requester
    assert resubmit(client, n, supplier_name="").status_code == 422  # same validation as a new request
    assert resubmit(client, n).status_code == 200
    assert resubmit(client, n).status_code == 409  # Resubmitted: waits for Purchasing again


def test_resubmit_logs_field_and_file_changes(client, monkeypatch):
    from app.services import email
    emails = []
    monkeypatch.setattr(email, "send_submission_email", lambda r, to=None, cc=None: emails.append(
        (email.subject_for(r), email.body_for(r), [a.file_name for a in email._live(r)])))
    first = submit(client, ALICE, files=[("supporting_files", ("old.pdf", PDF, "application/pdf"))]).json()
    n, old_id = first["request_number"], first["attachments"][0]["id"]
    send_back(client, n, status="Rejected", note="Amount doesn't match the quote")
    r = resubmit(client, n, amount=90000, description="Updated", remove=[old_id], note="Fixed the amount",
                 files=[("supporting_files", ("new.pdf", PDF, "application/pdf"))])
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["status"] == "Resubmitted" and body["amount"] == 90000 and body["email_status"] == "Pending"
    h = body["history"][-1]
    assert (h["old_status"], h["new_status"], h["changed_by"], h["note"]) == ("Rejected", "Resubmitted", "alice@ges.com", "Fixed the amount")
    assert h["changes"] == [
        {"field": "Total value", "old": "$85,000.00", "new": "$90,000.00"},
        {"field": "Description / notes", "old": "Annual network assessment for all show sites.", "new": "Updated"},
        {"field": "Supporting documents", "old": "old.pdf", "new": None},
        {"field": "Supporting documents", "old": None, "new": "new.pdf"},
    ]
    # The removed file is kept (still opens) but marked removed
    old = next(a for a in body["attachments"] if a["id"] == old_id)
    assert old["removed_at"] and client.get(f"/api/requests/{n}/attachments/{old_id}", headers=ALICE).content.startswith(b"%PDF-")
    # Resubmission email: marked, lists the changes, carries only the current files
    subject, html_body, files = emails[-1]
    assert "RESUBMITTED" in subject and "What changed" in html_body and "Fixed the amount" in html_body
    assert files == ["new.pdf"]
    assert client.get(f"/api/requests/{n}", headers=ALICE).json()["email_status"] == "Sent"


def test_resubmit_document_rules_count_kept_files(client):
    first = submit(client, ALICE).json()
    n, only = first["request_number"], first["attachments"][0]["id"]
    send_back(client, n)
    assert resubmit(client, n, remove=[only]).status_code == 422  # would leave no documents
    assert resubmit(client, n, remove=[99999]).status_code == 422  # not this request's file
    too_many = [("agreement_files", (f"a{i}.pdf", PDF, "application/pdf")) for i in range(4)]
    assert resubmit(client, n, files=too_many).status_code == 422


def test_statuses_cleaned_up(client):
    statuses = client.get("/api/lookups", headers=ALICE).json()["statuses"]
    assert statuses == ["Pending Review", "Info Needed", "Resubmitted", "REQ Submitted for Approval", "PO Issued", "Rejected"]
    n = submit(client, ALICE).json()["request_number"]
    for gone in ["In Review", "Closed", "PO/Req Created", "Contract Signed"]:
        assert client.patch(f"/api/requests/{n}/status", headers=ADMIN, json={"status": gone}).status_code == 422
    assert client.patch(f"/api/requests/{n}/status", headers=ADMIN, json={"status": "Resubmitted"}).status_code == 422


def test_retired_statuses_are_moved_at_startup(client):
    from app.db import SessionLocal, _retire_statuses
    from app.models import PurchaseRequest
    a = submit(client, ALICE).json()["request_number"]
    b = submit(client, ALICE).json()["request_number"]
    with SessionLocal() as db:
        ra = db.query(PurchaseRequest).filter_by(request_number=a).one()
        rb = db.query(PurchaseRequest).filter_by(request_number=b).one()
        ra.status, rb.status, rb.po_number = "In Review", "Closed", "4500999"
        db.commit()
    _retire_statuses()
    ra, rb = (client.get(f"/api/requests/{x}", headers=ADMIN).json() for x in (a, b))
    assert ra["status"] == "Pending Review" and rb["status"] == "PO Issued"
    assert rb["history"][-1] == {**rb["history"][-1], "old_status": "Closed", "changed_by": "system",
                                 "note": "The 'Closed' status was retired"}


def test_req_submitted_for_approval_set_by_hand_without_email(client, monkeypatch):
    from app.services import email
    sent = []
    monkeypatch.setattr(email, "send_sent_back_email", lambda *a: sent.append(a))
    n = submit(client, ALICE).json()["request_number"]
    body = client.patch(f"/api/requests/{n}/status", headers=ADMIN, json={"status": "REQ Submitted for Approval"}).json()
    assert body["status"] == "REQ Submitted for Approval" and body["history"][-1]["email_status"] is None
    assert sent == []
    assert send_back(client, n).status_code == 200  # can still be sent back afterwards
