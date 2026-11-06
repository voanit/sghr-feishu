"""IMAP 简历附件采集器。

以 :func:`fetch_resume_attachments` 为唯一公开入口:
- 连接 IMAP(SSL/明文均支持)
- 选择 folder(默认 INBOX)
- 拉取 ``since`` 之后的所有邮件；``since=None`` 时全量扫描
- 遍历附件,只保留 .pdf/.docx/.txt(旧版 .doc 不再支持)
- 返回 :class:`AttachmentBundle` 列表(主调用方负责入库 + 解析)

设计:
- 不在此处做 DB 写入 / Resume 解析,保持单一职责(便于测试)
- 失败抛 :class:`EmailFetchError`,主调用方负责标 last_status/last_error
- 逐封下载；单次 fetch 限 200 封邮件、每邮件附件限 30MB、累计附件限 64MB
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from imap_tools import AND, MailBox, MailBoxUnencrypted

logger = logging.getLogger(__name__)

_ALLOWED_EXT = {".pdf", ".docx", ".txt"}
_MAX_MESSAGES = 200
_MAX_ATT_BYTES = 30 * 1024 * 1024
# 单轮同步会把附件交给解析器和对象存储；限制总量，避免 200 封邮件同时占满 backend 内存。
_MAX_BATCH_ATT_BYTES = 64 * 1024 * 1024


def _match_sender(sender: str, allowlist: list[str]) -> bool:
    """检查发件人是否匹配白名单，支持完整邮箱或 @domain 通配。"""
    if not allowlist:
        return True
    sender_lower = sender.lower()
    for entry in allowlist:
        e = entry.strip().lower()
        if not e:
            continue
        if e.startswith("@"):
            # @domain 通配
            if e in sender_lower:
                return True
        else:
            # 完整邮箱匹配
            if sender_lower == e or sender_lower.endswith(f"<{e}>"):
                return True
    return False


class EmailFetchError(RuntimeError):
    """所有 IMAP 错误的统一封装(连接失败 / 认证失败 / 文件夹不存在等)。"""


@dataclass
class AttachmentBundle:
    """一封邮件中提取出的所有简历附件(可能多份)。"""

    message_uid: str
    sender: str
    subject: str
    received_at: datetime
    attachments: list[Attachment]


@dataclass
class Attachment:
    file_name: str
    mime: str
    data: bytes


@dataclass
class AttachmentFetchResult:
    bundles: list[AttachmentBundle]
    last_uid: int
    uid_validity: str | None


_IMAP_ID_ARGS = (
    '("name" "shiguang-hr" '
    '"version" "1.0" '
    '"vendor" "shiguang-hr" '
    '"contact" "noreply@shiguang-hr.local")'
)


def _send_imap_id(mb) -> None:
    """发送 IMAP ID 命令 (RFC 2971) 自报客户端身份。

    163/126 邮箱要求客户端在 SELECT 前通过 ID 上报身份, 否则 SELECT 会被
    拒绝并返回 ``SELECT Unsafe Login. Please contact kefu@188.com for help``。
    QQ/Gmail/Outlook 等忽略此命令, 无副作用。

    仅在服务器 capability 中宣告 ID 时发送, 出错只记日志不抛 — 即便
    服务器拒绝 ID, 后续 SELECT 还可能正常(只对 163 致命)。
    """
    try:
        capabilities = getattr(mb.client, "capabilities", ()) or ()
    except Exception:  # noqa: BLE001
        return
    if "ID" not in capabilities:
        return
    try:
        # imaplib 未内置 ID；通过扩展命令接口注册后发送。
        mb.client.xatom("ID", _IMAP_ID_ARGS)
        # 读掉 untagged 响应, 避免污染下一条命令的响应队列
        mb.client._untagged_response("OK", [None], "ID")  # noqa: SLF001
    except Exception as e:  # noqa: BLE001
        logger.warning("IMAP ID 命令发送失败 host=%s err=%s", getattr(mb, "_host", "?"), e)


def _open_mailbox(
    *,
    host: str,
    port: int,
    ssl: bool,
    email: str,
    password: str,
    timeout: int | None = None,
):
    cls = MailBox if ssl else MailBoxUnencrypted
    try:
        mb = cls(host, port=port, timeout=timeout)
        # 禁止 login 自动 SELECT，网易邮箱必须先上报客户端 ID 才能打开文件夹。
        mb.login(email, password, initial_folder=None)
    except Exception as e:  # noqa: BLE001 — imap_tools 抛多种异常
        raise EmailFetchError(f"IMAP 登录失败: {e}") from e
    _send_imap_id(mb)
    return mb


def _get_uid_validity(mb) -> str | None:
    """读取当前文件夹 UIDVALIDITY，用于判断持久化 UID 游标是否仍可用。"""
    response = mb.client.response("UIDVALIDITY")
    if not response or not response[1] or not response[1][0]:
        return None
    value = response[1][0]
    return value.decode() if isinstance(value, bytes) else str(value)


def fetch_resume_attachments(
    *,
    host: str,
    port: int,
    ssl: bool,
    email: str,
    password: str,
    folder: str = "INBOX",
    since: datetime | None = None,
    sender_allowlist: list[str] | None = None,
    timeout: int | None = None,
    last_uid: int | None = None,
    cursor_uid_validity: str | None = None,
) -> AttachmentFetchResult:
    """按 IMAP UID 增量拉取简历附件。

    有有效游标时只下载 UID 更大的新邮件；首次同步或 UIDVALIDITY 变化时，
    按 ``since`` 日期扫描，``since=None`` 表示不设日期限制。
    """
    mb = _open_mailbox(
        host=host,
        port=port,
        ssl=ssl,
        email=email,
        password=password,
        timeout=timeout,
    )
    bundles: list[AttachmentBundle] = []
    batch_bytes = 0
    next_uid = last_uid or 0
    uid_validity: str | None = None
    try:
        try:
            mb.folder.set(folder)
        except Exception as e:  # noqa: BLE001
            raise EmailFetchError(f"无法打开邮箱文件夹 {folder!r}: {e}") from e

        uid_validity = _get_uid_validity(mb)
        all_uids = sorted((str(uid) for uid in mb.uids("ALL")), key=int)
        current_max_uid = int(all_uids[-1]) if all_uids else 0
        cursor_valid = (
            last_uid is not None
            and uid_validity is not None
            and cursor_uid_validity == uid_validity
        )

        if cursor_valid:
            candidate_uids = [uid for uid in all_uids if int(uid) > last_uid]
        else:
            candidate_uids = list(
                mb.uids(AND(date_gte=since.date())) if since else mb.uids("ALL")
            )

        candidate_uids = sorted(set(candidate_uids), key=int)
        selected_uids = candidate_uids[:_MAX_MESSAGES]
        if len(candidate_uids) > _MAX_MESSAGES:
            logger.warning("IMAP 新邮件超过 %d 封，本轮截断", _MAX_MESSAGES)

        if cursor_valid:
            next_uid = max([last_uid, *(int(uid) for uid in selected_uids)])
        elif len(candidate_uids) > _MAX_MESSAGES:
            next_uid = max(int(uid) for uid in selected_uids)
        else:
            # 补偿扫描已覆盖时间窗内全部邮件，可直接追到当前邮箱末尾。
            next_uid = current_max_uid

        messages = (
            # bulk=True 会一次性下载全部邮件原文，附件上限来不及阻止内存暴涨。
            mb.fetch(uid_list=selected_uids, mark_seen=False, bulk=False)
            if selected_uids
            else ()
        )
        for msg in messages:
            # 发件人白名单过滤
            if sender_allowlist:
                sender = (msg.from_ or "").strip()
                if not _match_sender(sender, sender_allowlist):
                    continue

            atts: list[Attachment] = []
            total_bytes = 0
            for a in msg.attachments:
                ext = Path(a.filename or "").suffix.lower()
                if ext not in _ALLOWED_EXT:
                    continue
                if total_bytes + len(a.payload) > _MAX_ATT_BYTES:
                    logger.warning(
                        "邮件 %s 附件总大小超过 %dMB,跳过剩余",
                        msg.uid,
                        _MAX_ATT_BYTES // 1024 // 1024,
                    )
                    break
                total_bytes += len(a.payload)
                atts.append(
                    Attachment(
                        file_name=a.filename or f"unnamed{ext}",
                        mime=a.content_type or "application/octet-stream",
                        data=a.payload,
                    )
                )
            if batch_bytes + total_bytes > _MAX_BATCH_ATT_BYTES:
                # 整封邮件留给下一轮，不能提前推进 UID 游标，否则会漏掉未入库的附件。
                # UIDVALIDITY 变化时旧游标已失效，不能用旧 last_uid 覆盖新文件夹的进度。
                logger.warning(
                    "IMAP 本轮附件总大小超过 %dMB,保留当前邮件 UID 供下轮重试",
                    _MAX_BATCH_ATT_BYTES // 1024 // 1024,
                )
                next_uid = int(msg.uid) - 1
                break
            batch_bytes += total_bytes
            if atts:
                bundles.append(
                    AttachmentBundle(
                        message_uid=msg.uid or "",
                        sender=msg.from_ or "",
                        subject=msg.subject or "",
                        received_at=msg.date or datetime.utcnow(),
                        attachments=atts,
                    )
                )
    except EmailFetchError:
        raise
    except Exception as e:  # noqa: BLE001 — socket 超时及服务器异常统一返回给页面
        raise EmailFetchError(f"IMAP 拉取失败: {e}") from e
    finally:
        try:
            mb.logout()
        except Exception:  # noqa: BLE001
            pass
    return AttachmentFetchResult(
        bundles=bundles,
        last_uid=next_uid,
        uid_validity=uid_validity,
    )


def test_connection(
    *,
    host: str,
    port: int,
    ssl: bool,
    email: str,
    password: str,
    timeout: int | None = None,
) -> tuple[bool, str]:
    """轻量探测 IMAP 是否能登录,返回 (ok, message)。"""
    try:
        mb = _open_mailbox(
            host=host,
            port=port,
            ssl=ssl,
            email=email,
            password=password,
            timeout=timeout,
        )
        try:
            # 与实际同步保持一致，确认上报客户端 ID 后能够打开收件箱。
            try:
                mb.folder.set("INBOX")
            except Exception as e:  # noqa: BLE001
                raise EmailFetchError(f"无法打开邮箱文件夹 'INBOX': {e}") from e
            folders = [f.name for f in mb.folder.list()][:5]
            return True, f"登录成功,文件夹示例: {', '.join(folders) or '(无)'}"
        finally:
            try:
                mb.logout()
            except Exception:  # noqa: BLE001
                pass
    except EmailFetchError as e:
        return False, str(e)
