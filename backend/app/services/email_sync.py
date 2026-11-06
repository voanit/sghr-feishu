"""邮箱→简历库 同步服务。

把 :mod:`app.integrations.email.imap_collector` 拉到的附件,经过 M1 的
``resume_parser`` + ``candidates.upsert``,写入 ``resumes`` 表(``source="email"``)。

被两处调用:
- API ``POST /api/email/accounts/{id}/sync`` 手动触发
- ``app.main`` lifespan 后台任务,每 ``EMAIL_SYNC_INTERVAL_SECONDS`` 秒轮询所有
  ``is_enabled=true`` 的账户

幂等性:目前用文件名 + 大小做轻去重;真去重靠 candidates 表的邮箱/手机哈希。

并发安全:multi-worker 场景下,后台 loop 与 UI 触发都会去抢 ``ACCOUNT_LOCK_KEY``
单账户锁;loop 自身另有全局锁(见 :func:`app.main._email_sync_loop`)。锁实现见
:mod:`app.infra.locks`,redis 不可达时 fail-close(任务跳过)。
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import uuid
from dataclasses import dataclass
from datetime import UTC, date, datetime, time
from pathlib import Path

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from app.config import settings
from app.domain.models import EmailAccount, Resume
from app.infra.crypto import decrypt
from app.infra.locks import redis_lock
from app.infra.redis_client import get_redis
from app.infra.storage import build_object_store
from app.integrations.email.imap_collector import (
    EmailFetchError,
    fetch_resume_attachments,
)
from app.services.candidates import upsert_candidate
from app.services.resume_parser import parse_resume

logger = logging.getLogger(__name__)


# 单账户锁 key 模板。同一账户的后台 loop 同步与 UI 手动触发共用此 key,
# 让二者互斥。后端启 multi-worker 时,这是按账户去重的最后一道闸。
ACCOUNT_LOCK_KEY = "shiguang-hr:lock:email-sync:account:{id}"
ACCOUNT_CURSOR_KEY = "shiguang-hr:email-sync:cursor:{id}"


@dataclass
class SyncResult:
    fetched_messages: int
    new_resumes: int
    skipped_duplicates: int
    updated_sources: int


def _parse_allowlist(raw: str | None) -> list[str] | None:
    """解析逗号分隔的发件人白名单，过滤空值。"""
    if not raw or not raw.strip():
        return None
    parts = [p.strip() for p in raw.split(",") if p.strip()]
    return parts if parts else None


def _content_hash(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()[:32]


def _read_cursor(account_id: str) -> tuple[int | None, str | None]:
    """读取 IMAP 增量游标；Redis 不可用时退回补偿扫描，不影响正确性。"""
    try:
        values = get_redis().hmget(
            ACCOUNT_CURSOR_KEY.format(id=account_id),
            "last_uid",
            "uid_validity",
        )
    except Exception as e:  # noqa: BLE001
        logger.warning("[email-sync] 读取 UID 游标失败 account=%s err=%s", account_id, e)
        return None, None
    raw_uid, raw_validity = values
    try:
        last_uid = int(raw_uid) if raw_uid else None
    except (TypeError, ValueError):
        last_uid = None
    uid_validity = raw_validity.decode() if isinstance(raw_validity, bytes) else raw_validity
    return last_uid, uid_validity


def _write_cursor(account_id: str, last_uid: int, uid_validity: str | None) -> None:
    """业务数据提交成功后推进 UID 游标；写失败仅导致下次补偿扫描。"""
    if not uid_validity:
        return
    try:
        get_redis().hset(
            ACCOUNT_CURSOR_KEY.format(id=account_id),
            mapping={"last_uid": str(last_uid), "uid_validity": uid_validity},
        )
    except Exception as e:  # noqa: BLE001
        logger.warning("[email-sync] 写入 UID 游标失败 account=%s err=%s", account_id, e)


async def sync_account(
    db: Session,
    account: EmailAccount,
    *,
    rescan: bool = False,
    rescan_start_date: date | None = None,
) -> SyncResult:
    """同步单个账户；历史重扫可临时指定日期，并更新旧简历的来源邮箱。"""
    password = decrypt(account.password_encrypted)
    if not password:
        raise EmailFetchError("无法解密邮箱密码(可能加密 KEY 已变更)")

    if rescan:
        # 重新拉取只忽略本轮增量游标，不提前清除已保存游标；同步成功后再写入新进度。
        last_uid, uid_validity = None, None
        start_date = rescan_start_date or account.sync_start_date
        since = (
            datetime.combine(start_date, time.min)
            if start_date is not None
            else None
        )
    else:
        last_uid, uid_validity = _read_cursor(account.id)
        since = account.last_synced_at
        if since is None and account.sync_start_date is not None:
            since = datetime.combine(account.sync_start_date, time.min)

    fetch_result = await asyncio.to_thread(
        fetch_resume_attachments,
        host=account.imap_host,
        port=account.imap_port,
        ssl=account.imap_ssl,
        email=account.email,
        password=password,
        folder=account.folder,
        # 首次同步按账户配置的开始日期筛选；留空时传 None，让 IMAP 做全量扫描。
        since=since,
        sender_allowlist=_parse_allowlist(account.sender_allowlist),
        timeout=settings.email_sync_imap_timeout_seconds,
        last_uid=last_uid,
        cursor_uid_validity=uid_validity,
    )
    bundles = fetch_result.bundles

    store = build_object_store()
    new_count = 0
    skipped = 0
    updated_sources = 0
    fetched_messages = len(bundles)

    # 只读取去重及回填所需字段，避免历史重扫时把全部简历正文加载到内存。
    existing_resumes = list(
        db.execute(
            select(
                Resume.id,
                Resume.storage_key,
                Resume.source,
                Resume.source_email,
            ).where(Resume.tenant_id == account.tenant_id)
        ).all()
    )

    for b in bundles:
        for a in b.attachments:
            # 内容哈希去重必须先于 PDF/DOCX 解析。邮箱查询按日期过滤时会重复拉取
            # 当天邮件，若先解析再去重，每次手动同步都会白白解析全部历史附件。
            digest = _content_hash(a.data)
            duplicate_resumes = [r for r in existing_resumes if digest in r[1]]
            if duplicate_resumes:
                # 重新拉取以当前收件箱为准修正邮件来源；手动上传记录不属于邮箱来源。
                for resume_id, _, source, source_email in duplicate_resumes:
                    if resume_id and source == "email" and source_email != account.email:
                        result = db.execute(
                            update(Resume)
                            .where(
                                Resume.id == resume_id,
                                Resume.source == "email",
                                Resume.source_email.is_distinct_from(account.email),
                            )
                            .values(source_email=account.email)
                        )
                        updated_sources += result.rowcount or 0
                skipped += 1
                continue

            try:
                parsed = parse_resume(a.file_name, a.mime, a.data)
            except Exception as e:  # noqa: BLE001
                logger.warning("解析失败 file=%s err=%s", a.file_name, e)
                continue

            ext = Path(a.file_name).suffix.lower() or ".bin"
            now = datetime.utcnow()
            storage_key = (
                f"resumes/{account.tenant_id}/{now.year:04d}/{now.month:02d}/"
                f"email-{digest}-{uuid.uuid4().hex[:8]}{ext}"
            )

            await store.put(storage_key, a.data, content_type=a.mime)
            candidate = upsert_candidate(
                db,
                tenant_id=account.tenant_id,
                # 优先干净人名;解析失败退回 name_hint / 未识别占位
                name=(parsed.meta.person_name if parsed.meta else None)
                or parsed.name_hint
                or "未识别",
                email=parsed.email,
                phone=parsed.phone,
                job_title=parsed.meta.job_title if parsed.meta else None,
                city=parsed.meta.city if parsed.meta else None,
                salary=parsed.meta.salary if parsed.meta else None,
                work_years=parsed.meta.work_years if parsed.meta else None,
                # 邮箱轮询是系统行为，无当前操作人；岗位只匹配HR维护的标准岗位。
                actor_user_id=None,
            )
            resume = Resume(
                tenant_id=account.tenant_id,
                candidate_id=candidate.id,
                file_name=a.file_name,
                file_size=len(a.data),
                file_mime=a.mime,
                storage_key=storage_key,
                source="email",
                received_at=b.received_at,
                source_email=account.email,
                parsed_text=parsed.raw_text,
                parsed_data={
                    "email": parsed.email,
                    "phone": parsed.phone,
                    "skills": parsed.skills,
                    "name_hint": parsed.name_hint,
                    "email_subject": b.subject,
                    "email_sender": b.sender,
                },
                # 文件名结构化画像及真实应聘岗位留档在简历行。
                job_title=parsed.meta.job_title if parsed.meta else None,
                # 无岗位名的新简历不能误继承候选人上一份简历的岗位。
                applied_job_id=(
                    candidate.applied_job_id if parsed.meta and parsed.meta.job_title else None
                ),
                city=parsed.meta.city if parsed.meta else None,
                salary=parsed.meta.salary if parsed.meta else None,
                work_years=parsed.meta.work_years if parsed.meta else None,
                person_name=parsed.meta.person_name if parsed.meta else None,
                # 邮箱拉取走同步全量解析 (上面 parse_resume 已完成),
                # 直接落终态; 不写会停留默认 pending, UI 永远显示"已入队"。
                parse_status="done",
                parse_finished_at=datetime.utcnow(),
            )
            db.add(resume)
            existing_resumes.append((None, storage_key, "email", account.email))
            new_count += 1

    account.last_synced_at = datetime.now(UTC).replace(tzinfo=None)
    account.last_status = "ok"
    account.last_error = None
    db.commit()
    _write_cursor(
        account.id,
        fetch_result.last_uid,
        fetch_result.uid_validity,
    )
    return SyncResult(
        fetched_messages=fetched_messages,
        new_resumes=new_count,
        skipped_duplicates=skipped,
        updated_sources=updated_sources,
    )


async def sync_all_enabled(session_factory) -> None:
    """后台轮询任务的单次循环:遍历所有 enabled 账户依次同步。

    每个账户独立 commit,避免一个出错全失败。每个账户外层加 :data:`ACCOUNT_LOCK_KEY`
    单账户锁,与 UI 手动触发互斥;锁拿不到 → 跳过本轮,下一轮再试。
    """
    db = session_factory()
    try:
        accounts = db.scalars(select(EmailAccount).where(EmailAccount.is_enabled.is_(True))).all()
    finally:
        db.close()

    lock_ttl_ms = settings.email_sync_lock_ttl_seconds * 1000
    for acc_meta in accounts:
        lock_key = ACCOUNT_LOCK_KEY.format(id=acc_meta.id)
        with redis_lock(lock_key, lock_ttl_ms) as token:
            if token is None:
                # 可能是另一个 worker 正在同步, 也可能是 redis 不可达 (fail-close)
                logger.info("[email-sync] account=%s busy or redis down, skip", acc_meta.email)
                continue
            # 每个账户单独 session,避免共享脏数据
            db = session_factory()
            try:
                account = db.get(EmailAccount, acc_meta.id)
                if not account:
                    continue
                try:
                    result = await sync_account(db, account)
                    logger.info(
                        "[email-sync] %s: fetched=%d new=%d skipped=%d",
                        account.email,
                        result.fetched_messages,
                        result.new_resumes,
                        result.skipped_duplicates,
                    )
                except EmailFetchError as e:
                    account.last_status = "error"
                    account.last_error = str(e)[:500]
                    account.last_synced_at = datetime.now(UTC).replace(tzinfo=None)
                    db.commit()
                    logger.warning("[email-sync] %s 失败: %s", account.email, e)
            finally:
                db.close()
