import json
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.test import Client, SimpleTestCase, TestCase, override_settings
from django.urls import reverse

from store import performance
from store.access import CUSTOMER_GROUP, FINANCE_GROUP, WAREHOUSE_GROUP

SAMPLE = ["orders", "switch", "desktop", "normal", 125]


class TimingWindowTests(SimpleTestCase):
    def test_window_expires_on_reads_and_writes(self):
        window = performance.TimingWindow()
        with patch.object(performance, "monotonic", side_effect=[0, 1, 86400, 86401, 86401, 172801]):
            window.add([SAMPLE])
            window.add([SAMPLE[:4] + [0]])
            self.assertEqual(window.snapshot(), [(*SAMPLE[:4], 0)])
            window.add([SAMPLE])
            self.assertEqual(window.snapshot(), [tuple(SAMPLE)])
            self.assertEqual(window.snapshot(), [])

    def test_concurrent_batches_are_bounded_and_newest_survive(self):
        window = performance.TimingWindow()
        with ThreadPoolExecutor(max_workers=6) as executor:
            list(executor.map(lambda _: window.add([SAMPLE] * 24), range(100)))
        window.add([SAMPLE[:4] + [99]])
        self.assertEqual(window.snapshot(), [tuple(SAMPLE)] * 1999 + [(*SAMPLE[:4], 99)])


@override_settings(ERP_SEPARATE_WORKSPACE_SESSIONS=False)
class FactoryPerformanceTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        users = get_user_model().objects
        cls.admin = users.create_superuser("timing-admin")
        cls.worker = users.create_user("timing-worker")
        cls.buyer = users.create_user("timing-buyer")
        cls.finance = users.create_user("timing-finance")
        for user, role in ((cls.worker, WAREHOUSE_GROUP), (cls.buyer, CUSTOMER_GROUP), (cls.finance, FINANCE_GROUP)):
            Group.objects.get_or_create(name=role)[0].user_set.add(user)
        cls.url = reverse("factory:performance")
        cls.report = reverse("factory:performance_report")
        cls.settings_url = reverse("factory_settings")

    def setUp(self):
        window = patch.object(performance, "_window", performance.TimingWindow())
        self.window = window.start()
        self.addCleanup(window.stop)

    def post(self, payload):
        return self.client.post(self.url, payload, content_type="application/json")

    def test_only_factory_users_submit_only_admin_sees_summary(self):
        self.assertEqual(self.url, "/factory/performance/")
        self.assertEqual(self.report, "/factory/settings/performance/")
        self.assertEqual(self.post({"samples": [SAMPLE]}).status_code, 302)
        self.assertEqual(self.client.get(self.report).status_code, 302)
        for user in (self.buyer, self.finance):
            self.client.force_login(user)
            self.assertEqual(self.post({"samples": [SAMPLE]}).status_code, 403)
            self.assertEqual(self.client.get(self.report).status_code, 403)
        self.assertEqual(self.window.snapshot(), [])
        self.client.force_login(self.worker)
        self.assertNotContains(self.client.get(self.settings_url), self.report)
        self.assertEqual(self.client.get(self.report).status_code, 403)
        self.assertEqual(self.post({"samples": [SAMPLE]}).status_code, 204)
        self.client.force_login(self.admin)
        self.assertContains(self.client.get(self.settings_url), self.report)
        self.assertEqual(self.client.get(self.url).status_code, 405)
        self.assertEqual(self.client.post(self.report).status_code, 405)
        self.assertEqual(self.post({"samples": [SAMPLE]}).status_code, 204)
        self.assertEqual(self.window.snapshot(), [tuple(SAMPLE)] * 2)
        response = self.client.get(self.report)
        self.assertIn("no-store", response["Cache-Control"])
        self.assertNotContains(response, self.worker.username)

    @override_settings(ERP_SEPARATE_WORKSPACE_SESSIONS=True)
    def test_workspace_csrf_and_no_cross_portal_login(self):
        browser = Client(enforce_csrf_checks=True)
        browser.force_login(self.admin)
        browser.cookies[settings.SESSION_COOKIE_NAME + "_factory"] = browser.cookies[settings.SESSION_COOKIE_NAME].value
        browser.get(self.settings_url)
        csrf = browser.cookies[settings.CSRF_COOKIE_NAME + "_factory"].value
        payload = json.dumps({"samples": [SAMPLE]})
        self.assertEqual(browser.post(self.url, payload, content_type="application/json").status_code, 403)
        self.assertEqual(self.window.snapshot(), [])
        self.assertEqual(browser.post(self.url, payload, content_type="application/json", HTTP_X_CSRFTOKEN=csrf).status_code, 204)
        del browser.cookies[settings.SESSION_COOKIE_NAME + "_factory"]
        self.assertEqual(browser.post(self.url, payload, content_type="application/json", HTTP_X_CSRFTOKEN=csrf).status_code, 302)
        self.assertEqual(self.window.snapshot(), [tuple(SAMPLE)])

    def test_reject_entire_batch_on_malformed_data(self):
        self.client.force_login(self.admin)
        invalid = [
            {}, [], b"\xff", b"{", b"[" * 1500, b'{"samples":[],"samples":[["orders","save","mobile","slow",0]]}',
            {"samples": []}, {"samples": [SAMPLE] * 25}, {"samples": [SAMPLE], "user": 1}, {"samples": SAMPLE},
            {"samples": [SAMPLE, SAMPLE + ["extra"]]}, {"samples": [SAMPLE, None]}, {"samples": None},
        ]
        for position, bad in enumerate(["/products/123", "post", ["mobile"], "4g", True]):
            row = SAMPLE.copy()
            row[position] = bad
            invalid.append({"samples": [SAMPLE, row]})
        for ms in (-1, 120001, "50", 1.5, False, None, {}):
            invalid.append({"samples": [SAMPLE, [*SAMPLE[:4], ms]]})
        for i, payload in enumerate(invalid):
            with self.subTest(case=i):
                self.assertEqual(self.post(payload).status_code, 400)
        self.assertEqual(self.client.post(self.url, "{}", content_type="text/plain").status_code, 415)
        raw = json.dumps({"samples": [SAMPLE]})
        self.assertEqual(self.post(raw.ljust(4097)).status_code, 413)
        self.assertEqual(self.window.snapshot(), [])
        self.assertEqual(self.post(raw.ljust(4096)).status_code, 204)

    def test_nearest_rank_and_filters(self):
        self.client.force_login(self.admin)
        self.assertContains(self.client.get(self.report), "暂无匹配的样本")
        rows = [[*SAMPLE[:4], ms] for ms in range(1, 21)]
        rows.extend([
            ["products", "switch", "desktop", "normal", 0],
            ["orders", "switch", "mobile", "normal", 0],
            ["orders", "switch", "desktop", "slow", 120000],
            ["orders", "save", "mobile", "unknown", 30],
        ])
        self.assertEqual(self.post({"samples": rows}).status_code, 204)
        response = self.client.get(self.report)
        self.assertEqual(response.context["sample_count"], 24)
        self.assertEqual(len(response.context["overview"]), 2)
        self.assertEqual(len(response.context["rows"]), 5)
        filtered = self.client.get(self.report, {"device": "desktop", "network": "normal", "screen": "orders"})
        self.assertEqual(filtered.context["sample_count"], 20)
        self.assertEqual(filtered.context["overview"][0][1], {"count": 20, "p75": 15, "p95": 19})
        self.assertEqual(filtered.context["rows"][0][-1], filtered.context["overview"][0][1])
        self.assertContains(filtered, "P95 (ms)")

