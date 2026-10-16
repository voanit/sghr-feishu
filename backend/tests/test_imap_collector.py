"""IMAP 附件批次内存上限回归测试。"""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from app.integrations.email import imap_collector


class _FakeMailbox:
    def __init__(self) -> None:
        self.folder = SimpleNamespace(set=lambda _name: None)
        self.client = SimpleNamespace(
            response=lambda _name: ("OK", [b"1"]),
        )
        self.fetch_options = None
        self._messages = [
            SimpleNamespace(
                uid="1",
                from_="a@example.com",
                subject="one",
                date=None,
                attachments=[
                    SimpleNamespace(
                        filename="one.txt",
                        content_type="text/plain",
                        payload=b"1234",
                    )
                ],
            ),
            SimpleNamespace(
                uid="2",
                from_="b@example.com",
                subject="two",
                date=None,
                attachments=[
                    SimpleNamespace(
                        filename="two.txt",
                        content_type="text/plain",
                        payload=b"5678",
                    )
                ],
            ),
        ]

    def uids(self, _criteria):
        return ["1", "2"]

    def fetch(self, *, uid_list, **kwargs):
        self.fetch_options = kwargs
        return (message for message in self._messages if message.uid in uid_list)

    def logout(self):
        return None


@pytest.mark.parametrize("last_uid,cursor_uid_validity", [(None, None), (0, "1"), (99, "old")])
def test_fetch_caps_total_attachment_bytes_and_retries_unprocessed_uid(
    monkeypatch, last_uid, cursor_uid_validity,
):
    """单次轮询达到总字节上限后不再把后续附件累积进内存。"""
    mailbox = _FakeMailbox()
    monkeypatch.setattr(imap_collector, "_open_mailbox", lambda **_kwargs: mailbox)
    monkeypatch.setattr(imap_collector, "_MAX_BATCH_ATT_BYTES", 5, raising=False)

    result = imap_collector.fetch_resume_attachments(
        host="imap.example.com",
        port=993,
        ssl=True,
        email="hr@example.com",
        password="secret",
        last_uid=last_uid,
        cursor_uid_validity=cursor_uid_validity,
    )

    assert [a.file_name for b in result.bundles for a in b.attachments] == ["one.txt"]
    assert result.last_uid == 1
    assert mailbox.fetch_options["bulk"] is False

    # 已提交批次的 UID 游标用于下一轮，不能漏掉因上限而未处理的邮件。
    next_result = imap_collector.fetch_resume_attachments(
        host="imap.example.com", port=993, ssl=True,
        email="hr@example.com", password="secret",
        last_uid=result.last_uid, cursor_uid_validity=result.uid_validity,
    )
    assert [a.file_name for b in next_result.bundles for a in b.attachments] == ["two.txt"]
    assert next_result.last_uid == 2
