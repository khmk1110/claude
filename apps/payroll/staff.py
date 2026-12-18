"""正社員の給与（明細は作らない）。会社の報酬・手当制度に沿って、件数・出勤日数などから全額を自動で出す。

- 基本給：入社1・2か月目 25万円、3か月目から 28万円。営業に出るまでは日割り（稼働日数 ÷ 基準日数）
- 役職手当：メンバー0／サブリーダー1万／リーダー3万／主任5万／統括主任8万／部長10万
- インセンティブ：月間獲得件数（有効件数）60件1万・70件3万・80件5万・90件7万・100件10万・110件13万・120件18万、
  130件以上は10件ごとに +3万
- 家賃補助：獲得件数 60〜69件は家賃の1/4、70件以上は1/3（上限4万円）。出勤日数22日以上が条件
- 車手当：自家用車を使う人は月2万円
- サウナ手当・本の手当：社内規定の金額を入れる
- 交通費・その他の経費：承認した分をそのまま足す
"""

from __future__ import annotations

from decimal import Decimal

from django.db.models import Q

from apps.core.months import prev_month
from apps.members.models import EmploymentType, Member
from apps.shifts.services import members_for_month

from .models import BaseSalary, EmployeePay, SalesCount

OPEN = ("imported", "unchecked", "pending", "modified")
PARTS = EmployeePay.PARTS

BASE_FIRST, BASE_FROM_THIRD = 250_000, 280_000
ROLES = (("member", "メンバー", 0), ("sub_leader", "サブリーダー", 10_000), ("leader", "リーダー", 30_000),
         ("chief", "主任", 50_000), ("general_chief", "統括主任", 80_000), ("manager", "部長", 100_000))
ROLE_AMOUNT = {k: v for k, _, v in ROLES}
ROLE_LABEL = {k: label for k, label, _ in ROLES}
INCENTIVE_TIERS = ((60, 10_000), (70, 30_000), (80, 50_000), (90, 70_000), (100, 100_000), (110, 130_000), (120, 180_000))
CAR_ALLOWANCE = 20_000
RENT_CAP = 40_000
RENT_MIN_DAYS = 22
STANDARD_DAYS = Decimal("22")


def month_no(member, month):
    """入社して何か月目か（入社した月＝1か月目）。入社日がなければ None。"""
    j = member.joined_on
    if not j:
        return None
    return (month.year - j.year) * 12 + (month.month - j.month) + 1


def expected_base(member, month):
    n = month_no(member, month)
    if n is None or n < 1:
        return None
    return BASE_FIRST if n < 3 else BASE_FROM_THIRD


def incentive_for(count) -> int:
    if not count:
        return 0
    if count >= 130:
        return 180_000 + 30_000 * ((count - 120) // 10)
    amount = 0
    for threshold, value in INCENTIVE_TIERS:
        if count >= threshold:
            amount = value
    return amount


def rent_for(count, rent_amount, days) -> tuple[int, str]:
    """家賃補助と、その説明。"""
    if not rent_amount:
        return 0, "家賃が未入力"
    if not count or count < 60:
        return 0, "獲得60件未満のためなし"
    if days is not None and Decimal(days) < RENT_MIN_DAYS:
        return 0, f"出勤{days}日（22日以上が条件）のためなし"
    ratio, label = (Decimal(1) / 3, "1/3") if count >= 70 else (Decimal(1) / 4, "1/4")
    amount = min(int(Decimal(rent_amount) * ratio), RENT_CAP)
    note = f"家賃{rent_amount:,}円の{label}" + ("（上限4万円）" if amount == RENT_CAP else "")
    if days is None:
        note += "・出勤日数が未入力（22日以上が条件）"
    return amount, note


def default_inputs(member, month):
    """まだ保存していない月の入力：役職・車・家賃は前の月を引き継ぎ、件数と出勤日数は前月のデータから入れる。"""
    from apps.attendance import services as attendance

    from . import calc

    pm = prev_month(month)
    days, _ = attendance.actual_attendance_days(member, pm)
    return {
        "count": calc.sales_total(member, pm, SalesCount.Kind.ACQUIRED),
        "days": days,
        "sauna": 0, "book": 0, "adjust": 0, "prorate_days": None,
    }


def compute(member, month, inp) -> tuple[dict, dict]:
    """入力から各項目の金額と説明を出す。"""
    notes = {}
    base = expected_base(member, month)
    if base is None:
        last = EmployeePay.objects.filter(member=member, month__lt=month, base__gt=0).order_by("-month").first()
        bs = BaseSalary.for_month(member, month)
        base = last.base if last and not last.prorate_days else (bs.amount if bs else BASE_FIRST)
        notes["base"] = "入社日がないため前の月・登録した基本給を使っています"
    else:
        n = month_no(member, month)
        notes["base"] = f"入社{n}か月目（1・2か月目 25万／3か月目から 28万）"
    if inp.get("prorate_days") is not None:
        std = member.standard_days_for(month) or STANDARD_DAYS
        full = base
        base = int(Decimal(full) * Decimal(inp["prorate_days"]) / Decimal(std))
        notes["base"] = f"日割り {full:,}円 × {inp['prorate_days']}日 ÷ {std}日（営業に出るまで）"
    count, days = inp.get("count"), inp.get("days")
    role, has_car, rent_amount = member.role or "member", member.has_car, member.rent_amount  # メンバー情報から
    # 手当（役職・家賃補助・車）は出勤22日以上が条件
    days_ok = days is not None and Decimal(days) >= RENT_MIN_DAYS
    short = "出勤日数が未入力" if days is None else f"出勤{Decimal(days).normalize()}日（22日以上が条件）"
    rent, notes["rent"] = rent_for(count, rent_amount, days) if days_ok else (0, f"{short}のためなし" if rent_amount else "家賃が未入力（メンバー情報）")
    position = ROLE_AMOUNT.get(role, 0)
    car = CAR_ALLOWANCE if has_car else 0
    parts = {
        "base": base,
        "position": position if days_ok else 0,
        "incentive": incentive_for(count),
        "rent": rent,
        "car": car if days_ok else 0,
        "sauna": inp.get("sauna") or 0,
        "book": inp.get("book") or 0,
    }
    notes["position"] = ROLE_LABEL.get(role, "メンバー") + ("" if days_ok or not position else f"・{short}のためなし")
    notes["incentive"] = f"前月の獲得 {count}件" if count is not None else "獲得件数が未入力"
    notes["car"] = ("自家用車（月2万円）" + ("" if days_ok else f"・{short}のためなし")) if has_car else "自家用車なし（メンバー情報）"
    notes["sauna"] = notes["book"] = "社内規定の金額を入れる"
    return parts, notes


def _inputs_of(sp: EmployeePay) -> dict:
    return {"count": sp.count, "days": sp.days, "sauna": sp.sauna, "book": sp.book, "adjust": sp.adjust,
            "prorate_days": sp.prorate_days}


def staff_rows(month):
    from apps.expenses.models import ExpenseRecord

    recs = (ExpenseRecord.objects.filter(Q(target_month=month) | Q(target_month__isnull=True, auto_target_month=month))
            .exclude(status="excluded").select_related("member", "auto_member", "category", "auto_category"))
    exp = {}
    for r in recs:
        m, c = r.effective_member, r.effective_category
        if not m or m.employment_type != EmploymentType.EMPLOYEE or (c and c.code == "gasoline"):
            continue  # ガソリン代は会社のカードで払っているので、正社員の分は足さない
        e = exp.setdefault(m.pk, {"transport": 0, "other": 0, "open": 0})
        if r.status in OPEN:
            e["open"] += 1
            continue  # 確認待ちは承認するまで入れない
        e["transport" if c and c.code == "transport" else "other"] += r.effective_amount or 0
    ids = set(members_for_month(month, EmploymentType.EMPLOYEE).values_list("pk", flat=True)) | set(exp)
    ids |= set(EmployeePay.objects.filter(month=month).values_list("member_id", flat=True))
    saved = {p.member_id: p for p in EmployeePay.objects.filter(month=month)}
    rows = []
    for m in Member.objects.filter(pk__in=ids).order_by("display_order", "id"):
        e = exp.get(m.pk, {"transport": 0, "other": 0, "open": 0})
        sp = saved.get(m.pk)
        if m.is_officer:
            # 役員：制度の自動計算はしない。決まった額（役員報酬）を入れるだけ（前の月を引き継ぐ）
            last = sp or EmployeePay.objects.filter(member=m, month__lt=month).order_by("-month").first()
            fixed = last.base if last else 0
            checks = (sp.checks or {}) if sp else {}
            items = [{"key": "base", "label": "役員報酬（固定）", "value": fixed, "note": "役員のため自動計算なし",
                      "checked": bool(checks.get("base"))}]
            rows.append({"member": m, "officer": True, "inp": {"fixed": fixed}, "parts": {"base": fixed}, "items": items,
                         "salary": fixed, "saved": bool(sp), "src": "", "month_no": None, "expected_base": None,
                         "base_ng": False, "checked": items[0]["checked"] * 1, "check_total": 1,
                         **e, "total": fixed + e["transport"] + e["other"]})
            continue
        inp = _inputs_of(sp) if sp else default_inputs(m, month)
        parts, notes = compute(m, month, inp)
        checks = (sp.checks or {}) if sp else {}
        salary = sum(parts.values()) + (inp.get("adjust") or 0)
        items = [{"key": k, "label": label, "value": parts[k], "note": notes.get(k, ""), "checked": bool(checks.get(k))}
                 for k, label in PARTS]
        rows.append({"member": m, "inp": inp, "parts": parts, "items": items, "salary": salary, "saved": bool(sp),
                     "src": "" if sp else "前の月・前月のデータから", "month_no": month_no(m, month),
                     "expected_base": expected_base(m, month), "base_ng": False,
                     "checked": sum(1 for x in items if x["checked"]), "check_total": len(items),
                     **e, "total": salary + e["transport"] + e["other"]})
    return rows


def save_officer(member, month, fixed: int, checks: dict) -> EmployeePay:
    sp, _ = EmployeePay.objects.update_or_create(member=member, month=month, defaults={
        "base": fixed, "position": 0, "incentive": 0, "rent": 0, "car": 0, "sauna": 0, "book": 0, "adjust": 0,
        "salary": fixed, "role": "member", "checks": checks})
    return sp


def save_row(member, month, inp: dict, checks: dict) -> EmployeePay:
    parts, _ = compute(member, month, inp)
    salary = sum(parts.values()) + (inp.get("adjust") or 0)
    sp, _ = EmployeePay.objects.update_or_create(member=member, month=month, defaults={
        **parts, "salary": max(salary, 0), "adjust": inp.get("adjust") or 0, "count": inp.get("count"),
        "days": inp.get("days"), "role": member.role or "member", "has_car": member.has_car,  # 保存した時点のメンバー情報を記録
        "rent_amount": member.rent_amount, "prorate_days": inp.get("prorate_days"), "checks": checks})
    return sp


def staff_total(month):
    rows = staff_rows(month)
    if not rows:
        return None
    return {"amount": sum(r["total"] for r in rows), "count": len(rows),
            "unsaved": sum(1 for r in rows if not r["saved"]), "open": sum(r["open"] for r in rows)}
