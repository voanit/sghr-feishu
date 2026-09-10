"""candidates/resumes 结构化档案字段(姓名拆分 + 岗位/城市/薪资/年限)

Revision ID: 0029
Revises: 0028
Create Date: 2026-09-09

背景:candidates.name 历史上承载「【岗位 城市 薪资】姓名 年限」复合串,
UI 只能靠前端正则勉强清洗。本迁移把字段拆开:
- candidates 加 job_title / city / salary / work_years,name 重写为干净人名
- resumes 加同名字段 + person_name(每份简历保留自己的画像,候选人行取最近一份)
- 迁移内直接用 SQL 回填历史行(与 app.services.resume_parser.parse_filename_meta 同规则)

回填规则(同解析器):
- 【】内第 1 段 = 岗位,第 2 段 = 城市,其余用 - 连回薪资(30 50K → 30-50K)
- 【】后第 1 段 = 人名,末尾年限表达(5年 / 一年以内)归入 work_years
- 无【】的行:person_name 取文件名去扩展名后的第一段,其余留空
"""
from __future__ import annotations

from alembic import op
import sqlalchemy as sa


revision = "0029"
down_revision = "0028"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # ---- 加列(全部可空,历史行由下面 SQL 回填)----
    op.add_column("candidates", sa.Column("job_title", sa.String(128), nullable=True))
    op.add_column("candidates", sa.Column("city", sa.String(64), nullable=True))
    op.add_column("candidates", sa.Column("salary", sa.String(64), nullable=True))
    op.add_column("candidates", sa.Column("work_years", sa.String(32), nullable=True))

    op.add_column("resumes", sa.Column("job_title", sa.String(128), nullable=True))
    op.add_column("resumes", sa.Column("city", sa.String(64), nullable=True))
    op.add_column("resumes", sa.Column("salary", sa.String(64), nullable=True))
    op.add_column("resumes", sa.Column("work_years", sa.String(32), nullable=True))
    op.add_column("resumes", sa.Column("person_name", sa.String(128), nullable=True))

    # ---- 回填 resumes(文件名 → 元数据)----
    # 真实文件名分隔符有空格与下划线两种,统一归一为空格再拆。
    # 有【】的文件名:拆岗位/城市/薪资/人名/年限;无【】的:仅 person_name
    op.execute(
        """
        UPDATE resumes SET
            job_title   = split_part(bracket, ' ', 1),
            city        = CASE WHEN array_length(string_to_array(bracket, ' '), 1) > 1
                               THEN split_part(bracket, ' ', 2) END,
            salary      = CASE WHEN array_length(string_to_array(bracket, ' '), 1) > 2
                               THEN array_to_string(
                                        (SELECT array_agg(t) FROM unnest(
                                             string_to_array(bracket, ' ')
                                         ) WITH ORDINALITY AS u(t, ord)
                                         WHERE ord > 2), '-')
                          END,
            person_name = split_part(after_bracket, ' ', 1),
            work_years  = CASE
                              WHEN after_bracket ~ '(一年[以内以上]?|[0-9]+([~-到][0-9]+)?年?)$'
                              THEN substring(after_bracket from '(一年[以内以上]?|[0-9]+([~-到][0-9]+)?年?)$')
                          END
        FROM (
            SELECT id,
                   -- 【】内:下划线/横线归一为空格,避免「python高级开发工程师_北京_30-50K」整段进岗位
                   replace(replace(substring(file_name FROM '【([^】]+)】'), '_', ' '), '-', ' ') AS bracket,
                   -- 【】后:下划线归一为空格,便于拆人名/年限
                   btrim(replace(replace(split_part(split_part(file_name, '】', 2), '.', 1), '_', ' '), '-', ' ')) AS after_bracket
            FROM resumes
            WHERE file_name LIKE '%【%'
        ) src
        WHERE resumes.id = src.id
        """
    )
    op.execute(
        """
        UPDATE resumes SET person_name = split_part(btrim(regexp_replace(
            regexp_replace(split_part(file_name, '.', 1), '(简历|Resume|resume|CV|cv)$', ''),
            '[_-]', ' ', 'g')), ' ', 1)
        WHERE file_name NOT LIKE '%【%' AND person_name IS NULL
        """
    )

    # ---- 回填 candidates(取每名候选人「最近一份」简历的画像;name 改干净人名)----
    op.execute(
        """
        UPDATE candidates c SET
            name       = COALESCE(latest.person_name, c.name),
            job_title  = latest.job_title,
            city       = latest.city,
            salary     = latest.salary,
            work_years = latest.work_years
        FROM (
            SELECT DISTINCT ON (candidate_id)
                   candidate_id, job_title, city, salary, work_years, person_name
            FROM resumes
            WHERE candidate_id IS NOT NULL
            ORDER BY candidate_id, created_at DESC, id DESC
        ) latest
        WHERE c.id = latest.candidate_id
        """
    )
    # 没有简历的候选人(理论不存在,防御):name 里的【】前缀剥掉
    op.execute(
        """
        UPDATE candidates SET name = btrim(split_part(name, '】', 2))
        WHERE name LIKE '%【%' AND id NOT IN (SELECT DISTINCT candidate_id FROM resumes)
        """
    )


def downgrade() -> None:
    op.drop_column("resumes", "person_name")
    op.drop_column("resumes", "work_years")
    op.drop_column("resumes", "salary")
    op.drop_column("resumes", "city")
    op.drop_column("resumes", "job_title")
    op.drop_column("candidates", "work_years")
    op.drop_column("candidates", "salary")
    op.drop_column("candidates", "city")
    op.drop_column("candidates", "job_title")
