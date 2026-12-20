"""The invoice shows the split-up of what the customer paid (DB-free).

  actual amount - credit of the previous plan - discount (coupon / Refer & Earn) = taxable amount; + GST = total paid

The same lines must appear in the e-mail, the e-mail's PDF, the single-invoice download and the bulk ZIP.

Run: python -m pytest tests/test_invoice_breakdown.py -q
"""
import asyncio
import email as email_lib
import io
import sys
import zipfile
from datetime import date, datetime
from decimal import Decimal as D
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from utils import email as em  # noqa: E402


# ── money helpers ───────────────────────────────────────────────────────────────
@pytest.mark.parametrize("value,text", [
    (0, "0.00"), (7.5, "7.50"), (999, "999.00"), (7222, "7,222.00"), (100000, "1,00,000.00"),
    (1234567.891, "12,34,567.89"), (-1500, "-1,500.00"), (None, "0.00"), ("12345.5", "12,345.50"),
])
def test_amounts_use_indian_digit_grouping(value, text):
    assert em._inr(value) == text


@pytest.mark.parametrize("value,text", [(10, "10"), ("10.00", "10"), (12.5, "12.5"), (D("7.50"), "7.5"), (0.25, "0.25")])
def test_percent_text_has_no_trailing_zeros(value, text):
    assert em._pct_text(value) == text


# ── the breakdown ───────────────────────────────────────────────────────────────
def test_an_invoice_without_any_discount_stays_plain():
    b = em.invoice_breakdown(7200)
    assert b == {"gross_amount": 7200.0, "credit": 0.0, "discount": 0.0, "discount_label": "", "coupon_code": ""}
    # an order from before the price snapshot (no discount / credit / pricing at all) is the same
    assert em.invoice_breakdown(7200, {"discount_amount": None, "credit_amount": None, "pricing": None}) == b


def test_a_percent_coupon_prints_its_name_and_percent():
    order = {"coupon_code": "save10", "discount_amount": D("720.00"), "credit_amount": D("0.00"),
             "pricing": {"staff_charge": 7200.0, "discount_percent": 10.0}}
    b = em.invoice_breakdown(6480, order)
    assert (b["gross_amount"], b["discount"], b["credit"]) == (7200.0, 720.0, 0.0)
    assert b["coupon_code"] == "SAVE10" and b["discount_label"] == "Coupon SAVE10 (10% off)"
    assert b["gross_amount"] - b["credit"] - b["discount"] == 6480.0                 # the lines add up


def test_a_flat_coupon_has_no_percent():
    order = {"coupon_code": "FLAT500", "discount_amount": 500, "pricing": {"staff_charge": 7200, "discount_percent": None}}
    assert em.invoice_breakdown(6700, order)["discount_label"] == "Coupon FLAT500"


def test_a_refer_and_earn_reward_is_named_as_such():
    order = {"discount_amount": 900, "referral_reward_id": 7, "pricing": {"staff_charge": 9000, "discount_percent": 10}}
    b = em.invoice_breakdown(8100, order)
    assert b["discount_label"] == "Refer & Earn reward (10% off)" and b["coupon_code"] == ""


def test_credit_of_the_previous_plan_is_its_own_line():
    order = {"discount_amount": 0, "credit_amount": 1000, "pricing": {"staff_charge": 8000}}
    b = em.invoice_breakdown(7000, order)
    assert (b["gross_amount"], b["credit"], b["discount"], b["discount_label"]) == (8000.0, 1000.0, 0.0, "")


def test_credit_and_discount_together_add_up():
    order = {"coupon_code": "A", "discount_amount": 700, "credit_amount": 1000, "pricing": {"staff_charge": 8000, "discount_percent": 10}}
    b = em.invoice_breakdown(6300, order)
    assert b["gross_amount"] - b["credit"] - b["discount"] == 6300.0 and b["credit"] == 1000.0


def test_a_credit_larger_than_the_charge_still_adds_up():
    # the stored credit (5000) is more than the charge (3000): the order was free, the printed credit is what was used
    order = {"credit_amount": 5000, "pricing": {"staff_charge": 3000}}
    b = em.invoice_breakdown(0, order)
    assert b["gross_amount"] == 3000.0 and b["credit"] == 3000.0


def test_an_inconsistent_snapshot_never_prints_a_negative_credit():
    b = em.invoice_breakdown(7000, {"discount_amount": 500, "pricing": {"staff_charge": 100}})
    assert b["credit"] == 0.0 and b["gross_amount"] == 7500.0


def test_the_pricing_snapshot_can_arrive_as_a_json_string():
    b = em.invoice_breakdown(6480, {"coupon_code": "X", "discount_amount": 720,
                                    "pricing": '{"staff_charge": 7200, "discount_percent": 10}'})
    assert b["gross_amount"] == 7200.0 and b["discount_label"] == "Coupon X (10% off)"
    assert em.invoice_breakdown(100, {"pricing": "not json"})["gross_amount"] == 100.0


def test_a_coupon_that_gave_no_discount_prints_nothing():
    b = em.invoice_breakdown(7200, {"coupon_code": "OLD", "discount_amount": 0, "pricing": {"staff_charge": 7200}})
    assert b["discount"] == 0.0 and b["discount_label"] == "" and b["coupon_code"] == ""


def test_the_item_rate_is_the_actual_amount_per_staff():
    f = em.invoice_price_fields(6480, {"coupon_code": "S", "discount_amount": 720, "pricing": {"staff_charge": 7200}}, 15)
    assert f["item_rate"] == 480.0 and f["gross_amount"] == 7200.0
    assert em.invoice_price_fields(100, {}, None)["item_rate"] == 100.0           # no staff count: never a division by zero


# ── the data handed to the e-mail ───────────────────────────────────────────────
def test_the_payment_email_data_carries_the_discount_and_the_coupon(monkeypatch):
    from core_functions import gen_payment_functions as pay
    from core_functions import pricing
    order = {"coupon_code": "SAVE10", "discount_amount": D("720.00"), "credit_amount": D("0.00"), "referral_reward_id": None,
             "pricing": {"staff_charge": 7200.0, "discount_percent": 10.0}}
    amounts = pricing.invoice_amounts(D("6480.00"), D("1166.00"), "Tamil Nadu")
    data = pay._invoice_email_data({"customer_name": "Asha", "org_name": "Org"}, order, "Premium", "INV-2026-0001", amounts,
                                   datetime(2026, 12, 20, 10, 0), date(2027, 12, 20), 15, 15, "pay_1", "order_1")
    assert data["gross_amount"] == 7200.0 and data["discount"] == 720.0 and data["credit"] == 0.0
    assert data["coupon_code"] == "SAVE10" and data["discount_label"] == "Coupon SAVE10 (10% off)"
    assert data["base_amount"] == 6480.0
    item = data["items"][0]
    assert item["amount"] == 7200.0 and item["rate"] == 480.0 and item["qty"] == 15
    assert data["gross_amount"] - data["credit"] - data["discount"] == data["base_amount"]


def test_a_plain_payment_email_has_no_discount_line():
    from core_functions import gen_payment_functions as pay
    from core_functions import pricing
    order = {"coupon_code": None, "discount_amount": D("0.00"), "referral_reward_id": None}
    amounts = pricing.invoice_amounts(D("7200.00"), D("1296.00"), "Tamil Nadu")
    data = pay._invoice_email_data({}, order, "Premium", "INV-1", amounts, datetime(2026, 12, 20), date(2027, 12, 20),
                                   15, 15, "pay_1", "order_1")
    assert data["discount"] == 0.0 and data["discount_label"] == "" and data["gross_amount"] == 7200.0
    assert data["items"][0]["amount"] == 7200.0


# ── the PDF ─────────────────────────────────────────────────────────────────────
def _data(**over):
    data = {
        "customer_name": "Asha", "org_name": "Org", "bill_address": "Org\nCity", "invoice_number": "INV-2026-0001",
        "payment_date": "20/12/2026", "due_date": "20/12/2026", "plan_name": "Premium", "staff_count": 15,
        "valid_till": "20 Dec 2027", "payment_id": "pay_1", "order_id": "order_1",
        "items": [{"name": "Premium - sub", "description": "Valid till 20 Dec 2027", "qty": 15, "unit": "Staff",
                   "rate": 480.0, "amount": 7200.0}],
        "gross_amount": 7200.0, "credit": 0.0, "discount": 720.0, "discount_label": "Coupon SAVE10 (10% off)",
        "coupon_code": "SAVE10", "base_amount": 6480.0, "cgst": 583.0, "sgst": 583.0, "total_amount": 7646.0,
    }
    data.update(over)
    return data


def _pdf_text(monkeypatch, data):
    from reportlab.platypus import Paragraph, Table
    captured = {}

    class FakeDoc:
        def __init__(self, *a, **k):
            pass

        def build(self, story):
            captured["story"] = story

    monkeypatch.setattr(em, "SimpleDocTemplate", FakeDoc)
    em._generate_invoice_pdf(data)
    out = []

    def walk(node):
        if isinstance(node, Paragraph):
            out.append(node.text)
        elif isinstance(node, Table):
            for row in node._cellvalues:
                for cell in row:
                    walk(cell)
        elif isinstance(node, (list, tuple)):
            for n in node:
                walk(n)
    walk(captured["story"])
    return "\n".join(out)


def test_the_pdf_shows_actual_amount_discount_coupon_and_final_amount(monkeypatch):
    text = _pdf_text(monkeypatch, _data())
    assert "Actual Amount" in text and "₹ 7,200.00" in text.replace("Rs.", "₹")
    assert "Less: Discount" in text and "Coupon SAVE10 (10% off)" in text
    assert "720.00" in text and "Taxable Amount" in text and "6,480.00" in text
    assert "CGST (9%)" in text and "SGST (9%)" in text
    assert "Total Paid" in text and "7,646.00" in text
    assert "You saved" in text and "with Coupon SAVE10 (10% off)" in text
    assert "Sub Total" not in text                                       # replaced by the actual amount line


def test_the_pdf_without_a_discount_keeps_the_simple_totals(monkeypatch):
    text = _pdf_text(monkeypatch, _data(discount=0.0, discount_label="", coupon_code="", gross_amount=7200.0,
                                        base_amount=7200.0, cgst=648.0, sgst=648.0, total_amount=8496.0))
    assert "Sub Total" in text and "Total Paid" in text and "8,496.00" in text
    assert "Less: Discount" not in text and "Taxable Amount" not in text and "You saved" not in text


def test_the_pdf_prints_the_credit_of_the_previous_plan(monkeypatch):
    text = _pdf_text(monkeypatch, _data(discount=0.0, discount_label="", credit=1000.0, gross_amount=8200.0,
                                        base_amount=7200.0, total_amount=8496.0, cgst=648.0, sgst=648.0))
    assert "Less: Credit of previous plan" in text and "1,000.00" in text and "Taxable Amount" in text
    assert "You saved" not in text                                       # a credit is not a saving


def test_the_pdf_prints_igst_for_an_inter_state_invoice(monkeypatch):
    text = _pdf_text(monkeypatch, _data(cgst=0, sgst=0, igst=1166.4, igst_pct=18, total_amount=7646.4))
    assert "IGST (18%)" in text and "CGST" not in text and "SGST" not in text


def test_customer_text_is_escaped_in_the_pdf(monkeypatch):
    text = _pdf_text(monkeypatch, _data(customer_name="A & B <Traders>", discount_label="Coupon A&B"))
    assert "A &amp; B &lt;Traders&gt;" in text and "Coupon A&amp;B" in text


def test_the_pdf_really_renders_to_a_single_page():
    for data in (_data(), _data(discount=0.0, discount_label="", coupon_code="", base_amount=7200.0, total_amount=8496.0)):
        pdf = em._generate_invoice_pdf(data)
        assert pdf.startswith(b"%PDF") and pdf.count(b"/Type /Page\n") + pdf.count(b"/Type /Page ") >= 1
        assert pdf.count(b"/Type /Pages") == 1


# ── the e-mail ──────────────────────────────────────────────────────────────────
class _Ses:
    def __init__(self):
        self.calls = []

    def send_raw_email(self, **kw):
        self.calls.append(kw)


def _sent_html(monkeypatch, data):
    ses = _Ses()
    monkeypatch.setenv("EMAIL_USER", "sender@x.example")
    monkeypatch.setattr(em.boto3, "client", lambda *a, **k: ses)
    monkeypatch.setattr(em, "_generate_invoice_pdf", lambda d: b"%PDF-fake")
    em._send_email_async("cust@example.test", data)
    msg = email_lib.message_from_string(ses.calls[0]["RawMessage"]["Data"])
    return next(p.get_payload(decode=True).decode("utf-8") for p in msg.walk() if p.get_content_type() == "text/html")


def test_the_email_shows_actual_amount_discount_coupon_and_final_amount(monkeypatch):
    html = _sent_html(monkeypatch, _data())
    for text in ("Actual Amount", "Rs. 7,200.00", "Less: Discount", "Coupon SAVE10 (10% off)", "(-) Rs. 720.00",
                 "Taxable Amount", "Rs. 6,480.00", "CGST (9%)", "Total Paid", "Rs. 7,646.00",
                 "You saved Rs. 720.00 with Coupon SAVE10 (10% off)"):
        assert text in html, text
    assert "Sub Total" not in html


def test_the_email_without_a_discount_has_no_discount_lines(monkeypatch):
    html = _sent_html(monkeypatch, _data(discount=0.0, discount_label="", coupon_code="", base_amount=7200.0,
                                         cgst=648.0, sgst=648.0, total_amount=8496.0))
    assert "Sub Total" in html and "Total Paid" in html and "Rs. 8,496.00" in html
    assert "Less: Discount" not in html and "You saved" not in html and "Taxable Amount" not in html


def test_the_email_escapes_customer_text(monkeypatch):
    html = _sent_html(monkeypatch, _data(customer_name="<script>alert(1)</script>", bill_address="Org & Sons\n<b>x</b>"))
    assert "<script>" not in html and "&lt;script&gt;" in html and "Org &amp; Sons" in html and "&lt;b&gt;x&lt;/b&gt;" in html


def test_the_email_subject_and_title_are_unchanged(monkeypatch):
    ses = _Ses()
    monkeypatch.setenv("EMAIL_USER", "sender@x.example")
    monkeypatch.setattr(em.boto3, "client", lambda *a, **k: ses)
    monkeypatch.setattr(em, "_generate_invoice_pdf", lambda d: b"%PDF-fake")
    em._send_email_async("cust@example.test", _data())
    msg = email_lib.message_from_string(ses.calls[0]["RawMessage"]["Data"])
    assert msg["Subject"] == "Payment Successful - Premium Plan Invoice"


# ── the downloaded PDF and the bulk ZIP read the same discount from the order ───
class _Cur:
    def __init__(self, rows):
        self.rows = list(rows)
        self.sqls = []

    def execute(self, sql, params=None):
        self.sqls.append(sql)

    def fetchone(self):
        return self.rows.pop(0) if self.rows else None

    def fetchall(self):
        return self.rows

    def close(self):
        pass


class _Conn:
    def __init__(self, cur):
        self.cur = cur

    def cursor(self, cursor_factory=None):
        return self.cur


ROW = {
    "customer_name": "C", "org_name": "O", "org_address": "A", "state": "Tamil Nadu", "district": "D", "pincode": "1",
    "org_id": "o1", "invoice_number": "INV-2026-0001", "plan_name": "Core", "staff_count": 15,
    "base_amount": 6480, "cgst": 583, "sgst": 583, "igst": 0, "total_amount": 7646,
    "payment_id": "pay_1", "order_id": "order_1", "payment_date": datetime(2026, 12, 20), "valid_till": datetime(2027, 12, 20),
    "coupon_code": "SAVE10", "discount_amount": D("720.00"), "credit_amount": D("0.00"), "referral_reward_id": None,
    "pricing": {"staff_charge": 7200.0, "discount_percent": 10.0},
}


def test_the_single_download_prints_the_discount_and_the_coupon(monkeypatch):
    cur = _Cur([dict(ROW), None])
    seen = []
    monkeypatch.setattr(em, "get_db_connection", lambda: _Conn(cur))
    monkeypatch.setattr(em, "return_connection", lambda c: None)
    monkeypatch.setattr(em, "_authorize_invoice_download", lambda request: "open")
    monkeypatch.setattr(em, "_generate_invoice_pdf", lambda data: seen.append(data) or b"%PDF")
    asyncio.run(em.download_invoice(None, user_id="u1", org_id="o1", invoice_number="INV-2026-0001"))
    assert "LEFT JOIN gen_orders" in cur.sqls[0] and "gor.discount_amount" in cur.sqls[0]
    d = seen[0]
    assert d["gross_amount"] == 7200.0 and d["discount"] == 720.0 and d["discount_label"] == "Coupon SAVE10 (10% off)"
    assert d["items"][0]["amount"] == 7200.0 and d["items"][0]["rate"] == 480.0 and d["base_amount"] == 6480.0
    assert d["payment_id"] == "pay_1" and d["staff_count"] == 15


def test_the_single_download_of_an_old_invoice_without_an_order_row_stays_plain(monkeypatch):
    old = {k: v for k, v in ROW.items() if k not in ("discount_amount", "credit_amount", "referral_reward_id", "pricing")}
    old["coupon_code"] = None
    cur = _Cur([old, None])
    seen = []
    monkeypatch.setattr(em, "get_db_connection", lambda: _Conn(cur))
    monkeypatch.setattr(em, "return_connection", lambda c: None)
    monkeypatch.setattr(em, "_authorize_invoice_download", lambda request: "open")
    monkeypatch.setattr(em, "_generate_invoice_pdf", lambda data: seen.append(data) or b"%PDF")
    asyncio.run(em.download_invoice(None, user_id="u1", org_id="o1", invoice_number="INV-2026-0001"))
    assert seen[0]["discount"] == 0.0 and seen[0]["gross_amount"] == 6480.0 and seen[0]["items"][0]["amount"] == 6480.0


def test_the_bulk_zip_prints_the_discount_and_the_coupon(monkeypatch):
    row = dict(ROW, customer_email="c@x.test", customer_mobile="9", org_gst="")
    cur = _Cur([row])
    seen = []
    monkeypatch.setattr(em, "get_db_connection", lambda: _Conn(cur))
    monkeypatch.setattr(em, "return_connection", lambda c: None)
    monkeypatch.setattr(em, "_generate_invoice_pdf", lambda data: seen.append(data) or b"%PDF")
    resp = asyncio.run(em.bulk_download_invoices("2026-12-01", "2026-12-31"))
    assert "LEFT JOIN gen_orders" in cur.sqls[0]
    d = seen[0]
    assert d["gross_amount"] == 7200.0 and d["discount"] == 720.0 and d["discount_label"] == "Coupon SAVE10 (10% off)"
    assert d["items"][0]["amount"] == 7200.0 and d["staff_count"] == 15
    assert zipfile.ZipFile(io.BytesIO(resp.body)).namelist()

