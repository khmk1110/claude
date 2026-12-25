"""プロパン電気を全員に追加できるようにする（単価は電気と同じ自動単価）。件数を入れた月だけ明細に出る。

個人専用のプロパン電気がある人（商品別に計算する人）は、そちらで計算する（二重に出さない）。
"""

from django.db import migrations


def forward(apps, schema_editor):
    Item = apps.get_model("payroll", "PayrollItemDefinition")
    Product = apps.get_model("payroll", "Product")
    Product.objects.get_or_create(code="propane_denki", defaults={"name": "プロパン電気", "display_order": 25})
    Item.objects.get_or_create(code="product_propane_denki_std", defaults=dict(
        name="プロパン電気", kind="earning", method="product_commission",
        params={"product": "propane_denki", "unit_price": "auto", "for_others": True},
        default_amount=None, scope="all", employment_types=[], first_payroll_only=False, display_order=13, slip_label=""))
    St = apps.get_model("payroll", "PayrollStatement")
    St.objects.exclude(status="confirmed").update(stale=True)


class Migration(migrations.Migration):
    dependencies = [("payroll", "0033_copy_employee_info_to_member")]
    operations = [migrations.RunPython(forward, migrations.RunPython.noop)]
