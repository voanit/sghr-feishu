import json
from copy import deepcopy
from types import SimpleNamespace
from urllib.parse import quote

import pytest
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient

from app.integrations.feishu import FeishuError
from app.services.feishu_offer_attachment import create_offer_attachment_router


class Redis:
    def __init__(self):
        self.values = {}
        self.busy = False
        self.lease = True

    def get(self, key):
        return self.values.get(key)

    def set(self, key, value, **kwargs):
        self.values[key] = value
        return True

    def delete(self, key):
        self.values.pop(key, None)

    def lock(self, *args, **kwargs):
        owner = self

        class Lock:
            def __enter__(self):
                if owner.busy:
                    from redis.exceptions import LockError
                    raise LockError("busy")
                return self

            def __exit__(self, *args):
                pass

            def reacquire(self):
                return owner.lease

        return Lock()


class Client:
    def __init__(self):
        self.fields = {"阶段": "待入职", "备注": "保留", "Offer附件": []}
        self.uploads, self.writes = [], []
        self.upload_error = None
        self.update_error = None
        self.persist_update = True

    def upload_bitable_file(self, name, data):
        self.uploads.append((name, data))
        if self.upload_error:
            raise self.upload_error
        return {"file_token": f"asset_{len(self.uploads)}"}

    def update_record(self, table, record_id, fields):
        self.writes.append((table, record_id, deepcopy(fields)))
        if self.persist_update:
            self.fields.update(deepcopy(fields))
        if self.update_error:
            raise self.update_error
        return {"record_id": record_id, "fields": deepcopy(self.fields)}


def site():
    client, redis = Client(), Redis()
    allowed = [True]

    def principal(request: Request):
        if request.cookies.get("session") != "valid":
            raise HTTPException(401, "login required")
        return "ou_hr"

    def origin(request: Request):
        if request.headers.get("origin") != "https://hr.example.com":
            raise HTTPException(403, "origin")

    def managed(application_id, open_id):
        if application_id != "rec_app" or open_id != "ou_hr" or not allowed[0]:
            raise HTTPException(403, "unauthorized")
        return deepcopy(client.fields)

    runtime = SimpleNamespace(client=client, redis=redis, prefix="test", _schema=lambda *_: {"Offer附件": {"type": 17}})
    app = FastAPI()

    @app.exception_handler(FeishuError)
    async def feishu_error(_request, exc):
        return JSONResponse({"detail": str(exc)}, status_code=502)

    app.include_router(create_offer_attachment_router(runtime, tables={"应聘记录": "tbl_apps"},
        principal=principal, require_origin=origin, managed_application=managed))
    browser = TestClient(app, cookies={"session": "valid"}, headers={"Origin": "https://hr.example.com"})
    return browser, client, redis, allowed


def upload(browser, *, data=b"%PDF-1.7\nconfirmed terms", name="张三-Offer.pdf", mime="application/pdf"):
    return browser.post("/applications/rec_app/offer-attachment", content=data,
        headers={"Content-Type": mime, "X-File-Name": quote(name, safe="")})


def test_offer_pdf_upload_binds_only_current_application_attachment_and_replays_without_upload():
    browser, client, _, _ = site()
    response = upload(browser)
    assert response.status_code == 200
    assert response.json() == {"attachments": [{"name": "张三-Offer.pdf"}]}
    assert client.uploads == [("张三-Offer.pdf", b"%PDF-1.7\nconfirmed terms")]
    assert client.writes == [("tbl_apps", "rec_app", {"Offer附件": [{"file_token": "asset_1"}]})]
    assert client.fields["阶段"] == "待入职" and client.fields["备注"] == "保留"
    assert upload(browser).status_code == 200
    assert len(client.uploads) == len(client.writes) == 1


@pytest.mark.parametrize("name,mime,data", [
    ("Offer.docx", "application/pdf", b"%PDF-1.7"),
    ("Offer.pdf", "application/octet-stream", b"%PDF-1.7"),
    ("../Offer.pdf", "application/pdf", b"%PDF-1.7"),
    ("Offer.pdf", "application/pdf", b"not a pdf"),
    ("Offer.pdf", "application/pdf", b""),
])
def test_invalid_offer_upload_is_rejected_before_any_write(name, mime, data):
    browser, client, redis, _ = site()
    assert upload(browser, name=name, mime=mime, data=data).status_code in {400, 415}
    assert not client.uploads and not client.writes and not redis.values


def test_oversize_stream_is_capped_without_trusting_content_length():
    browser, client, _, _ = site()
    response = upload(browser, data=b"%PDF-" + b"x" * (20 * 1024 * 1024))
    assert response.status_code == 413
    assert not client.uploads and not client.writes


def test_login_origin_and_application_authorization_are_required():
    browser, client, _, allowed = site()
    allowed[0] = False
    assert upload(browser).status_code == 403
    allowed[0] = True
    browser.headers["Origin"] = "https://other.example.com"
    assert upload(browser).status_code == 403
    browser.headers["Origin"] = "https://hr.example.com"
    browser.cookies.clear()
    assert upload(browser).status_code == 401
    assert not client.uploads and not client.writes


def test_unknown_upload_blocks_repeated_upload_and_different_file():
    browser, client, _, _ = site()
    client.upload_error = FeishuError("timeout", outcome_unknown=True)
    assert upload(browser).status_code == 409
    assert upload(browser).status_code == 409
    assert upload(browser, data=b"%PDF-1.7\nother terms").status_code == 409
    assert len(client.uploads) == 1 and not client.writes


def test_known_upload_failure_allows_safe_retry():
    browser, client, _, _ = site()
    client.upload_error = FeishuError("rejected", outcome_unknown=False)
    assert upload(browser).status_code == 502
    client.upload_error = None
    assert upload(browser).status_code == 200
    assert len(client.uploads) == 2 and len(client.writes) == 1


def test_unknown_attachment_write_is_read_back_before_reporting_success():
    browser, client, _, _ = site()
    client.update_error = FeishuError("timeout", outcome_unknown=True)
    assert upload(browser).status_code == 200
    assert upload(browser).status_code == 200
    assert len(client.uploads) == len(client.writes) == 1


def test_unobserved_write_never_uploads_or_blindly_updates_again():
    browser, client, _, _ = site()
    client.update_error = FeishuError("timeout", outcome_unknown=True)
    client.persist_update = False
    assert upload(browser).status_code == 409
    assert upload(browser).status_code == 409
    assert len(client.uploads) == len(client.writes) == 1
    client.fields["Offer附件"] = [{"file_token": "asset_1", "name": "张三-Offer.pdf"}]
    assert upload(browser).status_code == 200
    assert len(client.uploads) == len(client.writes) == 1


def test_known_attachment_failure_recovers_using_saved_token():
    browser, client, _, _ = site()
    client.update_error = FeishuError("rejected", outcome_unknown=False)
    client.persist_update = False
    assert upload(browser).status_code == 502
    client.update_error = None
    client.persist_update = True
    assert upload(browser).status_code == 200
    assert len(client.uploads) == 1 and len(client.writes) == 2


def test_old_success_replay_never_overwrites_newer_offer_attachment():
    browser, client, _, _ = site()
    assert upload(browser).status_code == 200
    assert upload(browser, data=b"%PDF-1.7\nnew terms", name="新Offer.pdf").status_code == 200
    assert upload(browser).status_code == 409
    assert client.fields["Offer附件"] == [{"file_token": "asset_2"}]
    assert len(client.uploads) == len(client.writes) == 2


def test_locked_application_and_lost_lease_never_upload():
    browser, client, redis, _ = site()
    redis.busy = True
    assert upload(browser).status_code == 409
    redis.busy = False
    redis.lease = False
    assert upload(browser).status_code == 409
    assert not client.uploads and not client.writes


def test_corrupted_persistent_receipt_does_not_recreate_operation():
    browser, client, redis, _ = site()
    assert upload(browser).status_code == 200
    key = next(key for key in redis.values if ":offer-attachment:" in key and not key.endswith(":active"))
    redis.values[key] = json.dumps({"state": "unknown"})
    assert upload(browser).status_code == 409
    assert len(client.uploads) == 1
