"""PostgreSQL fixture accounts and the in-memory mail backend only."""
from datetime import datetime, time, timedelta, timezone as dtz
from io import BytesIO
from unittest.mock import patch
from uuid import uuid4

from django.core import mail, signing
from django.core.exceptions import ValidationError
from django.test import override_settings
from django.urls import reverse
from django.utils import timezone
from openpyxl import load_workbook

from store.models import CartItem, CustomerBillingProfile, CustomerOrdering, Order, OrderWindow, StatementDispatch
from store.order_window import current_window, window_status
from store.report_dates import BEIJING
from store.services import checkout_direct, transition_order
from store.statement_mail import SALT
from store.tests.test_order_races_qa import _OrderFixture


class CustomerHoursTests(_OrderFixture):
    def setUp(self):
        super().setUp()
        self.receive(25)
        self.staff = self.login(self.admin)
        self.detail = reverse("factory:customer_detail", args=[self.buyer.pk])
        self.url = reverse("factory:customer_ordering", args=[self.buyer.pk])
        self.account = dict(policy="custom", email="buyer@example.org", billing_group="Route A", revision=0,
                            zone="America/Los_Angeles", opens="08:00", cutoff="17:00")

    def test_form_permission_validation_and_stale_updates(self):
        self.assertContains(self.staff.get(self.detail), "account-schedule")
        self.assertContains(self.staff.get(reverse("factory:customers")), self.detail + "#account-ordering")
        self.assertNotEqual(self.login(self.buyer).post(self.url, self.account).status_code, 200)
        for bad in ({"email": "not valid"}, {"cutoff": "08:00"}, {"zone": "invalid"}):
            self.staff.post(self.url, {**self.account, **bad})
        self.assertFalse(CustomerOrdering.objects.exists())
        self.assertRedirects(self.staff.post(self.url, self.account), self.detail)
        self.assertContains(self.staff.get(reverse("factory:customers")), "buyer@example.org")
        self.staff.post(self.url, {**self.account, "email": "wrong@example.org", "cutoff": "22:00"})
        self.buyer.refresh_from_db()
        self.assertEqual(self.buyer.email, "buyer@example.org")
        self.assertEqual(current_window(self.buyer).cutoff, time(17))
        self.assertEqual(current_window(self.buyer).billing_group, "Route A")

    def test_custom_cutoff_does_not_block_other_customers(self):
        submit = self.confirm(self.buyer, self.review(self.buyer, 2))
        self.staff.post(self.url, self.account)
        cutoff = datetime(2026, 7, 8, 0, tzinfo=dtz.utc)
        with patch("store.order_window.window_status", side_effect=lambda w: window_status(w, cutoff)):
            self.assertContains(self.login(self.buyer).get(reverse("shop:catalog")), "17:00")
            self.assertContains(submit(), "当前暂停接单", status_code=409)
            with self.assertRaisesMessage(ValidationError, "当前暂停接单"):
                checkout_direct(self.buyer, self.product.pk, 1, self.product.price, uuid4(), sku=self.product.sku,
                                asin=self.product.asin, variant_label=self.product.variant_label)
            self.place(self.customer("other-buyer"), 1)
        self.assertEqual(CartItem.objects.get().quantity, 2)
        self.assertEqual(Order.objects.count(), 1)
        self.assert_stock(25, 1, 25)

    def test_allow_all_day_and_go_back_to_default(self):
        OrderWindow.objects.create(pk=1, enabled=True, opens=time(8), cutoff=time(20))
        self.assertTrue(current_window(self.buyer).enabled)
        self.staff.post(self.url, dict(policy="always", revision=0))
        self.assertFalse(current_window(self.buyer).enabled)
        self.assertTrue(current_window(self.customer("other-buyer")).enabled)
        self.staff.post(self.url, dict(policy="default", revision=1))
        self.assertTrue(current_window(self.buyer).enabled)
        self.assertEqual(current_window(self.buyer).cutoff, time(20))


SMTP_SETTINGS = dict(host="smtp.example.org", port="", username="robot", password="test-only",
                     use_ssl=False, sender="robot@example.org")


@override_settings(ERP_STATEMENT_SMTP=SMTP_SETTINGS)
class StatementMailTests(_OrderFixture):
    def setUp(self):
        super().setUp()
        self.receive(25)
        self.staff = self.login(self.admin)
        self.url = reverse("factory:customer_statements")
        self.dispatch = reverse("factory:customer_statement_send")
        self.today = timezone.localdate(timezone=BEIJING)
        self.params = dict(start_date=self.today.isoformat(), end_date=self.today.isoformat(),
                           currency=self.product.currency, billing_group="Route A")
        self.backend = mail.get_connection("django.core.mail.backends.locmem.EmailBackend")
        backend = patch("store.statement_mail.get_connection", return_value=self.backend)
        self.get_connection = backend.start()
        self.addCleanup(backend.stop)
        self.first = self.ship_for(self.buyer, 1)

    def ship_for(self, user, qty):
        user.first_name = "同名"
        user.email = f"{user.username}@example.org"
        user.save(update_fields=["email", "first_name"])
        CustomerOrdering.objects.create(customer=user, billing_group="Route A")
        order = self.place(user, qty)
        return transition_order(self.admin, order.pk, "transit", revision=0)

    def preview(self, **changes):
        result = self.staff.post(self.url, {**self.params, **changes})
        self.assertEqual(result.status_code, 200)
        return result.context["previews"]

    def send(self, ticket, **changes):
        return self.staff.post(self.dispatch, {"ticket": ticket, "confirm": "1", **changes})

    def test_only_usd_preview_and_old_currency_ticket_rejected(self):
        self.assertNotContains(self.staff.get(self.url), 'name="currency"')
        self.assertFalse(self.preview(currency="CNY"))
        self.params.pop("currency")
        preview, = self.preview()
        self.assertEqual(preview["statement"]["currency"], "USD")
        payload = signing.loads(preview["ticket"], salt=SALT)
        old_ticket = signing.dumps({**payload, "currency": "CNY"}, salt=SALT)
        self.assertEqual(self.send(old_ticket).status_code, 409)
        self.assertFalse(StatementDispatch.objects.exists())
        self.assertFalse(mail.outbox)
        self.get_connection.assert_not_called()

    def test_group_and_manual_selection_deduplicate_and_isolate_xlsx(self):
        other = self.customer("store-b")
        second = self.ship_for(other, 2)
        self.assertContains(self.staff.get(self.url), self.buyer.email)
        previews = self.preview(customers=[self.buyer.pk, other.pk])
        self.assertEqual(len(previews), 2)
        self.assertEqual(len(self.preview(billing_group="", customers=[other.pk])), 1)
        self.assertFalse(mail.outbox)
        for item in previews:
            self.assertEqual(self.send(item["ticket"]).status_code, 200)
            self.assertEqual(self.send(item["ticket"]).status_code, 409)
        self.assertEqual(StatementDispatch.objects.filter(status="accepted").count(), 2)
        self.assertEqual(len(mail.outbox), 2)
        by_recipient = {message.to[0]: message for message in mail.outbox}
        for account, own, excluded in ((self.buyer, self.first, second), (other, second, self.first)):
            message = by_recipient[account.email]
            self.assertIn(f"US${own.total:,.2f}", message.body)
            self.assertTrue(message.attachments[0][0].endswith("-USD.xlsx"))
            self.assertEqual(message.recipients(), [account.email])
            with BytesIO(message.attachments[0][1]) as stream:
                wb = load_workbook(stream, read_only=True)
                rows = list(wb.worksheets[1].values)
                self.assertTrue(all(name.endswith("(USD)") for name in rows[0][-3:]))
                self.assertEqual(rows[1][-3:], (own.total, None, own.total))
                lines = str(rows)
                self.assertIn(own.number, lines)
                self.assertNotIn(excluded.number, lines)
                self.assertIn(self.today.isoformat(), str(list(wb.worksheets[0].values)))
                wb.close()
        self.assertEqual(self.get_connection.call_args.kwargs["port"], 587)
        self.assertTrue(self.get_connection.call_args.kwargs["use_tls"])

    def test_validated_date_group_missing_address_and_empty_balance(self):
        self.assertFalse(self.preview(end_date=(self.today + timedelta(days=1)).isoformat()))
        self.assertFalse(self.preview(billing_group="not a group"))
        self.assertFalse(self.preview(billing_group=""))
        self.assertFalse(self.preview(customers=[self.admin.pk]))
        yesterday = (self.today - timedelta(days=1)).isoformat()
        self.assertFalse(self.preview(start_date=yesterday, end_date=yesterday)[0]["ticket"])
        self.buyer.email = ""
        self.buyer.save(update_fields=["email"])
        item = self.preview()[0]
        self.assertTrue(item["issue"])
        self.assertFalse(item["ticket"])
        self.get_connection.assert_not_called()

    def test_preview_requires_admin_confirmation_and_fresh_address(self):
        ticket = self.preview()[0]["ticket"]
        self.assertEqual(self.send(ticket, confirm="").status_code, 403)
        self.assertEqual(self.send(ticket + "x").status_code, 409)
        self.assertNotEqual(self.login(self.buyer).get(self.url).status_code, 200)
        admin = type(self.admin).objects.create_superuser("another-admin", password=self.password)
        other = self.login(admin)
        self.assertEqual(other.post(self.dispatch, {"ticket": ticket, "confirm": "1"}).status_code, 403)
        self.buyer.email = "changed@example.org"
        self.buyer.save(update_fields=["email"])
        self.assertEqual(self.send(ticket).status_code, 409)
        self.get_connection.assert_not_called()

    def test_unconfigured_preview_only_and_disconnect_no_retries(self):
        with override_settings(ERP_STATEMENT_SMTP={**SMTP_SETTINGS, "password": ""}):
            preview = self.staff.post(self.url, self.params)
            self.assertContains(preview, "仅可预览")
            self.assertNotContains(preview, 'name="ticket"')
            self.assertEqual(self.send("invalid").status_code, 503)
        self.get_connection.assert_not_called()
        ticket = self.preview()[0]["ticket"]
        with patch.object(self.backend, "send_messages", side_effect=TimeoutError()) as attempts:
            self.assertEqual(self.send(ticket).status_code, 502)
            self.assertEqual(self.send(ticket).status_code, 409)
            attempts.assert_called_once()
        self.assertEqual(StatementDispatch.objects.get().status, "unknown")
        self.assertFalse(mail.outbox)

    def test_personal_https_only_and_no_secret_in_dispatch(self):
        with override_settings(ERP_STATEMENT_SMTP={**SMTP_SETTINGS, "password": ""}):
            page = self.staff.post(self.url, self.params, secure=True, HTTP_ORIGIN="https://testserver")
            self.assertContains(page, 'id="personal-auth"')
            ticket = page.context["previews"][0]["ticket"]
            data = dict(ticket=ticket, confirm="1", sender="warehouse@gmail.com", app_password="demo app specific")
            self.assertEqual(self.staff.post(self.dispatch, data).status_code, 503)
            bad = {**data, "sender": "a@other.example.com"}
            self.assertEqual(self.staff.post(self.dispatch, bad, secure=True, HTTP_ORIGIN="https://testserver").status_code, 503)
            self.get_connection.assert_not_called()
            response = self.staff.post(self.dispatch, data, secure=True, HTTP_ORIGIN="https://testserver")
            self.assertEqual(response.status_code, 200)
            self.assertEqual(self.get_connection.call_args.kwargs["host"], "smtp.gmail.com")
            self.assertEqual(self.get_connection.call_args.kwargs["port"], 465)
            self.assertTrue(self.get_connection.call_args.kwargs["use_ssl"])
            self.assertEqual(self.get_connection.call_args.kwargs["password"], "demoappspecific")
            self.assertNotContains(response, "demoappspecific")
            self.assertEqual(mail.outbox[0].from_email, data["sender"])
            self.assertNotIn("demoappspecific", str(StatementDispatch.objects.values().get()))
            self.assertEqual(self.staff.post(self.dispatch, data, secure=True, HTTP_ORIGIN="https://testserver").status_code, 409)
            self.assertEqual(len(mail.outbox), 1)

    def test_eml_draft_never_sends_or_exposes_credentials(self):
        from email.parser import BytesParser
        from email.policy import default
        with override_settings(ERP_STATEMENT_SMTP={**SMTP_SETTINGS, "password": ""}):
            data = dict(ticket=self.preview()[0]["ticket"], confirm="1", draft="1")
            response = self.staff.post(self.dispatch, data)
            self.assertEqual(response.status_code, 200)
            msg = BytesParser(policy=default).parsebytes(response.content)
            self.assertIsNone(msg.get("From"))
            self.assertEqual(msg["To"], self.buyer.email)
            self.assertEqual(msg["X-Unsent"], "1")
            self.assertTrue(next(msg.iter_attachments()).get_filename().endswith(".xlsx"))
            self.assertFalse(StatementDispatch.objects.exists())
            self.assertFalse(mail.outbox)
            self.get_connection.assert_not_called()
            Order.objects.filter(pk=self.first.pk).update(warehouse_revision=2)
            self.assertEqual(self.staff.post(self.dispatch, data).status_code, 409)

    def test_selected_invoice_scope_and_attachment(self):
        other = self.customer("other-mail-account")
        second = self.ship_for(other, 2)
        ticket = next(x["ticket"] for x in self.preview() if x["statement"]["customer"] == self.buyer)
        self.assertEqual(self.send(ticket, invoice=second.pk).status_code, 409)
        self.assertEqual(self.send(ticket, pdf_only="1").status_code, 400)
        self.assertEqual(self.send(ticket, invoice=["2"]*2 + list(range(20))).status_code, 400)
        self.assertFalse(mail.outbox)
        self.assertFalse(StatementDispatch.objects.exists())
        with patch("store.mail_invoice_pdf.invoice_pdf", return_value=b"%PDF-test") as make_pdf:
            self.assertEqual(self.send(ticket, invoice=[self.first.pk, self.first.pk], pdf_only="1").status_code, 200)
            make_pdf.assert_called_once_with(self.first)
        message = mail.outbox[0]
        self.assertEqual(message.to, [self.buyer.email])
        self.assertEqual(len(message.attachments), 1)
        self.assertEqual(message.attachments[0][0], self.first.number + ".pdf")

    def test_pdf_uses_only_previewed_customer_billing_address_in_both_modes(self):
        from store.mail_invoice_pdf import _Invoice
        other = self.customer("other-billing-account")
        self.ship_for(other, 2)
        CustomerBillingProfile.objects.create(customer=other, address="Not this customer")
        profile = CustomerBillingProfile.objects.create(customer=self.buyer, address="Previous address")

        def ticket():
            return next(x["ticket"] for x in self.preview() if x["statement"]["customer"] == self.buyer)

        old = ticket()
        profile.address = "12 Billing Way\nSuite 202"
        profile.save()
        self.assertEqual(self.send(old, invoice=self.first.pk).status_code, 409)
        self.assertFalse(mail.outbox)
        draw = _Invoice.text
        rendered = []

        def record(instance, x, y, text, *args, **kwargs):
            rendered.append(text)
            return draw(instance, x, y, text, *args, **kwargs)

        for options in ({"pdf_only": "1"}, {}):
            rendered.clear()
            with patch.object(_Invoice, "text", record):
                self.assertEqual(self.send(ticket(), invoice=self.first.pk, **options).status_code, 200)
            message = mail.outbox[-1]
            self.assertEqual(message.to, [self.buyer.email])
            self.assertEqual(len(message.attachments), 1 if options else 2)
            self.assertTrue(message.attachments[-1][1].startswith(b"%PDF-"))
            text = "\n".join(rendered)
            self.assertIn("12 Billing Way\nSuite 202", text)
            self.assertNotIn("Previous address", text)
            self.assertNotIn("Not this customer", text)

    def test_full_return_invalidates_preview_even_during_attachment_generation(self):
        from store.delivery_reconciliation import reconcile_delivery
        from store.models import OrderEvent
        shipment = self.first.events.get(kind=OrderEvent.Kind.TRANSIT)
        row = self.first.lines.get()
        reconcile_delivery(self.admin, self.first.pk, shipment_id=shipment.pk,
                           revision=self.first.warehouse_revision, quantities={row.pk: 1},
                           returned={row.pk: 0}, received_boxes={row.pk: []}, note="核收")
        ticket = self.preview()[0]["ticket"]
        url = reverse("factory:return_delivery", args=[self.first.pk])
        data = {**self.staff.get(url).context["form"].initial, "reason": "全部退回", "confirm_return": "on",
                f"item-{self.product.pk}-returned": 1}

        def render_and_return(order):
            self.assertEqual(self.staff.post(url, data).status_code, 302)
            self.first.refresh_from_db()
            self.assertEqual(self.first.status, Order.Status.CANCELLED)
            return b"%PDF-test"

        with patch("store.mail_invoice_pdf.invoice_pdf", side_effect=render_and_return):
            self.assertEqual(self.send(ticket, invoice=self.first.pk).status_code, 409)
        self.assertEqual(self.send(ticket, draft="1").status_code, 409)
        self.assertFalse(mail.outbox)
        self.assertFalse(self.preview()[0]["ticket"])
        self.product.refresh_from_db()
        self.assertEqual(self.product.stock, 25)
