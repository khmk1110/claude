"""都市ガス電気を全員に追加できるようにする（単価は電気と同じ自動単価）。件数を入れた月だけ明細に出る。

個人専用の都市ガス電気がある人（商品別に計算する人）は、そちらで計算する（二重に出さない）。
"""

from django.db import migrations


def forward(apps, schema_editor):
    Item = apps.get_model("payroll", "PayrollItemDefinition")
    Product = apps.get_model("payroll", "Product")
    Product.objects.get_or_create(code="toshigas_denki", defaults={"name": "都市ガス電気", "display_order": 40})
    Item.objects.get_or_create(code="product_toshigas_denki_std", defaults=dict(
        name="都市ガス電気", kind="earning", method="product_commission",
        params={"product": "toshigas_denki", "unit_price": "auto", "for_others": True},
        default_amount=None, scope="all", employment_types=[], first_payroll_only=False, display_order=15, slip_label=""))
    apps.get_model("payroll", "PayrollStatement").objects.exclude(status="confirmed").update(stale=True)


class Migration(migrations.Migration):
    dependencies = [("payroll", "0034_propane_denki_for_everyone")]
    operations = [migrations.RunPython(forward, migrations.RunPython.noop)]
