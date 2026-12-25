from datetime import time, timedelta
from decimal import ROUND_HALF_UP, Decimal, localcontext
from uuid import uuid4

from django.conf import settings
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models
from django.db.models import F, Q, Sum
from django.db.models.functions import Coalesce, Lower, Now
from django.utils import timezone
from django.utils.translation import gettext_lazy as _


MAX_QUANTITY = 999_999_999
MAX_ORDER_LINES = 100


def weighed_case_amount(rate, weight):
    return (rate * Decimal(weight)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


class InventoryCategory(models.Model):
    name = models.CharField(_("分类名称"), max_length=60)
    is_active = models.BooleanField(_("启用"), default=True)
    english_name = models.CharField(_("分类英文名"), max_length=100, blank=True, default="", db_default="")
    is_internal = models.BooleanField(_("仅后台可见"), default=False, db_default=False)
    is_meat = models.BooleanField(_("肉类分类"), default=False, db_default=False)

    class Meta:
        ordering = ("name", "pk")
        constraints = [
            models.UniqueConstraint(Lower("name"), name="inventory_category_name_ci_unique"),
        ]

    def __str__(self):
        return self.name


class ProductGroup(models.Model):
    english_name = models.CharField(_("商品英文名"), max_length=160, blank=True, default="", db_default="")
    extra_categories = models.ManyToManyField(
        InventoryCategory, related_name="extra_groups", verbose_name=_("附加分类"), blank=True,
    )
    name = models.CharField(_("商品名称"), max_length=160)
    asin = models.CharField("ASIN", max_length=10, blank=True, default="", db_default="")
    deleted_at = models.DateTimeField(null=True, blank=True, editable=False)
    image = models.FileField(_("商品主图"), upload_to="product-groups/%Y/%m/", blank=True)
    option_names = models.JSONField(_("规格名称"), default=list, blank=True)
    category = models.ForeignKey(
        InventoryCategory, verbose_name=_("库存分类"), on_delete=models.PROTECT,
        related_name="product_groups", null=True, blank=True,
    )

    class Meta:
        ordering = ("name", "pk")
        constraints = [
            models.UniqueConstraint(Lower("asin"), condition=~Q(asin=""), name="product_group_asin_ci_unique"),
        ]

    def __str__(self):
        return self.name

    @property
    def is_meat_category(self):
        return bool(self.category_id and self.category.is_meat)


class ProductDisplayRule(models.Model):
    """Storefront override. An explicit null family opts the item out of name matching."""
    group = models.OneToOneField(ProductGroup, primary_key=True, on_delete=models.CASCADE,
                                 related_name="display_rule")
    family = models.UUIDField(null=True, db_index=True)
    title = models.CharField(max_length=160, blank=True)
    axis = models.CharField(max_length=5, blank=True, choices=[("size", _("尺寸")), ("model", _("型号"))])
    value = models.CharField(max_length=80, blank=True)
    revision = models.UUIDField(default=uuid4, editable=False)

    class Meta:
        constraints = [
            models.UniqueConstraint(F("family"), Lower("value"), name="display_family_value_unique"),
            models.CheckConstraint(
                condition=(Q(family__isnull=True, title="", axis="", value="") |
                           (Q(family__isnull=False, axis__in=("size", "model")) & ~Q(title="") & ~Q(value=""))),
                name="display_family_or_separate",
            ),
        ]


class Currency(models.TextChoices):
    USD = "USD", _("美元")

    @property
    def symbol(self):
        return "US$"


class PickZone(models.TextChoices):
    FROZEN = "frozen", _("冻货")
    DRY = "dry", _("干货")
    UNSPECIFIED = "", _("未设置")


class StockAlertMode(models.TextChoices):
    AUTO = "auto", _("自动判断")
    MARK = "mark", _("手动标记")
    IGNORE = "ignore", _("取消标记")


class DiscountKind(models.TextChoices):
    NONE = "", _("无折扣")
    AMOUNT = "amount", _("固定金额折扣")
    PERCENT = "percent", _("百分比折扣")

class Product(models.Model):
    DiscountKind = DiscountKind
    discount_kind = models.CharField(_("折扣方式"), max_length=7, blank=True, choices=DiscountKind.choices,
                                     default=DiscountKind.NONE, db_default="")
    discount_value = models.DecimalField(_("折扣数值"), max_digits=12, decimal_places=2,
                                         default=Decimal("0.00"), db_default=Decimal("0.00"))
    group = models.ForeignKey(ProductGroup, on_delete=models.PROTECT, related_name="variants")
    name = models.CharField(_("商品名称"), max_length=160)
    sku = models.CharField("SKU", max_length=64, unique=True)
    legacy_asin = models.CharField("ASIN", max_length=10, unique=True, blank=True, null=True, db_column="asin")
    price = models.DecimalField(_("单价"), max_digits=12, decimal_places=2)
    cost_price = models.DecimalField(
        _("成本价"), max_digits=12, decimal_places=2, blank=True, null=True,
        validators=[MinValueValidator(Decimal("0.00"))],
    )
    currency = models.CharField(
        _("币种"), max_length=3, choices=Currency.choices, default=Currency.USD, db_default=Currency.USD,
    )
    image = models.FileField(_("商品图片"), upload_to="products/%Y/%m/", blank=True)
    units_per_case = models.PositiveIntegerField(_("每箱件数"), blank=True, null=True)
    weight_lb = models.DecimalField(_("标称重量（磅）"), max_digits=10, decimal_places=3,
                                    validators=[MinValueValidator(Decimal("0.001"))], blank=True, null=True)
    max_order_quantity = models.PositiveIntegerField(_("每单限购数量"), blank=True, null=True,
                                                     validators=[MinValueValidator(1), MaxValueValidator(MAX_QUANTITY)])
    taxable = models.BooleanField(_("应计销售税"), default=False)
    sales_tax_rate = models.DecimalField(
        _("SKU 自定义税率（%）"), max_digits=6, decimal_places=3, blank=True, null=True,
        validators=[MinValueValidator(Decimal("0")), MaxValueValidator(Decimal("100"))],
    )
    pick_zone = models.CharField(_("拣货分区"), max_length=10, choices=PickZone.choices, blank=True, default="")
    sold_by_case = models.BooleanField(_("按箱下单和计算库存"), default=False)
    price_per_pound = models.BooleanField(_("按实际磅数计价"), default=False)
    customers_only = models.BooleanField(_("仅指定客户可见"), default=False)
    stock_source = models.ForeignKey("self", on_delete=models.PROTECT, related_name="stock_aliases",
                                     blank=True, null=True, editable=False)
    stock = models.PositiveBigIntegerField(_("实物库存"), default=0)
    reserved = models.PositiveBigIntegerField(_("已占用"), default=0)
    stock_alert_mode = models.CharField(
        _("缺货标记"), max_length=6, choices=StockAlertMode.choices,
        default=StockAlertMode.AUTO, db_default=StockAlertMode.AUTO,
    )
    is_listed = models.BooleanField(_("已上架"), default=False, db_index=True)
    option_values = models.JSONField(_("规格值"), default=list, blank=True)

    class Meta:
        ordering = ("sku", "pk")
        constraints = [
            models.UniqueConstraint(fields=("group", "option_values"), name="one_variant_per_option_combination"),
            models.CheckConstraint(
                condition=Q(stock_source__isnull=True) | (Q(stock=0, reserved=0) & ~Q(stock_source=F("id"))),
                name="shared_stock_separate_balance",
            ),
            models.CheckConstraint(condition=Q(price__gte=0), name="product_price_nonnegative"),
            models.CheckConstraint(
                condition=Q(discount_kind="", discount_value=0)
                | Q(discount_kind="amount", discount_value__gt=0, discount_value__lte=F("price"))
                | Q(discount_kind="percent", discount_value__gt=0, discount_value__lte=100),
                name="product_discount_valid",
            ),
            models.CheckConstraint(
                condition=Q(cost_price__isnull=True) | Q(cost_price__gte=0),
                name="product_cost_price_nonnegative",
            ),
            models.CheckConstraint(
                condition=Q(sales_tax_rate__isnull=True) | Q(sales_tax_rate__gte=0, sales_tax_rate__lte=100),
                name="product_sales_tax_rate_range",
            ),
            models.CheckConstraint(
                condition=Q(price_per_pound=False) | Q(sold_by_case=True, weight_lb__isnull=False, weight_lb__gt=0),
                name="weighted_product_has_nominal_case_weight",
            ),
            models.CheckConstraint(condition=Q(currency__in=Currency.values), name="product_currency_valid"),
            models.CheckConstraint(
                condition=Q(stock_alert_mode__in=StockAlertMode.values), name="product_stock_alert_mode_valid",
            ),
            models.CheckConstraint(
                condition=Q(stock__gte=0, stock__lte=MAX_QUANTITY),
                name="product_stock_in_range",
            ),
            models.CheckConstraint(
                condition=Q(reserved__gte=0, reserved__lte=MAX_QUANTITY),
                name="product_reservation_in_range",
            ),
        ]

    @property
    def asin(self):
        return self.group.asin or self.legacy_asin or ""

    @asin.setter
    def asin(self, value):
        # Older imports and integrations can still supply a historical catalog code.
        self.legacy_asin = value or None

    @property
    def discounted_price(self):
        percentage = getattr(self, "account_percentage", None)
        if not percentage and not self.discount_kind:
            return self.price
        from .offer_rules import calculate_offer_price
        if percentage:
            return calculate_offer_price(self.price, discount_kind=DiscountKind.PERCENT, discount_value=percentage)
        return calculate_offer_price(self.price, discount_kind=self.discount_kind, discount_value=self.discount_value)

    @property
    def discount_label(self):
        if getattr(self, "account_rate", None) is not None or getattr(self, "account_percentage", None):
            return _("专属折扣")
        return _("单品折扣")

    def estimated_subtotal(self, price, quantity):
        return self.estimated_case_amount(price) * quantity if self.price_per_pound else price * quantity

    def estimated_case_amount(self, price):
        return weighed_case_amount(price, self.weight_lb)

    @property
    def stock_owner(self):
        return self.stock_source if self.stock_source_id else self

    @property
    def available_stock(self):
        if self.stock_source_id and hasattr(self, "source_balance"):
            return max(self.source_balance, 0)
        owner = self.stock_owner
        return max(owner.stock - owner.reserved, 0)

    @property
    def purchase_quantity(self):
        if self.max_order_quantity is None:
            return self.available_stock
        return min(self.available_stock, self.max_order_quantity)

    @property
    def option_pairs(self):
        if not self.option_values:
            return ()
        return tuple(zip(self.group.option_names, self.option_values))

    @property
    def variant_label(self):
        return " · ".join(f"{name}: {value}" for name, value in self.option_pairs)

    def __str__(self):
        return f"{self.sku} · {self.name}"


class CustomerDiscount(models.Model):
    customer = models.OneToOneField(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, primary_key=True)
    percent = models.DecimalField(_("客户默认折扣（减免 %）"), max_digits=5, decimal_places=2)

    class Meta:
        constraints = [
            models.CheckConstraint(condition=Q(percent__gt=0, percent__lte=100), name="customer_discount_valid"),
        ]


class ProductCustomerOffer(models.Model):
    class Visibility(models.TextChoices):
        DEFAULT = "default", _("跟随商品设置")
        VISIBLE = "visible", _("对此客户可见")
        HIDDEN = "hidden", _("对此客户隐藏")

    DiscountKind = DiscountKind

    product = models.ForeignKey(Product, on_delete=models.CASCADE, related_name="customer_offers")
    customer = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    price = models.DecimalField(_("客户专属价格"), max_digits=12, decimal_places=2, blank=True, null=True,
                                validators=[MinValueValidator(Decimal("0"))])
    calculation_base = models.DecimalField(_("计价基准"), max_digits=12, decimal_places=2, blank=True, null=True)
    price_adjustment = models.DecimalField(_("价格增减"), max_digits=12, decimal_places=2, default=Decimal("0.00"))
    discount_kind = models.CharField(_("折扣方式"), max_length=7, blank=True, choices=DiscountKind.choices,
                                     default=DiscountKind.NONE)
    discount_value = models.DecimalField(_("折扣数值"), max_digits=12, decimal_places=2, default=Decimal("0.00"))
    visibility = models.CharField(
        _("商品可见性"), max_length=8, choices=Visibility.choices, default=Visibility.VISIBLE,
    )

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=("product", "customer"), name="unique_product_customer_offer"),
            models.CheckConstraint(condition=Q(price__isnull=True) | Q(price__gte=0), name="customer_offer_nonnegative"),
            models.CheckConstraint(
                condition=Q(visibility__in=("default", "visible", "hidden")),
                name="customer_offer_visibility_valid",
            ),
            models.CheckConstraint(
                condition=Q(
                    calculation_base__isnull=True, price_adjustment=0, discount_kind="", discount_value=0,
                ) | Q(calculation_base__gte=0, calculation_base__isnull=False, price__isnull=False),
                name="customer_offer_calculation_valid",
            ),
            models.CheckConstraint(
                condition=Q(discount_kind="", discount_value=0)
                | Q(discount_kind="amount", discount_value__gt=0)
                | Q(discount_kind="percent", discount_value__gt=0, discount_value__lte=100),
                name="customer_offer_discount_valid",
            ),
        ]


class CustomerCategoryRestriction(models.Model):
    customer = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="category_restrictions",
    )
    category = models.ForeignKey(InventoryCategory, on_delete=models.CASCADE, null=True, blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=("customer", "category"), name="unique_customer_hidden_category"),
            models.UniqueConstraint(
                fields=("customer",), condition=Q(category__isnull=True), name="unique_customer_hidden_uncategorized",
            ),
        ]


class SalesTaxSettings(models.Model):
    id = models.PositiveSmallIntegerField(primary_key=True, default=1, editable=False)
    default_rate = models.DecimalField(
        _("默认税率（%）"), max_digits=6, decimal_places=3, blank=True, null=True,
        validators=[MinValueValidator(Decimal("0")), MaxValueValidator(Decimal("100"))],
    )

    class Meta:
        constraints = [
            models.CheckConstraint(condition=Q(id=1), name="single_sales_tax_settings"),
            models.CheckConstraint(
                condition=Q(default_rate__isnull=True) | Q(default_rate__gte=0, default_rate__lte=100),
                name="default_sales_tax_rate_range",
            ),
        ]


class InventoryExport(models.Model):
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="inventory_exports",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    filters = models.JSONField(default=dict, blank=True)
    row_count = models.PositiveIntegerField()
    file_name = models.CharField(max_length=160)
    csv_bytes = models.BinaryField()

    class Meta:
        ordering = ("-created_at", "-pk")

    def __str__(self):
        return self.file_name


class CartReceipt(models.Model):
    customer = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    key = models.UUIDField()
    product_pk = models.PositiveBigIntegerField()
    delta = models.IntegerField()
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=("customer", "key"), name="uniq_customer_cart_request")]


class CartItem(models.Model):
    started_at = models.DateTimeField(default=timezone.now, db_default=Now())

    @property
    def deadline(self):
        return self.started_at + timedelta(hours=48)

    customer = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="cart_items",
    )
    product = models.ForeignKey(Product, on_delete=models.PROTECT, related_name="cart_items")
    quantity = models.PositiveBigIntegerField(_("数量"))

    class Meta:
        ordering = ("pk",)
        constraints = [
            models.UniqueConstraint(fields=("customer", "product"), name="one_cart_line_per_product"),
            models.CheckConstraint(
                condition=Q(quantity__gte=1, quantity__lte=MAX_QUANTITY),
                name="cart_quantity_in_range",
            ),
        ]


class CartBatchDraft(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid4, editable=False)
    customer = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    changes = models.JSONField(default=list)
    created_at = models.DateTimeField(default=timezone.now, db_index=True)
    applied_at = models.DateTimeField(null=True, blank=True)


class CustomerBillingProfile(models.Model):
    customer = models.OneToOneField(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    address = models.CharField(_("账单地址"), max_length=500, blank=True)


class OrderStatus(models.TextChoices):
    PENDING = "pending", _("待出库")
    DISPATCHED = "dispatched", _("已出库")
    TRANSIT = "transit", _("已发货")
    CLOSED = "closed", _("已完成")
    CANCELLED = "cancelled", _("已取消")


class Order(models.Model):
    Status = OrderStatus

    customer = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="store_orders",
    )
    status = models.CharField(max_length=10, choices=Status.choices, default=Status.PENDING)
    total = models.DecimalField(_("订单货值"), max_digits=24, decimal_places=2)
    currency = models.CharField(
        _("币种"), max_length=3, choices=Currency.choices, default=Currency.USD, db_default=Currency.USD,
    )
    delivery_note = models.CharField(max_length=500, blank=True, default="", db_default="")
    warehouse_note = models.CharField(_("仓库备注"), max_length=500, blank=True, default="")
    finance_note = models.CharField(_("财务跟进备注"), max_length=500, blank=True, default="", db_default="")
    delivery_contact = models.CharField(_("收货联系人"), max_length=150, blank=True, default="")
    delivery_phone = models.CharField(_("收货联系电话"), max_length=60, blank=True, default="")
    delivery_address = models.CharField(_("收货地址"), max_length=500, blank=True, default="")
    warehouse_revision = models.PositiveIntegerField(default=0)
    fulfillment_close_due_at = models.DateTimeField(null=True, blank=True, db_index=True)
    fulfillment_closed_at = models.DateTimeField(null=True, blank=True)
    tax_amount = models.DecimalField(max_digits=24, decimal_places=2, default=Decimal("0.00"), db_default=Decimal("0.00"))
    discount_amount = models.DecimalField(_("订单折扣金额"), max_digits=24, decimal_places=2,
                                          default=Decimal("0.00"), validators=[MinValueValidator(0)])
    settlement_rate = models.DecimalField(max_digits=5, decimal_places=3, null=True, blank=True)
    settlement_payable = models.DecimalField(max_digits=24, decimal_places=2, null=True, blank=True)
    settlement_paid = models.DecimalField(max_digits=24, decimal_places=2, null=True, blank=True)
    settlement_revision = models.PositiveIntegerField(null=True, blank=True)
    checkout_token = models.UUIDField()
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    closed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ("-created_at", "-pk")
        constraints = [
            models.UniqueConstraint(fields=("customer", "checkout_token"), name="one_order_per_checkout"),
            models.CheckConstraint(condition=Q(total__gte=0), name="order_total_nonnegative"),
            models.CheckConstraint(condition=Q(discount_amount__gte=0), name="order_discount_nonnegative"),
            models.CheckConstraint(condition=Q(currency__in=Currency.values), name="order_currency_valid"),
            models.CheckConstraint(
                condition=Q(status__in=OrderStatus.values),
                name="order_status_valid",
            ),
            models.CheckConstraint(
                condition=(
                    Q(status=OrderStatus.CLOSED, closed_at__isnull=False)
                    | (~Q(status=OrderStatus.CLOSED) & Q(closed_at__isnull=True))
                ),
                name="order_closed_date_matches_status",
            ),
        ]
        indexes = [
            models.Index(fields=("status", "closed_at"), name="closed_sales_window_idx"),
        ]

    @property
    def number(self):
        return f"SO-{self.pk:06d}"

    @property
    def proposed_rate(self):
        if self.status not in (self.Status.CLOSED, self.Status.CANCELLED):
            return self.settlement_rate

    def update_payment_preview(self, *, reviewed=False):
        """Reprice an open order under its existing lock, without recording a payment."""
        if self.proposed_rate is None:
            return ()
        with localcontext() as ctx:
            ctx.prec = 60
            self.settlement_paid = (self.total * self.proposed_rate / 10).quantize(
                Decimal("0.01"), rounding=ROUND_HALF_UP)
        self.settlement_payable = self.total
        self.settlement_revision = self.warehouse_revision if reviewed else None
        return ("settlement_payable", "settlement_paid", "settlement_revision")

    @property
    def settlement_discount(self):
        if self.settlement_paid is not None:
            return self.settlement_payable - self.settlement_paid

    @property
    def active_settlement(self):
        return (self.status != self.Status.CANCELLED and self.settlement_paid is not None
                and self.settlement_revision == self.warehouse_revision
                and self.settlement_payable == self.total)

    @property
    def net_merchandise_total(self):
        """After all posted discounts, excluding the final sales tax."""
        return self.total - self.tax_amount

    @property
    def merchandise_total(self):
        return self.total + self.discount_amount - self.tax_amount

    @property
    def has_shortage(self):
        if self.status != self.Status.PENDING:
            return False
        lines = list(self.lines.all())
        products = {line.product_id: line.product for line in lines}
        allocation = self.shipping_allocation(products)
        return any(line.quantity > allocation[line.product_id] for line in lines)

    def shipping_allocation(self, products, *, lines=None):
        owners = {sku.stock_owner.pk: sku.stock_owner for sku in products.values()}
        scarce = {pk for pk, product in owners.items() if product.stock < product.reserved}
        ahead = {}
        if scarce:
            preceding = Q(order__created_at__lt=self.created_at) | Q(order__created_at=self.created_at, order_id__lt=self.pk)
            ahead = dict(
                OrderLine.objects.filter(preceding, order__status=OrderStatus.PENDING)
                .annotate(owner_id=Coalesce("stock_source_id", "product_id"))
                .filter(owner_id__in=scarce).order_by().values("owner_id")
                .annotate(units=Sum("quantity")).values_list("owner_id", "units")
            )
        remaining = {pk: max(0, product.stock - ahead.get(pk, 0)) for pk, product in owners.items()}
        if len(owners) == len(products):
            return {pk: remaining[sku.stock_owner.pk] for pk, sku in products.items()}
        # Apportion one physical pool across the sales lines in stable order.
        result = {}
        for line in (self.lines.all() if lines is None else lines):
            owner = products[line.product_id].stock_owner.pk
            result[line.product_id] = min(line.quantity, remaining[owner])
            remaining[owner] -= result[line.product_id]
        return result

    @property
    def status_label(self):
        if self.status == self.Status.TRANSIT and self.fulfillment_closed_at:
            return _("已关单 · 待收款")
        return self.get_status_display()

    @property
    def cancellation_requires_phone(self):
        return self.status in (self.Status.DISPATCHED, self.Status.TRANSIT, self.Status.CLOSED)


class OrderLine(models.Model):
    # Immutable inventory link for history, even after the sales link is later detached.
    stock_source = models.ForeignKey(Product, on_delete=models.PROTECT, related_name="+",
                                    blank=True, null=True, editable=False)
    order = models.ForeignKey(Order, on_delete=models.PROTECT, related_name="lines")
    product = models.ForeignKey(Product, on_delete=models.PROTECT, related_name="order_lines")
    sku = models.CharField("SKU", max_length=64)
    asin = models.CharField("ASIN", max_length=10)
    name = models.CharField(_("商品名称"), max_length=160)
    variant_label = models.CharField(_("商品规格"), max_length=300, default="", blank=True)
    quantity = models.PositiveBigIntegerField(_("数量"))
    unit_price = models.DecimalField(_("下单单价"), max_digits=12, decimal_places=2)
    warehouse_note = models.CharField(_("商品备注"), max_length=500, blank=True, default="")
    weight_lb = models.DecimalField(_("标称重量（磅）"), max_digits=10, decimal_places=3, blank=True, null=True)
    units_per_case = models.PositiveIntegerField(_("每箱件数"), blank=True, null=True)
    sold_by_case = models.BooleanField(default=False)
    pick_zone = models.CharField(max_length=10, choices=PickZone.choices, blank=True, default="")
    taxable = models.BooleanField(default=None, null=True)
    tax_rate = models.DecimalField(max_digits=6, decimal_places=3, null=True)
    discount_share = models.DecimalField(max_digits=24, decimal_places=2, null=True)
    tax_amount = models.DecimalField(max_digits=24, decimal_places=2, default=Decimal("0.00"), db_default=Decimal("0.00"))
    price_per_pound = models.BooleanField(default=False)
    case_weights = models.JSONField(default=list, blank=True)
    weighed_subtotal = models.DecimalField(max_digits=24, decimal_places=2, null=True, blank=True)

    class Meta:
        ordering = ("pk",)
        constraints = [
            models.UniqueConstraint(fields=("order", "product"), name="one_order_line_per_product"),
            models.CheckConstraint(
                condition=Q(quantity__gte=1, quantity__lte=MAX_QUANTITY),
                name="order_quantity_in_range",
            ),
            models.CheckConstraint(condition=Q(unit_price__gte=0), name="order_line_price_nonnegative"),
        ]

    @property
    def subtotal(self):
        if self.weighed_subtotal is not None:
            return self.weighed_subtotal
        return self.unit_price * self.quantity

    def weighted_amount(self, weights, quantity):
        if weights:
            return sum((weighed_case_amount(self.unit_price, weight) for weight in weights), Decimal("0.00"))
        return weighed_case_amount(self.unit_price, self.weight_lb) * quantity

    @property
    def cases_and_loose_units(self):
        if self.sold_by_case:
            return self.quantity, 0
        if self.units_per_case:
            return divmod(self.quantity, self.units_per_case)
        return 0, self.quantity


class OrderShipmentSplit(models.Model):
    source = models.ForeignKey(Order, on_delete=models.PROTECT, related_name="shipment_splits")
    shipped_order = models.OneToOneField(Order, on_delete=models.PROTECT, related_name="shipment_split")
    token = models.UUIDField()
    fingerprint = models.CharField(max_length=64)

    class Meta:
        constraints = [models.UniqueConstraint(fields=("source", "token"), name="order_shipment_split_token_unique")]


class OrderEvent(models.Model):
    class Kind(models.TextChoices):
        SUBMITTED = "submitted", _("客户下单")
        DISPATCHED = "dispatched", _("确认出库")
        TRANSIT = "transit", _("发货")
        UNSHIP = "unship", _("取消发货")
        DELIVERY = "delivery", _("核对送达")
        CORRECTION = "correct", _("修正发货与收货")
        CLOSED = "closed", _("确认结单")
        CANCELLED = "cancelled", _("取消订单")

    order = models.ForeignKey(Order, on_delete=models.PROTECT, related_name="events")
    actor = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="store_order_events",
    )
    kind = models.CharField(max_length=10, choices=Kind.choices)
    note = models.CharField(_("备注"), max_length=500, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ("created_at", "pk")
        constraints = [
            models.UniqueConstraint(
                fields=("order", "kind"), condition=~Q(kind__in=("transit", "unship", "correct")),
                name="one_event_per_order_stage_v2",
            ),
        ]
        indexes = [models.Index(fields=("kind", "created_at"), name="order_event_kind_time_idx")]


class OrderDeliveryReceipt(models.Model):
    class Outcome(models.TextChoices):
        CONFIRMED = "confirmed", _("已确认收货")
        CANCELLED = "cancelled", _("送达取消")

    order = models.OneToOneField(Order, on_delete=models.PROTECT, related_name="delivery_receipt")
    shipment = models.ForeignKey(OrderEvent, on_delete=models.PROTECT, related_name="delivery_receipts")
    actor = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="verified_order_deliveries",
    )
    outcome = models.CharField(max_length=10, choices=Outcome.choices)
    reason = models.CharField(_("送达处理说明"), max_length=500, blank=True)
    original_total = models.DecimalField(max_digits=24, decimal_places=2)
    final_total = models.DecimalField(max_digits=24, decimal_places=2)
    original_discount = models.DecimalField(max_digits=24, decimal_places=2)
    final_discount = models.DecimalField(max_digits=24, decimal_places=2)
    lines = models.JSONField()
    fingerprint = models.CharField(max_length=64, editable=False)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=Q(outcome__in=("confirmed", "cancelled")),
                name="delivery_receipt_valid_outcome",
            ),
            models.CheckConstraint(
                condition=Q(original_total__gte=0, final_total__gte=0, original_discount__gte=0, final_discount__gte=0),
                name="delivery_receipt_nonnegative_amounts",
            ),
        ]


class StockAdjustmentBatch(models.Model):
    group = models.ForeignKey(ProductGroup, on_delete=models.PROTECT, related_name="stock_adjustment_batches")
    actor = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="stock_adjustment_batches",
    )
    token = models.UUIDField()
    fingerprint = models.CharField(max_length=64)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=("actor", "token"), name="unique_actor_stock_batch_token"),
        ]


class IncomingStock(models.Model):
    class Status(models.TextChoices):
        IN_TRANSIT = "in_transit", _("在途")
        RECEIVED = "received", _("已入库")

    product = models.ForeignKey(
        Product, verbose_name=_("商品规格"), on_delete=models.PROTECT, related_name="incoming_stock",
        null=True, blank=True,
    )
    name = models.CharField(_("商品名称"), max_length=160, blank=True, default="")
    image = models.FileField(_("商品图片"), upload_to="incoming-stock/%Y/%m/", blank=True, default="")
    quantity = models.PositiveBigIntegerField(_("数量"))
    expected_at = models.DateTimeField(_("预计到仓时间"))
    received_at = models.DateTimeField(_("实际到仓时间"), null=True, blank=True, db_index=True)
    received_asin = models.CharField("ASIN", max_length=10, blank=True, default="")
    received_sku = models.CharField("SKU", max_length=64, blank=True, default="")
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="created_incoming_stock",
    )
    received_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="received_incoming_stock", null=True, blank=True,
    )
    note = models.CharField(_("备注"), max_length=500, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    registration_token = models.UUIDField(default=uuid4, editable=False)
    registration_fingerprint = models.CharField(max_length=64, blank=True, default="", editable=False)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=("created_by", "registration_token"), name="incoming_registration_per_actor"),
            models.CheckConstraint(
                condition=Q(quantity__gte=1, quantity__lte=MAX_QUANTITY), name="incoming_quantity_in_range",
            ),
            models.CheckConstraint(
                condition=Q(received_at__isnull=True, received_by__isnull=True)
                | Q(received_at__isnull=False, received_by__isnull=False),
                name="incoming_receipt_fields_match",
            ),
            models.CheckConstraint(
                condition=Q(product__isnull=False) | ~Q(name=""), name="incoming_product_or_name",
            ),
            models.CheckConstraint(
                condition=Q(received_at__isnull=True) | Q(product__isnull=False),
                name="incoming_received_product_required",
            ),
        ]

    @property
    def status(self):
        return self.Status.RECEIVED if self.received_at else self.Status.IN_TRANSIT

    @property
    def status_label(self):
        return self.status.label

    @property
    def display_name(self):
        return self.name or (self.product.group.name if self.product_id is not None else "")

    @property
    def display_asin(self):
        return self.received_asin or (self.product.asin if self.product_id is not None else "")

    @property
    def display_sku(self):
        return self.received_sku or (self.product.sku if self.product_id is not None else "")


class StockMovement(models.Model):
    class Kind(models.TextChoices):
        RECEIPT = "receipt", _("入库")
        ISSUE = "issue", _("手工出库")
        COUNT = "count", _("盘点")
        SHIPMENT = "shipment", _("订单出库")
        UNSHIP = "unship", _("发货撤回")

    product = models.ForeignKey(Product, on_delete=models.PROTECT, related_name="stock_movements")
    actor = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="store_stock_movements",
    )
    order = models.ForeignKey(
        Order, on_delete=models.PROTECT, related_name="stock_movements", null=True, blank=True,
    )
    shipment_event = models.ForeignKey(
        OrderEvent, on_delete=models.PROTECT, null=True, blank=True,
    )
    batch = models.ForeignKey(
        StockAdjustmentBatch, on_delete=models.PROTECT, related_name="movements", null=True, blank=True,
    )
    incoming_stock = models.OneToOneField(
        IncomingStock, on_delete=models.PROTECT, related_name="movement", null=True, blank=True,
    )
    kind = models.CharField(max_length=8, choices=Kind.choices)
    quantity_delta = models.BigIntegerField(_("变动数量"))
    balance_after = models.PositiveBigIntegerField(_("变动后库存"))
    note = models.CharField(_("备注"), max_length=500, blank=True)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        ordering = ("-created_at", "-pk")
        constraints = [
            models.UniqueConstraint(
                fields=("order", "product"),
                condition=Q(order__isnull=False, shipment_event__isnull=True),
                name="one_stock_movement_per_order_product",
            ),
            models.UniqueConstraint(
                fields=("shipment_event", "product"), condition=Q(shipment_event__isnull=False),
                name="one_movement_per_shipment_event_product",
            ),
            models.UniqueConstraint(
                fields=("batch", "product"),
                condition=Q(batch__isnull=False),
                name="one_stock_movement_per_batch_product",
            ),
            models.CheckConstraint(
                condition=Q(incoming_stock__isnull=True)
                | Q(kind="receipt", quantity_delta__gt=0, order__isnull=True, batch__isnull=True),
                name="incoming_movement_is_receipt",
            ),
        ]


class ReceiptDraft(models.Model):
    actor = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="receipt_drafts",
    )
    source_text = models.TextField()
    source_photo = models.FileField(upload_to="receipt-photos/%Y/%m/", blank=True)
    receipt_reference = models.CharField(max_length=120, blank=True, default="")
    confirmed_receipt_key = models.CharField(max_length=64, blank=True, null=True, unique=True, editable=False)
    suggestions = models.JSONField(default=list, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    confirmed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ("-created_at", "-pk")


class ReceiptDraftLine(models.Model):
    draft = models.ForeignKey(ReceiptDraft, on_delete=models.PROTECT, related_name="lines")
    movement = models.OneToOneField(StockMovement, on_delete=models.PROTECT, related_name="receipt_draft_line")
    sku = models.CharField(max_length=64)
    lot = models.CharField(_("批号"), max_length=64, blank=True)
    expires_on = models.DateField(_("有效期"), null=True, blank=True)

    class Meta:
        ordering = ("pk",)


class FeedbackOrigin(models.TextChoices):
    FACTORY = "factory", _("工厂端")
    CUSTOMER = "customer", _("客户端")


class FeedbackThread(models.Model):
    Origin = FeedbackOrigin

    author = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="feedback_threads",
    )
    origin = models.CharField(max_length=8, choices=Origin.choices)
    subject = models.CharField(_("主题"), max_length=120)
    body = models.TextField(_("留言内容"), max_length=4000)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ("-created_at", "-pk")
        constraints = [
            models.CheckConstraint(condition=Q(origin__in=FeedbackOrigin.values), name="feedback_origin_valid"),
        ]


class FeedbackReply(models.Model):
    thread = models.ForeignKey(FeedbackThread, on_delete=models.CASCADE, related_name="replies")
    author = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="feedback_replies",
    )
    body = models.TextField(_("回复内容"), max_length=4000)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ("created_at", "pk")


class FeedbackImage(models.Model):
    thread = models.ForeignKey(FeedbackThread, on_delete=models.CASCADE, null=True, related_name="images")
    reply = models.ForeignKey(FeedbackReply, on_delete=models.CASCADE, null=True, related_name="images")
    image = models.FileField(upload_to="feedback/%Y/%m/%d/")

    class Meta:
        ordering = ("pk",)
        constraints = [
            models.CheckConstraint(
                condition=Q(thread__isnull=False, reply__isnull=True) | Q(thread__isnull=True, reply__isnull=False),
                name="feedback_image_has_one_message",
            ),
        ]


class RestockRequest(models.Model):
    customer = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="restock_requests",
    )
    product = models.ForeignKey(Product, on_delete=models.PROTECT, related_name="restock_requests")
    sku = models.CharField(max_length=64)
    asin = models.CharField(max_length=10)
    variant_label = models.CharField(max_length=300, blank=True)
    quantity = models.PositiveBigIntegerField(_("需求数量"))
    desired_date = models.DateField(_("期望收货日"), blank=True, null=True)
    allow_split = models.BooleanField(_("接受分批发货"), default=False)
    note = models.CharField(_("备注"), max_length=500, blank=True)
    class Resolution(models.TextChoices):
        WITHDRAWN = "withdrawn", _("客户已撤回")
        CLOSED = "closed", _("客服已关闭")

    resolution = models.CharField(max_length=10, choices=Resolution.choices, blank=True, default="", db_default="")
    resolution_note = models.CharField(max_length=500, blank=True, default="", db_default="")
    resolved_at = models.DateTimeField(null=True, blank=True)
    resolved_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.PROTECT,
                                    related_name="resolved_restock_requests")
    submission_token = models.UUIDField()
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ("-created_at", "-pk")
        constraints = [
            models.CheckConstraint(condition=Q(quantity__range=(1, MAX_QUANTITY)), name="restock_request_quantity_valid"),
            models.UniqueConstraint(fields=("customer", "submission_token"), name="one_restock_request_per_submission"),
        ]


class RestockOffer(models.Model):
    demand = models.ForeignKey(RestockRequest, on_delete=models.CASCADE, related_name="offers")
    author = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="restock_offers",
    )
    quantity = models.PositiveBigIntegerField(_("本批可安排数量"))
    dispatch_date = models.DateField(_("本批预计发货日"), blank=True, null=True)
    balance_dispatch_date = models.DateField(_("余量预计发货日"), blank=True, null=True)
    note = models.CharField(_("给客户的回复"), max_length=500, blank=True)
    unit_price = models.DecimalField(max_digits=12, decimal_places=2)
    currency = models.CharField(max_length=3, choices=Currency.choices, default=Currency.USD, db_default=Currency.USD)
    order = models.OneToOneField(
        Order, on_delete=models.PROTECT, related_name="restock_offer", blank=True, null=True,
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ("-pk",)
        constraints = [
            models.CheckConstraint(condition=Q(quantity__range=(0, MAX_QUANTITY)), name="restock_offer_quantity_valid"),
            models.CheckConstraint(condition=Q(currency__in=Currency.values, unit_price__gte=0), name="restock_offer_price_valid"),
        ]

    @property
    def total(self):
        return self.unit_price * self.quantity


class SupportNotification(models.Model):
    class Channel(models.TextChoices):
        FACTORY_RECEPTION = "factory_reception"
        FACTORY_INTERNAL = "factory_internal"
        FACTORY_RESTOCK = "factory_restock"
        CUSTOMER_SUPPORT = "customer_support"
        CUSTOMER_RESTOCK = "customer_restock"

    channel = models.CharField(max_length=24, choices=Channel.choices)
    sender = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="+")
    recipient = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="+", null=True)
    feedback = models.ForeignKey(FeedbackThread, on_delete=models.CASCADE, null=True, related_name="+")
    restock = models.ForeignKey(RestockRequest, on_delete=models.CASCADE, null=True, related_name="+")
    readers = models.ManyToManyField(settings.AUTH_USER_MODEL, related_name="read_support_notifications")

    class Meta:
        indexes = [models.Index(fields=("channel", "recipient"), name="support_notice_inbox")]
        constraints = [
            models.CheckConstraint(
                condition=Q(feedback__isnull=False, restock__isnull=True)
                | Q(feedback__isnull=True, restock__isnull=False),
                name="support_notice_one_thread",
            ),
        ]


class AssistantWorkspace(models.TextChoices):
    FACTORY = "factory", _("工厂端")
    CUSTOMER = "customer", _("客户端")
    FINANCE = "finance", _("财务端")


class AssistantConversation(models.Model):
    Workspace = AssistantWorkspace

    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="assistant_conversations")
    workspace = models.CharField(max_length=8, choices=Workspace.choices)
    turns = models.JSONField(default=list, blank=True)
    revision = models.PositiveBigIntegerField(default=0)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=("user", "workspace"), name="assistant_conversation_per_workspace"),
            models.CheckConstraint(condition=Q(workspace__in=AssistantWorkspace.values), name="assistant_workspace_valid"),
        ]


class AssistantHistoryEntry(models.Model):
    conversation = models.ForeignKey(
        AssistantConversation, on_delete=models.CASCADE, related_name="history_entries",
    )
    question = models.TextField()
    answer = models.TextField()
    sources = models.JSONField(default=list, blank=True)
    answered_at = models.DateTimeField(default=timezone.now, null=True, blank=True)

    class Meta:
        ordering = (F("answered_at").desc(nulls_last=True), "-pk")


class AuditEvent(models.Model):
    class Action(models.TextChoices):
        CREATE = "create", _("创建")
        UPDATE = "update", _("更新")
        PASSWORD_RESET = "password_reset", _("重设密码")
        STOCK_COUNT = "stock_count", _("盘点确认")

    class Target(models.TextChoices):
        USER = "user", _("客户账号")
        PRODUCT = "product", _("SKU 规格")
        PRODUCT_GROUP = "productgroup", _("商品")
        CATEGORY = "inventorycategory", _("库存分类")
        HOURS = "orderwindow", _("下单时段")
        SALES_TAX = "salestaxsettings", _("销售税设置")
        ORDER = "order", _("订单")

    actor = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL)
    action = models.CharField(max_length=16, choices=Action.choices)
    target_type = models.CharField(max_length=20, choices=Target.choices)
    target_id = models.BigIntegerField()
    before = models.JSONField(default=dict)
    after = models.JSONField(default=dict)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        ordering = ("-created_at", "-pk")


class TemporaryPassword(models.Model):
    user = models.OneToOneField(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)


class AssistantUsage(models.Model):
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    requested_at = models.DateTimeField(auto_now_add=True)
    tokens = models.PositiveIntegerField(default=0)
    alerted = models.BooleanField(default=False)

    class Meta:
        indexes = [models.Index(fields=("user", "requested_at")), models.Index(fields=("requested_at",))]


class LoginThrottle(models.Model):
    key = models.CharField(max_length=64, unique=True)
    started_at = models.DateTimeField(db_index=True)
    attempts = models.PositiveSmallIntegerField(default=0)


class OrderWindow(models.Model):
    enabled = models.BooleanField(default=False)
    zone = models.CharField(max_length=64, default="America/Los_Angeles")
    opens = models.TimeField()
    cutoff = models.TimeField()
    revision = models.PositiveIntegerField(default=0)

    class Meta:
        constraints = [
            models.CheckConstraint(condition=Q(pk=1), name="only_one_store_order_window"),
            models.CheckConstraint(condition=~Q(opens=F("cutoff")), name="order_window_distinct_times"),
        ]


class TransferredCheckout(models.Model):
    """Keep a used key consumed even when the order changes owners."""
    customer = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    token = models.UUIDField()

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=("customer", "token"), name="transferred_cart_once"),
        ]


class CustomerOrdering(models.Model):
    """Optional account settings. Absence means use the factory schedule."""
    customer = models.OneToOneField(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    billing_group = models.CharField(max_length=64, blank=True, db_index=True)
    override = models.BooleanField(default=False)
    enabled = models.BooleanField(default=True)
    zone = models.CharField(max_length=64, default="America/Los_Angeles")
    opens = models.TimeField(default=time.min)
    cutoff = models.TimeField(default=time(17))
    revision = models.PositiveIntegerField(default=0)

    class Meta:
        constraints = [
            models.CheckConstraint(condition=~Q(opens=F("cutoff")), name="customer_window_distinct_times"),
        ]


class StatementDispatch(models.Model):
    """One one-time confirmation per customer. Never retry ambiguous SMTP accepts."""
    token = models.UUIDField(primary_key=True)
    actor = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, related_name="+")
    customer = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, related_name="+")
    recipient = models.EmailField()
    start_date = models.DateField()
    end_date = models.DateField()
    currency = models.CharField(max_length=3)
    status = models.CharField(max_length=16, default="sending")
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)


class OriginalPriceCurrency(models.Model):
    """Original currency labels for reversible USD adoption. No amounts or customer data."""

    source = models.CharField(max_length=20)
    source_id = models.BigIntegerField()
    original = models.CharField(max_length=3)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=("source", "source_id"), name="one_original_currency_per_row"),
        ]
