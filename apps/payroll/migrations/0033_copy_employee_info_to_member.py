"""正社員の役職・自家用車・家賃を、給与の画面からメンバー情報に移す（前に入れていた分を引き継ぐ）。"""

from django.db import migrations


def forward(apps, schema_editor):
    EP = apps.get_model("payroll", "EmployeePay")
    Member = apps.get_model("members", "Member")
    for m in Member.objects.filter(employment_type="employee"):
        last = EP.objects.filter(member=m).order_by("-month").first()
        if last:
            m.role, m.has_car, m.rent_amount = last.role or "member", last.has_car, last.rent_amount
            m.save(update_fields=["role", "has_car", "rent_amount"])


class Migration(migrations.Migration):
    dependencies = [("payroll", "0032_employee_pay_rules"), ("members", "0008_member_employee_info")]
    operations = [migrations.RunPython(forward, migrations.RunPython.noop)]
