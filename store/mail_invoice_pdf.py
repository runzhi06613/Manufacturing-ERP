"""Render one customer invoice from prefetched order snapshots, without a browser or disk files."""
from decimal import Decimal
from io import BytesIO
import os
from pathlib import Path
from zoneinfo import ZoneInfo

from django.conf import settings
from django.utils.translation import gettext as _
from PIL import Image, ImageDraw, ImageFont

from .models import Order, OrderDeliveryReceipt
from .settlements import SETTLEMENT_WINDOW
from .templatetags.money import money


_DPI = 144
_WIDTH, _HEIGHT = (round(mm * _DPI / 25.4) for mm in (210, 297))
_LEFT, _RIGHT, _BOTTOM = 64, _WIDTH - 64, _HEIGHT - 112
_PACIFIC = ZoneInfo("America/Los_Angeles")


def _font_path():
    requested = os.getenv("ERP_INVOICE_FONT")
    windows = Path(os.getenv("WINDIR", "C:/Windows")) / "Fonts"
    candidates = [Path(requested)] if requested else [
        windows / "msyh.ttc", windows / "simsun.ttc", windows / "msjh.ttc",
        Path("/System/Library/Fonts/PingFang.ttc"),
        Path("/System/Library/Fonts/Hiragino Sans GB.ttc"),
        Path("/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc"),
        Path("/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc"),
    ]
    for path in candidates:
        if not path.is_file():
            continue
        try:
            font = ImageFont.truetype(str(path), 20)
        except OSError:
            continue
        if bytes(font.getmask("账")) != bytes(font.getmask("\U0010ffff")):
            return str(path)
    raise ValueError("Missing Chinese invoice font. Set ERP_INVOICE_FONT to a readable CJK font.")


def _totals(order):
    """Match store/invoice.html. An open discount preview is not a posted payment."""
    def amount(number):
        return money(number, order.currency)

    yield _("商品小计"), amount(order.merchandise_total)
    paid = order.status == Order.Status.CLOSED
    if paid and order.settlement_paid is not None:
        yield _("应付金额"), amount(order.settlement_payable)
        if order.settlement_rate is not None:
            yield _("结算折扣"), f"{order.settlement_rate.normalize():f}" + _("折")
        elif order.settlement_discount:
            yield _("结算折扣"), "-" + amount(order.settlement_discount)
        if order.tax_amount:
            yield _("折后商品金额（不含税）"), amount(order.net_merchandise_total)
        yield _("折后销售税"), amount(order.tax_amount)
        yield _("实收金额"), amount(order.settlement_paid)
    else:
        if order.discount_amount:
            yield _("订单折扣金额"), "-" + amount(order.discount_amount)
        yield _("销售税"), amount(order.tax_amount)
        yield _("账单金额"), amount(order.total)
    if order.proposed_rate is not None:
        rate = f"{order.proposed_rate.normalize():f}" + _("折")
        yield rate + " · " + _("预计折后应付"), amount(order.settlement_paid)
    yield _("应收余额"), amount(Decimal("0.00") if paid else order.total)


class _Invoice:
    def __init__(self, order):
        self.order = order
        self.pages = []
        self.font_path = _font_path()
        self.fonts = {}
        self.seen = set()
        self.missing = bytes(self.font(20).getmask("\U0010ffff"))

    def font(self, size):
        if size not in self.fonts:
            self.fonts[size] = ImageFont.truetype(self.font_path, size)
        return self.fonts[size]

    def text(self, x, y, text, size=20, *, right=False, ink=29, width=None, bold=False):
        for char in set(text) - self.seen:
            if not char.isspace() and bytes(self.font(20).getmask(char)) == self.missing:
                raise ValueError(f"Invoice font lacks U+{ord(char):04X}. Check ERP_INVOICE_FONT.")
            self.seen.add(char)
        if width:
            while self.font(size).getlength(text) > width:
                size -= 1
                if size < 10:
                    raise ValueError("Invoice cell exceeds available space.")
        self.draw.text((x, y), text, font=self.font(size), fill=ink, stroke_width=int(bold),
                       anchor="rm" if right else "lm")

    def wrap(self, value, width, size=20):
        font = self.font(size)
        rest = " ".join(value.split())
        while rest:
            lo, hi = 1, len(rest)
            while lo < hi:
                mid = (lo + hi + 1) // 2
                if font.getlength(rest[:mid]) <= width:
                    lo = mid
                else:
                    hi = mid - 1
            if lo < len(rest) and rest[lo] != " ":
                space = rest.rfind(" ", lo // 2, lo)
                if space != -1:
                    lo = space
            yield rest[:lo]
            rest = rest[lo:].lstrip()

    def page(self):
        page = Image.new("L", (_WIDTH, _HEIGHT), 255)
        self.pages.append(page)
        self.draw = ImageDraw.Draw(page)
        self.text(_LEFT, 84, "Sales Invoice", 40, bold=True)
        self.text(_RIGHT, 84, f"{self.order.number}   /   {self.order.currency}", 26, right=True, bold=True)
        self.draw.line((_LEFT, 130, _RIGHT, 130), fill=39, width=3)
        self.y = 159

    def detail(self, value):
        for line in self.wrap(value, _RIGHT - _LEFT):
            if self.y + 32 > _BOTTOM:
                self.page()
            self.text(_LEFT, self.y, line)
            self.y += 32

    def columns(self, values, heading=False):
        for x, width, value in zip((625, 782, 947, _RIGHT - 14), (148, 146, 154, 154), values):
            self.text(x, self.y + 28, value, 17 if heading else 20, right=True, width=width,
                      ink=255 if heading else 29)

    def items(self, receipt):
        order = self.order
        shipped = {row["product_id"]: row for row in receipt.lines} if receipt else {}
        header = True
        for index, line in enumerate(order.lines.all()):
            desc = list(self.wrap(line.name, 380))
            desc.extend(self.wrap(line.variant_label, 380))
            if line.case_weights:
                lbs = sum(Decimal(w) for w in line.case_weights)
                desc.append(f"{lbs:,.3f} lb")
            if line.tax_rate is not None:
                desc.extend(self.wrap(f"{_('销售税')} {line.tax_rate:g}% · {money(line.tax_amount, order.currency)}", 380))
            height = max(1, len(desc)) * 29 + 26
            if self.y + height + (56 if header else 0) > _BOTTOM:
                self.page()
                header = True
            if header:
                self.draw.rectangle((_LEFT, self.y, _RIGHT, self.y + 55), fill=52)
                self.text(_LEFT + 14, self.y + 28, _("商品与规格"), 18, ink=255)
                self.columns((_("出货数量"), _("实收数量"), _("下单单价"), _("小计")), heading=True)
                self.y += 56
                header = False
            if index % 2:
                self.draw.rectangle((_LEFT, self.y, _RIGHT, self.y + height), fill=242)
            for n, label in enumerate(desc):
                self.text(_LEFT + 14, self.y + 28 + 29 * n, label, ink=30 if not n else 83)
            unit = _("箱") if line.sold_by_case else _("件")
            qty = f"{line.quantity} {unit}"
            shipped_qty = qty
            if receipt:
                row = shipped.get(line.product_id)
                if not row or row.get("received_quantity") != line.quantity:
                    raise ValueError("Invoice quantity differs from confirmed receipt.")
                shipped_qty = f"{row['shipped_quantity']} {unit}"
            price = money(line.unit_price, order.currency) + (" / lb" if line.price_per_pound else "")
            self.columns((shipped_qty, qty if receipt else "-", price, money(line.subtotal, order.currency)))
            self.y += height

    def render(self, receipt):
        order = self.order
        self.page()
        if settings.ERP_STATEMENT_REMIT_TO:
            self.detail(_("收款方") + "   " + settings.ERP_STATEMENT_REMIT_TO)
        name = order.customer.first_name
        self.detail(_("账单客户") + "   " + (f"{name} · " if name else "") + order.customer.username)
        billing = getattr(order.customer, "customerbillingprofile", None)
        if billing and billing.address.strip():
            lines = billing.address.strip().splitlines()
            self.detail(_("账单地址") + "   " + lines[0])
            for line in lines[1:]:
                self.detail(line)
        when = order.shipped_at.astimezone(_PACIFIC)
        due = (order.shipped_at + SETTLEMENT_WINDOW).astimezone(_PACIFIC)
        self.detail(f"{_('实际发货日期')}   {when:%Y-%m-%d %Z}       {_('付款到期日')}   {due:%Y-%m-%d %Z}")
        self.detail(_("已确认收款") if order.status == Order.Status.CLOSED else _("待收款"))
        if receipt:
            self.detail(_("收货确认时间（美国太平洋时间）") + receipt.created_at.astimezone(_PACIFIC).strftime("   %Y-%m-%d %H:%M %Z"))
        elif order.status == Order.Status.TRANSIT:
            self.detail(_("确认实收前，账单暂按出货数量列示。"))
        self.y += 10
        self.items(receipt)
        totals = list(_totals(order))
        if self.y + 42 * len(totals) + 24 > _BOTTOM:
            self.page()
        self.y += 10
        self.draw.line((_LEFT, self.y, _RIGHT, self.y), fill=114, width=2)
        for i, (label, value) in enumerate(totals):
            self.y += 42
            final = i == len(totals) - 1
            self.text(694, self.y, label, right=True, width=610, bold=final)
            self.text(_RIGHT - 14, self.y, value, 24 if final else 20, right=True, width=394, bold=final)
        for i, page in enumerate(self.pages, 1):
            self.draw = ImageDraw.Draw(page)
            self.draw.line((_LEFT, _BOTTOM + 26, _RIGHT, _BOTTOM + 26), fill=169)
            self.text(_LEFT, _BOTTOM + 57, order.number, 17, ink=81)
            self.text(_RIGHT, _BOTTOM + 57, f"{i} / {len(self.pages)}", 17, right=True, ink=81)
        out = BytesIO()
        self.pages[0].save(out, "PDF", dpi=(_DPI, _DPI), quality=90, title=order.number,
                           save_all=True, append_images=self.pages[1:])
        return out.getvalue()


def invoice_pdf(order):
    """Return an A4 customer invoice, never an internal picking list or a cancelled bill."""
    receipt = getattr(order, "delivery_receipt", None)
    if (order.status not in (Order.Status.TRANSIT, Order.Status.CLOSED)
            or not getattr(order, "shipped_at", None)
            or receipt and receipt.outcome != OrderDeliveryReceipt.Outcome.CONFIRMED):
        raise ValueError("Only shipped, non-cancelled orders have a customer invoice.")
    invoice = _Invoice(order)
    try:
        return invoice.render(receipt)
    finally:
        for page in invoice.pages:
            page.close()
