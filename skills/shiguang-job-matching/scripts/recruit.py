"""招聘技能本地工具：发现既有CLI、生成稳定来源键与邮件冻结预览；不启动HTTP服务。"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import sys
from email.message import EmailMessage
from email.policy import SMTP
from email.utils import formatdate, make_msgid, parseaddr
from pathlib import Path


def discover():
    """仅检查文件存在，不执行授权命令、不读取账号配置。"""
    result = {}
    names = {"lark": ("SHIGUANG_LARK_CLI", "lark-cli"),
             "wecom": ("SHIGUANG_WECOM_CLI", "wecom-cli"),
             "mail": ("SHIGUANG_MAIL_CLI", "himalaya")}
    for name, (variable, program) in names.items():
        configured = os.environ.get(variable)
        resolved = str(Path(configured).expanduser().resolve()) if configured else shutil.which(program)
        result[name] = {"program": program, "available": bool(resolved and os.path.isfile(resolved) and os.access(resolved, os.X_OK)),
                        "path": resolved, "configuration_variable": variable}
    return {"status": "local_only", "tools": result, "authenticated": "not_checked"}


def source_key(connection: str, folder: str, validity: str, uid: str, attachment: str):
    """来源按邮箱/文件夹代次/UID/附件定位；同文件不同投递仍保留独立来源。"""
    if not all([connection, folder, validity, uid, attachment]):
        raise ValueError("来源键需要连接、文件夹、UIDVALIDITY、UID和附件标识")
    raw = json.dumps([connection, folder, validity, uid, attachment], ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(raw.encode()).hexdigest()


def freeze_mail(spec: dict, output: Path):
    """冻结已核对条款及附件，输出可由Himalaya发送的RFC5322；不发送、不改变Base。"""
    required = ["offer_record_id", "offer_version", "template_record_id", "template_version", "mail_account", "from", "to", "subject", "text"]
    missing = [key for key in required if not isinstance(spec.get(key), str) or not spec[key].strip()]
    if missing:
        raise ValueError("缺少字段：" + "、".join(missing))
    if spec.get("review_status") != "已通过":
        raise ValueError("Offer审核尚未通过")
    if spec.get("template_status") != "已发布" or spec.get("template_sendable") is not True:
        raise ValueError("模板须已发布且可发送")
    for key in ["from", "to"]:
        value = spec[key]
        if "\r" in value or "\n" in value or parseaddr(value)[1] != value or "@" not in value:
            raise ValueError("发件人与收件人必须是已核实的单个邮箱地址")
    if any(c in spec["subject"] for c in "\r\n"):
        raise ValueError("邮件主题不能含换行")
    if output.exists():
        raise ValueError("输出目录已存在，不能覆盖已冻结邮件")
    files = spec.get("attachments", [])
    if not isinstance(files, list) or any(not isinstance(x, str) for x in files):
        raise ValueError("attachments须为已授权附件的本地路径列表")
    msg = EmailMessage(policy=SMTP)
    msg["From"], msg["To"], msg["Subject"] = spec["from"], spec["to"], spec["subject"]
    msg["Date"], msg["Message-ID"] = formatdate(localtime=False), make_msgid(domain=spec["from"].split("@", 1)[1])
    msg.set_content(spec["text"])
    if spec.get("html"):
        msg.add_alternative(spec["html"], subtype="html")
    attachments = []
    for filename in files:
        file = Path(filename).expanduser()
        if file.is_symlink() or not file.is_file():
            raise ValueError("附件须为已授权普通文件")
        content = file.read_bytes()
        msg.add_attachment(content, maintype="application", subtype="octet-stream", filename=file.name)
        attachments.append({"name": file.name, "sha256": hashlib.sha256(content).hexdigest(), "size": len(content)})
    raw = msg.as_bytes()
    digest = hashlib.sha256(raw).hexdigest()
    output.mkdir(mode=0o700, parents=True)
    (output / "message.eml").write_bytes(raw)
    (output / "message.eml").chmod(0o600)
    manifest = {key: spec[key] for key in required if key != "text"}
    manifest.update({"message_id": str(msg["Message-ID"]), "sha256": digest, "attachments": attachments,
                     "status": "preview", "notice": "仅生成预览；须重新核对Base权限和版本后按本份内容确认发送"})
    (output / "preview.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2))
    (output / "preview.json").chmod(0o600)
    return manifest


def main():
    parser = argparse.ArgumentParser(description="飞书招聘CLI技能工具，不启动服务")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("doctor", help="只检查CLI路径，不访问真实账户")
    key = commands.add_parser("source-key", help="生成稳定投递来源键")
    for name in ["connection", "folder", "validity", "uid", "attachment"]:
        key.add_argument("--" + name, required=True)
    freeze = commands.add_parser("offer-freeze", help="从已核对JSON生成邮件冻结预览，不发送")
    freeze.add_argument("--spec", type=Path, required=True)
    freeze.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if args.command == "doctor":
        result = discover()
    elif args.command == "source-key":
        result = {"source_key": source_key(args.connection, args.folder, args.validity, args.uid, args.attachment)}
    else:
        result = freeze_mail(json.loads(args.spec.read_text()), args.output)
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, KeyError) as exc:
        print(json.dumps({"status": "not_completed", "error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        raise SystemExit(1)
