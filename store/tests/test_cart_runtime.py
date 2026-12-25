import os
import tempfile
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.db import OperationalError
from django.test import TestCase, SimpleTestCase, Client
from django.urls import reverse
from store.tests.account_review import reviewed_post
from store.access import CUSTOMER_GROUP
from store.management.commands import close_shipped_orders as close
from store.models import (CartItem, CartReceipt, CustomerCategoryRestriction, InventoryCategory,
                          Order, Product, ProductGroup, ProductCustomerOffer)


class RuntimeCartTest(TestCase):
    @classmethod
    def setUpTestData(cls):
        users = get_user_model().objects
        cls.admin = users.create_superuser("adm")
        cls.buyer = users.create_user("buyer")
        cls.other = users.create_user("other")
        Group.objects.create(name=CUSTOMER_GROUP).user_set.add(cls.buyer,cls.other)
        cls.a = InventoryCategory.objects.create(name="分类 A")
        cls.b = InventoryCategory.objects.create(name="分类 B")
        for i in range(26):
            group=ProductGroup.objects.create(name=f"sample{i:02d}", category=cls.a if i else cls.b)
            product=Product.objects.create(group=group, name=group.name,sku=f"TEST-{i}",stock=50,reserved=50 if i==0 else 0,price="1.20",is_listed=True)
            if i==1:
                cls.product=product
        cls.screen=reverse("factory:customer_terms",args=[cls.buyer.pk])
        cls.url=reverse("shop:live_cart")

    def setUp(self):
        self.client.force_login(self.buyer)

    def submit(self,key,delta,client=None):
        return (client or self.client).post(self.url,{"product":self.product.pk,"delta":delta},headers={"Idempotency-Key":str(key)})

    def test_idempotent_change_and_private_snapshots(self):
        key=uuid4()
        for i in range(2):
            row=self.submit(key,4).json()["lines"][0]
            self.assertEqual(row["quantity"],4)
            self.assertFalse(set(row)&{"stock","reserved","cost","sku","asin"})
        self.assertEqual(self.submit(key,3).status_code,409)
        self.assertEqual(self.submit(uuid4(),48).status_code,409)
        self.assertEqual(self.submit(uuid4(),-2).json()["lines"][0]["quantity"],2)
        other=Client()
        other.force_login(self.other)
        self.assertEqual(other.get(self.url).json()["lines"],[])
        self.assertEqual(self.submit(key,1,other).status_code,200)
        self.assertEqual(CartReceipt.objects.count(),3)

    def test_hidden_rejected_but_removable(self):
        self.submit(uuid4(),1)
        self.product.is_listed=False
        self.product.save()
        res=self.submit(uuid4(),1)
        self.assertEqual(res.status_code,409)
        self.assertNotIn("name",res.json()["lines"][0])
        self.assertEqual(self.submit(uuid4(),-1).json()["lines"],[])

    def test_review_and_replay(self):
        self.submit(uuid4(),4)
        res=self.client.post(reverse("shop:checkout"),{"selected":[self.product.pk]})
        quote=res.context["quote"]
        def confirm(key):
            return self.client.post(reverse("shop:checkout_confirm"),{"quote":quote},
                                    headers={"Idempotency-Key":str(key),"Accept":"application/json"})
        self.assertEqual(confirm(uuid4()).status_code,400)
        self.assertFalse(Order.objects.exists())
        first=confirm(res.context["token"]).json()
        self.assertEqual(first,confirm(res.context["token"]).json())
        self.assertEqual(Order.objects.count(),1)
        self.assertEqual(self.client.get(first["url"]).status_code,200)
        self.client.force_login(self.other)
        self.assertEqual(self.client.get(first["url"]).status_code,404)

    def test_before_pagination(self):
        first=self.client.get(reverse("shop:catalog")).context["rows"]
        last=self.client.get(reverse("shop:catalog"),{"page":2}).context["rows"]
        self.assertEqual(len(first),24)
        self.assertTrue(all(r["has_stock"] for r in first))
        self.assertEqual([r["has_stock"] for r in last],[True,False])

    def test_categories_atomic_and_independent(self):
        self.client.force_login(self.admin)
        def apply(action, ids):
            return reviewed_post(self.client, self.buyer, self.screen,{"bulk_action":action+"_categories","category":ids})
        ids=[self.a.pk,self.b.pk,"uncategorized",self.a.pk]
        self.assertEqual(apply("lock",ids+["bad"]).status_code,400)
        self.assertFalse(CustomerCategoryRestriction.objects.exists())
        self.assertEqual(apply("lock",ids).status_code,302)
        self.assertEqual(CustomerCategoryRestriction.objects.filter(customer=self.buyer).count(),3)
        self.assertFalse(CustomerCategoryRestriction.objects.filter(customer=self.other).exists())
        self.assertEqual(apply("unlock",ids).status_code,302)
        self.assertFalse(CustomerCategoryRestriction.objects.exists())


class WatchTest(SimpleTestCase):
    def test_retry_and_heartbeat(self):
        with tempfile.TemporaryDirectory() as folder:
            path=Path(folder)/"beat"
            with patch.dict(os.environ,ERP_CLOSE_BEAT=str(path)), patch.object(close,"connections"), \
                    patch.object(close,"close_due_shipments",side_effect=[OperationalError(),OperationalError(),0]), \
                    patch.object(close,"sleep",side_effect=[None,None,KeyboardInterrupt]) as wait:
                with self.assertRaises(KeyboardInterrupt):
                    close.Command().handle(watch=True)
                self.assertEqual([item.args[0] for item in wait.call_args_list],[1,2,30])
                self.assertTrue(path.exists())
