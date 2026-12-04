"""IMAP 附件批次内存上限回归测试。"""
from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest
from imap_tools import MailBox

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
    assert result.current_max_uid == 2
    assert mailbox.fetch_options["bulk"] is False

    # 已提交批次的 UID 游标用于下一轮，不能漏掉因上限而未处理的邮件。
    next_result = imap_collector.fetch_resume_attachments(
        host="imap.example.com", port=993, ssl=True,
        email="hr@example.com", password="secret",
        last_uid=result.last_uid, cursor_uid_validity=result.uid_validity,
    )
    assert [a.file_name for b in next_result.bundles for a in b.attachments] == ["two.txt"]
    assert next_result.last_uid == 2


@pytest.mark.parametrize("last_uid,cursor_uid_validity,expected", [
    (None, None, ["2", "3"]), (1, "1", ["2", "3"]), (2, "1", ["3"]),
    (99, "old", ["2", "3"]),
])
def test_bounded_date_scan_intersects_uid_cursor_and_does_not_cross_upper_day(
    monkeypatch, last_uid, cursor_uid_validity, expected,
):
    mailbox = _FakeMailbox()
    criteria = []

    def uids(query):
        if query == "ALL":
            return ["1", "2", "3", "4", "5"]
        criteria.append(str(query))
        return ["2", "3"]  # 仅 11/27；UID1在11/26，UID4/5在11/28之后。

    monkeypatch.setattr(mailbox, "uids", uids)
    monkeypatch.setattr(imap_collector, "_open_mailbox", lambda **_kwargs: mailbox)
    selected = []

    def fetch(*, uid_list, **kwargs):
        selected.extend(uid_list)
        return iter(())

    monkeypatch.setattr(mailbox, "fetch", fetch)
    result = imap_collector.fetch_resume_attachments(
        host="imap.example.com", port=993, ssl=True, email="hr@example.com", password="secret",
        since=datetime(2026, 11, 27), until=datetime(2026, 11, 28),
        last_uid=last_uid, cursor_uid_validity=cursor_uid_validity,
    )
    assert selected == expected
    assert len(criteria) == 1
    assert 'SINCE 27-Nov-2026' in criteria[0]
    assert 'BEFORE 28-Nov-2026' in criteria[0]
    assert result.last_uid == 3
    assert result.current_max_uid == 5


@pytest.mark.parametrize("last_uid,cursor_uid_validity,expected", [(None, None, 0), (3, "1", 3), (99, "old", 0)])
def test_empty_bounded_date_scan_never_advances_to_mailbox_highwater(
    monkeypatch, last_uid, cursor_uid_validity, expected,
):
    mailbox = _FakeMailbox()
    monkeypatch.setattr(mailbox, "uids", lambda query: ["1", "2", "3", "4"] if query == "ALL" else [])
    monkeypatch.setattr(imap_collector, "_open_mailbox", lambda **_kwargs: mailbox)
    result = imap_collector.fetch_resume_attachments(
        host="imap.example.com", port=993, ssl=True, email="hr@example.com", password="secret",
        since=datetime(2026, 11, 27), until=datetime(2026, 11, 28),
        last_uid=last_uid, cursor_uid_validity=cursor_uid_validity,
    )
    assert result.last_uid == expected
    assert result.current_max_uid == 4


@pytest.mark.parametrize("candidates,expected,last_uid", [([], 8, 3), (["4", "5"], 8, 3), (["4", "5", "6"], 5, 3)])
def test_incremental_open_ended_scan_reaches_highwater_only_after_last_candidate(
    monkeypatch, candidates, expected, last_uid,
):
    mailbox = _FakeMailbox()
    monkeypatch.setattr(mailbox, "uids", lambda query: [str(uid) for uid in range(1, 9)] if query == "ALL" else candidates)
    selected = []

    def fetch(*, uid_list, **kwargs):
        selected.extend(uid_list)
        return iter(())

    monkeypatch.setattr(mailbox, "fetch", fetch)
    monkeypatch.setattr(imap_collector, "_open_mailbox", lambda **_kwargs: mailbox)
    result = imap_collector.fetch_resume_attachments(
        host="imap.example.com", port=993, ssl=True, email="hr@example.com", password="secret",
        since=datetime(2026, 11, 1), last_uid=last_uid, cursor_uid_validity="1", max_messages=2,
    )
    assert selected == candidates[:2]
    assert result.bundles == [] and result.last_uid == expected and result.current_max_uid == 8


@pytest.mark.parametrize("until", [None, datetime(2026, 11, 28)])
def test_date_search_sends_unwrapped_criteria_to_real_imap_tools_uids(monkeypatch, until):
    """腾讯企业邮箱对最外层括号存在兼容问题，检查真实库发出的 UID SEARCH。"""
    searches = []
    selected = []
    mailbox = _FakeMailbox()

    def uid(command, *args):
        assert command == "SEARCH"
        criteria = args[-1]
        searches.append(criteria)
        if criteria == b"ALL":
            return "OK", [b"1 2 3 4 5"]
        # 复现服务端：包裹最外层括号会错误返回全部 UID；标准裸条件才按日期筛选。
        return "OK", [b"1 2 3 4 5" if criteria.startswith(b"(") else b"2 3"]

    mailbox.client.uid = uid
    mailbox.uids = MailBox.uids.__get__(mailbox, _FakeMailbox)
    monkeypatch.setattr(imap_collector, "_open_mailbox", lambda **_kwargs: mailbox)

    def fetch(*, uid_list, **kwargs):
        selected.extend(uid_list)
        return iter(())

    monkeypatch.setattr(mailbox, "fetch", fetch)
    imap_collector.fetch_resume_attachments(
        host="imap.example.com", port=993, ssl=True, email="hr@example.com", password="secret",
        since=datetime(2026, 11, 27), until=until,
    )
    expected = b"SINCE 27-Nov-2026" + (b" BEFORE 28-Nov-2026" if until is not None else b"")
    assert searches == [b"ALL", expected]
    assert selected == ["2", "3"]


def test_exact_sender_searches_union_before_batch_limit_and_keep_python_whitelist(monkeypatch):
    mailbox = _FakeMailbox()
    searches, selected = [], []

    def uid(command, *args):
        criteria = args[-1]
        searches.append(criteria)
        if criteria == b"ALL":
            return "OK", [b"1 2 3 4 5 6 7 8 9"]
        assert not criteria.startswith(b"(")
        assert b"SINCE 1-Nov-2026" in criteria
        return "OK", [b"2 4 5" if b'FROM "a@example.com"' in criteria else b"4 6"]

    mailbox.client.uid = uid
    mailbox.uids = MailBox.uids.__get__(mailbox, _FakeMailbox)
    mailbox._messages = [SimpleNamespace(**{**vars(mailbox._messages[0]), "uid": str(uid),
                                            "date": datetime(2026, 11, 2, tzinfo=UTC), "from_": sender})
                         for uid, sender in [(4, "a@example.com"), (5, "unrelated@example.com"), (6, "b@example.com")]]

    def fetch(*, uid_list, **kwargs):
        selected.extend(uid_list)
        return (message for message in mailbox._messages if message.uid in uid_list)

    monkeypatch.setattr(mailbox, "fetch", fetch)
    monkeypatch.setattr(imap_collector, "_open_mailbox", lambda **_kwargs: mailbox)
    result = imap_collector.fetch_resume_attachments(
        host="imap.example.com", port=993, ssl=True, email="hr@example.com", password="secret",
        since=datetime(2026, 11, 1), sender_allowlist=["a@example.com", "b@example.com"],
        last_uid=3, cursor_uid_validity="1", max_messages=2,
    )
    assert len(searches) == 3 and selected == ["4", "5"]
    assert [bundle.message_uid for bundle in result.bundles] == ["4"]
    assert result.last_uid == 5


@pytest.mark.parametrize("allowlist", [["@example.com"], ["a@example.com", "@other.com"], ["*"], []])
def test_non_exact_sender_allowlist_keeps_date_only_search(monkeypatch, allowlist):
    mailbox = _FakeMailbox()
    searches = []

    def uids(query):
        searches.append(query)
        return ["1", "2"] if query == "ALL" else []

    monkeypatch.setattr(mailbox, "uids", uids)
    monkeypatch.setattr(imap_collector, "_open_mailbox", lambda **_kwargs: mailbox)
    result = imap_collector.fetch_resume_attachments(
        host="imap.example.com", port=993, ssl=True, email="hr@example.com", password="secret",
        since=datetime(2026, 11, 1), sender_allowlist=allowlist,
    )
    assert searches == ["ALL", "SINCE 1-Nov-2026"] and result.last_uid == 2


@pytest.mark.parametrize("until,expected", [(None, 9), (datetime(2026, 11, 3), 3)])
def test_empty_exact_sender_search_highwater_respects_bounded_date(monkeypatch, until, expected):
    mailbox = _FakeMailbox()
    searches = []

    def uids(query):
        searches.append(query)
        return [str(uid) for uid in range(1, 10)] if query == "ALL" else []

    monkeypatch.setattr(mailbox, "uids", uids)
    monkeypatch.setattr(imap_collector, "_open_mailbox", lambda **_kwargs: mailbox)
    result = imap_collector.fetch_resume_attachments(
        host="imap.example.com", port=993, ssl=True, email="hr@example.com", password="secret",
        since=datetime(2026, 11, 1), until=until, sender_allowlist=["a@example.com"],
        last_uid=3, cursor_uid_validity="1",
    )
    assert 'FROM "a@example.com"' in searches[1] and not searches[1].startswith("(")
    assert result.last_uid == expected and result.bundles == []


@pytest.mark.parametrize("last_uid,cursor_uid_validity", [(None, None), (0, "1"), (99, "old")])
@pytest.mark.parametrize("until,expected", [(None, ["2", "3", "4"]), (datetime(2026, 11, 2), ["2", "3"])])
def test_downloaded_message_dates_enforce_china_window_even_if_server_ignores_search(
    monkeypatch, last_uid, cursor_uid_validity, until, expected,
):
    """服务端日期筛选失效时，旧邮件和日期缺失邮件也不能进入简历入库。"""
    mailbox = _FakeMailbox()
    china = ZoneInfo("Asia/Shanghai")
    dates = [
        datetime(2026, 10, 31, 23, 59, tzinfo=china),
        datetime(2026, 10, 31, 16, 0, tzinfo=UTC),
        datetime(2026, 11, 1, 23, 59, tzinfo=china),
        datetime(2026, 11, 2, 0, 0, tzinfo=china),
        None,
        datetime(2026, 10, 31, 15, 59, tzinfo=UTC),
    ]
    mailbox._messages = [
        SimpleNamespace(**{**vars(mailbox._messages[0]), "uid": str(index), "date": date})
        for index, date in enumerate(dates, start=1)
    ]
    # 复现邮箱返回全部 UID，包含日期范围外的邮件。
    monkeypatch.setattr(mailbox, "uids", lambda _query: [message.uid for message in mailbox._messages])
    monkeypatch.setattr(imap_collector, "_open_mailbox", lambda **_kwargs: mailbox)

    result = imap_collector.fetch_resume_attachments(
        host="imap.example.com", port=993, ssl=True, email="hr@example.com", password="secret",
        since=datetime(2026, 11, 1), until=until,
        last_uid=last_uid, cursor_uid_validity=cursor_uid_validity,
    )

    assert [bundle.message_uid for bundle in result.bundles] == expected
    assert result.last_uid == 6
