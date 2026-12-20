import boto3
import json
import os
import logging
import threading
import io
import zipfile
from decimal import Decimal, ROUND_HALF_UP
from typing import Optional
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from email.mime.application import MIMEApplication
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import Response
from core_functions import operator_auth
from core_functions.operator_auth import require_operator
from utils import auth_token, signed_urls
from html import escape as _xml
from core_functions.db_function import get_db_connection, return_connection
from utils import branding
from psycopg2.extras import RealDictCursor
from dotenv import load_dotenv
from openpyxl import Workbook
from openpyxl.styles import Font, PatternFill, Alignment
from reportlab.lib.pagesizes import A4
from reportlab.lib import colors
from reportlab.lib.units import mm
from reportlab.platypus import (
    SimpleDocTemplate, Table, TableStyle,
    Paragraph, Spacer, HRFlowable,
)
from reportlab.platypus import Image as RLImage
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.enums import TA_CENTER, TA_RIGHT, TA_LEFT
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
 
load_dotenv()
logger = logging.getLogger(__name__)
 
router = APIRouter(prefix="/invoice", tags=["email"])
 
 
# ── Register DejaVu fonts for ₹ glyph support ────────────────────────────────
_FONT      = 'Helvetica'
_FONT_BOLD = 'Helvetica-Bold'
 
for _p in ['/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf',
           '/usr/share/fonts/dejavu/DejaVuSans.ttf',
           'C:/Windows/Fonts/arial.ttf']:
    if os.path.exists(_p):
        try:
            pdfmetrics.registerFont(TTFont('DejaVu', _p))
            _FONT = 'DejaVu'
        except Exception:
            pass
        break
 
for _p in ['/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf',
           '/usr/share/fonts/dejavu/DejaVuSans-Bold.ttf',
           'C:/Windows/Fonts/arialbd.ttf']:
    if os.path.exists(_p):
        try:
            pdfmetrics.registerFont(TTFont('DejaVu-Bold', _p))
            _FONT_BOLD = 'DejaVu-Bold'
        except Exception:
            pass
        break


def _seller_lines() -> list:
    """Plain-text legal-entity lines under the seller name (CIN, registered office, GSTIN, contact).
    Values come from the SELLER_* env settings (utils/branding.py); unset values are left out."""
    lines = []
    if branding.seller_cin():
        lines.append(f"CIN: {branding.seller_cin()}")
    lines.extend(branding.seller_address_lines())
    if branding.seller_gstin():
        lines.append(f"GSTIN: {branding.seller_gstin()}")
    if branding.seller_email():
        lines.append(f"Email: {branding.seller_email()}")
    if branding.seller_phone():
        lines.append(f"Phone: {branding.seller_phone()}")
    return lines


def _invoice_footer_html() -> str:
    """Footer links of the invoice e-mail: support/seller e-mail and website, each only when configured."""
    parts = []
    contact = branding.seller_contact_email()
    if contact:
        parts.append(f'<a href="mailto:{_xml(contact, quote=True)}" '
                     f'style="color:#2563EB;text-decoration:none;">{_xml(contact)}</a>')
    site = branding.website_url() or branding.support_url()
    if site:
        label = site.split('://', 1)[-1].rstrip('/')
        parts.append(f'<a href="{_xml(site, quote=True)}" '
                     f'style="color:#2563EB;text-decoration:none;">{_xml(label)}</a>')
    if not parts:
        parts.append(_xml(branding.app_name()))
    return '\n          &nbsp;|&nbsp;\n          '.join(parts)


def format_full_address(org_name: str, org_address: Optional[str] = None,
                         district: Optional[str] = None, state: Optional[str] = None,
                         pincode: Optional[str] = None) -> str:
    """Build a full multi-line billing/shipping address including pincode."""
    lines = [org_name or '']
    if org_address:
        lines.append(org_address)
    locality = ', '.join([p for p in [district, state] if p])
    if locality and pincode:
        lines.append(f"{locality} - {pincode}")
    elif locality:
        lines.append(locality)
    elif pincode:
        lines.append(f"PIN: {pincode}")
    return '\n'.join([l for l in lines if l])


DOWNLOAD_PATH = "/invoice/download"
BULK_DOWNLOAD_PATH = "/invoice/bulk-download"


def _download_link(row: dict, user_id: str, org_id: Optional[str]) -> str:
    """`download_url` of an invoice row: a signed, expiring link (15 minutes) when AUTH_TOKEN_SECRET is configured
    (utils/signed_urls.py), else the plain link of before."""
    params = {"user_id": row.get("user_id", user_id), "org_id": row.get("org_id", org_id) or "",
              "invoice_number": row.get("invoice_number") or ""}
    signed = signed_urls.sign_url(DOWNLOAD_PATH, params)
    if signed:
        return signed
    return f"{DOWNLOAD_PATH}?user_id={params['user_id']}&org_id={params['org_id']}&invoice_number={params['invoice_number']}"


def _invoice_row_to_dict(row: dict, user_id: str, org_id: Optional[str] = None) -> dict:
    """Normalize an invoice-table row for API responses."""
    return {
        "invoice_id": row.get("invoice_id"),
        "invoice_number": row.get("invoice_number"),
        "user_id": row.get("user_id", user_id),
        "org_id": row.get("org_id", org_id),
        "customer_name": row.get("customer_name"),
        "org_name": row.get("org_name"),
        "plan_name": row.get("plan_name"),
        "staff_count": row.get("staff_count"),
        "base_amount": float(row["base_amount"]) if row.get("base_amount") is not None else 0,
        "cgst": float(row["cgst"]) if row.get("cgst") is not None else 0,
        "sgst": float(row["sgst"]) if row.get("sgst") is not None else 0,
        "igst": float(row["igst"]) if row.get("igst") is not None else 0,
        "total_amount": float(row["total_amount"]) if row.get("total_amount") is not None else 0,
        "payment_id": row.get("payment_id"),
        "order_id": row.get("order_id"),
        "payment_date": str(row["payment_date"]) if row.get("payment_date") else None,
        "valid_till": str(row["valid_till"]) if row.get("valid_till") else None,
        "created_at": str(row["created_at"]) if row.get("created_at") else None,
        "download_url": _download_link(row, user_id, org_id),
    }
 
 
# ── Amount → Indian-English words ─────────────────────────────────────────────
def _num_to_words(n: float) -> str:
    ones = ['', 'One', 'Two', 'Three', 'Four', 'Five', 'Six', 'Seven', 'Eight',
            'Nine', 'Ten', 'Eleven', 'Twelve', 'Thirteen', 'Fourteen', 'Fifteen',
            'Sixteen', 'Seventeen', 'Eighteen', 'Nineteen']
    tens = ['', '', 'Twenty', 'Thirty', 'Forty', 'Fifty',
            'Sixty', 'Seventy', 'Eighty', 'Ninety']
 
    def below1000(x):
        if x < 20:   return ones[x]
        if x < 100:  return tens[x // 10] + (' ' + ones[x % 10] if x % 10 else '')
        return ones[x // 100] + ' Hundred' + (' ' + below1000(x % 100) if x % 100 else '')
 
    def convert(x):
        if x < 1000:      return below1000(x)
        if x < 100000:    return below1000(x // 1000) + ' Thousand' + (' ' + below1000(x % 1000) if x % 1000 else '')
        if x < 10000000:  return below1000(x // 100000) + ' Lakh'   + (' ' + convert(x % 100000) if x % 100000 else '')
        return below1000(x // 10000000) + ' Crore' + (' ' + convert(x % 10000000) if x % 10000000 else '')
 
    rupees = int(n)
    paise  = round((n - rupees) * 100)
    result = 'Indian Rupee ' + convert(rupees) if rupees else ''
    if paise:
        result += (' and ' if result else 'Indian Rupee ') + convert(paise) + ' Paise'
    return (result + ' Only') if result else 'Zero'
 
 
# ── Invoice money: how the amount the customer paid is made up ────────────────
# gen_invoices keeps only the amount AFTER the discount (base_amount) plus the GST. The order the invoice belongs to
# (gen_orders) keeps the rest: the discount, the credit of the previous plan, the coupon and the full price snapshot.
# `invoice_breakdown` turns that into the lines printed on the invoice, so the e-mail, the downloaded PDF and the
# bulk ZIP all show the same split-up:  actual amount - credit - discount = taxable amount (+ GST = total paid).
_CENT = Decimal("0.01")
PRICE_KEYS = ("gross_amount", "credit", "discount", "discount_label", "coupon_code")


def _dec(value) -> Decimal:
    """Decimal of a DB / JSON number; anything unusable counts as 0."""
    try:
        return Decimal(str(value)) if value is not None else Decimal(0)
    except Exception:
        return Decimal(0)


def _money(value) -> Decimal:
    return _dec(value).quantize(_CENT, ROUND_HALF_UP)


def _pct_text(value) -> str:
    """10 -> '10', 12.5 -> '12.5' (no trailing zeros)."""
    return format(_dec(value).quantize(_CENT, ROUND_HALF_UP).normalize(), "f")


def _inr(value) -> str:
    """Amount with Indian digit grouping: 7222 -> '7,222.00', 123456.5 -> '1,23,456.50'."""
    amount = _money(value)
    sign = "-" if amount < 0 else ""
    whole, frac = f"{abs(amount):.2f}".split(".")
    if len(whole) > 3:
        head, tail = whole[:-3], whole[-3:]
        groups = []
        while len(head) > 2:
            groups.insert(0, head[-2:])
            head = head[:-2]
        if head:
            groups.insert(0, head)
        whole = ",".join(groups + [tail])
    return f"{sign}{whole}.{frac}"


def _snapshot(value) -> dict:
    """gen_orders.pricing (jsonb): a dict from psycopg2, possibly a JSON string elsewhere; anything else is empty."""
    if isinstance(value, dict):
        return value
    if isinstance(value, (str, bytes)):
        try:
            parsed = json.loads(value)
        except Exception:
            return {}
        return parsed if isinstance(parsed, dict) else {}
    return {}


def discount_label(coupon_code=None, percent=None, referral: bool = False) -> str:
    """'Coupon SAVE10 (10% off)', 'Refer & Earn reward (15% off)' or plain 'Discount'."""
    pct = f" ({_pct_text(percent)}% off)" if percent is not None and _dec(percent) > 0 else ""
    code = (coupon_code or "").strip().upper()
    if code:
        return f"Coupon {code}{pct}"
    if referral:
        return f"Refer & Earn reward{pct}"
    return f"Discount{pct}"


def invoice_breakdown(base, order=None) -> dict:
    """The printed lines of one invoice. ``base`` is the taxable amount that was charged (after credit and discount).

    ``order`` is the gen_orders row, or any mapping with the same names: ``discount_amount``, ``credit_amount``,
    ``coupon_code``, ``referral_reward_id`` and the ``pricing`` snapshot (its ``staff_charge`` is the actual amount and
    ``discount_percent`` the coupon / reward percent). An order from before the price snapshot has none of these: the
    result is then a plain invoice with no discount line.

    The credit is derived as ``gross - base - discount`` so the printed lines always add up, even when the stored
    credit was larger than the charge. Returns floats keyed by ``PRICE_KEYS``.
    """
    order = order or {}
    snap = _snapshot(order.get("pricing"))
    base_d = _money(base)
    discount = max(Decimal(0), _money(order.get("discount_amount")))
    stored_credit = max(Decimal(0), _money(order.get("credit_amount")))
    if snap.get("staff_charge") is not None:
        gross = _money(snap.get("staff_charge"))
    else:
        gross = base_d + discount + stored_credit
    if gross < base_d + discount:           # a snapshot that does not add up: never print a negative credit
        gross = base_d + discount
    credit = gross - base_d - discount
    code = (order.get("coupon_code") or "").strip().upper()
    label = discount_label(code, snap.get("discount_percent"), bool(order.get("referral_reward_id"))) if discount > 0 else ""
    return {
        "gross_amount": float(gross),
        "credit": float(credit),
        "discount": float(discount),
        "discount_label": label,
        "coupon_code": code if discount > 0 else "",
    }


def invoice_price_fields(base, order, staff) -> dict:
    """``invoice_breakdown`` plus ``item_rate``: the actual amount per charged staff, the Rate of the single line item."""
    fields = invoice_breakdown(base, order)
    count = max(int(staff or 1), 1)
    fields["item_rate"] = float(_money(Decimal(str(fields["gross_amount"])) / count))
    return fields


def _invoice_totals(d: dict) -> dict:
    """What the totals block prints, shared by the PDF and the e-mail so both always agree."""
    base = _money(d.get("base_amount"))
    discount = _money(d.get("discount"))
    credit = _money(d.get("credit"))
    gross = _money(d.get("gross_amount")) if d.get("gross_amount") else base + discount + credit
    taxes = []
    igst, cgst, sgst = _money(d.get("igst")), _money(d.get("cgst")), _money(d.get("sgst"))
    gst_pct = _dec(d.get("gst_pct") or d.get("igst_pct") or 18)
    if igst > 0:
        taxes.append((f"IGST ({_pct_text(gst_pct)}%)", igst))
    half = _pct_text(gst_pct / 2)
    if cgst > 0:
        taxes.append((f"CGST ({half}%)", cgst))
    if sgst > 0:
        taxes.append((f"SGST ({half}%)", sgst))
    return {
        "gross": gross, "credit": credit, "discount": discount, "base": base,
        "discount_label": (d.get("discount_label") or "").strip(),
        "has_deductions": discount > 0 or credit > 0,
        "taxes": taxes,
        "total": _money(d.get("total_amount")),
    }


# ─────────────────────────────────────────────────────────────────────────────
def _generate_invoice_pdf(invoice_data: dict) -> bytes:
    """
    A corporate-style TAX INVOICE (A4):

      • navy rule, then logo + seller details (left) | TAX INVOICE + PAID badge (right)
      • meta strip   : Invoice No / Invoice Date / Due Date / Place of Supply
      • two cards    : Bill To  |  Subscription & payment (plan, staff, validity, payment and order id)
      • line items   : # | Item & Description | Qty | Rate | Amount        (Rate x Qty = the ACTUAL amount, before any discount)
      • bottom left  : amount in words, notes, the system-generated line
      • bottom right : totals - actual amount, plan credit, discount (with the coupon name), taxable amount,
                       CGST / SGST or IGST, TOTAL PAID - and a "you saved" note when a discount was applied

    invoice_data keys
    -----------------
    company_gstin (the customer's), customer_name, phone_number, customer_email, bill_address
    invoice_number, payment_date, due_date, place_of_supply, plan_name, staff_count, valid_till, payment_id, order_id
    items          : list of dicts {name, description, sac, qty, unit, rate, amount}
    gross_amount, credit, discount, discount_label, coupon_code      (see invoice_breakdown)
    base_amount (taxable), igst_pct, igst, cgst, sgst, total_amount
    terms_conditions, new_plan, previous_plan
    """

    # ── Colour tokens ────────────────────────────────────────────
    NAVY     = colors.HexColor('#12284C')
    ACCENT   = colors.HexColor('#2563EB')
    INK      = colors.HexColor('#1F2937')
    MUTED    = colors.HexColor('#6B7280')
    LINE     = colors.HexColor('#E5E7EB')
    SOFT     = colors.HexColor('#F4F7FB')
    GREEN    = colors.HexColor('#15803D')
    GREEN_BG = colors.HexColor('#ECFDF3')
    WHITE    = colors.white
    RS       = '₹' if _FONT != 'Helvetica' else 'Rs.'      # the rupee glyph needs a TrueType font (DejaVu / Arial)

    PAGE_W = A4[0] - 30 * mm   # 180 mm usable width
    d = invoice_data

    LOGO_PATH = branding.logo_path()   # static/<BRAND_LOGO_FILE>; text mark when the file is absent

    buffer = io.BytesIO()
    doc = SimpleDocTemplate(
        buffer, pagesize=A4,
        rightMargin=15 * mm, leftMargin=15 * mm,
        topMargin=12 * mm, bottomMargin=12 * mm,
    )
    story = []

    # ── Helpers ───────────────────────────────────────────────────
    def ps(name, size, bold=False, color=INK, align=TA_LEFT, leading=None):
        return ParagraphStyle(
            name, fontSize=size,
            fontName=_FONT_BOLD if bold else _FONT,
            textColor=color, alignment=align,
            leading=leading or size * 1.35,
            spaceAfter=0, spaceBefore=0,
        )

    def money(value):
        return f'{RS} {_inr(value)}'

    def esc(value):
        return _xml(str(value)) if value not in (None, '') else ''

    def multiline(value):
        return '<br/>'.join(_xml(line) for line in str(value or '').split('\n'))

    def no_pad(extra=None):
        base = [('LEFTPADDING', (0, 0), (-1, -1), 0), ('RIGHTPADDING', (0, 0), (-1, -1), 0),
                ('TOPPADDING', (0, 0), (-1, -1), 0), ('BOTTOMPADDING', (0, 0), (-1, -1), 0)]
        return TableStyle(base + (extra or []))

    # ═════════════════════════════════════════════════════════════
    # 1.  NAVY RULE + HEADER  -  logo + seller (left)  |  TAX INVOICE + PAID (right)
    # ═════════════════════════════════════════════════════════════
    story.append(Table([['']], colWidths=[PAGE_W], rowHeights=[2.4 * mm],
                       style=[('BACKGROUND', (0, 0), (-1, -1), NAVY)]))
    story.append(Spacer(1, 5 * mm))

    # Use os.path.exists to avoid lazy-load exception from RLImage
    if os.path.exists(LOGO_PATH):
        logo_el = RLImage(LOGO_PATH, width=18 * mm, height=18 * mm, kind='proportional')
    else:
        logo_el = Paragraph(f'<b>{_xml(branding.initials())}</b>', ps('gi', 16, bold=True, color=ACCENT))

    # Customer GSTIN (when the caller supplies one) is printed under Bill To below; the seller's own
    # legal-entity lines come from branding (SELLER_* env values), never from the invoice data.
    company_gstin = d.get('company_gstin', '')

    addr_text = '<br/>'.join(_xml(line) for line in _seller_lines())
    seller_block = Table(
        [[Paragraph(f'<b>{_xml(branding.seller_name())}</b>', ps('cn', 11, bold=True, color=NAVY))],
         [Paragraph(addr_text, ps('ca', 7, color=MUTED, leading=10))]],
        colWidths=[105 * mm],
    )
    seller_block.setStyle(no_pad([('TOPPADDING', (0, 1), (-1, 1), 2)]))

    left_block = Table([[logo_el, seller_block]], colWidths=[22 * mm, 105 * mm])
    left_block.setStyle(no_pad([('VALIGN', (0, 0), (-1, -1), 'MIDDLE')]))

    paid_badge = Table([['', Paragraph('PAID', ps('pd', 8, bold=True, color=WHITE, align=TA_CENTER))]],
                       colWidths=[35 * mm, 18 * mm])
    paid_badge.setStyle(TableStyle([
        ('BACKGROUND', (1, 0), (1, 0), GREEN), ('ROUNDEDCORNERS', [3, 3, 3, 3]),
        ('LEFTPADDING', (0, 0), (-1, -1), 0), ('RIGHTPADDING', (0, 0), (-1, -1), 0),
        ('TOPPADDING', (0, 0), (-1, -1), 2.5), ('BOTTOMPADDING', (0, 0), (-1, -1), 3),
    ]))
    right_block = Table(
        [[Paragraph('TAX INVOICE', ps('ti', 20, bold=True, color=NAVY, align=TA_RIGHT))],
         [Spacer(1, 1.5 * mm)],
         [paid_badge]],
        colWidths=[53 * mm],
    )
    right_block.setStyle(no_pad())

    header = Table([[left_block, right_block]], colWidths=[127 * mm, 53 * mm])
    header.setStyle(no_pad([('VALIGN', (0, 0), (-1, -1), 'TOP')]))
    story.append(header)
    story.append(Spacer(1, 5 * mm))

    # ═════════════════════════════════════════════════════════════
    # 2.  META STRIP
    # ═════════════════════════════════════════════════════════════
    payment_date    = d.get('payment_date', 'N/A')
    place_of_supply = d.get('place_of_supply') or branding.seller_place_of_supply() or 'N/A'

    def meta_cell(label, value):
        return [Paragraph(label.upper(), ps(f'ml_{label}', 6.5, bold=True, color=MUTED)),
                Spacer(1, 1 * mm),
                Paragraph(esc(value), ps(f'mv_{label}', 9, bold=True, color=INK))]

    meta = Table(
        [[meta_cell('Invoice No.',     d.get('invoice_number', 'N/A')),
          meta_cell('Invoice Date',    payment_date),
          meta_cell('Due Date',        d.get('due_date', payment_date)),
          meta_cell('Place of Supply', place_of_supply)]],
        colWidths=[45 * mm] * 4,
    )
    meta.setStyle(TableStyle([
        ('BACKGROUND',   (0, 0), (-1, -1), SOFT),
        ('ROUNDEDCORNERS', [4, 4, 4, 4]),
        ('LINEAFTER',    (0, 0), (-2, -1), 0.5, LINE),
        ('TOPPADDING',   (0, 0), (-1, -1), 7),
        ('BOTTOMPADDING',(0, 0), (-1, -1), 8),
        ('LEFTPADDING',  (0, 0), (-1, -1), 9),
        ('RIGHTPADDING', (0, 0), (-1, -1), 6),
        ('VALIGN',       (0, 0), (-1, -1), 'TOP'),
    ]))
    story.append(meta)
    story.append(Spacer(1, 5 * mm))

    # ═════════════════════════════════════════════════════════════
    # 3.  BILL TO  |  SUBSCRIPTION & PAYMENT
    # ═════════════════════════════════════════════════════════════
    customer_name = d.get('customer_name', 'N/A')
    bill_address  = d.get('bill_address', 'N/A')
    CARD_W = 88 * mm

    bill_rows = [[Paragraph('BILL TO', ps('bth', 6.5, bold=True, color=ACCENT))],
                 [Paragraph(f'<b>{esc(customer_name)}</b>', ps('bn', 10, bold=True, color=INK, leading=13))]]
    if d.get('phone_number'):
        bill_rows.append([Paragraph(f'Phone: {esc(d["phone_number"])}', ps('bp', 8, color=MUTED, leading=12))])
    contact_email = d.get('customer_email') or d.get('email')
    if contact_email:
        bill_rows.append([Paragraph(f'Email: {esc(contact_email)}', ps('be', 8, color=MUTED, leading=12))])
    bill_rows.append([Paragraph(multiline(bill_address), ps('ba', 8, color=MUTED, leading=12))])
    if company_gstin:
        bill_rows.append([Paragraph(f'GSTIN: {_xml(company_gstin)}', ps('bg', 8, color=MUTED, leading=12))])
    def card(rows, row_pad, extra=0):
        """A bordered card; `extra` stretches the bottom so two cards side by side get the same height."""
        tbl = Table(rows, colWidths=[CARD_W])
        tbl.setStyle(TableStyle([
            ('BOX', (0, 0), (-1, -1), 0.6, LINE), ('ROUNDEDCORNERS', [4, 4, 4, 4]),
            ('LEFTPADDING', (0, 0), (-1, -1), 10), ('RIGHTPADDING', (0, 0), (-1, -1), 10),
            ('TOPPADDING', (0, 0), (-1, -1), row_pad), ('BOTTOMPADDING', (0, 0), (-1, -1), row_pad),
            ('TOPPADDING', (0, 0), (-1, 0), 8), ('BOTTOMPADDING', (0, -1), (-1, -1), 8 + extra),
            ('VALIGN', (0, 0), (-1, -1), 'TOP'),
        ]))
        return tbl

    bill_c = card(bill_rows, 1.5)

    details = [('Plan', d.get('plan_name')), ('Staff', d.get('staff_count')), ('Valid till', d.get('valid_till')),
               ('Payment ID', d.get('payment_id')), ('Order ID', d.get('order_id'))]
    detail_rows = [[Paragraph(label, ps(f'dl_{label}', 7.5, color=MUTED)),
                    Paragraph(f'<b>{esc(value)}</b>', ps(f'dv_{label}', 7.5, bold=True, color=INK))]
                   for label, value in details if value not in (None, '', 'N/A')]
    pay_rows = [[Paragraph('SUBSCRIPTION &amp; PAYMENT', ps('sph', 6.5, bold=True, color=ACCENT))]]
    if detail_rows:
        inner = Table(detail_rows, colWidths=[22 * mm, CARD_W - 20 - 22 * mm])
        inner.setStyle(no_pad([('TOPPADDING', (0, 0), (-1, -1), 2.2), ('BOTTOMPADDING', (0, 0), (-1, -1), 2.2),
                               ('VALIGN', (0, 0), (-1, -1), 'TOP')]))
        pay_rows.append([inner])
    pay_c = card(pay_rows, 0)
    gap = bill_c.wrap(CARD_W, 10000)[1] - pay_c.wrap(CARD_W, 10000)[1]
    if gap > 0.5:
        pay_c = card(pay_rows, 0, gap)
    elif gap < -0.5:
        bill_c = card(bill_rows, 1.5, -gap)

    cards = Table([[bill_c, '', pay_c]], colWidths=[CARD_W, PAGE_W - 2 * CARD_W, CARD_W])
    cards.setStyle(no_pad([('VALIGN', (0, 0), (-1, -1), 'TOP')]))
    story.append(cards)
    story.append(Spacer(1, 6 * mm))

    # ═════════════════════════════════════════════════════════════
    # 4.  LINE ITEMS  -  # | Item & Description | Qty | Rate | Amount
    # ═════════════════════════════════════════════════════════════
    items = d.get('items', [])
    COL_W = [9 * mm, 85 * mm, 20 * mm, 32 * mm, 34 * mm]

    def th(text, align=TA_LEFT):
        return Paragraph(f'<b>{text}</b>', ps(f'th_{text}', 8, bold=True, color=WHITE, align=align))

    rows = [[th('#', TA_CENTER), th('Item &amp; Description'), th('Qty', TA_CENTER),
             th('Rate', TA_RIGHT), th('Amount', TA_RIGHT)]]

    for idx, item in enumerate(items, 1):
        # Description cell: bold name + sub-text description + SAC
        desc = f'<b>{esc(item.get("name", ""))}</b>'
        if item.get('description'):
            desc += f'<br/><font size="7.5" color="#6B7280">{esc(item["description"])}</font>'
        if item.get('sac'):
            desc += f'<br/><font size="7" color="#9CA3AF">SAC: {esc(item["sac"])}</font>'

        # Qty cell: number + unit on second line
        qty = esc(item.get('qty', ''))
        if item.get('unit'):
            qty += f'<br/><font size="7" color="#9CA3AF">{esc(item["unit"])}</font>'

        rows.append([
            Paragraph(str(idx),                  ps(f'n{idx}', 8, color=MUTED, align=TA_CENTER)),
            Paragraph(desc,                      ps(f'd{idx}', 8, color=INK, leading=12)),
            Paragraph(qty,                       ps(f'q{idx}', 8, color=INK, align=TA_CENTER)),
            Paragraph(_inr(item.get('rate', 0)),   ps(f'r{idx}', 8, color=INK, align=TA_RIGHT)),
            Paragraph(_inr(item.get('amount', 0)), ps(f'a{idx}', 8, bold=True, color=INK, align=TA_RIGHT)),
        ])

    item_style = [
        ('BACKGROUND',   (0, 0), (-1, 0),  NAVY),
        ('ROUNDEDCORNERS', [4, 4, 0, 0]),
        ('LINEBELOW',    (0, 1), (-1, -1), 0.5, LINE),
        ('VALIGN',       (0, 0), (-1, -1), 'TOP'),
        ('VALIGN',       (0, 0), (-1, 0),  'MIDDLE'),
        ('TOPPADDING',   (0, 0), (-1, 0),  7),
        ('BOTTOMPADDING',(0, 0), (-1, 0),  7),
        ('TOPPADDING',   (0, 1), (-1, -1), 8),
        ('BOTTOMPADDING',(0, 1), (-1, -1), 8),
        ('LEFTPADDING',  (0, 0), (-1, -1), 6),
        ('RIGHTPADDING', (0, 0), (-1, -1), 6),
    ]
    items_tbl = Table(rows, colWidths=COL_W)
    items_tbl.setStyle(TableStyle(item_style))
    story.append(items_tbl)
    story.append(Spacer(1, 5 * mm))

    # ═════════════════════════════════════════════════════════════
    # 5.  BOTTOM SECTION
    #     Left : amount in words, payment note, terms / plan notes, system-generated line
    #     Right: totals + "you saved" note
    # ═════════════════════════════════════════════════════════════
    totals       = _invoice_totals(d)
    terms_text   = d.get('terms_conditions', '')
    new_plan     = d.get('new_plan', '')
    prev_plan    = d.get('previous_plan', '')
    amount_words = _num_to_words(float(totals['total']))

    # ── Left column ───────────────────────────────────────────────
    lrows = [
        [Paragraph('AMOUNT IN WORDS', ps('tiwh', 6.5, bold=True, color=ACCENT))],
        [Paragraph(f'<i>{esc(amount_words)}</i>', ps('tiwv', 8.5, color=INK, leading=12))],
        [Spacer(1, 3 * mm)],
    ]
    if payment_date and payment_date != 'N/A':
        lrows.append([Paragraph('PAYMENT', ps('pnh', 6.5, bold=True, color=ACCENT))])
        lrows.append([Paragraph(f'Payment received on {esc(payment_date)}.', ps('pnv', 8, color=MUTED, leading=12))])
        lrows.append([Spacer(1, 3 * mm)])

    if terms_text or new_plan or prev_plan:
        lrows.append([Paragraph('TERMS &amp; CONDITIONS', ps('tch', 6.5, bold=True, color=ACCENT))])
        for line in (terms_text or '').split('\n'):
            if line.strip():
                lrows.append([Paragraph(esc(line.strip()), ps('tcv', 8, color=MUTED, leading=12))])

        if new_plan:
            lrows.append([Spacer(1, 2 * mm)])
            lrows.append([Paragraph('<b>New Plan</b>', ps('nph', 8, bold=True, color=INK))])
            for line in new_plan.split('\n'):
                if line.strip():
                    lrows.append([Paragraph(esc(line.strip()), ps('npv', 8, color=MUTED, leading=12))])

        if prev_plan:
            lrows.append([Spacer(1, 2 * mm)])
            for line in prev_plan.split('\n'):
                if line.strip():
                    lrows.append([Paragraph(esc(line.strip()), ps('ppv', 8, color=MUTED, leading=12))])
        lrows.append([Spacer(1, 3 * mm)])

    # No signature image: the invoice is system generated.
    lrows.append([Paragraph('This is system generated invoice, no sign required',
                            ps('sl', 7.5, color=MUTED, leading=11))])

    left_tbl = Table(lrows, colWidths=[93 * mm])
    left_tbl.setStyle(no_pad([('TOPPADDING', (0, 0), (-1, -1), 1.5), ('BOTTOMPADDING', (0, 0), (-1, -1), 1.5),
                              ('RIGHTPADDING', (0, 0), (-1, -1), 8), ('VALIGN', (0, 0), (-1, -1), 'TOP')]))

    # ── Totals ────────────────────────────────────────────────────
    def label(text, sub=None, color=INK):
        markup = esc(text)
        if sub:
            markup += f'<br/><font size="7" color="#15803D">{esc(sub)}</font>'
        return Paragraph(markup, ps('tl', 8.5, color=color, leading=11))

    def value(text, color=INK, bold=False, size=8.5):
        return Paragraph(text, ps('tv', size, bold=bold, color=color, align=TA_RIGHT, leading=11))

    srows = []
    srows.append([label('Actual Amount' if totals['has_deductions'] else 'Sub Total'), value(money(totals['gross']))])
    if totals['credit'] > 0:
        srows.append([label('Less: Credit of previous plan'), value(f'(-) {money(totals["credit"])}')])
    if totals['discount'] > 0:
        srows.append([label('Less: Discount', totals['discount_label'], GREEN),
                      value(f'(-) {money(totals["discount"])}', GREEN)])
    if totals['has_deductions']:
        srows.append([label('Taxable Amount'), value(money(totals['base']), bold=True)])
    for tax_label, tax_amount in totals['taxes']:
        srows.append([label(tax_label), value(money(tax_amount))])
    n_body = len(srows)
    srows.append([Paragraph('<b>Total Paid</b>', ps('ts', 10, bold=True, color=WHITE)),
                  Paragraph(f'<b>{money(totals["total"])}</b>', ps('tt', 11, bold=True, color=WHITE, align=TA_RIGHT))])

    sum_style = [
        ('TOPPADDING',   (0, 0), (-1, -1), 5),
        ('BOTTOMPADDING',(0, 0), (-1, -1), 5),
        ('LEFTPADDING',  (0, 0), (-1, -1), 8),
        ('RIGHTPADDING', (0, 0), (-1, -1), 8),
        ('VALIGN',       (0, 0), (-1, -1), 'MIDDLE'),
        ('BACKGROUND',   (0, n_body), (-1, n_body), NAVY),
        ('TOPPADDING',   (0, n_body), (-1, n_body), 8),
        ('BOTTOMPADDING',(0, n_body), (-1, n_body), 8),
        ('ROUNDEDCORNERS', [0, 0, 4, 4]),
    ]
    for r in range(n_body):
        sum_style.append(('LINEBELOW', (0, r), (-1, r), 0.5, LINE))
    sum_tbl = Table(srows, colWidths=[47 * mm, 35 * mm])
    sum_tbl.setStyle(TableStyle(sum_style))

    right_rows = [[sum_tbl]]
    if totals['discount'] > 0:
        saved_text = f'You saved {money(totals["discount"])}'
        if totals['discount_label']:
            saved_text += f' with {esc(totals["discount_label"])}'
        saved = Table([[Paragraph(saved_text, ps('sv', 8, bold=True, color=GREEN, align=TA_CENTER, leading=11))]],
                      colWidths=[82 * mm])
        saved.setStyle(TableStyle([
            ('BACKGROUND', (0, 0), (-1, -1), GREEN_BG), ('ROUNDEDCORNERS', [4, 4, 4, 4]),
            ('TOPPADDING', (0, 0), (-1, -1), 6), ('BOTTOMPADDING', (0, 0), (-1, -1), 7),
            ('LEFTPADDING', (0, 0), (-1, -1), 6), ('RIGHTPADDING', (0, 0), (-1, -1), 6),
        ]))
        right_rows += [[Spacer(1, 3 * mm)], [saved]]
    right_tbl = Table(right_rows, colWidths=[82 * mm])
    right_tbl.setStyle(no_pad([('VALIGN', (0, 0), (-1, -1), 'TOP')]))

    story.append(Table([[left_tbl, right_tbl]], colWidths=[98 * mm, 82 * mm],
                       style=no_pad([('VALIGN', (0, 0), (-1, -1), 'TOP')])))

    # ── Thank-you line ────────────────────────────────────────────
    story.append(Spacer(1, 10 * mm))
    story.append(HRFlowable(width='100%', thickness=0.6, color=LINE))
    story.append(Spacer(1, 2.5 * mm))
    story.append(Paragraph(f'Thank you for choosing {_xml(branding.app_name())}.',
                           ps('ty', 8, color=MUTED, align=TA_CENTER)))

    doc.build(story)
    return buffer.getvalue()


# ─────────────────────────────────────────────────────────────────────────────

# Colours of the invoice e-mail (the same family as the PDF)
_H_NAVY, _H_ACCENT, _H_INK, _H_MUTED = '#12284C', '#2563EB', '#1F2937', '#6B7280'
_H_LINE, _H_SOFT, _H_GREEN, _H_GREEN_BG = '#E5E7EB', '#F4F7FB', '#15803D', '#ECFDF3'


def _build_items_html(items: list) -> str:
    """Rows of the line-items table (inline styles only: mail clients drop <style> blocks)."""
    rows = []
    for i, item in enumerate(items, 1):
        desc_html = ''
        if item.get('description'):
            desc_html += f'<div style="font-size:11px;color:{_H_MUTED};margin-top:2px;">{_xml(str(item["description"]))}</div>'
        if item.get('sac'):
            desc_html += f'<div style="font-size:10px;color:#9CA3AF;margin-top:2px;">SAC: {_xml(str(item["sac"]))}</div>'
        qty_html = _xml(str(item.get('qty', '')))
        if item.get('unit'):
            qty_html += f'<div style="font-size:10px;color:#9CA3AF;">{_xml(str(item["unit"]))}</div>'
        cell = f'padding:12px 6px;border-bottom:1px solid {_H_LINE};font-size:12px;color:{_H_INK};vertical-align:top;'
        rows.append(f"""
            <tr>
              <td style="{cell}color:{_H_MUTED};text-align:center;">{i}</td>
              <td style="{cell}"><b>{_xml(str(item.get('name', '')))}</b>{desc_html}</td>
              <td style="{cell}text-align:center;">{qty_html}</td>
              <td style="{cell}text-align:right;white-space:nowrap;">{_inr(item.get('rate', 0))}</td>
              <td style="{cell}text-align:right;white-space:nowrap;font-weight:700;">{_inr(item.get('amount', 0))}</td>
            </tr>""")
    return ''.join(rows)


def _totals_html(totals: dict) -> str:
    """The totals block: actual amount, credit, discount (with the coupon name), taxable amount, GST, total paid."""
    row = f'padding:7px 12px;border-bottom:1px solid {_H_LINE};font-size:12px;'

    def line(label, amount, sub='', color=_H_INK, bold=False):
        sub_html = f'<div style="font-size:10px;color:{_H_GREEN};margin-top:1px;">{_xml(sub)}</div>' if sub else ''
        weight = 'font-weight:700;' if bold else ''
        return (f'<tr><td style="{row}color:{color};">{_xml(label)}{sub_html}</td>'
                f'<td style="{row}color:{color};text-align:right;white-space:nowrap;{weight}">{amount}</td></tr>')

    rows = [line('Actual Amount' if totals['has_deductions'] else 'Sub Total', f'Rs. {_inr(totals["gross"])}')]
    if totals['credit'] > 0:
        rows.append(line('Less: Credit of previous plan', f'(-) Rs. {_inr(totals["credit"])}'))
    if totals['discount'] > 0:
        rows.append(line('Less: Discount', f'(-) Rs. {_inr(totals["discount"])}', totals['discount_label'], _H_GREEN))
    if totals['has_deductions']:
        rows.append(line('Taxable Amount', f'Rs. {_inr(totals["base"])}', bold=True))
    for tax_label, tax_amount in totals['taxes']:
        rows.append(line(tax_label, f'Rs. {_inr(tax_amount)}'))
    body = ''.join(rows)
    return f"""
        <table style="width:100%;border-collapse:collapse;">{body}
          <tr>
            <td style="padding:12px;background:{_H_NAVY};color:#fff;font-size:14px;font-weight:700;
                       border-radius:0 0 0 8px;">Total Paid</td>
            <td style="padding:12px;background:{_H_NAVY};color:#fff;font-size:16px;font-weight:700;
                       text-align:right;white-space:nowrap;border-radius:0 0 8px 0;">Rs. {_inr(totals["total"])}</td>
          </tr>
        </table>"""


def _build_invoice_html(d: dict) -> str:
    """The body of the invoice e-mail: header, payment confirmation, invoice details, Bill To, line items and totals."""
    app_name_html     = _xml(branding.app_name())
    seller_name_html  = _xml(branding.seller_name())
    seller_lines_html = '<br/>'.join(_xml(line) for line in _seller_lines())
    footer_html       = _invoice_footer_html()
    totals            = _invoice_totals(d)

    def esc(value):
        return _xml(str(value)) if value not in (None, '') else ''

    customer      = esc(d.get('customer_name', 'N/A'))
    plan_name     = esc(d.get('plan_name') or 'Subscription')
    payment_date  = esc(d.get('payment_date', 'N/A'))
    due_date      = esc(d.get('due_date', d.get('payment_date', 'N/A')))
    place         = esc(d.get('place_of_supply') or branding.seller_place_of_supply() or 'N/A')
    invoice_no    = esc(d.get('invoice_number', 'N/A'))
    bill_address  = '<br/>'.join(_xml(line) for line in str(d.get('bill_address', '') or '').split('\n'))
    email_addr    = d.get('customer_email') or d.get('email')
    gstin         = d.get('company_gstin')

    contact_html = ''
    if d.get('phone_number'):
        contact_html += f'<div style="font-size:11px;color:{_H_MUTED};margin-top:3px;">Phone: {esc(d["phone_number"])}</div>'
    if email_addr:
        contact_html += f'<div style="font-size:11px;color:{_H_MUTED};margin-top:3px;">Email: {esc(email_addr)}</div>'
    gstin_html = (f'<div style="font-size:11px;color:{_H_MUTED};margin-top:3px;">GSTIN: {_xml(str(gstin))}</div>'
                  if gstin else '')

    details = [('Plan', d.get('plan_name')), ('Staff', d.get('staff_count')), ('Valid till', d.get('valid_till')),
               ('Payment ID', d.get('payment_id')), ('Order ID', d.get('order_id'))]
    detail_rows = ''.join(
        f'<tr><td style="padding:3px 0;font-size:11px;color:{_H_MUTED};width:78px;vertical-align:top;">{label}</td>'
        f'<td style="padding:3px 0;font-size:11px;color:{_H_INK};font-weight:700;overflow-wrap:anywhere;word-break:break-word;">{esc(value)}</td></tr>'
        for label, value in details if value not in (None, '', 'N/A'))

    saved_html = ''
    if totals['discount'] > 0:
        with_label = f' with {_xml(totals["discount_label"])}' if totals['discount_label'] else ''
        saved_html = (f'<div style="margin-top:12px;padding:10px 12px;background:{_H_GREEN_BG};border-radius:8px;'
                      f'font-size:12px;font-weight:700;color:{_H_GREEN};text-align:center;">'
                      f'You saved Rs. {_inr(totals["discount"])}{with_label}</div>')

    label_style = f'font-size:10px;font-weight:700;letter-spacing:.6px;text-transform:uppercase;color:{_H_MUTED};'
    value_style = f'font-size:13px;font-weight:700;color:{_H_INK};padding-top:3px;'
    card_head   = f'font-size:10px;font-weight:700;letter-spacing:.6px;text-transform:uppercase;color:{_H_ACCENT};margin-bottom:8px;'
    th          = (f'padding:10px 6px;background:{_H_NAVY};color:#fff;font-size:10px;font-weight:700;'
                   f'letter-spacing:.3px;text-transform:uppercase;')

    return f"""<!DOCTYPE html>
<html>
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <title>Invoice – {app_name_html}</title>
  <style>
    @media only screen and (max-width:540px) {{ .card {{ width:100% !important; margin-right:0 !important; }} }}
  </style>
</head>
<body style="margin:0;padding:0;font-family:Arial,Helvetica,sans-serif;background:#EEF2F7;">
  <div style="display:none;max-height:0;overflow:hidden;opacity:0;color:#EEF2F7;">
    Payment of Rs. {_inr(totals["total"])} received for your {plan_name} plan. Invoice {invoice_no} is attached.
  </div>
  <div style="padding:24px 12px;">
    <div style="max-width:680px;margin:0 auto;background:#fff;border-radius:14px;overflow:hidden;
                box-shadow:0 8px 28px rgba(18,40,76,0.12);">

      <!-- Header -->
      <div style="background:{_H_NAVY};padding:24px;">
        <table style="width:100%;border-collapse:collapse;">
          <tr>
            <td style="font-size:19px;font-weight:700;color:#fff;vertical-align:top;">{seller_name_html}</td>
            <td style="text-align:right;vertical-align:top;">
              <div style="font-size:20px;font-weight:800;color:#fff;letter-spacing:1.5px;">TAX INVOICE</div>
              <div style="font-size:11px;color:#A8B8D4;margin-top:4px;"># {invoice_no}</div>
            </td>
          </tr>
          <tr>
            <td colspan="2" style="font-size:10px;color:#A8B8D4;padding-top:8px;line-height:1.6;">{seller_lines_html}</td>
          </tr>
        </table>
      </div>
      <div style="height:4px;background:{_H_ACCENT};"></div>

      <!-- Payment confirmation -->
      <div style="padding:24px 24px 4px;">
        <div style="display:inline-block;padding:4px 12px;background:{_H_GREEN_BG};color:{_H_GREEN};
                    border-radius:999px;font-size:11px;font-weight:700;letter-spacing:.6px;">PAYMENT RECEIVED</div>
        <div style="font-size:20px;font-weight:700;color:{_H_INK};margin-top:12px;">Thank you, {customer}!</div>
        <div style="font-size:13px;color:{_H_MUTED};margin-top:6px;line-height:1.6;">
          We have received your payment of <b style="color:{_H_INK};">Rs. {_inr(totals["total"])}</b>
          for the <b style="color:{_H_INK};">{plan_name}</b> plan. Your invoice is shown below and attached as a PDF.
        </div>
      </div>

      <!-- Invoice details -->
      <div style="margin:18px 24px 0;padding:14px 18px;background:{_H_SOFT};border-radius:10px;">
        <table style="width:100%;border-collapse:collapse;">
          <tr>
            <td style="width:50%;vertical-align:top;padding:4px 8px 10px 0;"><div style="{label_style}">Invoice No.</div><div style="{value_style}">{invoice_no}</div></td>
            <td style="width:50%;vertical-align:top;padding:4px 0 10px 8px;"><div style="{label_style}">Invoice Date</div><div style="{value_style}">{payment_date}</div></td>
          </tr>
          <tr>
            <td style="width:50%;vertical-align:top;padding:4px 8px 0 0;"><div style="{label_style}">Due Date</div><div style="{value_style}">{due_date}</div></td>
            <td style="width:50%;vertical-align:top;padding:4px 0 0 8px;"><div style="{label_style}">Place of Supply</div><div style="{value_style}">{place}</div></td>
          </tr>
        </table>
      </div>

      <!-- Bill To / Subscription & payment -->
      <div style="padding:16px 24px 0;font-size:0;">
        <div class="card" style="display:inline-block;vertical-align:top;box-sizing:border-box;width:49%;min-width:240px;
                    margin:0 1% 8px 0;padding:16px 18px;border:1px solid {_H_LINE};border-radius:10px;">
          <div style="{card_head}">Bill To</div>
          <div style="font-size:14px;font-weight:700;color:{_H_INK};">{customer}</div>
          {contact_html}
          <div style="font-size:11px;color:{_H_MUTED};margin-top:3px;line-height:1.6;">{bill_address}</div>
          {gstin_html}
        </div><div class="card" style="display:inline-block;vertical-align:top;box-sizing:border-box;width:49%;min-width:240px;
                    margin:0 0 8px 0;padding:16px 18px;border:1px solid {_H_LINE};border-radius:10px;">
          <div style="{card_head}">Subscription &amp; Payment</div>
          <table style="width:100%;border-collapse:collapse;">{detail_rows}</table>
        </div>
      </div>

      <!-- Items -->
      <div style="padding:14px 24px 0;">
        <table style="width:100%;border-collapse:collapse;">
          <thead>
            <tr>
              <th style="{th}text-align:center;border-radius:8px 0 0 0;width:28px;">#</th>
              <th style="{th}text-align:left;">Item &amp; Description</th>
              <th style="{th}text-align:center;">Qty</th>
              <th style="{th}text-align:right;">Rate</th>
              <th style="{th}text-align:right;border-radius:0 8px 0 0;">Amount</th>
            </tr>
          </thead>
          <tbody>
            {_build_items_html(d.get('items', []))}
          </tbody>
        </table>
      </div>

      <!-- Totals -->
      <div style="padding:18px 24px 26px;">
        <div style="max-width:340px;margin-left:auto;">
          {_totals_html(totals)}
          {saved_html}
        </div>
        <div style="font-size:11px;color:{_H_MUTED};margin-top:16px;line-height:1.6;">
          Amount in words: <i>{_xml(_num_to_words(float(totals["total"])))}</i><br/>
          This is a system generated invoice and does not need a signature.
        </div>
      </div>

      <!-- Footer -->
      <div style="background:{_H_SOFT};border-top:1px solid {_H_LINE};padding:16px 24px;text-align:center;">
        <p style="margin:0 0 4px;font-size:12px;color:{_H_INK};font-weight:700;">Thank you for choosing {app_name_html}.</p>
        <p style="margin:0;font-size:12px;color:{_H_MUTED};">
          {footer_html}
        </p>
      </div>

    </div>
  </div>
</body>
</html>"""


def _send_email_async(to_email: str, invoice_data: dict):
    try:
        email_user = os.getenv('EMAIL_USER')
        ses_region = os.getenv('AWS_SES_REGION', 'ap-south-1')

        if not email_user:
            logger.error("EMAIL_USER not configured")
            return

        pdf_bytes = _generate_invoice_pdf(invoice_data)

        msg = MIMEMultipart('mixed')
        msg['Subject'] = (
            f"Payment Successful - "
            f"{invoice_data.get('plan_name', 'Subscription')} Plan Invoice"
        )
        msg['From'] = email_user
        msg['To']   = to_email

        msg.attach(MIMEText(_build_invoice_html(invoice_data), 'html'))

        pdf_part = MIMEApplication(pdf_bytes, _subtype='pdf')
        pdf_part.add_header('Content-Disposition', 'attachment',
                            filename=branding.invoice_pdf_filename())
        msg.attach(pdf_part)

        ses = boto3.client('ses', region_name=ses_region)
        ses.send_raw_email(
            Source=email_user,
            Destinations=[to_email],
            RawMessage={'Data': msg.as_string()},
        )
        logger.info(f"Invoice email sent to {to_email}")

    except Exception as e:
        logger.error(f"Failed to send email to {to_email}: {str(e)}")


def send_invoice_email(to_email: str, invoice_data: dict):
    """Fire-and-forget: send invoice email in a background thread."""
    thread = threading.Thread(target=_send_email_async, args=(to_email, invoice_data))
    thread.daemon = True
    thread.start()
    logger.info(f"Email sending initiated for {to_email}")
 
 
# ─────────────────────────────────────────────────────────────────────────────
 
@router.get("/details")
async def get_invoice_details(user_id: str, org_id: Optional[str] = None):
    conn   = None
    cursor = None
    try:
        conn   = get_db_connection()
        cursor = conn.cursor(cursor_factory=RealDictCursor)
 
        cursor.execute("""
            SELECT
                u.name              AS client_name,
                u.mobile_number     AS phone,
                u.email,
                ps.start_date       AS plan_start_date,
                ps.end_date         AS plan_end_date,
                gp.plan_name,
                gp.plan_month       AS plan_duration_months,
                gi.total_amount     AS amount_paid,
                gi.invoice_number,
                gi.base_amount,
                gi.cgst,
                gi.sgst,
                gi.payment_date,
                gi.igst,
                gi.razorpay_payment_id AS payment_id,
                gi.razorpay_order_id   AS order_id,
                gi.valid_till,
                gi.created_at
            FROM users u
            LEFT JOIN org_info             o   ON u.org_id   = o.org_id
            LEFT JOIN subscription ps  ON u.org_id   = ps.org_id
                                               AND ps.status  = 'ACTIVE'
            LEFT JOIN gen_plans             gp  ON ps.plan_id  = gp.plan_id
            LEFT JOIN gen_invoices          gi  ON gi.user_id  = u.user_id
            WHERE u.user_id = %s
              AND (%s IS NULL OR gi.org_id = %s)
            ORDER BY gi.created_at DESC
            LIMIT 1
        """, (user_id, org_id, org_id))

        result = cursor.fetchone()
        if not result:
            return {"success": False, "message": "No invoice found"}
 
        plan_name = result['plan_name'] or ''
        pln_lower = plan_name.lower()
        if 'business' in pln_lower:
            subscription_type = 'Business Premium'
        elif 'premium' in pln_lower:
            subscription_type = 'Premium'
        elif 'standard' in pln_lower:
            subscription_type = 'Standard'
        elif 'basic' in pln_lower:
            subscription_type = 'Basic'
        else:
            subscription_type = plan_name
 
        months        = result['plan_duration_months'] or 1
        plan_duration = '1 Month' if months == 1 else f'{months} Months'
 
        total_amount = float(result['amount_paid'])  if result['amount_paid']  else 0
        base_amount  = float(result['base_amount'])  if result['base_amount']  else total_amount / 1.18
        igst         = float(result.get('igst') or 0)    # inter-state invoice: no CGST / SGST to back-fill
        cgst         = float(result['cgst'])         if result['cgst']         else (0.0 if igst else base_amount * 0.09)
        sgst         = float(result['sgst'])         if result['sgst']         else (0.0 if igst else base_amount * 0.09)
 
        return {
            "success": True,
            "data": {
                "client_name":       result['client_name'],
                "phone":             result['phone'],
                "email":             result['email'],
                "invoice_number":    result.get('invoice_number', 'N/A'),
                "payment_id":        result.get('payment_id', 'N/A'),
                "payment_date":      str(result['payment_date']) if result.get('payment_date') else None,
                "subscription_type": subscription_type,
                "plan_duration":     plan_duration,
                "plan_start_date":   str(result['plan_start_date']) if result['plan_start_date'] else None,
                "plan_end_date":     str(result['plan_end_date'])   if result['plan_end_date']   else None,
                "plan_amount":       base_amount,
                "cgst":              cgst,
                "sgst":              sgst,
                "amount_paid":       total_amount,
                "order_id":          result.get('order_id', 'N/A'),
                "valid_till":        str(result['valid_till']) if result.get('valid_till') else None,
            },
        }
 
    except Exception as e:
        logger.error("Error fetching invoice: %s", e, exc_info=True)
        raise HTTPException(status_code=500, detail="Error fetching invoice")
    finally:
        if cursor:
            cursor.close()
        if conn:
            return_connection(conn)


@router.get("/history")
async def get_invoice_history(user_id: str, org_id: str):
    conn = None
    cursor = None
    try:
        if not user_id or not org_id:
            raise HTTPException(status_code=400, detail="user_id and org_id are required")

        conn = get_db_connection()
        cursor = conn.cursor(cursor_factory=RealDictCursor)

        cursor.execute("""
            SELECT
                gi.invoice_id,
                gi.invoice_number,
                gi.user_id,
                gi.org_id,
                u.name                  AS customer_name,
                o.org_name,
                gi.plan_name,
                gi.staff_count,
                gi.base_amount,
                gi.cgst,
                gi.sgst,
                gi.total_amount,
                gi.igst,
                gi.razorpay_payment_id  AS payment_id,
                gi.razorpay_order_id    AS order_id,
                gi.payment_date,
                gi.valid_till,
                gi.created_at
            FROM gen_invoices gi
            JOIN users u ON u.user_id = gi.user_id
            JOIN org_info o ON o.org_id = gi.org_id
            WHERE gi.user_id = %s
              AND gi.org_id = %s
            ORDER BY gi.created_at DESC, gi.payment_date DESC
        """, (user_id, org_id))

        rows = cursor.fetchall()
        history = [_invoice_row_to_dict(row, user_id, org_id) for row in rows]

        return {
            "success": True,
            "count": len(history),
            "data": history,
        }

    except HTTPException:
        raise
    except Exception as e:
        logger.error("Error fetching invoice history: %s", e, exc_info=True)
        raise HTTPException(status_code=500, detail="Error fetching invoice history")
    finally:
        if cursor:
            cursor.close()
        if conn:
            return_connection(conn)


def _authorize_invoice_download(request: Request) -> str:
    """Who may fetch an invoice PDF (the route is public in auth_policy, this is its own gate):
      * a valid, unexpired signature (`exp` + `sig` of /invoice/history `download_url`)      -> "signed"
      * REQUIRE_AUTH off: the legacy unsigned call, as before                                -> "open"
      * REQUIRE_AUTH on: a valid app token of an administrator (the organisation of the invoice
        is checked once the row is read)                                                     -> "token"
      * REQUIRE_AUTH on: a platform operator (the admin console: operator session token or the key, see
        core_functions/operator_auth.py); an operator may fetch any organisation's invoice    -> "operator"
    otherwise 401 / 403."""
    state = signed_urls.verify(DOWNLOAD_PATH, dict(request.query_params))
    if state == "ok":
        return "signed"
    if not auth_token.require_auth_enabled():
        return "open"
    identity = getattr(request.state, "identity", None)
    if identity is None:
        # Not an app user: the console sends an operator session token (Authorization) or the operator key.
        # authorize() raises its own 401 / 403 / 429 when that credential is wrong.
        if request.headers.get("authorization") or request.headers.get(operator_auth.KEY_HEADER):
            operator_auth.authorize(request, always_check=True)
            return "operator"
        raise HTTPException(status_code=401, detail="Link expired" if state == "expired" else "Not authenticated",
                            headers={"WWW-Authenticate": "Bearer"})
    if identity.role_id != 1:
        raise HTTPException(status_code=403, detail="Forbidden")
    return "token"


@router.get("/download")
async def download_invoice(request: Request, user_id: str, org_id: Optional[str] = None, invoice_number: Optional[str] = None):
    access = _authorize_invoice_download(request)
    conn   = None
    cursor = None
    try:
        conn   = get_db_connection()
        cursor = conn.cursor(cursor_factory=RealDictCursor)
 
        cursor.execute("""
            SELECT
                u.name                         AS customer_name,
                o.org_name, o.org_address, o.state, o.district, o.pincode,
                gi.org_id,
                gi.invoice_number,
                gi.plan_name,
                gi.staff_count,
                gi.base_amount,
                gi.cgst,
                gi.sgst,
                gi.total_amount,
                gi.igst,
                gi.razorpay_payment_id         AS payment_id,
                gi.razorpay_order_id           AS order_id,
                gi.payment_date,
                gi.valid_till,
                gi.coupon_code,
                gor.discount_amount, gor.credit_amount, gor.pricing,
                gor.referral_reward_id
            FROM gen_invoices gi
            JOIN users    u ON u.user_id  = gi.user_id
            JOIN org_info o ON o.org_id   = gi.org_id
            LEFT JOIN gen_orders gor ON gor.razorpay_order_id = gi.razorpay_order_id
            WHERE gi.user_id = %s
              AND (%s IS NULL OR gi.org_id = %s)
              AND (%s IS NULL OR gi.invoice_number = %s)
            ORDER BY gi.created_at DESC
            LIMIT 1
        """, (user_id, org_id, org_id, invoice_number, invoice_number))
 
        row = cursor.fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="No invoice found")
        if access == "token":
            from core_functions.auth_dependency import assert_same_org
            assert_same_org(request, row['org_id'])          # the invoice must belong to one of the caller's organisations

        base  = float(row['base_amount'])
        cgst  = float(row['cgst'])
        sgst  = float(row['sgst'])
        igst  = float(row.get('igst') or 0)      # inter-state invoice: IGST instead of CGST + SGST
        total = float(row['total_amount'])
 
        cursor.execute("""
            SELECT c.pan_number, c.gst_number, o.org_address
            FROM company_additional_info c
            JOIN org_info o ON o.org_id = c.org_id
            WHERE c.org_id = %s
            LIMIT 1
        """, (row['org_id'],))
        company_row = cursor.fetchone()
 
        company_gstin   = company_row['gst_number']  if company_row and company_row['gst_number']  else ''
        company_address = company_row['org_address'] if company_row and company_row['org_address'] else 'Bengaluru, Karnataka, India'
        full_address = format_full_address(
            row['org_name'], row.get('org_address'), row.get('district'),
            row.get('state'), row.get('pincode')
        )

        price = invoice_price_fields(base, row, row.get('staff_count'))     # actual amount, credit, discount, coupon
        invoice_data = {
            'company_name':    row['org_name'],
            'company_address': company_address,
            'company_gstin':   company_gstin,
            'customer_name':   row['customer_name'],
            'org_name':        row['org_name'],
            'bill_address':    full_address,
            'ship_address':    full_address,
            'invoice_number':  row['invoice_number'],
            'plan_name':       row['plan_name'],
            'staff_count':     row.get('staff_count'),
            'payment_id':      row.get('payment_id'),
            'order_id':        row.get('order_id'),
            'payment_date':    (row['payment_date'].strftime('%d/%m/%Y')
                                if row['payment_date'] else 'N/A'),
            'due_date':        (row['payment_date'].strftime('%d/%m/%Y')
                                if row['payment_date'] else 'N/A'),
            'valid_till':      (row['valid_till'].strftime('%d %b %Y')
                                if row['valid_till'] else 'N/A'),
            'items': [{
                'name':        branding.invoice_item_name(row['plan_name']),
                'description': '',
                'qty':         row.get('staff_count') or 1,
                'unit':        'Staff',
                'rate':        price['item_rate'],
                'amount':      price['gross_amount'],
            }],
            **{key: price[key] for key in PRICE_KEYS},
            'base_amount':  base,
            'cgst':         cgst,
            'sgst':         sgst,
            'total_amount': total,
        }
        if igst:
            invoice_data['igst'] = igst
            invoice_data['igst_pct'] = 18
 
        pdf_bytes = _generate_invoice_pdf(invoice_data)
        filename  = f"{row['invoice_number']}.pdf"
 
        return Response(
            content=pdf_bytes,
            media_type='application/pdf',
            headers={'Content-Disposition': f'attachment; filename="{filename}"'},
        )
 
    except HTTPException:
        raise
    except Exception as e:
        logger.error("Error generating invoice PDF: %s", e, exc_info=True)
        raise HTTPException(status_code=500, detail="Error generating invoice PDF")
    finally:
        if cursor:
            cursor.close()
        if conn:
            return_connection(conn)


def _build_invoice_summary_workbook(rows: list) -> bytes:
    """Build a single consolidated Excel workbook summarizing all invoices — for audit/filing."""
    wb = Workbook()
    ws = wb.active
    ws.title = "Invoices Summary"

    headers = [
        "Invoice Number", "Payment Date", "Organization", "GST Number",
        "Customer Name", "Customer Email", "Customer Mobile",
        "Plan Name", "Staff Count", "Coupon Code",
        "Base Amount", "CGST", "SGST", "Total Amount",
        "Payment ID", "Order ID", "Valid Till",
    ]
    ws.append(headers)

    header_fill = PatternFill(start_color="1F2937", end_color="1F2937", fill_type="solid")
    header_font = Font(bold=True, color="FFFFFF")
    for col_idx in range(1, len(headers) + 1):
        cell = ws.cell(row=1, column=col_idx)
        cell.fill = header_fill
        cell.font = header_font
        cell.alignment = Alignment(horizontal="center")

    grand_total = 0.0
    for r in rows:
        total = float(r["total_amount"]) if r.get("total_amount") is not None else 0
        grand_total += total
        ws.append([
            r.get("invoice_number") or "",
            r["payment_date"].strftime("%d/%m/%Y") if r.get("payment_date") else "",
            r.get("org_name") or "",
            r.get("org_gst") or "",
            r.get("customer_name") or "",
            r.get("customer_email") or "",
            r.get("customer_mobile") or "",
            r.get("plan_name") or "",
            r.get("staff_count") or 0,
            r.get("coupon_code") or "",
            float(r["base_amount"]) if r.get("base_amount") is not None else 0,
            float(r["cgst"]) if r.get("cgst") is not None else 0,
            float(r["sgst"]) if r.get("sgst") is not None else 0,
            total,
            r.get("payment_id") or "",
            r.get("order_id") or "",
            r["valid_till"].strftime("%d/%m/%Y") if r.get("valid_till") else "",
        ])

    # Totals row
    total_row = ["", "", "", "", "", "", "", "", "", "TOTAL", "", "", "", grand_total, "", "", ""]
    ws.append(total_row)
    last_row = ws.max_row
    ws.cell(row=last_row, column=10).font = Font(bold=True)
    ws.cell(row=last_row, column=14).font = Font(bold=True)

    # Column widths
    widths = [18, 12, 24, 16, 20, 24, 14, 16, 10, 14, 12, 10, 10, 12, 22, 22, 12]
    for i, w in enumerate(widths, start=1):
        ws.column_dimensions[chr(64 + i) if i <= 26 else "A"].width = w

    ws.freeze_panes = "A2"

    buffer = io.BytesIO()
    wb.save(buffer)
    return buffer.getvalue()


@router.get("/bulk-download-link", dependencies=[Depends(require_operator)])
async def bulk_download_link(from_date: str, to_date: str):
    """Operator only: a signed, expiring link (15 minutes) for `/invoice/bulk-download`, so the zip can be opened in a
    browser tab or passed to a download manager that cannot send the operator header."""
    url = signed_urls.sign_url(BULK_DOWNLOAD_PATH, {"from_date": from_date, "to_date": to_date})
    if not url:
        raise HTTPException(status_code=503, detail="Signed links need AUTH_TOKEN_SECRET to be configured")
    return {"success": True, "url": url, "expires_in": signed_urls.ttl_seconds()}


@router.get("/bulk-download")
async def bulk_download_invoices(from_date: str, to_date: str, request: Request = None):
    """
    Zip up every invoice PDF issued in [from_date, to_date] (same PDF sent to
    clients via email) plus one consolidated Excel summary — for audit/filing.

    Operator route: the operator guard (core_functions/operator_auth.py) unless the link carries a valid signature
    minted by `/invoice/bulk-download-link`.
    """
    if request is not None and signed_urls.verify(BULK_DOWNLOAD_PATH, dict(request.query_params)) != "ok":
        operator_auth.authorize(request)          # (request is None only for a direct Python call, never over HTTP)
    conn = None
    cursor = None
    try:
        conn = get_db_connection()
        cursor = conn.cursor(cursor_factory=RealDictCursor)

        cursor.execute("""
            SELECT
                gi.invoice_number, gi.plan_name, gi.staff_count,
                gi.base_amount, gi.cgst, gi.sgst, gi.igst, gi.total_amount,
                gi.razorpay_payment_id AS payment_id, gi.razorpay_order_id AS order_id,
                gi.payment_date, gi.valid_till, gi.coupon_code,
                gor.discount_amount, gor.credit_amount, gor.pricing, gor.referral_reward_id,
                u.name AS customer_name, u.email AS customer_email, u.mobile_number AS customer_mobile,
                o.org_name, o.org_gst, o.org_address, o.state, o.district, o.pincode
            FROM gen_invoices gi
            JOIN users    u ON u.user_id = gi.user_id
            JOIN org_info o ON o.org_id  = gi.org_id
            LEFT JOIN gen_orders gor ON gor.razorpay_order_id = gi.razorpay_order_id
            WHERE gi.payment_date::date BETWEEN %s AND %s
            ORDER BY gi.payment_date ASC
        """, (from_date, to_date))
        rows = cursor.fetchall()

        if not rows:
            raise HTTPException(status_code=404, detail="No invoices found for the selected date range")

        zip_buffer = io.BytesIO()
        with zipfile.ZipFile(zip_buffer, mode="w", compression=zipfile.ZIP_DEFLATED) as zf:
            used_names = set()
            for row in rows:
                base = float(row["base_amount"]) if row["base_amount"] is not None else 0
                cgst = float(row["cgst"]) if row["cgst"] is not None else 0
                sgst = float(row["sgst"]) if row["sgst"] is not None else 0
                total = float(row["total_amount"]) if row["total_amount"] is not None else 0
                staff_count = row["staff_count"] or 1
                full_address = format_full_address(
                    row["org_name"], row.get("org_address"), row.get("district"),
                    row.get("state"), row.get("pincode")
                )

                price = invoice_price_fields(base, row, staff_count)
                invoice_data = {
                    "company_name":    row["org_name"],
                    "company_address": row["org_address"] or "Bengaluru, Karnataka, India",
                    "company_gstin":   row["org_gst"] or "",
                    "customer_name":   row["customer_name"],
                    "org_name":        row["org_name"],
                    "bill_address":    full_address,
                    "ship_address":    full_address,
                    "invoice_number":  row["invoice_number"],
                    "plan_name":       row["plan_name"],
                    "staff_count":     staff_count,
                    "payment_id":      row.get("payment_id"),
                    "order_id":        row.get("order_id"),
                    "payment_date":    row["payment_date"].strftime("%d/%m/%Y") if row["payment_date"] else "N/A",
                    "due_date":        row["payment_date"].strftime("%d/%m/%Y") if row["payment_date"] else "N/A",
                    "valid_till":      row["valid_till"].strftime("%d %b %Y") if row["valid_till"] else "N/A",
                    "items": [{
                        "name":        branding.invoice_item_name(row['plan_name']),
                        "description": "",
                        "qty":         staff_count,
                        "unit":        "Staff",
                        "rate":        price["item_rate"],
                        "amount":      price["gross_amount"],
                    }],
                    **{key: price[key] for key in PRICE_KEYS},
                    "base_amount":  base,
                    "cgst":         cgst,
                    "sgst":         sgst,
                    "total_amount": total,
                }
                igst = float(row.get("igst") or 0)
                if igst:
                    invoice_data["igst"] = igst
                    invoice_data["igst_pct"] = 18

                try:
                    pdf_bytes = _generate_invoice_pdf(invoice_data)
                except Exception as e:
                    logger.error(f"Failed to generate PDF for invoice {row['invoice_number']}: {str(e)}")
                    continue

                name = f"{row['invoice_number'] or 'invoice'}.pdf"
                # Guard against duplicate invoice numbers colliding inside the zip
                if name in used_names:
                    name = f"{row['invoice_number']}_{row['payment_id']}.pdf"
                used_names.add(name)
                zf.writestr(name, pdf_bytes)

            excel_bytes = _build_invoice_summary_workbook(rows)
            zf.writestr(branding.invoice_summary_filename(from_date, to_date), excel_bytes)

        zip_bytes = zip_buffer.getvalue()
        zip_filename = branding.invoice_zip_filename(from_date, to_date)

        return Response(
            content=zip_bytes,
            media_type="application/zip",
            headers={"Content-Disposition": f'attachment; filename="{zip_filename}"'},
        )

    except HTTPException:
        raise
    except Exception as e:
        logger.error("Error generating bulk invoices: %s", e, exc_info=True)
        raise HTTPException(status_code=500, detail="Error generating bulk invoices")
    finally:
        if cursor:
            cursor.close()
        if conn:
            return_connection(conn)
