"""面试邀请与 Offer 邮件模板的受控渲染。"""
from __future__ import annotations

import html
import re
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.domain.models import EmailTemplate

_TEMPLATE_KINDS = ("interview_invite", "interview_schedule", "offer")
_VARIABLE_RE = re.compile(r"{{\s*([a-z_][a-z0-9_]*)\s*}}")

_ALLOWED_VARIABLES: dict[str, tuple[str, ...]] = {
    "interview_invite": (
        "candidate_name",
        "job_title",
        "invite_url",
        "expires_at",
        "question_count",
        "interview_mode",
        "interview_details",
        "sender_name",
    ),
    "interview_schedule": (
        "candidate_name",
        "job_title",
        "interview_stage",
        "start_time",
        "end_time",
        "location",
        "meeting_url",
        "sender_name",
    ),
    "offer": (
        "candidate_name",
        "job_title",
        "salary",
        "start_date",
        "work_location",
        "probation",
        "response_url",
        "expires_at",
        "sender_name",
        "note",
    ),
}

_DEFAULTS: dict[str, dict[str, str]] = {
    "interview_invite": {
        "subject_template": "[面试邀请] {{job_title}}",
        "text_template": (
            "{{candidate_name}} 您好：\n\n"
            "感谢你投递「{{job_title}}」岗位。我们邀请你参加{{interview_mode}}。\n"
            "{{interview_details}}\n"
            "题目数量：{{question_count}}，请在 {{expires_at}} 前完成。\n\n"
            "面试链接：\n{{invite_url}}\n\n"
            "如有疑问，请回复本邮件联系 HR。\n\n— {{sender_name}}\n"
        ),
        "html_template": (
            "<div style='font-family:-apple-system,BlinkMacSystemFont,Segoe UI,sans-serif;"
            "color:#0F1115;line-height:1.7;max-width:600px'>"
            "<p>{{candidate_name}} 您好：</p>"
            "<p>感谢你投递「<b>{{job_title}}</b>」岗位。我们邀请你参加"
            "{{interview_mode}}。</p><p>{{interview_details}}</p>"
            "<p>题目数量：<b>{{question_count}}</b>，请在 <b>{{expires_at}}</b> 前完成。</p>"
            "<p><a href='{{invite_url}}' style='display:inline-block;background:#0F1115;"
            "color:#fff;padding:10px 20px;border-radius:8px;text-decoration:none'>开始面试</a></p>"
            "<p style='color:#6B7280;font-size:12px'>如果按钮无法点击，请复制："
            "<br><span style='word-break:break-all'>{{invite_url}}</span></p>"
            "<p>如有疑问，请回复本邮件联系 HR。</p>"
            "<p style='color:#6B7280;font-size:12px'>— {{sender_name}}</p></div>"
        ),
    },
    "interview_schedule": {
        "subject_template": "[面试邀约] {{job_title}} - {{interview_stage}}",
        "text_template": (
            "{{candidate_name}} 您好：\n\n"
            "我们邀请你参加「{{job_title}}」岗位的{{interview_stage}}。\n"
            "开始时间：{{start_time}}\n结束时间：{{end_time}}\n"
            "地点：{{location}}\n会议链接：{{meeting_url}}\n\n"
            "如需调整时间，请回复本邮件联系 HR。\n\n— {{sender_name}}\n"
        ),
        "html_template": (
            "<div style='font-family:-apple-system,BlinkMacSystemFont,Segoe UI,sans-serif;"
            "color:#0F1115;line-height:1.7;max-width:600px'><p>{{candidate_name}} 您好：</p>"
            "<p>我们邀请你参加「<b>{{job_title}}</b>」岗位的{{interview_stage}}。</p>"
            "<p>开始时间：{{start_time}}<br>结束时间：{{end_time}}<br>"
            "地点：{{location}}<br>会议链接：{{meeting_url}}</p>"
            "<p>如需调整时间，请回复本邮件联系 HR。</p>"
            "<p style='color:#6B7280;font-size:12px'>— {{sender_name}}</p></div>"
        ),
    },
    "offer": {
        "subject_template": "[录用通知] {{job_title}}",
        "text_template": (
            "{{candidate_name}} 您好：\n\n"
            "我们诚挚邀请你加入，担任「{{job_title}}」。\n"
            "薪酬：{{salary}}\n入职日期：{{start_date}}\n工作地点：{{work_location}}\n"
            "试用期：{{probation}}\n\n{{note}}\n\n"
            "请在 {{expires_at}} 前通过以下链接查看 Offer 并接受或拒绝：\n"
            "{{response_url}}\n\n— {{sender_name}}\n"
        ),
        "html_template": (
            "<div style='font-family:-apple-system,BlinkMacSystemFont,Segoe UI,sans-serif;"
            "color:#0F1115;line-height:1.7;max-width:600px'>"
            "<p>{{candidate_name}} 您好：</p><p>我们诚挚邀请你加入，担任「<b>{{job_title}}</b>」。</p>"
            "<table style='border-collapse:collapse'><tr><td>薪酬</td><td>{{salary}}</td></tr>"
            "<tr><td>入职日期</td><td>{{start_date}}</td></tr>"
            "<tr><td>工作地点</td><td>{{work_location}}</td></tr>"
            "<tr><td>试用期</td><td>{{probation}}</td></tr></table>"
            "<p>{{note}}</p><p>请在 <b>{{expires_at}}</b> 前确认：</p>"
            "<p><a href='{{response_url}}' style='display:inline-block;background:#0F1115;"
            "color:#fff;padding:10px 20px;border-radius:8px;text-decoration:none'>查看 Offer</a></p>"
            "<p style='color:#6B7280;font-size:12px'>— {{sender_name}}</p></div>"
        ),
    },
}


@dataclass(frozen=True)
class RenderedEmail:
    subject: str
    text: str
    html: str | None


def template_kinds() -> tuple[str, ...]:
    return _TEMPLATE_KINDS


def allowed_variables(kind: str) -> tuple[str, ...]:
    _ensure_kind(kind)
    return _ALLOWED_VARIABLES[kind]


def default_template(kind: str) -> dict[str, str]:
    _ensure_kind(kind)
    return dict(_DEFAULTS[kind])


def get_template(db: Session, tenant_id: str, kind: str) -> EmailTemplate | None:
    _ensure_kind(kind)
    return db.scalars(
        select(EmailTemplate).where(
            EmailTemplate.tenant_id == tenant_id,
            EmailTemplate.kind == kind,
        )
    ).first()


def validate_template(kind: str, subject: str, text: str, html_text: str | None) -> None:
    _ensure_kind(kind)
    if not subject.strip():
        raise ValueError("邮件主题不能为空")
    if not text.strip():
        raise ValueError("邮件纯文本正文不能为空")
    allowed = set(_ALLOWED_VARIABLES[kind])
    used = set()
    for content in (subject, text, html_text or ""):
        used.update(_VARIABLE_RE.findall(content))
        leftover = _VARIABLE_RE.sub("", content)
        if "{{" in leftover or "}}" in leftover:
            raise ValueError("模板变量格式错误，请使用 {{variable}}")
    unknown = sorted(used - allowed)
    if unknown:
        raise ValueError(f"模板包含不支持的变量：{'、'.join(unknown)}")


def render_template(
    db: Session,
    tenant_id: str,
    kind: str,
    values: dict[str, object],
) -> RenderedEmail:
    row = get_template(db, tenant_id, kind)
    source = (
        {
            "subject_template": row.subject_template,
            "text_template": row.text_template,
            "html_template": row.html_template,
        }
        if row
        else default_template(kind)
    )
    validate_template(
        kind,
        source["subject_template"],
        source["text_template"],
        source.get("html_template"),
    )
    plain_values = {key: str(values.get(key) or "—") for key in _ALLOWED_VARIABLES[kind]}
    html_values = {key: html.escape(value, quote=True) for key, value in plain_values.items()}
    return RenderedEmail(
        subject=_render(source["subject_template"], plain_values),
        text=_render(source["text_template"], plain_values),
        html=_render(source["html_template"], html_values)
        if source.get("html_template")
        else None,
    )


def _render(template: str, values: dict[str, str]) -> str:
    return _VARIABLE_RE.sub(lambda match: values[match.group(1)], template)


def _ensure_kind(kind: str) -> None:
    if kind not in _TEMPLATE_KINDS:
        raise ValueError(f"不支持的邮件模板类型：{kind}")
