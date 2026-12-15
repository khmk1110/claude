from django.test import TestCase

from apps.members.models import Member


class MemberDeleteWithRecordsTests(TestCase):
    """シフトや件数が入っていても削除できる（確定した給与がある人・チームのリーダーは除く）。"""

    def setUp(self):
        from apps.accounts.models import User

        self.user = User.objects.create_user("o", password="x-pass-12345", role=User.Role.OWNER)
        self.client.force_login(self.user)

    def test_delete_member_with_counts_and_draft_statement(self):
        from datetime import date

        from apps.payroll.models import PayrollStatement, SalesCount

        m = Member.objects.create(name="架空 削除", employment_type="contractor")
        SalesCount.objects.create(member=m, month=date(2026, 11, 1), kind="confirmed", count=3)
        PayrollStatement.objects.create(member=m, month=date(2026, 11, 1), employment_type="contractor")
        self.assertContains(self.client.get(f"/members/{m.pk}/edit/"), "このメンバーを削除")
        self.client.post(f"/members/{m.pk}/delete/")
        self.assertFalse(Member.objects.filter(pk=m.pk).exists())

    def test_confirmed_payroll_blocks_delete(self):
        from datetime import date

        from apps.payroll.models import PayrollStatement

        m = Member.objects.create(name="架空 確定", employment_type="contractor")
        st = PayrollStatement.objects.create(member=m, month=date(2026, 11, 1), employment_type="contractor")
        PayrollStatement.objects.filter(pk=st.pk).update(status="confirmed")
        self.client.post(f"/members/{m.pk}/delete/")
        self.assertTrue(Member.objects.filter(pk=m.pk).exists())
