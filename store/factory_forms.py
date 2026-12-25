from datetime import date
from decimal import Decimal
from unicodedata import normalize
from uuid import uuid4

from django import forms
from django.contrib.auth import get_user_model
from django.core.validators import RegexValidator
from django.db.models import Q
from django.db.models.functions import Lower
from django.forms import BaseFormSet, formset_factory
from django.utils import timezone
from django.utils.translation import gettext_lazy as _

from .account_passwords import ConfirmPasswordForm
from .catalog_pricing import prepare_repricing
from .images import clean_uploaded_image
from .models import MAX_QUANTITY, Currency, InventoryCategory, Order, Product, ProductGroup, StockMovement
from .report_dates import BEIJING, MAX_REPORT_DAYS


User = get_user_model()
validate_asin = RegexValidator(r"^[A-Z0-9]{10}$", _("ASIN 必须由 10 个字母或数字组成。"), code="invalid_asin")


def product_asin_field():
    return forms.CharField(
        label=_("商品 ASIN"), max_length=10,
        widget=forms.TextInput(attrs={"spellcheck": "false", "autocapitalize": "characters"}),
    )


def clean_product_asin(value, group):
    value = value.upper()
    validate_asin(value)
    group_id = group.pk if group else None
    if (ProductGroup.objects.filter(asin__iexact=value).exclude(pk=group_id).exists()
            or Product.objects.filter(legacy_asin__iexact=value).exclude(group_id=group_id).exists()):
        raise forms.ValidationError(_("该 ASIN 已被其他商品使用。"))
    return value


def bind_legacy_asin(data, group):
    if data is None or "asin" in data:
        return data
    if group and group.asin:
        codes = {group.asin}
    elif group and group.pk:
        codes = group.variants.values_list("legacy_asin", flat=True)
    else:
        codes = (value for key, value in data.items() if key.startswith("variants-") and key.endswith("-asin"))
    values = {value.strip().upper() for value in codes if value and value.strip()}
    if len(values) == 1:
        data = data.copy()
        data["asin"] = values.pop()
    return data


def product_cost_field():
    return forms.DecimalField(
        label=_("成本价（仅工厂可见）"), min_value=0, max_digits=12, decimal_places=2, required=False,
        help_text=_("按美元填写，计价单位与统一售价相同。可留空。"),
    )


def order_limit_field():
    return forms.IntegerField(
        label=_("每单限购数量"), min_value=1, max_value=MAX_QUANTITY, required=False,
        help_text=_("留空表示不限购。按当前规格的件数或箱数填写。"),
    )


def validate_cost_basis(form, product, *, unit_changed=False):
    if product and product.pk and "price" in form.cleaned_data:
        try:
            form.pending_repricing = prepare_repricing(
                product, form.cleaned_data["price"], form.cleaned_data.get("cost_price", product.cost_price),
            )
        except forms.ValidationError as error:
            form.add_error("price", error)
    if product and product.discount_kind:
        from .offer_rules import calculate_offer_price
        if unit_changed:
            form.add_error("price", _("更改计价单位前，请先移除单品折扣。"))
        elif "price" in form.cleaned_data:
            try:
                final = calculate_offer_price(form.cleaned_data["price"], discount_kind=product.discount_kind,
                                              discount_value=product.discount_value)
            except forms.ValidationError as error:
                form.add_error("price", error)
            else:
                cost = form.cleaned_data.get("cost_price", product.cost_price)
                if cost is not None and final < cost:
                    form.add_error("price", _("折后单价低于成本价，请调整折扣。"))
    if (
        product and product.cost_price is not None and "cost_price" in form.cleaned_data
        and form.cleaned_data["cost_price"] == product.cost_price
        and unit_changed
    ):
        form.add_error("cost_price", _("更改计价单位时，请重新填写成本价，或清空后保存。"))


def validate_meat_conversion(form, product):
    if not product or not product.pk:
        return
    if not product.sold_by_case and (
        product.stock or product.reserved or product.order_lines.filter(
            order__status__in=(Order.Status.PENDING, Order.Status.DISPATCHED, Order.Status.TRANSIT),
        ).exists()
    ):
        form.add_error("weight_lb", _("此 SKU 仍有按件库存或未完结订单。请先处理订单并核对旧库存，再切换为按箱计库存。"))
    if not product.price_per_pound and product.customer_offers.filter(price__isnull=False).exists():
        form.add_error("price", _("此 SKU 有按原单位设置的客户专属价格。请先清除专属价格，切换后再按磅设置。"))


def validate_shared_units(form, product, values):
    if not product or not product.pk:
        return
    fields = ("sold_by_case", "price_per_pound", "units_per_case")
    if any((key in values and (key != "units_per_case" or form.add_prefix(key) in form.data)
            and values[key] != getattr(product, key)) for key in fields):
        if product.stock_source_id or product.stock_aliases.exists():
            form.add_error(None, _("更改库存单位、每箱件数或计价方式前，请先解除共享库存。"))


class USDInput(forms.TextInput):
    def format_value(self, value):
        return Currency.USD


def currency_field():
    # Read-only in all SKU editors. Reject outdated forms on the server too.
    return forms.ChoiceField(
        label=_("币种"), choices=Currency.choices, required=False, initial=Currency.USD,
        widget=USDInput(attrs={"readonly": True}), error_messages={"invalid_choice": _("币种已更新，请刷新页面后重试。")},
    )


class ProductForm(forms.ModelForm):
    cost_price = product_cost_field()
    max_order_quantity = order_limit_field()
    currency = currency_field()
    units_per_case = forms.IntegerField(label=_("每箱件数"), min_value=1, max_value=MAX_QUANTITY, required=False)
    image = forms.FileField(
        label=_("产品图片"),
        required=False,
        help_text=_("支持 JPG、PNG 或 WebP，文件大小最多 5 MB。"),
        widget=forms.FileInput(attrs={"accept": "image/jpeg,image/png,image/webp"}),
    )
    remove_image = forms.BooleanField(label=_("移除当前图片"), required=False)
    initial_stock = forms.IntegerField(label=_("期初库存"), min_value=0, max_value=MAX_QUANTITY, initial=0, required=False)

    class Meta:
        model = Product
        fields = (
            "name", "sku", "price", "currency", "cost_price", "units_per_case", "weight_lb", "max_order_quantity",
            "pick_zone", "sold_by_case", "price_per_pound", "customers_only", "image", "is_listed",
        )
        labels = {
            "name": _("商品名称"), "sku": _("SKU"), "price": _("统一售价"), "is_listed": _("上架给客户"),
        }
        help_texts = {
            "sold_by_case": _("库存与下单数量直接按箱计。启用前请核对当前库存单位。"),
            "price_per_pound": _("启用后售价为每磅价格，按标称重量估算，揀货按每箱实际重量结算。"),
        }
        widgets = {"sku": forms.TextInput(attrs={"spellcheck": "false"}), "price": forms.NumberInput(attrs={"step": "0.01", "min": "0"})}

    def __init__(self, *args, lock_codes=False, is_meat=False, **kwargs):
        super().__init__(*args, **kwargs)
        self.is_meat = is_meat
        if self.instance.pk:
            self.fields.pop("initial_stock")
            for name in ("cost_price", "max_order_quantity"):
                if self.is_bound and self.add_prefix(name) not in self.data:
                    self.fields[name].disabled = True
        if not self.instance.image:
            self.fields.pop("remove_image")
        if lock_codes:
            self.fields["sku"].disabled = True
            self.fields["sku"].help_text = _("该商品已有订单，编码已锁定。")
        if self.instance.pk and self.is_bound and self.data.get("ordering_preferences") != "1":
            for name in (
                "units_per_case", "weight_lb", "pick_zone", "sold_by_case",
                "price_per_pound", "customers_only",
            ):
                if name not in self.data:
                    self.fields[name].disabled = True
        if self.is_meat:
            self.fields["price"].label = _("统一售价（每磅）")
            self.fields["weight_lb"].label = _("每箱标称重量（磅）")
            self.fields["weight_lb"].required = True
            for name in ("sold_by_case", "price_per_pound"):
                self.fields[name].disabled = True
                self.initial[name] = True

    def clean_sku(self):
        return self.cleaned_data["sku"].upper()

    def clean_currency(self):
        return Currency.USD

    def clean(self):
        values = super().clean()
        validate_shared_units(self, self.instance, values)
        changed_units = "sold_by_case" in self.data or self.data.get("ordering_preferences") == "1"
        if self.is_meat:
            validate_meat_conversion(self, self.instance)
        elif self.instance.pk and self.instance.reserved and changed_units and values.get("sold_by_case") != self.instance.sold_by_case:
            self.add_error("sold_by_case", _("有待出库订单占用库存时，须先处理这些订单才能变更库存单位。"))
        if not self.is_meat and values.get("price_per_pound") and (not values.get("sold_by_case") or not values.get("weight_lb")):
            self.add_error("price_per_pound", _("按磅计价需要同时启用按箱下单并填写每箱标称重量。"))
        if self.instance.pk and "currency" in values:
            previous_unit = (self.instance.price_per_pound, self.instance.sold_by_case)
            unit = (values.get("price_per_pound", previous_unit[0]), values.get("sold_by_case", previous_unit[1]))
            validate_cost_basis(self, self.instance, unit_changed=unit != previous_unit)
        if values.get("remove_image") and "image" not in self.files:
            values["image"] = False
        return values

    def clean_image(self):
        return clean_uploaded_image(self.cleaned_data["image"])

class StockForm(forms.Form):
    token = forms.UUIDField(
        widget=forms.HiddenInput, initial=uuid4,
        error_messages={"invalid": _("库存调整凭据无效，请刷新后重试。"),
                        "required": _("库存调整凭据无效，请刷新后重试。")},
    )
    count_version = forms.CharField(widget=forms.HiddenInput, required=False, max_length=128)
    kind = forms.ChoiceField(label=_("操作"), choices=[
        (StockMovement.Kind.RECEIPT, _("入库")),
        (StockMovement.Kind.ISSUE, _("出库")),
        (StockMovement.Kind.COUNT, _("盘点")),
    ])
    quantity = forms.IntegerField(label=_("数量"), min_value=0, max_value=MAX_QUANTITY)
    note = forms.CharField(
        label=_("操作说明"), max_length=300, required=False,
        widget=forms.TextInput(attrs={"placeholder": _("例如：补货、样品出库或盘点差异")}),
    )


class CustomerForm(ConfirmPasswordForm):
    field_order = ("username", "password", "password_confirm")
    username = forms.CharField(
        label=_("账号"), max_length=150, validators=[User.username_validator],
        widget=forms.TextInput(attrs={"autocomplete": "off", "autocapitalize": "none"}),
    )
    password = forms.CharField(
        label=_("密码"), max_length=256, strip=False, widget=forms.PasswordInput(attrs={"autocomplete": "new-password"}),
        help_text=_("使用至少 10 个字符的密码。"),
    )

    def clean_username(self):
        username = User.normalize_username(self.cleaned_data["username"])
        if User.objects.filter(username__iexact=username).exists():
            raise forms.ValidationError(_("该账号已存在。"))
        return username


class CustomerNameForm(forms.Form):
    display_name = forms.CharField(label=_("客户显示名称"), max_length=150, required=False)


class CustomerBillingForm(CustomerNameForm):
    billing_address = forms.CharField(label=_("账单地址"), max_length=500, required=False,
                                      widget=forms.Textarea(attrs={"rows": 3}))


class NewCustomerForm(CustomerForm, CustomerBillingForm):
    email = forms.EmailField(label=_("账单邮箱"), max_length=254, required=False)
    field_order = ("username", "display_name", "email", "billing_address", "password", "password_confirm")


class ResetCustomerPasswordForm(ConfirmPasswordForm):
    pass


class OrderNoteForm(forms.Form):
    note = forms.CharField(label=_("操作说明"), max_length=300, required=False)


class OrderActionForm(OrderNoteForm):
    revision = forms.IntegerField(min_value=0, required=False, widget=forms.HiddenInput)


class CancelShipmentForm(OrderNoteForm):
    shipment_event = forms.IntegerField(min_value=1, max_value=2**63 - 1, widget=forms.HiddenInput)
    revision = forms.IntegerField(min_value=0, required=False, widget=forms.HiddenInput)


class SalesFilterForm(forms.Form):
    days = forms.IntegerField(label=_("查询天数"), min_value=1, max_value=MAX_REPORT_DAYS, initial=7)
    sort = forms.ChoiceField(label=_("销量排序"), choices=[("desc", _("从高到低")), ("asc", _("从低到高"))], initial="desc")
    q = forms.CharField(label=_("名称、SKU 或 ASIN"), max_length=120, required=False,
                        help_text=_("用 ASIN 查整款商品，用 SKU 查单个规格。"))
    identifier = forms.ChoiceField(choices=(("sku", "SKU"), ("asin", "ASIN")), widget=forms.HiddenInput, required=False)
    end = forms.DateField(input_formats=("%Y-%m-%d",), widget=forms.HiddenInput, required=False,
                          error_messages={"invalid": _("请输入有效的截止日期。")})

    def clean_end(self):
        end = self.cleaned_data["end"]
        if end and not date(1900, 1, 1) <= end <= timezone.localdate(timezone=BEIJING):
            raise forms.ValidationError(_("请输入有效的截止日期。"))
        return end


OPTION_COUNT = 3
MAX_VARIANTS = 100
OPTION_INDEXES = range(1, OPTION_COUNT + 1)


def _identity(value):
    return normalize("NFKC", value).casefold()


def _distinct(values):
    return len({_identity(value) for value in values}) == len(values)


def _option_fields(key):
    return [f"{key}_{index}" for index in OPTION_INDEXES]


def section_choice(section):
    return f"{section.name} · {_('仅后台可见')}" if section.is_internal else section.name


class ProductGroupForm(forms.Form):
    english_name = forms.CharField(label=_("商品英文名"), max_length=160, required=False)
    extra_categories = forms.ModelMultipleChoiceField(
        label=_("附加分类"), queryset=InventoryCategory.objects.none(), required=False,
        widget=forms.CheckboxSelectMultiple,
    )
    name = forms.CharField(label=_("商品名称"), max_length=160)
    asin = product_asin_field()
    category = forms.ModelChoiceField(
        label=_("库存分类"), queryset=InventoryCategory.objects.none(),
        required=False, empty_label=_("未分类"),
    )
    image = forms.FileField(
        label=_("商品主图"), required=False,
        help_text=_("支持 JPG、PNG 或 WebP，文件大小最多 5 MB。"),
        widget=forms.FileInput(attrs={"accept": "image/jpeg,image/png,image/webp"}),
    )
    remove_image = forms.BooleanField(label=_("移除当前图片"), required=False)
    option_name_1 = forms.CharField(label=_("规格名称"), required=False, max_length=24)
    option_name_2 = forms.CharField(label=_("规格名称"), required=False, max_length=24)
    option_name_3 = forms.CharField(label=_("规格名称"), required=False, max_length=24)

    def __init__(self, *args, group=None, **kwargs):
        self.group = group
        if group:
            kwargs["initial"] = {
                "name": group.name, "asin": group.asin, "image": group.image, "category": group.category_id,
                "english_name": group.english_name,
                "extra_categories": list(group.extra_categories.values_list("pk", flat=True)) if group.pk else [],
                **{f"option_name_{i}": name for i, name in enumerate(group.option_names, 1)},
            }
        super().__init__(*args, **kwargs)
        self.section_version = ",".join(str(i) for i in (
            self.initial.get("category") or 0, *sorted(self.initial.get("extra_categories", ())),
        ))
        assignable = Q(is_active=True)
        if group and group.category_id is not None:
            assignable |= Q(pk=group.category_id)
            if not group.category.is_active:
                self.fields["category"].help_text = _("当前分类已停用，可保留或重新选择。")
        self.fields["category"].queryset = InventoryCategory.objects.filter(assignable)
        self.fields["category"].label_from_instance = section_choice
        self.fields["extra_categories"].label_from_instance = section_choice
        self.fields["extra_categories"].queryset = InventoryCategory.objects.filter(
            Q(is_active=True) | Q(pk__in=self.initial.get("extra_categories", ()))
        )
        if not group or not group.image:
            self.fields.pop("remove_image")
        for key, placeholder in zip(
            _option_fields("option_name"), (_("口味"), _("包装"), _("规格")),
        ):
            self.fields[key].widget.attrs.update(placeholder=placeholder, **{"data-option-name": ""})

    @property
    def option_fields(self):
        return [self[key] for key in _option_fields("option_name")]

    def clean_image(self):
        return clean_uploaded_image(self.cleaned_data["image"])

    def clean_asin(self):
        return clean_product_asin(self.cleaned_data["asin"], self.group)

    def clean_english_name(self):
        if self.group and self.add_prefix("english_name") not in self.data:
            return self.group.english_name
        return self.cleaned_data["english_name"]

    def clean_extra_categories(self):
        if self.group and self.data.get("section_version", self.section_version) != self.section_version:
            raise forms.ValidationError(_("分类设置已更新，请刷新页面后重试。"))
        if self.group and self.group.pk and "edit_sections" not in self.data and "extra_categories" not in self.data:
            return self.group.extra_categories.all()
        return self.cleaned_data["extra_categories"]

    def clean_category(self):
        if self.group and self.add_prefix("category") not in self.data:
            return self.group.category
        return self.cleaned_data["category"]

    def clean(self):
        data = super().clean()
        names = [data.get(f"option_name_{index}", "") for index in OPTION_INDEXES]
        active_names = [name for name in names if name]
        if not _distinct(active_names):
            raise forms.ValidationError(_("规格名称不能重复。"))
        data["option_names"] = names
        return data


class VariantForm(forms.Form):
    variant_id = forms.IntegerField(widget=forms.HiddenInput, required=False)
    option_value_1 = forms.CharField(label=_("规格值"), max_length=50, required=False)
    option_value_2 = forms.CharField(label=_("规格值"), max_length=50, required=False)
    option_value_3 = forms.CharField(label=_("规格值"), max_length=50, required=False)
    sku = forms.CharField(label=_("SKU"), max_length=64,
                          widget=forms.TextInput(attrs={"spellcheck": "false"}))
    price = forms.DecimalField(label=_("统一售价"), min_value=0, max_digits=12, decimal_places=2)
    currency = currency_field()
    units_per_case = forms.IntegerField(label=_("每箱件数"), min_value=1, max_value=MAX_QUANTITY, required=False)
    initial_stock = forms.IntegerField(
        label=_("期初库存"), min_value=0, max_value=MAX_QUANTITY, initial=0, required=False,
    )
    image = forms.FileField(
        label=_("变体图片"), required=False,
        widget=forms.FileInput(attrs={"accept": "image/jpeg,image/png,image/webp"}),
    )
    remove_image = forms.BooleanField(label=_("移除当前图片"), required=False)
    is_listed = forms.BooleanField(label=_("上架给客户"), required=False)

    def __init__(self, *args, product=None, **kwargs):
        self.product = product
        super().__init__(*args, **kwargs)
        if product:
            self.fields.pop("initial_stock")
            self.initial["image"] = product.image
            self.initial["units_per_case"] = product.units_per_case
            if product.has_orders:
                self.fields["sku"].disabled = True
                self.fields["sku"].help_text = _("该商品已有订单，编码已锁定。")
        if not product or not product.image:
            self.fields.pop("remove_image")
        for key in _option_fields("option_value"):
            self.fields[key].widget.attrs["data-option-value"] = ""

    @property
    def option_fields(self):
        return [self[key] for key in _option_fields("option_value")]

    @property
    def detail_fields(self):
        return [self[key] for key in ("sku", "price", "currency", "units_per_case", "initial_stock", "max_order_quantity",
                                      "image", "remove_image", "is_listed")
                if key in self.fields]

    @property
    def listing_extra_fields(self):
        return [self[key] for key in ("units_per_case", "image", "remove_image") if key in self.fields]

    def clean_currency(self):
        return Currency.USD

    def clean_variant_id(self):
        value = self.cleaned_data["variant_id"]
        if value != (self.product.pk if self.product else None):
            raise forms.ValidationError(_("变体列表已更新，请刷新页面。"))
        return value

    def clean_sku(self):
        return self.cleaned_data["sku"].upper()

    def clean_image(self):
        return clean_uploaded_image(self.cleaned_data["image"])


class ListingVariantForm(VariantForm):
    cost_price = product_cost_field()
    max_order_quantity = order_limit_field()
    weight_lb = forms.DecimalField(
        label=_("每箱标称重量（磅）"), max_digits=10, decimal_places=3,
        min_value=Decimal("0.001"), required=False,
    )

    def __init__(self, *args, is_meat=False, **kwargs):
        super().__init__(*args, **kwargs)
        self.is_meat = is_meat
        self.is_weighted = is_meat or bool(self.product and self.product.price_per_pound)
        self.fields["weight_lb"].required = self.is_weighted
        if self.product:
            # Missing keys from older editors preserve the locked SKU's values.
            # An explicitly submitted blank still clears the optional field.
            for name in ("cost_price", "max_order_quantity"):
                self.initial[name] = getattr(self.product, name)
                if self.is_bound and self.add_prefix(name) not in self.data:
                    self.fields[name].disabled = True
            self.initial["weight_lb"] = self.product.weight_lb
            if not is_meat and self.add_prefix("weight_lb") not in self.data:
                self.fields["weight_lb"].disabled = True

    def clean(self):
        values = super().clean()
        if self.is_meat:
            validate_meat_conversion(self, self.product)
        values["sold_by_case"] = self.is_meat or bool(self.product and self.product.sold_by_case)
        values["price_per_pound"] = self.is_weighted
        validate_shared_units(self, self.product, values)
        if "currency" in values:
            old_basis = (self.product.sold_by_case, self.product.price_per_pound) if self.product else (False, False)
            validate_cost_basis(
                self, self.product,
                unit_changed=(values["sold_by_case"], values["price_per_pound"]) != old_basis,
            )
        return values

    @property
    def listing_fields(self):
        return [self[key] for key in ("sku", "price", "currency", "initial_stock", "max_order_quantity", "cost_price", "is_listed")
                if key in self.fields]


class BaseVariantFormSet(BaseFormSet):
    def __init__(self, *args, products, option_names, **kwargs):
        self.products = products
        self.option_names = option_names
        initial = [{
            "variant_id": product.pk, "sku": product.sku,
            "price": product.price, "currency": product.currency, "is_listed": product.is_listed,
            **{f"option_value_{index}": value for index, value in enumerate(product.option_values, 1)},
        } for product in products]
        super().__init__(*args, initial=initial, **kwargs)

    def get_form_kwargs(self, index):
        kwargs = super().get_form_kwargs(index)
        if index is not None and index < len(self.products):
            kwargs["product"] = self.products[index]
        return kwargs

    def clean(self):
        super().clean()
        if self.initial_form_count() != len(self.products) or len(self.forms) < len(self.products):
            raise forms.ValidationError(_("变体列表已更新，请刷新页面。"))
        if any(self.errors):
            return
        forms_with_data = [form for form in self.forms if form.cleaned_data]
        option_combinations = []
        codes = []

        for form in forms_with_data:
            values = []
            for index, name in enumerate(self.option_names, 1):
                value = form.cleaned_data.get(f"option_value_{index}", "")
                if name and not value:
                    form.add_error(f"option_value_{index}", _("请为每种已配置规格填写一个值。"))
                if name:
                    values.append(value)
            form.cleaned_data["option_values"] = values
            combination = tuple(_identity(value) for value in values)
            product = form.product
            if product and product.has_orders and product.option_values:
                original = tuple(_identity(value) for value in product.option_values)
                if combination != original:
                    form.add_error(None, _("已有订单的变体不能更换规格组合。请添加新的 SKU。"))
            option_combinations.append(combination)
            codes.append((form, form.cleaned_data["sku"].lower()))

        if len(set(option_combinations)) != len(option_combinations):
            raise forms.ValidationError(_("每个规格组合只能有一个变体。"))

        if not _distinct([sku for _, sku in codes]):
            raise forms.ValidationError(_("变体的 SKU 不能重复。"))

        sku_owners = dict(Product.objects.alias(sku_key=Lower("sku")).filter(
            sku_key__in=[sku for _, sku in codes],
        ).values_list(Lower("sku"), "pk"))
        for form, sku in codes:
            identifier = form.product.pk if form.product else None
            if sku in sku_owners and sku_owners[sku] != identifier:
                form.add_error("sku", _("该 SKU 已被使用。"))


VariantFormSet = formset_factory(
    ListingVariantForm, formset=BaseVariantFormSet,
    extra=0, min_num=1, max_num=MAX_VARIANTS, validate_min=True, validate_max=True,
    absolute_max=MAX_VARIANTS,
)
