"""Send the Clockyn introduction e-mail to a list of addresses through Amazon SES.

1. Paste the addresses into EMAIL_LIST below, separated by commas (new lines work too).
2. Run it from the backend folder, with the same .env / environment as the backend
   (EMAIL_USER, AWS credentials, AWS_SES_REGION, ANDROID_STORE_URL, IOS_STORE_URL, SUPPORT_EMAIL):

    python scripts/send_marketing_email.py --preview            look at the e-mail first (nothing is sent):
                                                                 writes email_drafts/marketing_email_preview.html
    python scripts/send_marketing_email.py --test-to me@x.com   send ONE copy to yourself
    python scripts/send_marketing_email.py --dry-run            check the list (count, duplicates, bad addresses), send nothing
    python scripts/send_marketing_email.py                      send to everyone in EMAIL_LIST (asks you to type SEND first)
    python scripts/send_marketing_email.py --yes                the same, without the question

Every person gets their own e-mail (nobody sees the other addresses). The links, sender and contact lines come from the
deployment settings (utils/branding.py): the e-mail is never sent without at least one store link.
"""
import argparse
import base64
import os
import re
import sys
import time
from email.header import Header
from email.mime.image import MIMEImage
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from email.utils import formataddr
from pathlib import Path
from typing import Dict, List, Optional, Tuple

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

# ══════════════════════════════════════════════════════════════════════════════
#  EDIT HERE
# ══════════════════════════════════════════════════════════════════════════════
EMAIL_LIST = "gokulavanisk01@gmail.com, smartapppicker@gmail.com"          # paste the addresses between the quotes, separated by commas:  "asha@example.com, ravi@example.com"
SUBJECT = "Clockyn: attendance, team and payroll, all in one app"
FREE_TRIAL = "1-month free trial"
SUPPORT_HOURS = "Mon to Fri, 10 AM to 6 PM IST"     # the in-app Live Chat hours
WEB_URL = "https://clockyn.in"                       # where company admins open Clockyn in a browser ("" hides the web link)
PAUSE_SECONDS = 0.2      # wait between two e-mails, so SES is never sent faster than its limit
# ══════════════════════════════════════════════════════════════════════════════

# Live human support is said ONCE, in its own panel: real people answer in the app's Live Chat (Support tab).
SUPPORT_TITLE = "Stuck? Chat with a real person."
SUPPORT_POINTS: List[str] = [
    "Chat with our support team right inside the app. No bots.",
    f"Available {SUPPORT_HOURS}.",
]

FEATURES: List[Tuple[str, str]] = [
    ("Face-verified attendance", "Staff punch in with one tap, a face check and their location."),
    ("Live team location", "See where your field team is, on a map."),
    ("Branches, shifts and holidays", "Set up your company the way it really runs."),
    ("One-tap approvals", "Leave, permission and shift requests in one place."),
    ("Automatic payroll", "Salary sheets from real attendance: wages, overtime, incentives and bonus."),
    ("Chat and announcements", "One-to-one and group chat, and announcements everyone sees."),
]

# One line for each person who uses the app.
ROLES: List[Tuple[str, str]] = [
    ("Owners and HR", "See who is present, late and absent, every day."),
    ("Managers", "Approve requests and check your team on a map."),
    ("Staff", "Punch in, ask for leave and chat, all in the app."),
]

SAMPLE_ENV = {
    "ANDROID_STORE_URL": "https://example.com/android",
    "IOS_STORE_URL": "https://example.com/ios",
    "SUPPORT_EMAIL": "support@example.com",
}

# The official Google Play / App Store badges (static/). Used as they are: only the transparent margin of the Google file
# was trimmed. A missing file falls back to a plain text button, so a send never breaks because of a picture.
BADGE_HEIGHT = 44
STATIC_DIR = ROOT / "static"
BADGES = {
    "google": ("Get it on Google Play", "badge_google_play.png"),
    "apple": ("Download on the App Store", "badge_app_store.png"),
}

TEMPLATE = """<!doctype html>
<html lang="en" xmlns="http://www.w3.org/1999/xhtml">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta http-equiv="X-UA-Compatible" content="IE=edge">
<meta name="color-scheme" content="light dark">
<meta name="supported-color-schemes" content="light dark">
<title>{{title}}</title>
<style>
  body { margin:0; padding:0; width:100% !important; -webkit-text-size-adjust:100%; -ms-text-size-adjust:100%; }
  table { border-collapse:collapse; mso-table-lspace:0; mso-table-rspace:0; }
  img { border:0; outline:none; text-decoration:none; -ms-interpolation-mode:bicubic; }
  a { text-decoration:none; }
  .btn:hover { opacity:.9; }
  @media (max-width:620px) {
    .container { width:100% !important; }
    .px { padding-left:24px !important; padding-right:24px !important; }
    .stack { display:block !important; width:100% !important; padding-left:0 !important; padding-right:0 !important; }
    .h1 { font-size:32px !important; line-height:38px !important; }
    .hide-sm { display:none !important; }
    .btn-cell { display:block !important; width:100% !important; padding:0 0 10px !important; }
    .btn-cell a { display:block !important; text-align:center !important; }
  }
  @media (prefers-color-scheme: dark) {
    body, .page { background:#0A0A0A !important; }
    .card { background:#141414 !important; border-color:#292929 !important; }
    .ink { color:#F5F5F5 !important; }
    .muted { color:#A3A3A3 !important; }
    .foot { color:#8A8A8A !important; }
    .footbg { background:#0F0F0F !important; border-color:#292929 !important; }
    .btn-dark { background:#F5F5F5 !important; color:#0A0A0A !important; }
    .btn-dark-td { background:#F5F5F5 !important; }
    .link { color:#34E3A5 !important; }
    .support-panel { background:#10261D !important; border-color:#1E4B38 !important; }
    .support-kicker { color:#34E3A5 !important; }
    .webbox { background:#1A1A1A !important; border-color:#2E2E2E !important; }
  }
</style>
</head>
<body class="page" style="margin:0;padding:0;background:#F2F1EE;">

<div style="display:none;max-height:0;overflow:hidden;opacity:0;color:transparent;font-size:1px;line-height:1px;">
  {{preheader}}
  &#847;&zwnj;&nbsp;&#847;&zwnj;&nbsp;&#847;&zwnj;&nbsp;&#847;&zwnj;&nbsp;&#847;&zwnj;&nbsp;&#847;&zwnj;&nbsp;&#847;&zwnj;&nbsp;
</div>

<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" class="page" style="background:#F2F1EE;">
<tr><td align="center" style="padding:32px 12px 44px;">

  <table role="presentation" class="container" width="600" cellpadding="0" cellspacing="0" border="0" style="width:600px;max-width:600px;">

    <!-- ============ HERO (graphite) ============ -->
    <tr><td class="px" bgcolor="#141416" style="background:#141416;background-image:linear-gradient(160deg,#2A2A2E 0%,#17171A 55%,#0D0D0E 100%);border-radius:22px 22px 0 0;padding:34px 44px 44px;font-family:'Segoe UI',Helvetica,Arial,sans-serif;">
      <table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0">
        <tr>
          <td style="font-size:20px;line-height:24px;font-weight:700;letter-spacing:.2px;color:#FFFFFF;">
            {{wordmark}}
          </td>
          <td align="right" class="hide-sm" style="font-size:11px;letter-spacing:2.4px;font-weight:600;color:#8E8E93;text-transform:uppercase;">Track &nbsp;&middot;&nbsp; Manage &nbsp;&middot;&nbsp; Pay</td>
        </tr>
      </table>

      <table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" style="margin-top:44px;">
        <tr><td style="font-size:11px;letter-spacing:2.6px;font-weight:700;color:#34E3A5;text-transform:uppercase;">Meet {{app}}</td></tr>
        <tr><td class="h1" style="padding-top:14px;font-family:Georgia,'Times New Roman',serif;font-size:40px;line-height:46px;font-weight:400;letter-spacing:-.6px;color:#FFFFFF;">
          Attendance, team and payroll. <span style="color:#34E3A5;">All in one app.</span>
        </td></tr>
        <tr><td style="padding-top:8px;"><div style="width:44px;height:2px;background:#34E3A5;font-size:0;line-height:0;">&nbsp;</div></td></tr>
        <tr><td style="padding-top:20px;font-size:16px;line-height:26px;color:#C9C9CE;">
          Run your business from your phone. Staff punch in with their face and location, you approve requests in a tap, and salaries are built from real attendance.
        </td></tr>
{{hero_buttons}}
{{hero_web}}
      </table>
    </td></tr>

    <!-- ============ LIVE HUMAN SUPPORT (the main message) ============ -->
    <tr><td class="card px" style="background:#FFFFFF;padding:34px 44px 8px;border-left:1px solid #E1DFD9;border-right:1px solid #E1DFD9;font-family:'Segoe UI',Helvetica,Arial,sans-serif;">
      <table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" class="support-panel" bgcolor="#EAFBF4" style="background:#EAFBF4;border:1px solid #BFEFD9;border-radius:16px;">
        <tr><td style="padding:26px 28px 14px;">
          <div class="support-kicker" style="font-size:11px;letter-spacing:2.4px;font-weight:700;color:#0A7A4B;text-transform:uppercase;">Live human support</div>
          <div class="ink" style="font-family:Georgia,'Times New Roman',serif;font-size:26px;line-height:32px;color:#0D0D0D;padding-top:8px;">{{support_title}}</div>
          <table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" style="margin-top:12px;">
{{support_points}}
          </table>
        </td></tr>
      </table>
    </td></tr>

    <!-- ============ FEATURES ============ -->
    <tr><td class="card px" style="background:#FFFFFF;padding:30px 44px 8px;border-left:1px solid #E1DFD9;border-right:1px solid #E1DFD9;font-family:'Segoe UI',Helvetica,Arial,sans-serif;">
      <table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0">
{{features}}
      </table>
    </td></tr>

    <!-- ============ FOR EVERYONE ON THE TEAM ============ -->
    <tr><td class="card px" style="background:#FFFFFF;padding:6px 44px 6px;border-left:1px solid #E1DFD9;border-right:1px solid #E1DFD9;font-family:'Segoe UI',Helvetica,Arial,sans-serif;">
      <div style="font-size:11px;letter-spacing:2.4px;font-weight:700;color:#0A7A4B;text-transform:uppercase;padding-bottom:12px;">One app, the right screens for everyone</div>
      <table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0"><tr>
{{roles}}
      </tr></table>
    </td></tr>
{{web_section}}
    <!-- ============ DOWNLOAD ============ -->
    <tr><td class="card px" align="center" style="background:#FFFFFF;padding:22px 44px 40px;border-left:1px solid #E1DFD9;border-right:1px solid #E1DFD9;font-family:'Segoe UI',Helvetica,Arial,sans-serif;">
      <div class="ink" style="font-family:Georgia,'Times New Roman',serif;font-size:24px;line-height:30px;color:#0D0D0D;">Start with a {{trial}}.</div>
      <table role="presentation" cellpadding="0" cellspacing="0" border="0" style="margin:18px auto 0;"><tr>
{{cta_buttons}}
      </tr></table>
    </td></tr>

    <!-- ============ FOOTER ============ -->
    <tr><td class="footbg px" style="background:#F7F6F3;border:1px solid #E1DFD9;border-radius:0 0 22px 22px;padding:22px 44px 26px;font-family:'Segoe UI',Helvetica,Arial,sans-serif;">
      <div class="muted" style="font-size:13px;line-height:20px;color:#6B6B6B;">{{support_line}}</div>
    </td></tr>

  </table>

</td></tr>
</table>
</body>
</html>
"""

_BUTTON_ROW = """          <tr><td style="padding-top:{{top}}px;"><table role="presentation" cellpadding="0" cellspacing="0" border="0"><tr>
{{cells}}
          </tr></table></td></tr>
"""
_HERO_CELL = """            <td class="btn-cell" style="padding-right:10px;"><table role="presentation" cellpadding="0" cellspacing="0" border="0"><tr>
              <td bgcolor="{{bg}}" style="border-radius:999px;background:{{bg}};">
                <a class="btn" href="{{href}}" style="display:inline-block;padding:14px 26px;font-size:15px;font-weight:700;letter-spacing:.2px;color:{{fg}};border-radius:999px;font-family:'Segoe UI',Helvetica,Arial,sans-serif;">{{label}}</a>
              </td></tr></table></td>"""
_CTA_CELL = """        <td class="btn-cell" style="padding:0 5px;"><table role="presentation" cellpadding="0" cellspacing="0" border="0"><tr>
          <td class="btn-dark-td" bgcolor="#0D0D0D" style="border-radius:999px;background:#0D0D0D;">
            <a class="btn btn-dark" href="{{href}}" style="display:inline-block;padding:14px 28px;font-size:15px;font-weight:700;letter-spacing:.2px;color:#FFFFFF;border-radius:999px;font-family:'Segoe UI',Helvetica,Arial,sans-serif;">{{label}}</a>
          </td></tr></table></td>"""
_BADGE_HERO_CELL = """            <td class="btn-cell" style="padding:0 12px 0 0;"><a href="{{href}}" style="text-decoration:none;"><img src="cid:{{cid}}" width="{{w}}" height="{{h}}" alt="{{label}}" style="display:block;border:0;width:{{w}}px;height:{{h}}px;"></a></td>"""
_BADGE_CTA_CELL = """        <td class="btn-cell" style="padding:0 6px;"><a href="{{href}}" style="text-decoration:none;"><img src="cid:{{cid}}" width="{{w}}" height="{{h}}" alt="{{label}}" style="display:block;border:0;width:{{w}}px;height:{{h}}px;"></a></td>"""
_ROLE_CELL = """          <td class="stack" width="33%" valign="top" style="padding:0 {{right}}px 18px 0;">
            <div class="ink" style="font-size:15px;font-weight:700;line-height:21px;color:#0D0D0D;">{{title}}</div>
            <div class="muted" style="font-size:13px;line-height:19px;color:#6B6B6B;padding-top:3px;">{{text}}</div>
          </td>"""
_HERO_WEB = """        <tr><td style="padding-top:18px;font-size:14px;line-height:20px;color:#A3A3A8;">Or open it in your browser: <a class="link" href="{{href}}" style="color:#34E3A5;font-weight:700;">{{label}}</a></td></tr>
"""
_WEB_SECTION = """    <tr><td class="card px" style="background:#FFFFFF;padding:14px 44px 8px;border-left:1px solid #E1DFD9;border-right:1px solid #E1DFD9;font-family:'Segoe UI',Helvetica,Arial,sans-serif;">
      <table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" class="webbox" bgcolor="#F7F6F3" style="background:#F7F6F3;border:1px solid #E1DFD9;border-radius:16px;">
        <tr><td style="padding:20px 24px;">
          <div class="ink" style="font-size:16px;font-weight:700;line-height:22px;color:#0D0D0D;">Also on the web</div>
          <div class="muted" style="font-size:14px;line-height:21px;color:#6B6B6B;padding-top:3px;">Company admins can sign in from any browser and manage the company from a big screen. Staff use the Android or iPhone app.</div>
          <div style="padding-top:14px;"><a class="link" href="{{href}}" style="font-size:15px;font-weight:700;color:#0A7A4B;">Open {{label}} &rarr;</a></div>
        </td></tr>
      </table>
    </td></tr>
"""
_SUPPORT_POINT = """            <tr>
              <td width="30" valign="top" style="padding:0 0 12px;"><span style="display:inline-block;width:20px;height:20px;line-height:20px;text-align:center;border-radius:50%;background:#34E3A5;color:#0A0A0A;font-size:12px;font-weight:700;">&#10003;</span></td>
              <td class="ink" valign="top" style="padding:0 0 12px;font-size:15px;line-height:22px;color:#1F2937;">{{point}}</td>
            </tr>"""
_FEATURE_ROW = """        <tr>
{{cells}}
        </tr>
"""
_FEATURE_CELL = """          <td class="stack" width="50%" valign="top" style="padding:0 {{right}}px 26px {{left}}px;">
            <div style="border-left:3px solid #34E3A5;padding-left:14px;">
              <div class="ink" style="font-size:16px;font-weight:700;line-height:22px;color:#0D0D0D;">{{title}}</div>
              <div class="muted" style="font-size:14px;line-height:21px;color:#6B6B6B;padding-top:3px;">{{text}}</div>
            </div>
          </td>"""
_WORDMARK_DOT = """<span style="display:inline-block;width:10px;height:10px;border-radius:50%;background:#34E3A5;vertical-align:middle;margin-right:9px;"></span><span style="vertical-align:middle;">{{app}}</span>"""
_WORDMARK_LOGO = """<table role="presentation" cellpadding="0" cellspacing="0" border="0"><tr>
              <td valign="middle" style="padding-right:11px;"><img src="{{logo_src}}" width="40" height="40" alt="{{app}}" style="display:block;border:0;border-radius:10px;"></td>
              <td valign="middle" style="font-size:20px;line-height:24px;font-weight:700;letter-spacing:.2px;color:#FFFFFF;">{{app}}</td>
            </tr></table>"""


# ── building the e-mail ──────────────────────────────────────────────────────
class Mail:
    def __init__(self, subject, html, text, logo_cid, logo_bytes, images=None):
        self.subject, self.html, self.text, self.logo_cid, self.logo_bytes = subject, html, text, logo_cid, logo_bytes
        self.images = images or []                     # [(content_id, png_bytes, file_name)] the badges, sent inline like the logo


def _load_badge(key: str):
    """(content_id, png_bytes, width, height) of a store badge at BADGE_HEIGHT, or None when the file is missing or not a PNG."""
    import struct
    path = STATIC_DIR / BADGES[key][1]
    try:
        data = path.read_bytes()
    except OSError:
        return None
    if data[:8] != b"\x89PNG\r\n\x1a\n" or data[12:16] != b"IHDR":
        return None
    width, height = struct.unpack(">II", data[16:24])
    if not width or not height:
        return None
    return f"badge-{key}@clockyn", data, round(width * BADGE_HEIGHT / height), BADGE_HEIGHT


def render() -> Mail:
    """The e-mail from the deployment settings. Same look and the same settings as the welcome e-mail."""
    from utils import branding
    from utils.welcome_email_template import _e, _fill, _one_line, _resolve_logo, _safe_email, _safe_url

    app = _one_line(branding.app_name(), 60) or "Clockyn"
    android, ios = _safe_url(branding.android_store_url()), _safe_url(branding.ios_store_url())
    support = _safe_email(branding.support_email())
    stores = [(key, BADGES[key][0], url) for key, url in (("google", android), ("apple", ios)) if url]

    images, hero_parts, cta_parts = [], [], []
    for i, (key, label, url) in enumerate(stores):
        badge = _load_badge(key)
        if badge:
            cid, data, width, height = badge
            images.append((cid, data, BADGES[key][1]))
            values = {"href": _e(url), "cid": cid, "w": str(width), "h": str(height), "label": _e(label)}
            hero_parts.append(_fill(_BADGE_HERO_CELL, values))
            cta_parts.append(_fill(_BADGE_CTA_CELL, values))
        else:                                          # no picture available: the plain text button
            hero_parts.append(_fill(_HERO_CELL, {"bg": "#34E3A5" if i == 0 else "#FFFFFF", "fg": "#0A0A0A", "href": _e(url), "label": _e(label)}))
            cta_parts.append(_fill(_CTA_CELL, {"href": _e(url), "label": _e(label)}))
    hero_cells, cta_cells = "\n".join(hero_parts), "\n".join(cta_parts)

    rows = []
    for i in range(0, len(FEATURES), 2):
        pair = FEATURES[i:i + 2]
        cells = "\n".join(
            _fill(_FEATURE_CELL, {"title": _e(t), "text": _e(x), "left": "0", "right": "12" if len(pair) == 2 and j == 0 else "0"})
            for j, (t, x) in enumerate(pair))
        if len(pair) == 1:
            cells += '\n          <td class="stack" width="50%"></td>'
        rows.append(_fill(_FEATURE_ROW, {"cells": cells}))

    support_html = "\n".join(_fill(_SUPPORT_POINT, {"point": _e(point)}) for point in SUPPORT_POINTS)
    roles_html = "\n".join(
        _fill(_ROLE_CELL, {"title": _e(t), "text": _e(x), "right": "0" if i == len(ROLES) - 1 else "14"})
        for i, (t, x) in enumerate(ROLES))
    web = _safe_url(WEB_URL)
    web_label = re.sub(r"^https?://(www\.)?|/+$", "", web) if web else ""

    logo_src, logo_cid, logo_bytes = _resolve_logo()
    preheader = f"Attendance, team management and payroll in one app. Start with a {FREE_TRIAL}."
    values = {
        "title": _e(f"Meet {app}"),
        "wordmark": _fill(_WORDMARK_LOGO, {"logo_src": _e(logo_src), "app": _e(app)}) if logo_src else _fill(_WORDMARK_DOT, {"app": _e(app)}),
        "preheader": _e(preheader),
        "app": _e(app),
        "trial": _e(FREE_TRIAL),
        "hero_buttons": _fill(_BUTTON_ROW, {"top": "28", "cells": hero_cells}) if stores else "",
        "hero_web": _fill(_HERO_WEB, {"href": _e(web), "label": _e(web_label)}) if web else "",
        "roles": roles_html,
        "web_section": _fill(_WEB_SECTION, {"href": _e(web), "label": _e(web_label)}) if web else "",
        "support_title": _e(SUPPORT_TITLE),
        "support_points": support_html,
        "features": "".join(rows),
        "cta_buttons": cta_cells,
        "support_line": (f'Questions? Just reply to this e-mail or write to <a class="link" href="mailto:{_e(support)}" '
                         f'style="color:#0A7A4B;font-weight:700;">{_e(support)}</a>.') if support else "Questions? Just reply to this e-mail.",
    }
    html = _fill(TEMPLATE, values)

    text = [f"MEET {app.upper()}", "", "Attendance, team and payroll. All in one app.",
            "Run your business from your phone. Staff punch in with their face and location, you approve requests in a tap, "
            "and salaries are built from real attendance.", "",
            "LIVE HUMAN SUPPORT: " + SUPPORT_TITLE]
    text += [f"- {point}" for point in SUPPORT_POINTS]
    text += ["", "WHAT YOU GET"]
    text += [f"- {t}: {x}" for t, x in FEATURES]
    text += ["", "ONE APP, THE RIGHT SCREENS FOR EVERYONE"]
    text += [f"- {t}: {x}" for t, x in ROLES]
    if web:
        text += ["", f"ALSO ON THE WEB: company admins can sign in from any browser at {web}. Staff use the Android or iPhone app."]
    text += ["", f"Start with a {FREE_TRIAL}."]
    text += [f"{label}: {url}" for _key, label, url in stores]
    text += ["", f"Questions? Just reply to this e-mail{' or write to ' + support if support else ''}."]
    return Mail(_one_line(SUBJECT, 200), html, "\n".join(text) + "\n", logo_cid, logo_bytes, images)


def build_mime(sender: str, to_email: str, mail: Mail, reply_to: Optional[str]) -> MIMEMultipart:
    """multipart/alternative (text, html), wrapped in multipart/related when the logo travels inline (cid:)."""
    from utils import branding
    alternative = MIMEMultipart("alternative")
    alternative.attach(MIMEText(mail.text, "plain", "utf-8"))
    alternative.attach(MIMEText(mail.html, "html", "utf-8"))
    inline = ([(mail.logo_cid, mail.logo_bytes, "logo.png")] if mail.logo_bytes else []) + list(mail.images)
    if inline:
        root = MIMEMultipart("related")
        root.attach(alternative)
        for cid, data, file_name in inline:
            image = MIMEImage(data, _subtype="png")
            image.add_header("Content-ID", f"<{cid}>")
            image.add_header("Content-Disposition", "inline", filename=file_name)
            root.attach(image)
    else:
        root = alternative
    root["Subject"] = Header(mail.subject, "utf-8")
    root["From"] = formataddr((branding.app_name(), sender))
    root["To"] = to_email
    if reply_to:
        root["Reply-To"] = reply_to
        root["List-Unsubscribe"] = f"<mailto:{reply_to}?subject=UNSUBSCRIBE>"
    return root


# ── the address list ─────────────────────────────────────────────────────────
_VALID = re.compile(r"^[A-Za-z0-9._%+\-']+@[A-Za-z0-9\-]+(\.[A-Za-z0-9\-]+)*\.[A-Za-z]{2,}$")


def parse_list(raw: str) -> Tuple[List[str], List[str], int]:
    """(valid addresses without duplicates, invalid entries, number of duplicates removed). Commas, semicolons and new lines all separate."""
    valid, invalid, seen, dupes = [], [], set(), 0
    for item in re.split(r"[,;\n\r\t ]+", raw or ""):
        item = item.strip().strip("<>\"'")
        if not item:
            continue
        if not _VALID.match(item):
            invalid.append(item)
        elif item.lower() in seen:
            dupes += 1
        else:
            seen.add(item.lower())
            valid.append(item)
    return valid, invalid, dupes


# ── commands ─────────────────────────────────────────────────────────────────
def write_preview() -> int:
    names = ("APP_NAME", "ANDROID_STORE_URL", "APP_PLAY_STORE_LINK", "IOS_STORE_URL", "APP_APP_STORE_LINK", "SUPPORT_EMAIL")
    saved = {name: os.environ.get(name) for name in names}
    try:
        for name in names:
            os.environ.pop(name, None)
        os.environ.update(SAMPLE_ENV)                  # sample links for this render only
        mail = render()
    finally:
        for name, value in saved.items():              # put the real settings back
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value
    html = mail.html
    pictures = ([(mail.logo_cid, mail.logo_bytes)] if mail.logo_bytes else []) + [(cid, data) for cid, data, _name in mail.images]
    for cid, data in pictures:                         # a browser cannot open cid:, so the PREVIEW FILE ONLY embeds the pictures
        html = html.replace(f"cid:{cid}", "data:image/png;base64," + base64.b64encode(data).decode("ascii"))
    out = ROOT / "email_drafts"
    out.mkdir(exist_ok=True)
    (out / "marketing_email_preview.html").write_text(html, encoding="utf-8", newline="\n")
    (out / "marketing_email_preview.txt").write_text(f"Subject: {mail.subject}\n\n{mail.text}", encoding="utf-8", newline="\n")
    print(f"subject: {mail.subject}")
    print(f"wrote {out / 'marketing_email_preview.html'}  (open it in a browser; the store badges use sample links)")
    return 0


def check_settings() -> Optional[str]:
    from utils import branding
    if not (os.getenv("EMAIL_USER") or "").strip():
        return "EMAIL_USER is not set: there is no sender address for SES"
    if not (branding.android_store_url() or branding.ios_store_url()):
        return "ANDROID_STORE_URL and IOS_STORE_URL are both empty: the e-mail would have no download button"
    return None


def send_all(addresses: List[str], assume_yes: bool) -> int:
    from utils import branding
    problem = check_settings()
    if problem:
        print(f"ERROR: {problem}")
        return 1
    import boto3
    sender = os.getenv("EMAIL_USER").strip()
    region = os.getenv("AWS_SES_REGION", "ap-south-1")
    mail = render()
    reply_to = branding.support_email() or None
    print(f"\nsubject : {mail.subject}")
    print(f"from    : {branding.app_name()} <{sender}>   (SES region {region})")
    print(f"to      : {len(addresses)} address(es), one e-mail each, e.g. {', '.join(addresses[:3])}{' ...' if len(addresses) > 3 else ''}")
    print(f"links   : Google Play={'yes' if branding.android_store_url() else 'NO'}   App Store={'yes' if branding.ios_store_url() else 'NO'}")
    if not assume_yes and input("\nType SEND to send these e-mails now: ").strip() != "SEND":
        print("Cancelled. Nothing was sent.")
        return 1

    ses = boto3.client("ses", region_name=region)
    sent, failed = 0, []
    for number, to_email in enumerate(addresses, 1):
        try:
            message = build_mime(sender, to_email, mail, reply_to)
            ses.send_raw_email(Source=sender, Destinations=[to_email], RawMessage={"Data": message.as_bytes()})
            sent += 1
            print(f"[{number}/{len(addresses)}] sent    {to_email}")
        except Exception as exc:                       # one bad address never stops the rest
            failed.append(to_email)
            print(f"[{number}/{len(addresses)}] FAILED  {to_email}: {str(exc)[:160]}")
        time.sleep(PAUSE_SECONDS)

    print(f"\nDone: {sent} sent, {len(failed)} failed.")
    if failed:
        print("Failed addresses (paste them into EMAIL_LIST to try again):\n" + ", ".join(failed))
    return 0 if not failed else 2


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--preview", action="store_true", help="write email_drafts/marketing_email_preview.html and stop")
    ap.add_argument("--test-to", metavar="ADDRESS", help="send one copy to this address only")
    ap.add_argument("--dry-run", action="store_true", help="check EMAIL_LIST and show what would happen; send nothing")
    ap.add_argument("--yes", action="store_true", help="do not ask for the SEND confirmation")
    args = ap.parse_args(argv)

    try:
        from dotenv import load_dotenv
        load_dotenv(ROOT / ".env")
    except ImportError:
        pass

    if args.preview:
        return write_preview()
    if args.test_to:
        addresses, invalid, _ = parse_list(args.test_to)
        if not addresses:
            print(f"ERROR: {args.test_to!r} is not a valid e-mail address")
            return 1
        return send_all(addresses[:1], assume_yes=True)

    addresses, invalid, dupes = parse_list(EMAIL_LIST)
    print(f"{len(addresses)} valid address(es), {dupes} duplicate(s) removed, {len(invalid)} invalid")
    if invalid:
        print("Invalid (skipped): " + ", ".join(invalid[:20]) + (" ..." if len(invalid) > 20 else ""))
    if not addresses:
        print("EMAIL_LIST is empty: paste the addresses between the quotes near the top of this file.")
        return 1
    if args.dry_run:
        problem = check_settings()
        print(f"Settings: {'OK' if not problem else 'PROBLEM - ' + problem}")
        print("Dry run: nothing was sent.")
        return 0 if not problem else 1
    return send_all(addresses, args.yes)


if __name__ == "__main__":
    raise SystemExit(main())
