"""面试邀请与 Offer 邮件模板的受控渲染。"""
from __future__ import annotations

import html
import re
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.domain.models import EmailTemplate, User

_INTERVIEW_SCHEDULE_KINDS = {
    "initial": "interview_schedule_initial",
    "second": "interview_schedule_second",
    "final": "interview_schedule_final",
}
_TEMPLATE_KINDS = (
    "interview_invite",
    "interview_schedule",
    *_INTERVIEW_SCHEDULE_KINDS.values(),
    "interview_schedule_offline",
    "offer",
    "offer_social",
    "offer_fresh_graduate",
    "offer_intern",
)
_VARIABLE_RE = re.compile(r"{{\s*([a-z_][a-z0-9_]*)\s*}}")

_SCHEDULE_VARIABLES = (
    "candidate_name",
    "job_title",
    "interview_stage",
    "start_time",
    "end_time",
    "location",
    "meeting_url",
    "meeting_no",
    "duration",
    "interview_method",
    "interviewer_title",
    "sender_name",
    "contact_name",
    "contact_phone",
)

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
        "contact_name",
        "contact_phone",
    ),
    "interview_schedule": _SCHEDULE_VARIABLES,
    "interview_schedule_initial": _SCHEDULE_VARIABLES,
    "interview_schedule_second": _SCHEDULE_VARIABLES,
    "interview_schedule_final": _SCHEDULE_VARIABLES,
    "interview_schedule_offline": _SCHEDULE_VARIABLES,
    "offer": (
        "candidate_name", "job_title", "salary", "start_date", "start_date_cn",
        "issue_date", "work_location", "probation", "response_url", "expires_at",
        "sender_name", "note", "contact_name", "contact_phone",
    ),
    "offer_social": (
        "candidate_name",
        "job_title",
        "salary",
        "start_date",
        "start_date_cn",
        "issue_date",
        "work_location",
        "probation",
        "response_url",
        "expires_at",
        "sender_name",
        "note",
        "contact_name",
        "contact_phone",
    ),
    "offer_fresh_graduate": (
        "candidate_name", "job_title", "salary", "start_date", "start_date_cn",
        "issue_date", "work_location", "probation", "response_url", "expires_at",
        "sender_name", "note", "contact_name", "contact_phone",
    ),
    "offer_intern": (
        "candidate_name", "job_title", "salary", "start_date", "start_date_cn",
        "issue_date", "work_location", "probation", "response_url", "expires_at",
        "sender_name", "note", "contact_name", "contact_phone",
    ),
}

_COMPANY_INTRO_TEXT = (
    "公司介绍\n"
    "官网链接：https://www.shiguangshufang.com\n"
    "拾光文化是云鹏之道集团重点布局的子公司，早在“双减”政策前成功转型，并获得"
    "真格基金500万美金投资。拾光伴学创建于2020年，投资者及核心创始团队来自前新东方"
    "及纽交所上市教育机构，企业拥有一支由中学资深教师及人工智能专家组成的研发队伍。"
    "拾光开创了“智能学习产品+人性化服务”的智能自习室新模式。经过近三年的多次迭代升级，"
    "拾光伴学已帮助全国近2000家机构实现合规转型，并成功升级拓展到初高中刚需市场，"
    "助力数万名学子在更舒心的场所更高效地自主学习。秉承育人初心，不恋教培过往，"
    "拾光伴学在近千家合作伙伴的共同实践中，真正跑通了智能化自主学习的全新模式。"
    "携手拾光，机构将实现顺利转型、合规持续发展。"
)

_COMPANY_INTRO_HTML = (
    "<h3 style='font-size:16px;margin:24px 0 8px'>公司介绍</h3>"
    "<p>官网链接：<a href='https://www.shiguangshufang.com'>"
    "https://www.shiguangshufang.com</a></p>"
    "<p>拾光文化是云鹏之道集团重点布局的子公司，早在“双减”政策前成功转型，并获得"
    "真格基金500万美金投资。拾光伴学创建于2020年，投资者及核心创始团队来自前新东方"
    "及纽交所上市教育机构，企业拥有一支由中学资深教师及人工智能专家组成的研发队伍。"
    "拾光开创了“智能学习产品+人性化服务”的智能自习室新模式。经过近三年的多次迭代升级，"
    "拾光伴学已帮助全国近2000家机构实现合规转型，并成功升级拓展到初高中刚需市场，"
    "助力数万名学子在更舒心的场所更高效地自主学习。秉承育人初心，不恋教培过往，"
    "拾光伴学在近千家合作伙伴的共同实践中，真正跑通了智能化自主学习的全新模式。"
    "携手拾光，机构将实现顺利转型、合规持续发展。</p>"
)

_DEFAULTS: dict[str, dict[str, str]] = {
    "interview_invite": {
        "subject_template": "线上版-AI面试邀请 -拾光伴学-{{candidate_name}}",
        "text_template": (
            "您好{{candidate_name}}：\n\n"
            "我们诚挚邀请您参与拾光伴学的{{interview_mode}}。\n\n"
            "面试信息\n"
            "- 面试岗位：{{job_title}}\n"
            "- 面试方式：线上\n"
            "- 面试内容：{{interview_details}}\n"
            "- 题目数量：{{question_count}}\n"
            "- 完成期限：{{expires_at}}\n"
            "- 面试链接：{{invite_url}}\n\n"
            + _COMPANY_INTRO_TEXT
            + "\n\n温馨提示\n请在截止时间前完成面试，并确保网络和设备状态正常。"
            "如有疑问请及时联系。\n"
            "联系人：{{contact_name}}\n联系电话：{{contact_phone}}\n\n"
            "期待您的参与！\n\n{{sender_name}}\n"
        ),
        "html_template": (
            "<div style='font-family:-apple-system,BlinkMacSystemFont,Segoe UI,sans-serif;"
            "color:#0F1115;line-height:1.75;max-width:680px;font-size:15px'>"
            "<p>您好{{candidate_name}}：</p>"
            "<p>我们诚挚邀请您参与拾光伴学的{{interview_mode}}。</p>"
            "<h3 style='font-size:16px;margin:24px 0 8px'>面试信息</h3>"
            "<p>面试岗位：{{job_title}}<br>面试方式：线上<br>"
            "面试内容：{{interview_details}}<br>题目数量：{{question_count}}<br>"
            "完成期限：{{expires_at}}</p>"
            "<p><a href='{{invite_url}}' style='display:inline-block;background:#0F1115;"
            "color:#fff;padding:10px 20px;border-radius:6px;text-decoration:none'>开始面试</a></p>"
            "<p style='color:#6B7280;font-size:13px'>如果按钮无法点击，请复制："
            "<br><span style='word-break:break-all'>{{invite_url}}</span></p>"
            + _COMPANY_INTRO_HTML
            + "<h3 style='font-size:16px;margin:24px 0 8px'>温馨提示</h3>"
            "<p>请在截止时间前完成面试，并确保网络和设备状态正常。如有疑问请及时联系。</p>"
            "<p>联系人：{{contact_name}}<br>联系电话：{{contact_phone}}</p>"
            "<p>期待您的参与！</p><p style='color:#6B7280'>{{sender_name}}</p></div>"
        ),
    },
    "interview_schedule": {
        "subject_template": "线上版-面试邀请 -拾光伴学-{{candidate_name}}",
        "text_template": (
            "您好{{candidate_name}}：\n\n"
            "我们诚挚邀请您参与拾光伴学的进一步沟通交流。\n\n"
            "面试信息\n"
            "- 面试时间：{{start_time}}\n"
            "- 面试方式：{{interview_method}}\n"
            "- 会议链接：{{meeting_url}}\n"
            "- 会议号：{{meeting_no}}\n"
            "- 预计时长：{{duration}}\n"
            "- 面试官岗位：{{interviewer_title}}\n"
            "- 面试轮次：{{interview_stage}}\n"
            "- 面试地点：{{location}}\n\n"
            + _COMPANY_INTRO_TEXT
            + "\n\n温馨提示\n请提前3分钟上线，调试网络、摄像头和麦克风，保持环境安静。"
            "如有项目作品，可以提前准备展示。\n\n如时间冲突请及时告知。\n"
            "联系人：{{contact_name}}\n联系电话：{{contact_phone}}\n\n"
            "期待线上交流！\n\n{{sender_name}}\n"
        ),
        "html_template": (
            "<div style='font-family:-apple-system,BlinkMacSystemFont,Segoe UI,sans-serif;"
            "color:#0F1115;line-height:1.75;max-width:680px;font-size:15px'>"
            "<p>您好{{candidate_name}}：</p>"
            "<p>我们诚挚邀请您参与拾光伴学的进一步沟通交流。</p>"
            "<h3 style='font-size:16px;margin:24px 0 8px'>面试信息</h3>"
            "<p>面试时间：{{start_time}}<br>面试方式：{{interview_method}}<br>"
            "会议链接：<a href='{{meeting_url}}'>{{meeting_url}}</a><br>"
            "会议号：{{meeting_no}}<br>预计时长：{{duration}}<br>"
            "面试官岗位：{{interviewer_title}}<br>面试轮次：{{interview_stage}}<br>"
            "面试地点：{{location}}</p>"
            + _COMPANY_INTRO_HTML
            + "<h3 style='font-size:16px;margin:24px 0 8px'>温馨提示</h3>"
            "<p>请提前3分钟上线，调试网络、摄像头和麦克风，保持环境安静。"
            "如有项目作品，可以提前准备展示。</p><p>如时间冲突请及时告知。</p>"
            "<p>联系人：{{contact_name}}<br>联系电话：{{contact_phone}}</p>"
            "<p>期待线上交流！</p><p style='color:#6B7280'>{{sender_name}}</p></div>"
        ),
    },
    "interview_schedule_offline": {
        "subject_template": "线下版-面试邀请 -拾光伴学-{{candidate_name}}",
        "text_template": (
            "您好{{candidate_name}}：\n\n"
            "我们诚挚邀请您参与拾光伴学的进一步沟通交流。\n\n"
            "面试信息\n"
            "面试时间：{{start_time}}\n面试方式：线下\n预计时长：{{duration}}\n"
            "面试轮次：{{interview_stage}}\n面试地点：{{location}}\n\n"
            + _COMPANY_INTRO_TEXT
            + "\n\n如时间冲突请及时告知。\n\n"
            "联系人：曹梦莹\n联系电话：18911354053\n\n期待线下交流！\n"
        ),
        "html_template": (
            "<div style='font-family:-apple-system,BlinkMacSystemFont,Segoe UI,sans-serif;"
            "color:#0F1115;line-height:1.75;max-width:680px;font-size:15px'>"
            "<p>您好{{candidate_name}}：</p>"
            "<p>我们诚挚邀请您参与拾光伴学的进一步沟通交流。</p>"
            "<h3 style='font-size:16px;margin:24px 0 8px'>面试信息</h3>"
            "<p>面试时间：{{start_time}}<br>面试方式：线下<br>预计时长：{{duration}}<br>"
            "面试轮次：{{interview_stage}}<br>面试地点：{{location}}</p>"
            + _COMPANY_INTRO_HTML
            + "<p>如时间冲突请及时告知。</p>"
            "<p>联系人：曹梦莹<br>联系电话：18911354053</p>"
            "<p>期待线下交流！</p></div>"
        ),
    },
    "offer_social": {
        "subject_template": "拾光伴学-录用通知书",
        "text_template": (
            "{{candidate_name}}老师，您好：\n\n"
            "欢迎您加入北京拾光书房文化传媒有限公司，期待您有一段美好的职业旅程！\n"
            "请您确认预计入职时间 {{start_date_cn}}，详细阅读附件【员工聘用通知书】，并准备相关入职材料。\n"
            "入职当天，请携带相关入职资料。\n\n"
            "如果对【员工聘用通知书】及入职时间没有异议，请邮件回复确认。\n\n"
            "公司地址：{{work_location}}\n\n"
            "入职安排：{{start_date_cn}}9：00，到达约定地点办理入职"
            "（若入职另有约定，如远程办理等，按约定执行）\n\n"
            "报到所需证件：\n"
            "身份证（原件及复印件 1 张）；\n"
            "学历学位证书、资格证明、获奖证明等原件及复印件（原件及复印件 1 张）；\n"
            "学信网证明（复印件 1 张）；\n"
            "招商银行储蓄卡（原件及复印件 1 张）；\n"
            "上一家公司的离职证明原件；\n"
            "体检报告，即 3 个月以内由市级以上医院或体检中心提供的体检合格证明"
            "（验血、验尿、胸透、心电图）；\n\n"
            "温馨提示：\n"
            "如入职时间需要调整，请至少在约定日期前1天与我们联系；\n"
            "公司实行薪资保密制度，请勿向他人透露您的薪资情况。\n\n"
            "北京拾光书房文化传媒有限公司 人力资源部\n\n{{issue_date}}\n"
        ),
        "html_template": (
            "<div style='font-family:-apple-system,BlinkMacSystemFont,Segoe UI,sans-serif;"
            "color:#0F1115;line-height:1.75;max-width:680px;font-size:15px'>"
            "<p>{{candidate_name}}老师，您好：</p>"
            "<p>欢迎您加入北京拾光书房文化传媒有限公司，期待您有一段美好的职业旅程！<br>"
            "请您确认预计入职时间 {{start_date_cn}}，详细阅读附件【员工聘用通知书】，并准备相关入职材料。<br>"
            "入职当天，请携带相关入职资料。</p>"
            "<p>如果对【员工聘用通知书】及入职时间没有异议，请邮件回复确认。</p>"
            "<p>公司地址：{{work_location}}</p>"
            "<p>入职安排：{{start_date_cn}}9：00，到达约定地点办理入职"
            "（若入职另有约定，如远程办理等，按约定执行）</p>"
            "<h3 style='font-size:16px;margin:24px 0 8px'>报到所需证件：</h3>"
            "<ol style='padding-left:24px'>"
            "<li>身份证（原件及复印件 1 张）；</li>"
            "<li>学历学位证书、资格证明、获奖证明等原件及复印件（原件及复印件 1 张）；</li>"
            "<li>学信网证明（复印件 1 张）；</li>"
            "<li>招商银行储蓄卡（原件及复印件 1 张）；</li>"
            "<li>上一家公司的离职证明原件；</li>"
            "<li>体检报告，即 3 个月以内由市级以上医院或体检中心提供的体检合格证明"
            "（验血、验尿、胸透、心电图）；</li></ol>"
            "<h3 style='font-size:16px;margin:24px 0 8px'>温馨提示：</h3>"
            "<ol style='padding-left:24px'>"
            "<li>如入职时间需要调整，请至少在约定日期前1天与我们联系；</li>"
            "<li>公司实行薪资保密制度，请勿向他人透露您的薪资情况。</li></ol>"
            "<p>北京拾光书房文化传媒有限公司 人力资源部</p><p>{{issue_date}}</p></div>"
        ),
    },
    "offer_fresh_graduate": {
        "subject_template": "拾光伴学-录用通知书",
        "text_template": (
            "{{candidate_name}}老师，您好：\n\n"
            "欢迎您加入北京拾光书房文化传媒有限公司，期待您有一段美好的职业旅程！\n"
            "请您确认预计入职时间 {{start_date_cn}}，详细阅读附件【员工聘用通知书】，并准备相关入职材料。\n"
            "入职当天，请携带相关入职资料。\n\n"
            "如果对【员工聘用通知书】及入职时间没有异议，请邮件回复确认。\n\n"
            "公司地址：{{work_location}}\n\n"
            "入职安排：{{start_date_cn}}9：00，到达约定地点办理入职"
            "（若入职另有约定，如远程办理等，按约定执行）\n\n"
            "报到所需证件：\n"
            "身份证（原件及复印件 1 张）；\n"
            "学历学位证书、资格证明、获奖证明等原件及复印件（原件及复印件 1 张）；\n"
            "学信网证明（复印件 1 张）；\n"
            "招商银行储蓄卡（原件及复印件 1 张）；\n\n"
            "温馨提示：\n"
            "如入职时间需要调整，请至少在约定日期前1天与我们联系；\n"
            "公司实行薪资保密制度，请勿向他人透露您的薪资情况。\n\n"
            "北京拾光书房文化传媒有限公司 人力资源部\n\n{{issue_date}}\n"
        ),
        "html_template": (
            "<div style='font-family:-apple-system,BlinkMacSystemFont,Segoe UI,sans-serif;"
            "color:#0F1115;line-height:1.75;max-width:680px;font-size:15px'>"
            "<p>{{candidate_name}}老师，您好：</p>"
            "<p>欢迎您加入北京拾光书房文化传媒有限公司，期待您有一段美好的职业旅程！<br>"
            "请您确认预计入职时间 {{start_date_cn}}，详细阅读附件【员工聘用通知书】，并准备相关入职材料。<br>"
            "入职当天，请携带相关入职资料。</p>"
            "<p>如果对【员工聘用通知书】及入职时间没有异议，请邮件回复确认。</p>"
            "<p>公司地址：{{work_location}}</p>"
            "<p>入职安排：{{start_date_cn}}9：00，到达约定地点办理入职"
            "（若入职另有约定，如远程办理等，按约定执行）</p>"
            "<h3 style='font-size:16px;margin:24px 0 8px'>报到所需证件：</h3>"
            "<ol style='padding-left:24px'>"
            "<li>身份证（原件及复印件 1 张）；</li>"
            "<li>学历学位证书、资格证明、获奖证明等原件及复印件（原件及复印件 1 张）；</li>"
            "<li>学信网证明（复印件 1 张）；</li>"
            "<li>招商银行储蓄卡（原件及复印件 1 张）；</li></ol>"
            "<h3 style='font-size:16px;margin:24px 0 8px'>温馨提示：</h3>"
            "<ol style='padding-left:24px'>"
            "<li>如入职时间需要调整，请至少在约定日期前1天与我们联系；</li>"
            "<li>公司实行薪资保密制度，请勿向他人透露您的薪资情况。</li></ol>"
            "<p>北京拾光书房文化传媒有限公司 人力资源部</p><p>{{issue_date}}</p></div>"
        ),
    },
    "offer_intern": {
        "subject_template": "拾光伴学-录用通知书",
        "text_template": (
            "{{candidate_name}}您好：\n\n"
            "欢迎您加入北京拾光书房文化传媒有限公司，期待您有一段美好的职业旅程！\n"
            "请您确认入职时间{{start_date_cn}}，薪资{{salary}}元/天，请准备相关入职材料。\n"
            "入职当天，请携带相关入职资料。\n\n"
            "如果对【员工聘用通知书】及入职时间没有异议，请邮件回复确认。\n\n"
            "公司地址：{{work_location}}\n\n"
            "入职安排：{{start_date_cn}}9:00，到达约定地点办理入职"
            "（若入职另有约定，如远程办理等，按约定执行）\n\n"
            "报到所需证件：\n"
            "1、身份证(原件及复印件1张）；\n"
            "2、招商银行储蓄卡（原件及复印件1张）；\n"
            "3、学生证。\n\n"
            "温馨提示：\n"
            "1. 如入职时间需要调整，请至少在约定日期前1天与我们联系；\n"
            "2. 公司实行薪资保密制度，请勿向他人透露您的薪资情况。\n\n"
            "北京拾光书房文化传媒有限公司 人力资源部\n\n{{issue_date}}\n"
        ),
        "html_template": (
            "<div style='font-family:-apple-system,BlinkMacSystemFont,Segoe UI,sans-serif;"
            "color:#0F1115;line-height:1.75;max-width:680px;font-size:15px'>"
            "<p>{{candidate_name}}您好：</p>"
            "<p>欢迎您加入北京拾光书房文化传媒有限公司，期待您有一段美好的职业旅程！<br>"
            "请您确认入职时间{{start_date_cn}}，薪资{{salary}}元/天，请准备相关入职材料。<br>"
            "入职当天，请携带相关入职资料。</p>"
            "<p>如果对【员工聘用通知书】及入职时间没有异议，请邮件回复确认。</p>"
            "<p>公司地址：{{work_location}}</p>"
            "<p>入职安排：{{start_date_cn}}9:00，到达约定地点办理入职"
            "（若入职另有约定，如远程办理等，按约定执行）</p>"
            "<h3 style='font-size:16px;margin:24px 0 8px'>报到所需证件：</h3>"
            "<ol style='padding-left:24px'><li>身份证(原件及复印件1张）；</li>"
            "<li>招商银行储蓄卡（原件及复印件1张）；</li><li>学生证。</li></ol>"
            "<h3 style='font-size:16px;margin:24px 0 8px'>温馨提示：</h3>"
            "<ol style='padding-left:24px'><li>如入职时间需要调整，请至少在约定日期前1天与我们联系；</li>"
            "<li>公司实行薪资保密制度，请勿向他人透露您的薪资情况。</li></ol>"
            "<p>北京拾光书房文化传媒有限公司 人力资源部</p><p>{{issue_date}}</p></div>"
        ),
    },
}

# ``offer`` 是旧版模板接口，保留默认读取兼容；新 Offer 按三种类型分别使用上述模板。
_DEFAULTS["offer"] = dict(_DEFAULTS["offer_social"])

for _kind, _stage_label in (
    ("interview_schedule_initial", "初试"),
    ("interview_schedule_second", "复试"),
    ("interview_schedule_final", "终试"),
):
    _stage_default = dict(_DEFAULTS["interview_schedule"])
    _stage_default["subject_template"] = (
        f"线上版-{_stage_label}面试邀请 -拾光伴学-{{{{candidate_name}}}}"
    )
    _DEFAULTS[_kind] = _stage_default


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


def recruitment_contact_values(
    db: Session,
    *,
    tenant_id: str,
    created_by: str | None,
    fallback_name: str,
) -> dict[str, str]:
    """按业务记录创建人取招聘联系人，历史记录缺失时使用邮件账号兜底。"""
    creator = db.get(User, created_by) if created_by else None
    if creator is not None and creator.tenant_id != tenant_id:
        creator = None
    return {
        "contact_name": (creator.contact_name if creator else None) or fallback_name,
        "contact_phone": (creator.contact_phone if creator else None) or "请直接回复本邮件",
    }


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
    source_kind = kind
    if row is None and kind == "offer_social":
        # 0047 前保存的 offer 自定义模板迁移前仍可读取，避免发布窗口丢失租户文案。
        row = get_template(db, tenant_id, "offer")
        if row is not None:
            source_kind = "offer"

    if row is None and kind in _INTERVIEW_SCHEDULE_KINDS.values():
        # 阶段模板尚未配置时兼容原真人面试自定义模板，避免升级后覆盖租户已有文案。
        row = get_template(db, tenant_id, "interview_schedule")
        if row is not None:
            source_kind = "interview_schedule"
    source = (
        {
            "subject_template": row.subject_template,
            "text_template": row.text_template,
            "html_template": row.html_template,
        }
        if row
        else default_template(kind)
    )
    if kind == "interview_schedule" or kind in _INTERVIEW_SCHEDULE_KINDS.values():
        # 升级前已保存的模板仍使用旧字段时，按当前面试官岗位规则渲染，避免继续发送旧文案。
        source = dict(source)
        source["text_template"] = source["text_template"].replace(
            "面试岗位：{{job_title}}",
            "面试官岗位：{{interviewer_title}}",
        )
        if source.get("html_template"):
            source["html_template"] = source["html_template"].replace(
                "面试岗位：{{job_title}}",
                "面试官岗位：{{interviewer_title}}",
            )
    validate_template(
        source_kind,
        source["subject_template"],
        source["text_template"],
        source.get("html_template"),
    )
    plain_values = {
        key: str(values.get(key) or ("" if key == "interviewer_title" else "—"))
        for key in _ALLOWED_VARIABLES[source_kind]
    }
    html_values = {key: html.escape(value, quote=True) for key, value in plain_values.items()}
    rendered_text = _render(source["text_template"], plain_values)
    rendered_html = (
        _render(source["html_template"], html_values) if source.get("html_template") else None
    )
    if not values.get("interviewer_title"):
        rendered_text = re.sub(r"(?m)^.*面试官岗位：\s*$\n?", "", rendered_text)
        if rendered_html:
            rendered_html = re.sub(
                r"面试官岗位：\s*(?:<br>)?",
                "",
                rendered_html,
            )
    return RenderedEmail(
        subject=_render(source["subject_template"], plain_values),
        text=rendered_text,
        html=rendered_html,
    )


def interview_schedule_kind(stage: str, method: str = "online") -> str:
    try:
        online_kind = _INTERVIEW_SCHEDULE_KINDS[stage]
    except KeyError as exc:
        raise ValueError(f"不支持的面试阶段：{stage}") from exc
    # 线下不回退租户已有的线上模板，避免混入会议链接和提前上线提示。
    return "interview_schedule_offline" if method == "offline" else online_kind


def _render(template: str, values: dict[str, str]) -> str:
    return _VARIABLE_RE.sub(lambda match: values[match.group(1)], template)


def _ensure_kind(kind: str) -> None:
    if kind not in _TEMPLATE_KINDS:
        raise ValueError(f"不支持的邮件模板类型：{kind}")
