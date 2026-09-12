"""简历岗位归属到真实 jobs

Revision ID: 0031
Revises: 0030
Create Date: 2026-09-10

文件名解析出的 ``job_title`` 是应聘岗位，不是人才分组。本迁移：
- candidates / resumes 增加 ``applied_job_id``；
- 按租户、组织和岗位名复用已有岗位；不存在时创建待完善草稿岗位；
- 回填候选人及每份简历的真实岗位关联。

历史 ``description='按岗位自动分组'`` 的分组及成员不删除，避免不可逆数据丢失；
应用层会停止创建并隐藏这类旧分组。
"""
from __future__ import annotations

from alembic import op
import sqlalchemy as sa


revision = "0031"
down_revision = "0030"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "candidates", sa.Column("applied_job_id", sa.String(36), nullable=True)
    )
    op.create_index(
        "ix_candidates_applied_job_id", "candidates", ["applied_job_id"]
    )
    op.create_foreign_key(
        "fk_candidates_applied_job_id_jobs",
        "candidates",
        "jobs",
        ["applied_job_id"],
        ["id"],
        ondelete="SET NULL",
    )

    op.add_column(
        "resumes", sa.Column("applied_job_id", sa.String(36), nullable=True)
    )
    op.create_index("ix_resumes_applied_job_id", "resumes", ["applied_job_id"])
    op.create_foreign_key(
        "fk_resumes_applied_job_id_jobs",
        "resumes",
        "jobs",
        ["applied_job_id"],
        ["id"],
        ondelete="SET NULL",
    )

    # 先汇总候选人与简历中的岗位名。已有同组织岗位或租户共享岗位时直接复用；
    # 只有岗位名而没有 JD 的历史数据创建 paused + draft 岗位，等待 HR 补充。
    op.execute(
        """
        WITH title_sources AS (
            SELECT c.tenant_id,
                   c.org_unit_id,
                   btrim(c.job_title) AS title,
                   c.created_at AS seen_at
            FROM candidates c
            WHERE c.job_title IS NOT NULL AND btrim(c.job_title) <> ''
            UNION ALL
            SELECT r.tenant_id,
                   c.org_unit_id,
                   btrim(r.job_title) AS title,
                   r.created_at AS seen_at
            FROM resumes r
            JOIN candidates c ON c.id = r.candidate_id
            WHERE r.job_title IS NOT NULL AND btrim(r.job_title) <> ''
        ), distinct_titles AS (
            SELECT DISTINCT ON (
                tenant_id,
                COALESCE(org_unit_id, ''),
                lower(title)
            ) tenant_id, org_unit_id, title
            FROM title_sources
            ORDER BY tenant_id,
                     COALESCE(org_unit_id, ''),
                     lower(title),
                     seen_at ASC
        ), missing_titles AS (
            SELECT d.*
            FROM distinct_titles d
            WHERE NOT EXISTS (
                SELECT 1
                FROM jobs j
                WHERE j.tenant_id = d.tenant_id
                  AND lower(btrim(j.title)) = lower(d.title)
                  AND (
                      j.org_unit_id = d.org_unit_id
                      OR j.org_unit_id IS NULL
                  )
            )
        )
        INSERT INTO jobs (
            id, tenant_id, org_unit_id, title, level, status,
            description, skills, created_by, publish_status, current_version
        )
        SELECT
            substr(md5(
                tenant_id || ':' || COALESCE(org_unit_id, 'shared') || ':' || lower(title)
            ), 1, 8) || '-' ||
            substr(md5(
                tenant_id || ':' || COALESCE(org_unit_id, 'shared') || ':' || lower(title)
            ), 9, 4) || '-' ||
            substr(md5(
                tenant_id || ':' || COALESCE(org_unit_id, 'shared') || ':' || lower(title)
            ), 13, 4) || '-' ||
            substr(md5(
                tenant_id || ':' || COALESCE(org_unit_id, 'shared') || ':' || lower(title)
            ), 17, 4) || '-' ||
            substr(md5(
                tenant_id || ':' || COALESCE(org_unit_id, 'shared') || ':' || lower(title)
            ), 21, 12),
            tenant_id,
            org_unit_id,
            title,
            'intermediate',
            'paused',
            '',
            '[]'::json,
            NULL,
            'draft',
            1
        FROM missing_titles
        """
    )

    # 为迁移自动创建的岗位补首版快照，使其与岗位详情的版本治理保持一致。
    op.execute(
        """
        INSERT INTO job_versions (
            id, tenant_id, job_id, version_no, change_kind, change_note,
            title, level, description, skills, competency_model,
            publish_status, author_id, author_email
        )
        SELECT
            substr(md5('version:' || j.id), 1, 8) || '-' ||
            substr(md5('version:' || j.id), 9, 4) || '-' ||
            substr(md5('version:' || j.id), 13, 4) || '-' ||
            substr(md5('version:' || j.id), 17, 4) || '-' ||
            substr(md5('version:' || j.id), 21, 12),
            j.tenant_id,
            j.id,
            1,
            'auto_create_from_resume',
            '根据历史简历岗位自动创建，岗位信息待完善',
            j.title,
            j.level,
            j.description,
            j.skills,
            NULL,
            j.publish_status,
            'system',
            '系统迁移'
        FROM jobs j
        WHERE j.publish_status = 'draft'
          AND j.status = 'paused'
          AND j.description = ''
          -- 仅匹配本迁移按岗位自然键生成的确定性 ID，避免误给历史草稿岗位补快照。
          -- 这样岗位只出现在某一份简历、候选人主档 job_title 为空时也不会漏掉。
          AND j.id = (
              substr(md5(
                  j.tenant_id || ':' || COALESCE(j.org_unit_id, 'shared') || ':' || lower(btrim(j.title))
              ), 1, 8) || '-' ||
              substr(md5(
                  j.tenant_id || ':' || COALESCE(j.org_unit_id, 'shared') || ':' || lower(btrim(j.title))
              ), 9, 4) || '-' ||
              substr(md5(
                  j.tenant_id || ':' || COALESCE(j.org_unit_id, 'shared') || ':' || lower(btrim(j.title))
              ), 13, 4) || '-' ||
              substr(md5(
                  j.tenant_id || ':' || COALESCE(j.org_unit_id, 'shared') || ':' || lower(btrim(j.title))
              ), 17, 4) || '-' ||
              substr(md5(
                  j.tenant_id || ':' || COALESCE(j.org_unit_id, 'shared') || ':' || lower(btrim(j.title))
              ), 21, 12)
          )
          AND NOT EXISTS (
              SELECT 1 FROM job_versions v WHERE v.job_id = j.id
          )
        """
    )

    op.execute(
        """
        UPDATE candidates c
        SET applied_job_id = (
            SELECT j.id
            FROM jobs j
            WHERE j.tenant_id = c.tenant_id
              AND lower(btrim(j.title)) = lower(btrim(c.job_title))
              AND (j.org_unit_id = c.org_unit_id OR j.org_unit_id IS NULL)
            ORDER BY CASE WHEN j.org_unit_id = c.org_unit_id THEN 0 ELSE 1 END,
                     j.created_at ASC,
                     j.id ASC
            LIMIT 1
        )
        WHERE c.job_title IS NOT NULL AND btrim(c.job_title) <> ''
        """
    )
    op.execute(
        """
        UPDATE resumes r
        SET applied_job_id = (
            SELECT j.id
            FROM candidates c
            JOIN jobs j ON j.tenant_id = r.tenant_id
            WHERE c.id = r.candidate_id
              AND lower(btrim(j.title)) = lower(btrim(r.job_title))
              AND (j.org_unit_id = c.org_unit_id OR j.org_unit_id IS NULL)
            ORDER BY CASE WHEN j.org_unit_id = c.org_unit_id THEN 0 ELSE 1 END,
                     j.created_at ASC,
                     j.id ASC
            LIMIT 1
        )
        WHERE r.job_title IS NOT NULL AND btrim(r.job_title) <> ''
        """
    )


def downgrade() -> None:
    # 自动创建的岗位可能已被 HR 补充或产生业务关联，降级时不删除岗位数据。
    op.drop_constraint(
        "fk_resumes_applied_job_id_jobs", "resumes", type_="foreignkey"
    )
    op.drop_index("ix_resumes_applied_job_id", table_name="resumes")
    op.drop_column("resumes", "applied_job_id")

    op.drop_constraint(
        "fk_candidates_applied_job_id_jobs", "candidates", type_="foreignkey"
    )
    op.drop_index("ix_candidates_applied_job_id", table_name="candidates")
    op.drop_column("candidates", "applied_job_id")
