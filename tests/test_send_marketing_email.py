"""scripts/send_marketing_email.py: the Clockyn introduction e-mail sent through SES (DB-free, SES is faked: nothing is ever sent).

Run: python -m pytest tests/test_send_marketing_email.py -q
"""
import email as email_lib
import re
import sys
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

import send_marketing_email as m  # noqa: E402

LEGACY = ("punch" + "app", "gen" + "sharp")           # earlier product / vendor names: never in this e-mail


@pytest.fixture(autouse=True)
def settings(monkeypatch):
    for name in ("APP_NAME", "APP_PLAY_STORE_LINK", "APP_APP_STORE_LINK", "WEBSITE_URL", "SUPPORT_URL", "SELLER_NAME",
                 "SELLER_ADDRESS", "EMAIL_LOGO_URL", "AWS_SES_REGION"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("EMAIL_USER", "hello@clockyn.example")
    monkeypatch.setenv("ANDROID_STORE_URL", "https://play.example/clockyn")
    monkeypatch.setenv("IOS_STORE_URL", "https://apps.example/clockyn")
    monkeypatch.setenv("SUPPORT_EMAIL", "support@clockyn.example")


class FakeSes:
    def __init__(self, fail=()):
        self.calls, self.fail = [], set(fail)

    def send_raw_email(self, Source, Destinations, RawMessage):
        if Destinations[0] in self.fail:
            raise RuntimeError("MessageRejected: address is on the suppression list")
        self.calls.append({"Source": Source, "Destinations": Destinations, "Raw": RawMessage["Data"]})


@pytest.fixture
def ses(monkeypatch):
    fake = FakeSes()
    monkeypatch.setitem(sys.modules, "boto3", types.SimpleNamespace(client=lambda *a, **k: fake))
    monkeypatch.setattr(m, "PAUSE_SECONDS", 0)
    return fake


# ── the list ────────────────────────────────────────────────────────────────────
def test_the_list_accepts_commas_semicolons_and_new_lines():
    valid, invalid, dupes = m.parse_list("a@x.com, B@y.in;c@z.co.in\n d@e.com\t,<f@g.com>")
    assert valid == ["a@x.com", "B@y.in", "c@z.co.in", "d@e.com", "f@g.com"] and invalid == [] and dupes == 0


def test_duplicates_are_removed_ignoring_case_and_bad_entries_are_reported():
    valid, invalid, dupes = m.parse_list("a@x.com, A@X.COM, bad@, no-at-sign, a@x.com, ok@site.io")
    assert valid == ["a@x.com", "ok@site.io"] and invalid == ["bad@", "no-at-sign"] and dupes == 2


def test_an_empty_list_gives_nothing():
    assert m.parse_list("") == ([], [], 0) and m.parse_list(None) == ([], [], 0) and m.parse_list(" , ;\n") == ([], [], 0)


def test_the_list_in_the_file_is_shipped_empty():
    assert m.EMAIL_LIST == ""


# ── the e-mail ──────────────────────────────────────────────────────────────────
def test_the_email_introduces_clockyn_as_a_new_app_with_both_store_buttons():
    mail = m.render()
    assert mail.subject == "Clockyn: attendance, team and payroll, all in one app"
    for text in ("Meet Clockyn", "1-month free trial", "Face-verified attendance", "Live team location", "Automatic payroll",
                 "One-tap approvals", "Branches, shifts and holidays", "Chat and announcements"):
        assert text in mail.html, text
    assert mail.html.count('href="https://play.example/clockyn"') == 2          # top and bottom
    assert mail.html.count('href="https://apps.example/clockyn"') == 2
    assert 'alt="Get it on Google Play"' in mail.html and 'alt="Download on the App Store"' in mail.html


def test_the_email_never_names_the_old_app_or_hints_at_an_upgrade():
    mail = m.render()
    body = (mail.html + mail.text + mail.subject).lower()
    for word in LEGACY + ("upgrade", "new version", "next version", "previous app", "old app", "existing user", "existing customer"):
        assert word not in body, word
    assert all(word not in m.SUBJECT.lower() for word in LEGACY)


def test_live_human_support_is_said_once_in_its_own_panel():
    mail = m.render()
    visible = re.sub(r"<!--.*?-->", "", mail.html, flags=re.S)                                           # comments are not shown
    assert len(re.findall(r"live human support", visible, flags=re.I)) == 1                              # the panel heading, nowhere else
    assert len(re.findall(r"live human support", mail.text, flags=re.I)) == 1
    assert "live human support" not in (mail.subject + m.SUBJECT).lower()
    assert "Stuck? Chat with a real person." in mail.html and "No bots." in mail.html
    assert "Mon to Fri, 10 AM to 6 PM IST" in mail.html and "Mon to Fri, 10 AM to 6 PM IST" in mail.text
    assert mail.html.index("Live human support") < mail.html.index("Face-verified attendance")           # before the features
    assert mail.text.index("LIVE HUMAN SUPPORT") < mail.text.index("WHAT YOU GET")
    for promise in ("24/7", "24x7", "24 x 7", "5 minutes", "instant"):                                   # no promise the team does not make
        assert promise not in (mail.html + mail.text).lower(), promise


def test_the_support_hours_follow_the_setting_at_the_top_of_the_file(monkeypatch):
    monkeypatch.setattr(m, "SUPPORT_HOURS", "Mon to Sat, 9 AM to 7 PM IST")
    monkeypatch.setattr(m, "SUPPORT_POINTS", ["Chat with us.", f"Available {m.SUPPORT_HOURS}."])
    assert "Mon to Sat, 9 AM to 7 PM IST" in m.render().html


def test_the_email_covers_the_core_features_for_every_role_and_stays_short():
    mail = m.render()
    assert len(m.FEATURES) == 6 and all(len(text) <= 80 for _, text in m.FEATURES)
    assert [title for title, _ in m.ROLES] == ["Owners and HR", "Managers", "Staff"] and all(len(x) <= 60 for _, x in m.ROLES)
    assert len(m.SUPPORT_POINTS) == 2 and all(len(point) <= 60 for point in m.SUPPORT_POINTS)
    for title, _ in m.ROLES:
        assert title in mail.html and title in mail.text
    assert "One app, the right screens for everyone" in mail.html
    assert len(mail.text.split()) < 330


def test_the_web_link_opens_clockyn_in_a_browser_for_admins():
    mail = m.render()
    assert m.WEB_URL == "https://clockyn.in"
    assert mail.html.count('href="https://clockyn.in"') == 2                    # under the badges at the top, and the "Also on the web" box
    assert "Open clockyn.in" in mail.html and "Also on the web" in mail.html and "Company admins" in mail.html
    assert "https://clockyn.in" in mail.text and "company admins" in mail.text.lower()


def test_no_web_link_when_the_address_is_empty_or_not_http(monkeypatch):
    for value in ("", "javascript:alert(1)"):
        monkeypatch.setattr(m, "WEB_URL", value)
        mail = m.render()
        assert "clockyn.in" not in mail.html and "Also on the web" not in mail.html and "browser" not in mail.html.lower().split("<body")[1]


def test_only_the_configured_store_is_shown(monkeypatch):
    monkeypatch.delenv("IOS_STORE_URL")
    mail = m.render()
    assert "Google Play" in mail.html and "App Store" not in mail.html and "App Store" not in mail.text
    assert [cid for cid, _data, _name in mail.images] == ["badge-google@clockyn"]


def test_the_footer_has_only_the_support_line_no_unsubscribe_text_and_no_company_address(monkeypatch):
    monkeypatch.setenv("SELLER_NAME", "Some Company Pvt Ltd")
    monkeypatch.setenv("SELLER_ADDRESS", "12 Example Street, Chennai")
    mail = m.render()
    assert 'href="mailto:support@clockyn.example"' in mail.html and "Questions?" in mail.html
    for gone in ("UNSUBSCRIBE", "Not interested", "Some Company", "Example Street"):
        assert gone not in mail.html and gone not in mail.text, gone


def test_the_store_buttons_are_the_official_badge_pictures_sent_inline():
    mail = m.render()
    assert [cid for cid, _data, _name in mail.images] == ["badge-google@clockyn", "badge-apple@clockyn"]
    for cid in ("badge-google@clockyn", "badge-apple@clockyn"):
        assert mail.html.count(f'src="cid:{cid}"') == 2                       # top and bottom
    assert 'href="https://play.example/clockyn"' in mail.html and 'href="https://apps.example/clockyn"' in mail.html
    assert 'height="44"' in mail.html and 'width="148"' in mail.html and 'width="132"' in mail.html
    msg = email_lib.message_from_bytes(m.build_mime("hello@clockyn.example", "asha@x.com", mail, "support@clockyn.example").as_bytes())
    inline = {p["Content-ID"]: p.get_content_type() for p in msg.walk() if p.get("Content-ID")}
    assert inline["<badge-google@clockyn>"] == "image/png" and inline["<badge-apple@clockyn>"] == "image/png"
    assert msg.get_content_type() == "multipart/related"


def test_the_badge_files_are_valid_pngs_with_the_expected_shape():
    import struct
    for name, ratio in (("badge_google_play.png", 564 / 168), ("badge_app_store.png", 3.0)):
        data = (ROOT / "static" / name).read_bytes()
        assert data[:8] == b"\x89PNG\r\n\x1a\n" and len(data) < 40_000
        width, height = struct.unpack(">II", data[16:24])
        assert abs(width / height - ratio) < 0.02


def test_a_missing_badge_file_falls_back_to_a_text_button_and_still_sends(tmp_path, monkeypatch):
    monkeypatch.setattr(m, "STATIC_DIR", tmp_path)
    mail = m.render()
    assert mail.images == [] and "cid:badge" not in mail.html
    assert mail.html.count('href="https://play.example/clockyn"') == 2 and "Get it on Google Play" in mail.html
    assert "btn" in mail.html


def test_a_badge_file_that_is_not_a_png_is_ignored(tmp_path, monkeypatch):
    (tmp_path / "badge_google_play.png").write_bytes(b"not a picture")
    monkeypatch.setattr(m, "STATIC_DIR", tmp_path)
    mail = m.render()
    assert mail.images == [] and 'href="https://play.example/clockyn"' in mail.html


def test_values_from_the_settings_are_escaped(monkeypatch):
    monkeypatch.setenv("APP_NAME", "A & B <Co>")
    html = m.render().html
    assert "A &amp; B &lt;Co&gt;" in html and "<Co>" not in html


def test_a_link_that_is_not_http_is_never_written(monkeypatch):
    monkeypatch.setenv("ANDROID_STORE_URL", "javascript:alert(1)")
    mail = m.render()
    assert "javascript:" not in mail.html and "Google Play" not in mail.html


def test_the_mime_has_text_and_html_and_the_unsubscribe_header():
    mail = m.render()
    msg = email_lib.message_from_bytes(m.build_mime("hello@clockyn.example", "asha@x.com", mail, "support@clockyn.example").as_bytes())
    assert msg["To"] == "asha@x.com" and "hello@clockyn.example" in msg["From"] and msg["Reply-To"] == "support@clockyn.example"
    assert msg["List-Unsubscribe"] == "<mailto:support@clockyn.example?subject=UNSUBSCRIBE>"
    assert {p.get_content_type() for p in msg.walk()} >= {"text/plain", "text/html"}
    assert msg["Bcc"] is None and msg["Cc"] is None


# ── sending ─────────────────────────────────────────────────────────────────────
def test_every_person_gets_their_own_email_and_nobody_sees_the_others(ses):
    code = m.send_all(["a@x.com", "b@y.in", "c@z.co"], assume_yes=True)
    assert code == 0 and [c["Destinations"] for c in ses.calls] == [["a@x.com"], ["b@y.in"], ["c@z.co"]]
    assert all(c["Source"] == "hello@clockyn.example" for c in ses.calls)
    assert b"b@y.in" not in ses.calls[0]["Raw"] and b"c@z.co" not in ses.calls[0]["Raw"]


def test_one_failed_address_does_not_stop_the_rest_and_is_listed(ses, capsys):
    ses.fail = {"b@y.in"}
    code = m.send_all(["a@x.com", "b@y.in", "c@z.co"], assume_yes=True)
    out = capsys.readouterr().out
    assert code == 2 and [c["Destinations"][0] for c in ses.calls] == ["a@x.com", "c@z.co"]
    assert "Done: 2 sent, 1 failed." in out and "FAILED  b@y.in" in out and out.strip().endswith("b@y.in")


def test_nothing_is_sent_unless_you_type_send(ses, monkeypatch, capsys):
    monkeypatch.setattr("builtins.input", lambda prompt="": "yes")
    assert m.send_all(["a@x.com"], assume_yes=False) == 1 and ses.calls == []
    assert "Cancelled" in capsys.readouterr().out
    monkeypatch.setattr("builtins.input", lambda prompt="": "SEND")
    assert m.send_all(["a@x.com"], assume_yes=False) == 0 and len(ses.calls) == 1


def test_it_refuses_to_send_without_a_sender_or_without_any_download_link(ses, monkeypatch, capsys):
    monkeypatch.delenv("EMAIL_USER")
    assert m.send_all(["a@x.com"], assume_yes=True) == 1 and "EMAIL_USER" in capsys.readouterr().out
    monkeypatch.setenv("EMAIL_USER", "hello@clockyn.example")
    monkeypatch.delenv("ANDROID_STORE_URL")
    monkeypatch.delenv("IOS_STORE_URL")
    assert m.send_all(["a@x.com"], assume_yes=True) == 1 and "download button" in capsys.readouterr().out
    assert ses.calls == []


# ── the preview ─────────────────────────────────────────────────────────────────
def test_the_preview_is_written_with_sample_links_and_nothing_is_sent(tmp_path, monkeypatch, ses):
    monkeypatch.setattr(m, "ROOT", tmp_path)
    monkeypatch.delenv("ANDROID_STORE_URL")
    monkeypatch.delenv("IOS_STORE_URL")
    assert m.write_preview() == 0
    html = (tmp_path / "email_drafts" / "marketing_email_preview.html").read_text(encoding="utf-8")
    assert "https://example.com/android" in html and "Meet Clockyn" in html and ses.calls == []
    assert "cid:" not in html                                                  # a browser cannot open cid:, the pictures are embedded
    assert (tmp_path / "email_drafts" / "marketing_email_preview.txt").read_text(encoding="utf-8").startswith("Subject: Clockyn: attendance, team and payroll, all in one app")
    import os
    assert "ANDROID_STORE_URL" not in os.environ and os.environ["SUPPORT_EMAIL"] == "support@clockyn.example"   # the real settings are back
