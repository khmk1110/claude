import io
from datetime import date

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings

from apps.accounts import stepup

from . import invoice
from .models import Payee, Payment, Sale

NOV = date(2026, 11, 1)

INVOICE_TEXT = """請求書
架空商事株式会社 御中
2026年11月5日
株式会社サンプル物流
東京都架空区1-2-3 TEL 03-0000-0000
ご請求金額 ¥108,251-
品目 数量 単価 金額
配送料 1 98,410 98,410
消費税 9,841
合計 108,251
お支払期限 2026年11月30日
お振込先 みずほ銀行 渋谷支店 普通 1234567
口座名義 カ)サンプルブツリュウ"""


def invoice_png(lines):
    from PIL import Image, ImageDraw, ImageFont

    f = ImageFont.truetype("/usr/share/fonts/opentype/ipafont-gothic/ipag.ttf", 30)
    img = Image.new("RGB", (1200, 80 + 56 * len(lines)), "white")
    d = ImageDraw.Draw(img)
    for i, ln in enumerate(lines):
        d.text((50, 40 + 56 * i), ln, font=f, fill="black")
    buf = io.BytesIO()
    img.save(buf, "PNG")
    return buf.getvalue()


class InvoiceGuessTests(TestCase):
    def test_fields_from_text(self):
        g = invoice.guess(INVOICE_TEXT, own_company="架空商事株式会社", today=date(2026, 11, 10))
        self.assertEqual(g.amount, 108251)
        self.assertEqual(g.due_date, date(2026, 11, 30))
        self.assertIn("株式会社サンプル物流", g.payee)
        self.assertIn("みずほ銀行", g.bank)

    def test_known_payee_preferred(self):
        g = invoice.guess(INVOICE_TEXT, own_company="架空商事株式会社", known_payees=["サンプル物流"])
        self.assertEqual(g.payee, "サンプル物流")


@override_settings(OCR_IN_BACKGROUND=False)
class PaymentFlowTests(TestCase):
    def setUp(self):
        stepup.set_password("payroll", "pay-pass")

    def unlock(self):
        self.client.post("/stepup/payroll/", {"password": "pay-pass", "next": "/payments/"})

    def test_needs_payroll_password(self):
        self.assertIn("/stepup/payroll/", self.client.get("/payments/")["Location"])

    def test_upload_confirm_pay_and_remember_payee(self):
        self.unlock()
        # 画像のテスト用の字体は 0 に点があり 9 と読まれやすいので、0 のない金額にする
        png = invoice_png(["株式会社サンプル物流", "ご請求金額 125,451円", "お支払期限 2026年11月30日", "お振込先 みずほ銀行 渋谷支店 普通 1234567"])
        self.client.post("/payments/upload/?month=2026-11", {"files": [SimpleUploadedFile("inv.png", png, content_type="image/png")]})
        p = Payment.objects.get()
        self.assertEqual(p.status, "draft")
        self.assertEqual(p.amount, 125451)
        self.assertIn("サンプル物流", p.payee_name)
        self.assertContains(self.client.get("/payments/?month=2026-11"), "確認待ち")
        # 確認して保存（分類を付ける・毎月払う）
        self.client.post(f"/payments/{p.pk}/", {"payee_name": "サンプル物流", "amount": "125,451", "category": "外注・業務委託",
                                                "bank": p.bank, "due_date": "2026-11-30", "month": "2026-11", "monthly": "1", "monthly_shown": "1"})
        p.refresh_from_db()
        self.assertEqual(p.status, "unpaid")
        payee = Payee.objects.get(name="サンプル物流")
        self.assertTrue(payee.monthly)
        self.assertIn("みずほ銀行", payee.bank)
        # 支払った
        r = self.client.post(f"/payments/{p.pk}/paid/", {"on": "1"})
        self.assertTrue(r.json()["on"])
        p.refresh_from_db()
        self.assertEqual(p.status, "paid")
        # 来月：毎月の支払いを入れる
        self.client.post("/payments/monthly/?month=2026-12")
        dec = Payment.objects.get(month=date(2026, 12, 1))
        self.assertEqual((dec.payee_name, dec.amount, dec.category), ("サンプル物流", 125451, "外注・業務委託"))
        csv_text = self.client.get("/payments/?month=2026-11&format=csv").content.decode("utf-8-sig")
        self.assertIn("支払い済み", csv_text)

    def test_import_old_sheet(self):
        import openpyxl

        self.unlock()
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = "10月"
        ws["A1"] = "2026年10月 収支表"
        ws["D8"], ws["E8"], ws["F8"] = "支払相手", "支払い金額（円）", "状況"
        ws["D9"], ws["E9"], ws["F9"] = "架空運送", 108251, "支払い済"
        ws["D10"], ws["E10"] = "事務所家賃", 30000
        buf = io.BytesIO()
        wb.save(buf)
        f = SimpleUploadedFile("sheet.xlsx", buf.getvalue())
        self.client.post("/payments/import-sheet/?month=2026-11", {"file": f})
        oct_ = {p.payee_name: p.status for p in Payment.objects.filter(month=date(2026, 10, 1))}
        self.assertEqual(oct_, {"架空運送": "paid", "事務所家賃": "unpaid"})
        f2 = SimpleUploadedFile("sheet.xlsx", buf.getvalue())
        self.client.post("/payments/import-sheet/?month=2026-11", {"file": f2})  # 二重に入れない
        self.assertEqual(Payment.objects.count(), 2)


@override_settings(OCR_IN_BACKGROUND=False)
class SalesAndPayrollRowTests(TestCase):
    def setUp(self):
        stepup.set_password("payroll", "pay-pass")
        self.client.post("/stepup/payroll/", {"password": "pay-pass", "next": "/payments/"})

    def test_payroll_confirmed_total_is_added_automatically(self):
        from apps.members.models import Member
        from apps.payroll.models import PayrollStatement, StatementDelivery

        m = Member.objects.create(name="大石 一郎", employment_type="contractor")
        st = PayrollStatement.objects.create(member=m, month=NOV, employment_type="contractor")
        PayrollStatement.objects.filter(pk=st.pk).update(status="confirmed", net_amount=250000, snapshot={"lines": []})
        Payment.objects.create(month=NOV, payee_name="事務所家賃", amount=30000, status="unpaid")
        page = self.client.get("/payments/?month=2026-11")
        self.assertContains(page, "個人事業主・インターン・代理店")
        self.assertContains(page, "280,000")  # 支払い合計に給与の確定額が入る
        StatementDelivery.objects.create(statement_id=st.pk, paid_at="2026-11-30T10:00:00+09:00")
        self.assertContains(self.client.get("/payments/?month=2026-11"), "全員振込済み")

    def test_sales_manual_entry_and_yearly(self):
        self.client.post("/payments/sales/new/?month=2026-11", {"client": "架空商事", "amount": "500,000", "month": "2026-11"})
        x = Sale.objects.get()
        self.assertFalse(x.received)
        self.client.post(f"/payments/sales/{x.pk}/received/", {"on": "1"})
        x.refresh_from_db()
        self.assertTrue(x.received)
        self.client.post("/payments/new/?month=2026-11", {"payee_name": "事務所家賃", "amount": "120000", "month": "2026-11"})
        page = self.client.get("/payments/year/?month=2026-11")
        self.assertContains(page, "500,000")
        self.assertContains(page, "380,000")  # 500,000 − 120,000

    def test_sheet_import_includes_sales(self):
        import openpyxl

        wb = openpyxl.Workbook()
        ws = wb.active
        ws["A1"] = "2026年10月 収支表"
        ws["A9"], ws["B9"], ws["C9"] = "架空商事", 668736, "入金済"
        ws["D9"], ws["E9"] = "架空運送", 1000
        buf = io.BytesIO()
        wb.save(buf)
        self.client.post("/payments/import-sheet/?month=2026-11", {"file": SimpleUploadedFile("s.xlsx", buf.getvalue())})
        sale = Sale.objects.get()
        self.assertEqual((sale.client, sale.amount, sale.received), ("架空商事", 668736, True))


class SaleDocumentTests(TestCase):
    def test_guess_client_from_our_invoice_and_from_payment_notice(self):
        own = "架空商事株式会社"
        ours = "請求書\n株式会社サンプル電力 御中\n架空商事株式会社\nご請求金額 668,736円\nお支払期限 2026年12月10日"
        g = invoice.guess_sale(ours, own_company=own, today=date(2026, 11, 20))
        self.assertEqual((g.payee, g.amount, g.due_date), ("株式会社サンプル電力", 668736, date(2026, 12, 10)))
        notice = "支払通知書\n架空商事株式会社 御中\n株式会社サンプルガス\nお支払金額 4,819,000円"
        g = invoice.guess_sale(notice, own_company=own)
        self.assertEqual((g.payee, g.amount), ("株式会社サンプルガス", 4819000))

    @override_settings(OCR_IN_BACKGROUND=False)
    def test_upload_confirm_and_totals(self):
        stepup.set_password("payroll", "pay-pass")
        self.client.post("/stepup/payroll/", {"password": "pay-pass", "next": "/payments/"})
        png = invoice_png(["請求書", "株式会社サンプル電力 御中", "ご請求金額 668,736円"])  # 0 のない金額
        self.client.post("/payments/sales/upload/?month=2026-11", {"files": [SimpleUploadedFile("s.png", png, content_type="image/png")]})
        x = Sale.objects.get()
        self.assertEqual(x.state, "draft")
        self.assertEqual(x.amount, 668736)
        self.assertIn("サンプル電力", x.client)
        self.assertContains(self.client.get("/payments/sales/?month=2026-11"), "確認待ち")
        self.assertNotContains(self.client.get("/payments/year/?month=2026-11"), "668,736")  # 確認前は合計に入れない
        self.client.post(f"/payments/sales/{x.pk}/", {"client": x.client, "amount": "668736", "month": "2026-11"})
        x.refresh_from_db()
        self.assertEqual(x.state, "ok")
        self.assertContains(self.client.get("/payments/year/?month=2026-11"), "668,736")


class InvoiceVariantsTests(TestCase):
    """よくある請求書の書き方（架空の会社）。"""

    def test_column_header_amount_and_phone_not_amount(self):
        text = ("請求書\n架空商事株式会社 御中\nサンプル会計事務所\n350-0046\n架空県架空市1-2-3\n電話:080 5426 8557\n"
                "小計 消費税 源泉所得税 請求金額\n20000 円 2000.000 円 -2042.042 円 19,958 円\n入金期日 2026-11-25")
        g = invoice.guess(text, own_company="架空商事株式会社")
        self.assertEqual(g.amount, 19958)
        self.assertEqual(g.due_date, date(2026, 11, 25))
        self.assertEqual(g.payee, "サンプル会計事務所")

    def test_year_and_dates_not_amount_and_due_after_label(self):
        text = "株式会社DREAM&EFFECT 様\n株式会社サンプル不動産\nご請求金額 (税込) 120.000 円\n締日:2026年10月31日 お支払期限:2026年11月30日"
        g = invoice.guess(text, own_company="株式会社DREAM&EFFECT")
        self.assertEqual((g.amount, g.due_date, g.payee), (120000, date(2026, 11, 30), "株式会社サンプル不動産"))

    def test_known_payee_with_misread_char(self):
        g = invoice.guess("林岩運送株式会社\n合計金額 ¥38742", known_payees=["水岩運送株式会社"])
        self.assertEqual(g.payee, "水岩運送株式会社")


@override_settings(OCR_IN_BACKGROUND=False)
class RereadTests(TestCase):
    def test_reread_all_stuck(self):
        stepup.set_password("payroll", "pay-pass")
        self.client.post("/stepup/payroll/", {"password": "pay-pass", "next": "/payments/"})
        png = invoice_png(["株式会社サンプル物流", "ご請求金額 125,451円"])
        p = Payment.objects.create(month=NOV, status="draft", file=SimpleUploadedFile("a.png", png), original_name="a.png",
                                   error_message="読み取りが終わりませんでした。手で入力してください。")
        page = self.client.get("/payments/?month=2026-11")
        self.assertContains(page, "読み取れなかった 1件")
        self.client.post("/payments/reread-all/?month=2026-11")
        p.refresh_from_db()
        self.assertEqual(p.amount, 125451)
        self.assertEqual(p.error_message, "")


class BulkEditTests(TestCase):
    def setUp(self):
        stepup.set_password("payroll", "pay-pass")
        self.client.post("/stepup/payroll/", {"password": "pay-pass", "next": "/payments/"})

    def test_bulk_edit_payments(self):
        d = Payment.objects.create(month=NOV, status="draft", payee_name="林岩運送株式会社", amount=38742, original_name="a.png")
        u = Payment.objects.create(month=NOV, status="unpaid", payee_name="事務所家賃", amount=30000)
        x = Payment.objects.create(month=NOV, status="unpaid", payee_name="不要", amount=1)
        self.assertContains(self.client.get("/payments/bulk/?month=2026-11"), "林岩運送株式会社")
        self.client.post("/payments/bulk/?month=2026-11", {
            f"name_{d.pk}": "水岩運送株式会社", f"amount_{d.pk}": "38,742", f"cat_{d.pk}": "外注・業務委託", f"due_{d.pk}": "2026-11-30",
            f"name_{u.pk}": "事務所家賃", f"amount_{u.pk}": "120000", f"cat_{u.pk}": "家賃", f"due_{u.pk}": "",
            f"name_{x.pk}": "不要", f"amount_{x.pk}": "1", f"del_{x.pk}": "1",
        })
        d.refresh_from_db(); u.refresh_from_db()
        self.assertEqual((d.payee_name, d.status, d.due_date), ("水岩運送株式会社", "unpaid", date(2026, 11, 30)))
        self.assertEqual((u.amount, u.category), (120000, "家賃"))
        self.assertFalse(Payment.objects.filter(pk=x.pk).exists())
        self.assertEqual(Payee.objects.get(name="水岩運送株式会社").category, "外注・業務委託")

    def test_bulk_edit_sales(self):
        s = Sale.objects.create(month=NOV, state="draft", client="サンプル電カ", amount=668736)
        self.client.post("/payments/sales/bulk/?month=2026-11", {f"name_{s.pk}": "サンプル電力", f"amount_{s.pk}": "668,736", f"due_{s.pk}": ""})
        s.refresh_from_db()
        self.assertEqual((s.client, s.state), ("サンプル電力", "ok"))


class TextImportAndStatementTests(TestCase):
    def setUp(self):
        stepup.set_password("payroll", "pay-pass")
        self.client.post("/stepup/payroll/", {"password": "pay-pass", "next": "/payments/"})

    def test_parse_lines(self):
        rows = invoice.parse_text_lines("事務所家賃 105,500円 支払い済\n税金 100,000円\n返済 30万円\n家賃 3万5000\nメモだけ")
        self.assertEqual([(r.name, r.amount, r.done) for r in rows],
                         [("事務所家賃", 105500, True), ("税金", 100000, False), ("返済", 300000, False), ("家賃", 35000, False)])
        self.assertEqual(rows[0].category, "家賃")

    def test_text_import_and_statement_includes_payroll(self):
        from apps.members.models import Member
        from apps.payroll.models import PayrollStatement

        self.client.post("/payments/text/?month=2026-11", {"text": "事務所家賃 30,000円 支払い済\n税金 100000"})
        self.assertEqual({p.payee_name: p.status for p in Payment.objects.all()}, {"事務所家賃": "paid", "税金": "unpaid"})
        self.client.post("/payments/sales/text/?month=2026-11", {"text": "架空商事 500,000円 入金済"})
        self.assertTrue(Sale.objects.get().received)
        m = Member.objects.create(name="大石 一郎", employment_type="contractor")
        st = PayrollStatement.objects.create(member=m, month=NOV, employment_type="contractor")
        PayrollStatement.objects.filter(pk=st.pk).update(status="confirmed", net_amount=200000, snapshot={"lines": []})
        page = self.client.get("/payments/list/?month=2026-11")
        self.assertContains(page, "個人事業主・インターン・代理店")
        self.assertContains(page, "330,000円")   # 支出 = 30,000 + 100,000 + 給与 200,000
        self.assertContains(page, "170,000円")   # 差引 = 500,000 − 330,000


class PayrollTotalTests(TestCase):
    def test_calculated_but_unconfirmed_is_included(self):
        from apps.members.models import Member
        from apps.payments.views import month_totals
        from apps.payroll.models import PayrollStatement

        a = Member.objects.create(name="架空 一", employment_type="contractor")
        b = Member.objects.create(name="架空 二", employment_type="contractor")
        c = Member.objects.create(name="架空 三", employment_type="intern")
        for m, net, status in ((a, 150000, "confirmed"), (b, 80000, "calculated"), (c, -5000, "calculated")):
            st = PayrollStatement.objects.create(member=m, month=NOV, employment_type=m.employment_type)
            PayrollStatement.objects.filter(pk=st.pk).update(status=status, net_amount=net)
        t = month_totals(NOV)
        self.assertEqual(t["payments"], 230000)  # 未確定も見込みで入れる・マイナスの人は0


class PayrollRowAutoPaidTests(TestCase):
    def test_all_paid_shows_automatic_status_not_button(self):
        from django.utils import timezone

        from apps.accounts import stepup
        from apps.accounts.models import User
        from apps.members.models import Member
        from apps.payroll.models import PayrollStatement, StatementDelivery

        u = User.objects.create_user("o", password="x-pass-12345", role=User.Role.OWNER)
        stepup.set_password("payroll", "pay-pass")
        self.client.force_login(u)
        self.client.post("/stepup/payroll/", {"password": "pay-pass"})
        m = Member.objects.create(name="架空 一", employment_type="contractor")
        st = PayrollStatement.objects.create(member=m, month=NOV, employment_type="contractor")
        PayrollStatement.objects.filter(pk=st.pk).update(status="confirmed", net_amount=100000, snapshot={"lines": []})
        StatementDelivery.objects.create(statement=st, paid_at=timezone.now())
        page = self.client.get("/payments/?month=2026-11")
        self.assertContains(page, "全員振込済み（給与の振込から自動）")


class QuickEditTests(TestCase):
    def test_amount_and_bank_editable_even_after_paid(self):
        from apps.accounts import stepup
        from apps.accounts.models import User

        u = User.objects.create_user("o", password="x-pass-12345", role=User.Role.OWNER)
        stepup.set_password("payroll", "pay-pass")
        self.client.force_login(u)
        self.client.post("/stepup/payroll/", {"password": "pay-pass"})
        payee = Payee.objects.create(name="架空商店")
        p = Payment.objects.create(month=NOV, payee=payee, payee_name="架空商店", amount=1000, status=Payment.Status.PAID)
        page = self.client.get("/payments/?month=2026-11")
        self.assertContains(page, "振込先（未登録）")
        self.assertEqual(self.client.post(f"/payments/{p.pk}/quick/", {"amount": "2,500"}).status_code, 200)
        self.client.post(f"/payments/{p.pk}/quick/", {"bank": "架空銀行 本店 普通 1111111"})
        p.refresh_from_db()
        payee.refresh_from_db()
        self.assertEqual((p.amount, p.bank, p.status), (2500, "架空銀行 本店 普通 1111111", Payment.Status.PAID))
        self.assertEqual(payee.bank, "架空銀行 本店 普通 1111111")  # 次回から自動で入る


@override_settings(OCR_IN_BACKGROUND=False)
class MailInboxTests(TestCase):
    """メールで届いた請求書を「確認待ち」に入れる。合言葉が合う時だけ・同じものは二重に入れない。"""

    def post(self, payload, token=None):
        import json

        from .inbox import get_token

        return self.client.post("/inbox/invoices/", data=json.dumps(payload), content_type="application/json",
                                HTTP_X_INBOX_TOKEN=token if token is not None else get_token(create=True))

    def test_token_required_and_body_only_mail(self):
        self.assertEqual(self.post({"message_id": "m1"}, token="wrong").status_code, 403)
        body = "請求書\\n架空商事株式会社\\nご請求金額 ¥55,000\\nお支払期限 2026年12月25日"
        r = self.post({"message_id": "m1", "subject": "12月分 請求書", "from": "架空商事 <a@example.com>", "body": body})
        self.assertEqual(r.json()["created"], 1)
        self.assertEqual(self.post({"message_id": "m1", "subject": "12月分 請求書", "body": body}).json()["created"], 0)  # 二重に入れない
        p = Payment.objects.get(source_key="mail:m1:body")
        self.assertEqual((p.status, p.amount), ("draft", 55000))

    def test_encrypted_pdf_goes_to_monthly_reminder(self):
        import base64

        from django.utils import timezone

        from .views import ensure_monthly_reminders

        payee = Payee.objects.create(name="株式会社ゼット", monthly=True, monthly_variable=True)
        month = timezone.localdate().replace(day=1)
        self.assertEqual(ensure_monthly_reminders(month), 1)
        self.assertEqual(ensure_monthly_reminders(month), 0)  # 1か月に1つだけ
        pdf = b"%PDF-1.4\\n1 0 obj<</Encrypt 2 0 R>>endobj\\n%%EOF"
        r = self.post({"message_id": "m2", "subject": "請求書のご送付", "from": "ゼット 管理部 <z@example.com>",
                       "attachments": [{"name": "invoice.pdf", "data": base64.b64encode(pdf).decode()}]})
        self.assertEqual(r.json()["created"], 1)
        ps = list(Payment.objects.filter(payee=payee, month=month))
        self.assertEqual(len(ps), 1)  # 毎月出しているものに請求書を付ける（増やさない）
        self.assertIn("パスワード付き", ps[0].error_message)
        self.assertEqual(ps[0].payee_name, "株式会社ゼット")


class MailSetupPageTests(TestCase):
    def test_setup_page_shows_script_with_token(self):
        from apps.accounts import stepup
        from apps.accounts.models import User

        from .inbox import get_token

        u = User.objects.create_user("o", password="x-pass-12345", role=User.Role.OWNER)
        stepup.set_password("payroll", "pay-pass")
        self.client.force_login(u)
        self.client.post("/stepup/payroll/", {"password": "pay-pass"})
        page = self.client.get("/payments/mail/")
        self.assertContains(page, "sendInvoices")
        self.assertContains(page, get_token())
        self.assertContains(page, "/inbox/invoices/")


class TextMonthlyAndDeleteTests(TestCase):
    def setUp(self):
        from apps.accounts import stepup
        from apps.accounts.models import User

        u = User.objects.create_user("o", password="x-pass-12345", role=User.Role.OWNER)
        stepup.set_password("payroll", "pay-pass")
        self.client.force_login(u)
        self.client.post("/stepup/payroll/", {"password": "pay-pass"})

    def test_monthly_keyword_and_delete(self):
        self.client.post("/payments/text/?month=2026-11", {"text": "架空事務所家賃 30,000円 毎月\n架空備品 5,000円"})
        payee = Payee.objects.get(name__contains="事務所家賃")
        self.assertEqual((payee.monthly, payee.monthly_amount), (True, 30000))
        self.assertFalse(Payee.objects.get(name__contains="備品").monthly)
        p = Payment.objects.get(payee_name__contains="備品")
        self.assertEqual(self.client.post(f"/payments/{p.pk}/quick/", {"delete": "1"}).status_code, 200)
        self.assertFalse(Payment.objects.filter(pk=p.pk).exists())
        self.assertContains(self.client.get("/payments/?month=2026-11"), "削除")
        # 次の月は、毎月の支払いが自動で入っている
        from datetime import date

        from django.utils import timezone

        from .views import ensure_monthly_reminders

        nxt = (timezone.localdate().replace(day=1) + __import__("datetime").timedelta(days=32)).replace(day=1)
        ensure_monthly_reminders(nxt)
        self.assertEqual(Payment.objects.get(month=nxt, payee=payee).amount, 30000)


class MailMonthTests(TestCase):
    def test_month_from_text(self):
        from datetime import date

        from .inbox import month_from_text

        today = date(2026, 12, 21)
        self.assertEqual(month_from_text("11月分 請求書", today), date(2026, 11, 1))
        self.assertEqual(month_from_text("１２月分のご請求", today), date(2026, 12, 1))
        self.assertEqual(month_from_text("2027年1月分", today), date(2027, 1, 1))
        self.assertEqual(month_from_text("1月分", today), date(2027, 1, 1))
        self.assertEqual(month_from_text("12月分", date(2027, 1, 5)), date(2026, 12, 1))
        self.assertIsNone(month_from_text("請求書のご送付", today))



class PayMonthTests(TestCase):
    def test_pay_month(self):
        from datetime import date

        from .inbox import pay_month

        self.assertEqual(pay_month(date(2026, 12, 10)), date(2026, 12, 1))
        self.assertEqual(pay_month(date(2026, 11, 25)), date(2026, 11, 1))  # 届いた月の支払い
        self.assertEqual(pay_month(date(2026, 12, 28)), date(2026, 12, 1))


@override_settings(OCR_IN_BACKGROUND=False)
class DuplicateHintTests(TestCase):
    def test_possible_duplicate_is_flagged(self):
        from datetime import date
        from unittest import mock

        from . import invoice
        from .views import _read_invoice

        Payment.objects.create(month=date(2026, 12, 1), payee_name="架空商事", amount=55000, status=Payment.Status.UNPAID)
        p = Payment.objects.create(month=date(2026, 12, 1), status=Payment.Status.PROCESSING, original_name="a.png")
        p.file.save("a.png", __import__("django.core.files.base", fromlist=["ContentFile"]).ContentFile(b"x"), save=True)
        g = invoice.Guess() if hasattr(invoice, "Guess") else None
        fake = mock.Mock(payee="架空商事", amount=55000, due_date=None, bank="")
        with mock.patch.object(invoice, "text_from_file", return_value="請求書"), mock.patch.object(invoice, "guess", return_value=fake):
            _read_invoice(p.pk)
        p.refresh_from_db()
        self.assertIn("重複なら削除", p.error_message)


@override_settings(OCR_IN_BACKGROUND=True)
class RecoverReadingTests(TestCase):
    def test_unread_mail_invoice_is_read_when_page_opens(self):
        from unittest import mock

        from django.core.files.base import ContentFile
        from django.utils import timezone

        from . import views

        month = timezone.localdate().replace(day=1)
        p = Payment(month=month, status=Payment.Status.DRAFT, original_name="a.pdf", source_key="mail:x:1")
        p.file.save("a.pdf", ContentFile(b"%PDF-1.4"), save=False)
        p.save()
        with mock.patch.object(views, "_enqueue") as enq:
            self.assertEqual(views.recover_reading(month), 1)
        enq.assert_called_once_with("payment", p.pk)


class EditPageShowsDataTests(TestCase):
    def test_existing_payment_page_shows_its_data(self):
        from datetime import date

        from apps.accounts import stepup
        from apps.accounts.models import User

        u = User.objects.create_user("o", password="x-pass-12345", role=User.Role.OWNER)
        stepup.set_password("payroll", "pay-pass")
        self.client.force_login(u)
        self.client.post("/stepup/payroll/", {"password": "pay-pass"})
        p = Payment.objects.create(month=date(2026, 12, 1), payee_name="架空コンサル", amount=20358, status="unpaid",
                                   bank="架空銀行 本店 普通 1234567")
        page = self.client.get(f"/payments/{p.pk}/")
        self.assertNotContains(page, "支払いを追加")
        self.assertContains(page, 'value="架空コンサル"')
        self.assertContains(page, 'value="20358"')
        self.assertContains(page, "架空銀行 本店")


class InboxPingAndPrefillTests(TestCase):
    def test_ping_records_last_contact_and_prefill(self):
        import json

        from apps.accounts import stepup
        from apps.accounts.models import User
        from apps.core.models import SiteSetting

        from .inbox import get_token

        r = self.client.post("/inbox/invoices/", data=json.dumps({"ping": True}), content_type="application/json",
                             HTTP_X_INBOX_TOKEN=get_token(create=True))
        self.assertEqual(r.json()["created"], 0)
        self.assertTrue(SiteSetting.get("invoice_inbox_last"))
        u = User.objects.create_user("o", password="x-pass-12345", role=User.Role.OWNER)
        stepup.set_password("payroll", "pay-pass")
        self.client.force_login(u)
        self.client.post("/stepup/payroll/", {"password": "pay-pass"})
        self.assertContains(self.client.get("/payments/mail/"), "つながっています")
        self.assertContains(self.client.get("/payments/?add=架空家賃 1000円 毎月"), "架空家賃 1000円 毎月</textarea>")


class ShareTextTests(TestCase):
    def test_copy_text_lists_payments_and_total(self):
        from datetime import date

        from apps.accounts import stepup
        from apps.accounts.models import User

        u = User.objects.create_user("o", password="x-pass-12345", role=User.Role.OWNER)
        stepup.set_password("payroll", "pay-pass")
        self.client.force_login(u)
        self.client.post("/stepup/payroll/", {"password": "pay-pass"})
        Payment.objects.create(month=date(2026, 12, 1), payee_name="架空商店", amount=20000, status="unpaid", due_date=date(2026, 12, 25))
        Payment.objects.create(month=date(2026, 12, 1), payee_name="架空家賃", amount=30000, status="paid")
        page = self.client.get("/payments/?month=2026-12")
        text = page.context["share_text"]
        self.assertIn("・架空商店 20,000円（期限 12/25）", text)
        self.assertIn("■支払い済 1件 30,000円", text)
        self.assertIn("支出合計 50,000円", text)
        self.assertIn("うち未払い 20,000円", text)
