"""商品別に報酬を計算する人（営業報酬の対象外にしている人）は、交通費から35,000円を引かない設定にする。

実際の名前はコードに書かないため、「商品別に計算する人」の設定から対象を決める。設定画面（交通費の差し引き）で変えられる。
"""

from django.db import migrations


def forward(apps, schema_editor):
    Item = apps.get_model("payroll", "PayrollItemDefinition")
    St = apps.get_model("payroll", "PayrollStatement")
    tr = Item.objects.filter(code="transport_contractor").first()
    sc = Item.objects.filter(code="sales_commission").first()
    if not tr or not sc:
        return
    ids = set((tr.params or {}).get("no_subtract_members") or [])
    ids |= set(sc.excluded_members.values_list("pk", flat=True))
    params = dict(tr.params or {})
    params["no_subtract_members"] = sorted(ids)
    tr.params = params
    tr.save(update_fields=["params"])
    St.objects.exclude(status="confirmed").update(stale=True)


class Migration(migrations.Migration):
    dependencies = [("payroll", "0029_recalc_rule_back")]
    operations = [migrations.RunPython(forward, migrations.RunPython.noop)]
