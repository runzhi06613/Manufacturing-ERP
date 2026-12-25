from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.test import TestCase
from django.urls import reverse

from store.access import CUSTOMER_GROUP
from store.models import (AuditEvent, CustomerCategoryRestriction, InventoryCategory, Product,
                          ProductCustomerOffer, ProductGroup)
from store.tests.account_review import reviewed_post


class AccessReviewTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        users = get_user_model().objects
        cls.staff = users.create_superuser("access-admin")
        cls.other = users.create_superuser("second-staff")
        cls.old = users.create_user("erpqa_old", first_name="饺子")
        cls.current = users.create_user("饺子", first_name="无敌大侠")
        cls.twin = users.create_user("Buyer02", first_name="饺子")
        Group.objects.create(name=CUSTOMER_GROUP).user_set.add(cls.old, cls.current, cls.twin)
        cls.cat = InventoryCategory.objects.create(name="冻货")
        cls.group = ProductGroup.objects.create(name="手作饺子", category=cls.cat)
        cls.sku = Product.objects.create(group=cls.group, name="猪肉", sku="SKU-100", stock=6,
                                         is_listed=True, customers_only=True, price=20)
        cls.offer = reverse("factory:product_offers",args=[cls.sku.pk])
        cls.terms = reverse("factory:customer_terms",args=[cls.current.pk])

    def setUp(self):
        self.client.force_login(self.staff)
        self.data = {"customer": self.old.pk, "visibility": "visible", "expected_currency":"USD"}

    def review(self, url, data, actor):
        r=self.client.post(url, data)
        self.assertContains(r, 'data-access-review')
        self.assertContains(r, actor.username)
        self.assertContains(r, actor.first_name)
        return {**data, 'access_ticket':r.context['access_ticket'], 'verify_login':actor.username}

    def test_both_name_and_login_and_never_implicit(self):
        doc=self.client.get(self.offer)
        self.assertContains(doc, '登录账号 erpqa_old · 客户名称 饺子')
        self.assertContains(doc, '登录账号 饺子 · 客户名称 无敌大侠')
        self.assertContains(doc, '登录账号 Buyer02 · 客户名称 饺子')
        ready=self.review(self.offer,self.data,self.old)
        self.assertFalse(ProductCustomerOffer.objects.exists())
        for extra in ({'verify_login':'饺子'}, {'verify_login':''}, {'customer':self.twin.pk, 'verify_login':'Buyer02'},
                      {'visibility':'hidden'}, {'price':'3.00'}, {'access_ticket':'bad'},
                      {'customer':[self.current.pk,self.old.pk]}, {'action':'remove'}):
            self.assertEqual(self.client.post(self.offer,{**ready,**extra}).status_code,400)
        self.assertFalse(ProductCustomerOffer.objects.exists())
        self.assertFalse(AuditEvent.objects.exists())

    def test_user_identity_changed_or_ticket_expired(self):
        confirmed=self.review(self.offer,self.data,self.old)
        with patch('django.core.signing.time.time',return_value=4102444800):
            self.assertEqual(self.client.post(self.offer,confirmed).status_code,400)
        self.client.force_login(self.other)
        self.assertEqual(self.client.post(self.offer,confirmed).status_code,400)
        self.client.force_login(self.staff)
        for key,value in [('first_name','另一个客户'),('username','new-login')]:
            get_user_model().objects.filter(pk=self.old.pk).update(**{key:value})
            self.assertEqual(self.client.post(self.offer,confirmed).status_code,400)
        self.assertFalse(ProductCustomerOffer.objects.exists())

    def test_change_only_reviewed_target_delete_and_stale_rule(self):
        existing=ProductCustomerOffer.objects.create(customer=self.twin,product=self.sku,visibility='hidden',price='12.00')
        data={**self.data,'customer':self.current.pk}
        self.assertEqual(reviewed_post(self.client,self.current,self.offer,data).status_code,302)
        self.assertContains(self.client.get(self.offer),self.current.first_name)
        remove={'customer':self.current.pk,'action':'remove'}
        confirmed=self.review(self.offer,remove,self.current)
        self.assertEqual(self.client.post(self.offer,{**confirmed,'verify_login':'无敌大侠'}).status_code,400)
        ProductCustomerOffer.objects.filter(customer=self.current).update(price='17.00')
        self.assertEqual(self.client.post(self.offer,confirmed).status_code,400)
        self.assertEqual(reviewed_post(self.client,self.current,self.offer,remove).status_code,302)
        self.assertEqual(list(ProductCustomerOffer.objects.values_list('pk','visibility')),[(existing.pk,'hidden')])
        self.sku.refresh_from_db()
        self.assertEqual((self.sku.stock,self.sku.reserved),(6,0))

    def test_group_and_category_and_terms_require_verification(self):
        other_url=reverse("factory:customer_terms",args=[self.old.pk])
        for post in [{'bulk_action':'lock_categories','category':[self.cat.pk,'uncategorized']},
                     {'bulk_action':'unlock_category','category':self.cat.pk},
                     {'bulk_action':'hide_products','groups':[self.group.pk]},
                     {'bulk_action':'restore_products','groups':[self.group.pk]},
                     {'product':self.sku.pk,'visibility':'visible','expected_currency':'USD'}]:
            prepared=self.review(self.terms,post,self.current)
            self.assertEqual(self.client.post(other_url,{**prepared,'verify_login':self.old.username}).status_code,400)
            self.assertEqual(self.client.post(self.terms,{**prepared,'verify_login':'无敌大侠'}).status_code,400)
        self.assertFalse(ProductCustomerOffer.objects.exists())
        self.assertFalse(CustomerCategoryRestriction.objects.exists())
        self.assertFalse(AuditEvent.objects.exists())
