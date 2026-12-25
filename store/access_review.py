"""Read-only preview, then verify the intended customer and exact form in the write transaction."""
import hashlib
import json

from django import forms
from django.core import signing
from django.core.exceptions import ValidationError
from django.shortcuts import get_object_or_404, render
from django.utils.translation import gettext as _

from .customer_catalog import in_section
from .catalog_pricing import offer_price
from .models import CustomerDiscount
from .factory import _customer_accounts
from .models import CustomerCategoryRestriction, Product, ProductCustomerOffer, ProductGroup


SALT = 'store.account-access.review.v1'
MAX_AGE = 600
REVIEW_FIELDS = {'csrfmiddlewaretoken', 'access_ticket', 'verify_login'}


def _bulk_review(post, customer, categories):
    action = post['bulk_action']
    labels = {
        'hide_products': _('隐藏已勾选商品'), 'restore_products': _('解除已勾选商品的单独隐藏'),
        'lock_category': _('锁定分类并隐藏商品'), 'lock_categories': _('锁定分类并隐藏商品'),
        'unlock_category': _('解锁分类'), 'unlock_categories': _('解锁勾选的分类'),
        'restore_category_products': _('批量解除单独隐藏'), 'hide_category': _('按分类隐藏'),
    }
    if action not in labels:
        raise ValidationError(_('请选择有效的批量操作。'))
    if action in ('hide_products', 'restore_products'):
        key = forms.IntegerField(min_value=1, max_value=2**63-1)
        ids = {key.clean(v) for v in post.getlist('groups')}
        if not ids:
            raise ValidationError(_('请至少勾选一件商品。'))
        groups = ProductGroup.objects.filter(pk__in=ids, deleted_at=None).order_by('pk')
        items = [f"{g.name} · {g.asin or ('#' + str(g.pk))}" for g in groups]
        if len(items) != len(ids):
            raise ValidationError(_('部分所选商品已不存在，请刷新后重新选择。'))
        products = Product.objects.filter(group_id__in=ids)
    else:
        names = {str(c.pk): c.name for c in categories}
        names['uncategorized'] = _('未分类')
        keys = set(post.getlist('category'))
        if not keys or not keys.issubset(names) or (not action.endswith('categories') and len(keys) != 1):
            raise ValidationError(_('请选择有效的分类。'))
        items = [names[k] for k in sorted(keys)]
        if action not in ('restore_category_products', 'hide_category'):
            locks = list(CustomerCategoryRestriction.objects.filter(customer=customer)
                         .order_by('pk').values_list('category_id', flat=True))
            return labels[action], items, locks
        key = post['category']
        products = Product.objects.filter(in_section(None if key == 'uncategorized' else int(key)), group__deleted_at=None)
    variants = list(products.order_by('pk').values_list('pk', 'sku', 'group_id'))
    offers = list(ProductCustomerOffer.objects.filter(customer=customer, product__in=products)
                  .order_by('product_id').values_list('product_id', 'visibility'))
    return labels[action], items, [variants, offers]


def check_access_review(request, customer, *, sku_id=None, categories=(), removing=False, price_preview=None):
    """Caller owns the transaction through the actual save. Never accept a display name as a login."""
    post = request.POST
    checking = 'access_ticket' in post or 'verify_login' in post
    if checking:
        customer = get_object_or_404(_customer_accounts().select_for_update(of=('self',)), pk=customer.pk)
    if any(len(post.getlist(k)) != 1 for k in post if k not in ('category', 'groups')):
        raise ValidationError(_('请重新选择客户并核对登录账号。'))
    price_note = ''
    if sku_id is None:
        action, items, snapshot = _bulk_review(post, customer, categories)
    else:
        if checking:
            group_id = get_object_or_404(Product.objects.values_list('group_id', flat=True), pk=sku_id)
            group = get_object_or_404(ProductGroup.objects.select_for_update(), pk=group_id, deleted_at=None)
            item = get_object_or_404(group.variants.select_for_update(), pk=sku_id)
        else:
            item = get_object_or_404(Product.objects.select_related('group'), pk=sku_id, group__deleted_at=None)
        rule = ProductCustomerOffer.objects.filter(customer=customer, product=item).first()
        current = {field.attname: getattr(rule, field.attname) for field in rule._meta.concrete_fields} if rule else None
        item.account_percentage = CustomerDiscount.objects.filter(customer=customer).values_list("percent", flat=True).first()
        previous = offer_price(rule, item) if rule and rule.price is not None else item.discounted_price
        if removing:
            next_price = item.discounted_price
        elif price_preview:
            next_price = price_preview(item, rule)
        else:
            next_price = post.get('price') or item.discounted_price
        if next_price is not None:
            price_note = _('客户单价（%(currency)s） %(old)s → %(new)s') % {
                'currency': item.currency, 'old': previous, 'new': next_price,
            }
        vis = ProductCustomerOffer.Visibility
        visibility = post.get('visibility') or (current or {}).get('visibility', vis.VISIBLE)
        action = _('移除客户设置，恢复商品默认规则') if removing else str(vis(visibility).label)
        items = [f'{item.group.name} · SKU {item.sku}']
        snapshot = [item.pk, item.group_id, item.currency, item.price, item.discounted_price, item.customers_only, current]
    fields = [(key, post.getlist(key)) for key in sorted(set(post) - REVIEW_FIELDS)]
    binding = [request.user.pk, request.path, customer.pk, customer.username, customer.first_name,
               customer.is_active, customer.date_joined, fields, items, snapshot]
    digest = hashlib.sha256(json.dumps(binding, default=str, sort_keys=True).encode()).hexdigest()
    if checking:
        try:
            reviewed = signing.loads(post.get('access_ticket', ''), salt=SALT, max_age=MAX_AGE)
        except signing.BadSignature:
            reviewed = None
        if reviewed != digest:
            raise ValidationError(_('核对已过期或设置有变动，请重新核对。'))
        if post.get('verify_login') != customer.username:
            raise ValidationError(_('登录账号不匹配，未保存任何更改。'))
        return None
    return render(request, 'factory/access_review.html', {
        'customer': customer, 'operation': action, 'items': items, 'price_note': price_note,
        'review_fields': fields, 'access_ticket': signing.dumps(digest, salt=SALT),
        'back': request.get_full_path(),
    })
