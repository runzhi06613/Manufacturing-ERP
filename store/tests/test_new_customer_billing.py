from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse

from store.access import CUSTOMER_GROUP
from store.models import AuditEvent, CustomerBillingProfile, TemporaryPassword
from store.tests.test_workflow import PASSWORD


class NewCustomerBillingTests(TestCase):
    def setUp(self):
        self.admin = get_user_model().objects.create_superuser("billing-admin")
        self.client.force_login(self.admin)
        self.endpoint = reverse("factory:customer_new")
        self.data = {
            "username": "billing-buyer", "display_name": "测试门店", "email": "test@example.org",
            "password": PASSWORD, "password_confirm": PASSWORD,
        }

    def test_address_is_saved_displayed_and_audited_on_account_creation(self):
        self.assertContains(self.client.get(self.endpoint), '<textarea name="billing_address"')
        address = "湾区门店 1 号\n200 Test Lane, Unit A & B\nSan Francisco, CA 94104"
        response = self.client.post(self.endpoint, {**self.data, "billing_address": address}, follow=True)
        customer = get_user_model().objects.get(username=self.data["username"])
        self.assertRedirects(response, reverse("factory:customer_detail", args=[customer.pk]))
        self.assertEqual(response.context["name_form"]["billing_address"].value(), address)
        self.assertEqual(customer.customerbillingprofile.address, address)
        self.assertEqual(customer.email, self.data["email"])
        self.assertEqual(customer.first_name, self.data["display_name"])
        self.assertTrue(customer.groups.filter(name=CUSTOMER_GROUP).exists())
        self.assertTrue(TemporaryPassword.objects.filter(user=customer).exists())
        event = AuditEvent.objects.get(actor=self.admin, action="create", target_type="user", target_id=customer.pk)
        self.assertEqual(event.after["billing_address"], address)
        self.assertNotIn(PASSWORD, str(event.after))

    def test_omitted_and_blank_addresses_do_not_create_empty_profiles(self):
        for index, fields in enumerate(({}, {"billing_address": " \n "})):
            data = {**self.data, "username": f"no-billing-{index}", **fields}
            self.assertEqual(self.client.post(self.endpoint, data).status_code, 302)
        self.assertFalse(CustomerBillingProfile.objects.exists())

    def test_address_length_limit_and_duplicate_account_preserve_original_address(self):
        data = {**self.data, "billing_address": "楼" * 500}
        response = self.client.post(self.endpoint, {**data, "billing_address": data["billing_address"] + "层"})
        self.assertIn("billing_address", response.context["form"].errors)
        self.assertFalse(get_user_model().objects.filter(username=data["username"]).exists())
        self.assertEqual(self.client.post(self.endpoint, data).status_code, 302)
        duplicate = self.client.post(self.endpoint, {**data, "billing_address": "Other address"})
        self.assertIn("username", duplicate.context["form"].errors)
        self.assertEqual(CustomerBillingProfile.objects.get().address, data["billing_address"])

    def test_profile_failure_rolls_back_account_and_temporary_password(self):
        with patch.object(CustomerBillingProfile.objects, "create", side_effect=RuntimeError("profile failed")):
            with self.assertRaisesMessage(RuntimeError, "profile failed"):
                self.client.post(self.endpoint, {**self.data, "billing_address": "Warehouse Road"})
        self.assertFalse(get_user_model().objects.filter(username=self.data["username"]).exists())
        self.assertFalse(TemporaryPassword.objects.exists())
        self.assertFalse(AuditEvent.objects.filter(actor=self.admin, action="create").exists())

    def test_finance_account_does_not_accept_billing_address(self):
        endpoint = reverse("factory:customer_finance_new")
        self.assertNotContains(self.client.get(endpoint), 'name="billing_address"')
        response = self.client.post(endpoint, {**self.data, "billing_address": "Not a customer"})
        self.assertRedirects(response, reverse("factory:customer_finance_accounts"))
        self.assertFalse(CustomerBillingProfile.objects.exists())
