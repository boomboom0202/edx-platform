"""Tests for the payments tab of the staff log."""
from datetime import datetime, timezone

from django.test import TestCase
from halyk_payments.models import Payment

from common.djangoapps.student.tests.factories import UserFactory

PASSWORD = "Password1234"
COURSE = "course-v1:EKTU+PAY101+2026"
BANK = {
    "dateTime": "2026-11-30T10:15:00+05:00", "code": "ok", "reason": "success", "reasonCode": 0,
    "cardMask": "440043******1234", "approvalCode": "123456", "secret_hash": "never-on-the-page",
    "cardId": "card-token-never-on-the-page", "terminal": "terminal-never-on-the-page",
}


def payment(user, invoice, status="pending", **fields):
    return Payment.objects.create(
        invoice_id=invoice, user=user, course_id=COURSE, course_mode="verified",
        amount=50000, status=status, **fields,
    )


class PaymentsTabTest(TestCase):

    def setUp(self):
        super().setUp()
        self.buyer = UserFactory(username="buyer", email="buyer@example.com")
        self.paid = payment(self.buyer, "100001", "paid", callback_payload=BANK, enrolled=True,
                            card_mask="440043******1234", transaction_id="T-1",
                            paid_at=datetime(2026, 11, 30, 5, 15, tzinfo=timezone.utc))
        self.unfinished = payment(UserFactory(username="walker"), "100002")
        self.failed = payment(self.buyer, "100003", "failed", callback_payload={"reason": "declined"},
                              failure_reason="Card declined")

    def get(self, user, url):
        self.client.login(username=user.username, password=PASSWORD)
        return self.client.get(url)

    def test_learners_are_refused(self):
        assert self.get(self.buyer, "/course-log/payments/").status_code == 403
        assert self.get(self.buyer, f"/course-log/payments/{self.paid.pk}/").status_code == 403

    def test_unfinished_checkouts_are_hidden_until_asked_for(self):
        staff = UserFactory(is_staff=True)
        page = self.get(staff, "/course-log/payments/").content.decode()
        assert "100001" in page and "100003" in page
        assert "100002" not in page
        assert "100002" in self.get(staff, "/course-log/payments/?unfinished=1").content.decode()
        assert "100002" in self.get(staff, "/course-log/payments/?state=unfinished").content.decode()

    def test_search_and_state(self):
        staff = UserFactory(is_staff=True)
        page = self.get(staff, "/course-log/payments/?state=failed").content.decode()
        assert "100003" in page and "100001" not in page
        page = self.get(staff, "/course-log/payments/?q=walker&unfinished=1").content.decode()
        assert "100002" in page and "100001" not in page

    def test_detail_hides_the_bank_secrets(self):
        page = self.get(UserFactory(is_staff=True), f"/course-log/payments/{self.paid.pk}/").content.decode()
        assert "123456" in page and "440043******1234" in page
        assert "never-on-the-page" not in page
        assert "/admin/halyk_payments/payment/" not in page

    def test_superusers_get_the_admin_link(self):
        page = self.get(UserFactory(is_staff=True, is_superuser=True), f"/course-log/payments/{self.paid.pk}/")
        assert f"/admin/halyk_payments/payment/{self.paid.pk}/change/" in page.content.decode()
