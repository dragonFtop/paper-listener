"""日报邮件推送：Markdown 原文 + 同源 HTML，SMTP 发送，失败重试。

密码只从环境变量读取（默认 SMTP_PASSWORD），不落配置文件。
"""

from __future__ import annotations

import html as html_mod
import os
import re
import smtplib
import time
from datetime import datetime
from email.message import EmailMessage
from email.utils import formataddr, formatdate
from pathlib import Path

_LINK_RE = re.compile(r"\[([^\]]+)\]\(([^)\s]+)\)")
_BOLD_RE = re.compile(r"\*\*([^*]+)\*\*")
_CODE_RE = re.compile(r"`([^`]+)`")

_WRAP = ('<div style="font-family:-apple-system,BlinkMacSystemFont,'
         "'Segoe UI','PingFang SC','Microsoft YaHei',sans-serif;"
         'line-height:1.75;color:#1f2328;max-width:760px;margin:0 auto;'
         'padding:8px 4px;font-size:15px">')
_H1 = 'font-size:20px;font-weight:600;margin:18px 0 8px;color:#0f172a'
_H2 = 'font-size:17px;font-weight:600;margin:20px 0 8px;color:#0f172a'
_H3 = 'font-size:15px;font-weight:600;margin:14px 0 6px;color:#0f172a'


def _inline(text: str) -> str:
    """行内 Markdown → HTML（先转义，再处理链接/加粗/行内代码）。"""
    s = html_mod.escape(text, quote=False)
    s = _LINK_RE.sub(r'<a href="\2" style="color:#2563eb;text-decoration:none">\1</a>', s)
    s = _BOLD_RE.sub(r"<strong>\1</strong>", s)
    s = _CODE_RE.sub(r'<code style="background:#f1f5f9;padding:1px 5px;'
                     r'border-radius:3px;font-size:13px">\1</code>', s)
    return s


def render_html(markdown_text: str) -> str:
    """把本项目生成的 Markdown 日报渲染为简洁 HTML（覆盖用到的语法子集）。"""
    out: list[str] = [_WRAP]
    in_list = False
    in_quote = False

    def close_blocks() -> None:
        nonlocal in_list, in_quote
        if in_list:
            out.append("</ul>")
            in_list = False
        if in_quote:
            out.append("</blockquote>")
            in_quote = False

    for raw in markdown_text.splitlines():
        line = raw.rstrip()
        stripped = line.strip()
        if not stripped:
            close_blocks()
            continue
        if stripped.startswith("### "):
            close_blocks()
            out.append(f'<h3 style="{_H3}">{_inline(stripped[4:])}</h3>')
        elif stripped.startswith("## "):
            close_blocks()
            out.append(f'<h2 style="{_H2}">{_inline(stripped[3:])}</h2>')
        elif stripped.startswith("# "):
            close_blocks()
            out.append(f'<h1 style="{_H1}">{_inline(stripped[2:])}</h1>')
        elif stripped.startswith("---"):
            close_blocks()
            out.append('<hr style="border:none;border-top:1px solid #e5e7eb;margin:18px 0">')
        elif stripped.startswith("> "):
            if not in_quote:
                close_blocks()
                out.append('<blockquote style="margin:8px 0;padding:8px 12px;'
                           'background:#f8fafc;border-left:3px solid #cbd5e1;color:#475569">')
                in_quote = True
            out.append(f"<div>{_inline(stripped[2:])}</div>")
        elif stripped.startswith("- "):
            if not in_list:
                close_blocks()
                out.append('<ul style="margin:8px 0;padding-left:22px">')
                in_list = True
            out.append(f"<li style=\"margin:4px 0\">{_inline(stripped[2:])}</li>")
        elif in_list and raw.startswith("  "):
            # 列表项的续行（新闻摘要）：并入上一条 li
            extra = f'<br><span style="color:#475569">{_inline(stripped)}</span>'
            if out[-1].endswith("</li>"):
                out[-1] = out[-1][:-5] + extra + "</li>"
            else:
                out.append(f"<p>{extra}</p>")
        else:
            close_blocks()
            out.append(f"<p style=\"margin:8px 0\">{_inline(stripped)}</p>")

    close_blocks()
    out.append("</div>")
    return "\n".join(out)


def build_message(mail_cfg: dict, subject: str,
                  markdown_text: str) -> tuple[EmailMessage, list[str]]:
    """构造 multipart/alternative 邮件：纯文本放 Markdown，HTML 放渲染结果。"""
    sender = mail_cfg.get("user", "")
    to = [a for a in (mail_cfg.get("to") or []) if a]
    cc = [a for a in (mail_cfg.get("cc") or []) if a]
    if not to:
        raise RuntimeError("邮件收件人未配置（mail.to 为空）")
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = formataddr((mail_cfg.get("from_name", "论文监听器"), sender))
    msg["To"] = ", ".join(to)
    if cc:
        msg["Cc"] = ", ".join(cc)
    msg["Date"] = formatdate(localtime=True)
    msg.set_content(markdown_text)
    msg.add_alternative(render_html(markdown_text), subtype="html")
    return msg, to + cc


def _deliver(mail_cfg: dict, msg: EmailMessage, recipients: list[str],
             retries: int) -> None:
    """SMTP 发送，失败按 2s/4s 退避重试；最终失败抛异常由调用方记录。"""
    env_name = mail_cfg.get("password_env", "SMTP_PASSWORD")
    password = os.environ.get(env_name, "")
    if not password:
        raise RuntimeError(f"未设置环境变量 {env_name}（邮箱授权码），跳过发送")

    host = mail_cfg.get("host", "")
    port = int(mail_cfg.get("port", 465))
    timeout = int(mail_cfg.get("timeout", 30))
    use_ssl = bool(mail_cfg.get("ssl", True))
    use_starttls = bool(mail_cfg.get("starttls", False))

    last_err: Exception | None = None
    for attempt in range(retries):
        try:
            if use_ssl:
                server = smtplib.SMTP_SSL(host, port, timeout=timeout)
            else:
                server = smtplib.SMTP(host, port, timeout=timeout)
            try:
                server.ehlo()
                if use_starttls and not use_ssl:
                    server.starttls()
                    server.ehlo()
                server.login(mail_cfg.get("user", ""), password)
                server.send_message(msg, to_addrs=recipients)
            finally:
                try:
                    server.quit()
                except Exception:  # noqa: BLE001 - quit 失败不影响已发送结果
                    pass
            print(f"  [mail] 已发送：{msg['Subject']} → {', '.join(recipients)}")
            return
        except (smtplib.SMTPException, OSError) as e:
            last_err = e
            print(f"  [mail] 发送失败（第 {attempt + 1}/{retries} 次）：{e}")
            if attempt < retries - 1:
                time.sleep(2 * (attempt + 1))
    raise RuntimeError(f"邮件发送失败：{last_err}")


def send_report(mail_cfg: dict, path: str | Path, date_label: str,
                paper_count: int, news_count: int, retries: int = 3,
                subject_prefix: str | None = None) -> None:
    """发送日报/周报。"""
    text = Path(path).read_text(encoding="utf-8")
    prefix = subject_prefix or mail_cfg.get("subject_prefix", "[论文日报]")
    subject = f"{prefix} {date_label} · 论文 {paper_count} / 新闻 {news_count}"
    msg, recipients = build_message(mail_cfg, subject, text)
    _deliver(mail_cfg, msg, recipients, retries)


def send_markdown(mail_cfg: dict, subject: str, markdown_text: str,
                  retries: int = 3) -> None:
    """发送任意 Markdown 内容（创意工坊等非日报场景）。"""
    msg, recipients = build_message(mail_cfg, subject, markdown_text)
    _deliver(mail_cfg, msg, recipients, retries)


def send_alert(mail_cfg: dict, title: str, detail: str,
               retries: int = 1) -> None:
    """发送运行失败告警邮件。"""
    prefix = mail_cfg.get("alert_prefix", "[论文监听器告警]")
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    lines = [
        "# 运行失败",
        "",
        f"- 时间：{now}",
        f"- 原因：{title}",
        "",
        "---",
        "",
        "> 详细错误：",
    ]
    lines += [f"> {ln}" for ln in (detail or "(无详细信息)")[-2000:].splitlines()]
    lines += ["", "本地日志：`logs/app.log`"]
    body = "\n".join(lines)
    msg, recipients = build_message(mail_cfg, f"{prefix} {title}", body)
    print(f"  [mail] 发送失败告警：{title}")
    _deliver(mail_cfg, msg, recipients, retries)


def notify_failure(mail_cfg: dict, title: str, detail: str = "") -> bool:
    """告警的安全包装：未启用/未开启告警或发送失败都只记录，不抛异常。"""
    if not mail_cfg.get("enabled", False):
        return False
    if not mail_cfg.get("alert_on_failure", True):
        return False
    try:
        send_alert(mail_cfg, title, detail)
        return True
    except Exception as e:  # noqa: BLE001 - 告警失败不能再打断主流程
        print(f"  [mail] 告警发送失败：{e}")
        return False
