"""給与・報酬管理の画面。すべてのビューに追加認証（payroll）を必須にする（ミドルウェアと二重）。"""

from __future__ import annotations

import csv
import io
import re
import unicodedata
from datetime import date
from decimal import Decimal, InvalidOperation

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db import transaction
from django.http import HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views.decorators.http import require_POST

from apps.accounts.decorators import stepup_required
from apps.attendance import services as attendance
from apps.core import audit
from apps.core.models import ImmutableAfterConfirmError
from apps.core.monthnav import month_context, month_from_request
from apps.core.models import AuditLog
from apps.core.months import next_month, prev_month
from apps.members.matching import match_member
from apps.members.models import EmploymentType, Member
from apps.shifts.services import members_for_month

from . import calc
from .models import (
    BaseSalary,
    PayrollInput,
    PayrollItemDefinition,
    PayrollLine,
    PayrollStatement,
    Product,
    RateTable,
    SalesCount,
    SalesEvidence,
)
from .pdf import render_pdf

S = PayrollStatement.Status


def payroll_view(view):
    return login_required(stepup_required("payroll")(view))


def _int_or_none(text):
    text = unicodedata.normalize("NFKC", str(text or "")).replace(",", "").strip()
    if text == "":
        return None
    if not re.fullmatch(r"-?\d+", text):
        raise ValueError(f"「{text}」は整数で入力してください。")
    return int(text)


def _dec_or_none(text):
    text = unicodedata.normalize("NFKC", str(text or "")).replace(",", "").strip()
    if text == "":
        return None
    try:
        return Decimal(text)
    except InvalidOperation:
        raise ValueError(f"「{text}」は数値で入力してください。")


# ---------------------------------------------------------------------------
# 月次一覧
# ---------------------------------------------------------------------------
@payroll_view
def index(request):
    month = month_from_request(request)
    statements = list(
        PayrollStatement.objects.filter(month=month).select_related("member").prefetch_related("inputs")
        .order_by("member__display_order", "member_id")
    )
    rows = []
    for st in statements:
        inputs = {i.key: i for i in st.inputs.all()}
        rows.append({"st": st, "in": {k: (inputs[k].value if k in inputs else None) for k in PayrollInput.Key.values},
                     "overridden": any(i.is_overridden for i in inputs.values())})
    counts = {s: sum(1 for st in statements if st.status == s) for s in S.values}
    pending_members = members_for_month(month).filter(employment_type__in=calc.PAYROLL_TYPES).exclude(
        payroll_statements__month=month
    ).count()
    return render(request, "payroll/index.html", {
        **month_context(month), "rows": rows, "counts": counts, "status_choices": S.choices,
        "pending_members": pending_members, "payment_date": calc.ensure_month(month).payment_date if statements else None,
        "total_net": sum((st.net_amount or 0) for st in statements),
        "unconfirmed": sum(1 for st in statements if st.status != S.CONFIRMED),
    })


OPEN_EXPENSE = ["imported", "unchecked", "pending", "modified"]
TRANSPORT_DEDUCTION = 35000


def _month_expense_records(month, codes=None, exclude_codes=None):
    """その月の給与に入る経費（修正後の値で判定）。"""
    from django.db.models import Q

    from apps.expenses.models import ExpenseRecord

    qs = (ExpenseRecord.objects.filter(Q(target_month=month) | Q(target_month__isnull=True, auto_target_month=month))
          .select_related("member", "auto_member", "category", "auto_category", "source_file").prefetch_related("issues"))
    recs = list(qs.order_by("source_file_id", "row_number"))

    def code(r):
        c = r.effective_category
        return c.code if c else ""

    if codes is not None:
        recs = [r for r in recs if code(r) in codes]
    if exclude_codes:
        recs = [r for r in recs if code(r) not in exclude_codes]
    return recs


def _person_rows(recs):
    """経費を人ごとにまとめる（対象外は除く）。"""
    by = {}
    for r in recs:
        if r.status == "excluded":
            continue
        m = r.effective_member
        key = m.pk if m else f"?{r.card_code or r.name_text or r.pk}"
        row = by.setdefault(key, {"member": m, "label": m.name if m else (r.name_text or (f"カード {r.card_code}" if r.card_code else "（不明）")),
                                  "cards": set(), "amount": 0, "open": 0, "approved": 0, "issues": [], "records": []})
        if r.card_code:
            row["cards"].add(r.card_code)
        row["amount"] += r.effective_amount or 0
        row["records"].append(r)
        if r.status in OPEN_EXPENSE:
            row["open"] += 1
        else:
            row["approved"] += 1
        row["issues"] += [i.message for i in r.issues.all() if not i.resolved]
    rows = sorted(by.values(), key=lambda x: (x["member"] is None, getattr(x["member"], "display_order", 0), x["label"]))
    for row in rows:
        row["cards"] = "・".join(sorted(row["cards"]))
        row["state"] = "attn" if (row["member"] is None or row["issues"]) else ("open" if row["open"] else "ok")
    return rows


def _expense_panels(month, members):
    """給与の画面の「経費」ステップ用：ガソリン代・交通費・その他を分けてまとめる。"""
    from apps.expenses.models import SourceFile

    files = list(SourceFile.objects.filter(target_month=month).order_by("-uploaded_at"))
    processing = [f for f in files if f.status == "processing"]
    if processing:
        from apps.expenses import importer as _imp

        _imp.recover_processing(processing)  # 再起動などで止まった読み取りを入れ直す／長すぎるものはエラーにする
        processing = [f for f in files if f.status == "processing"]
    errors = [f for f in files if f.status == "error"]

    gas_recs = _month_expense_records(month, codes={"gasoline"})
    gas_rows = _person_rows(gas_recs)
    gas_files = [f for f in files if f.document_kind == "gasoline"]
    checks = []
    for f in gas_files:
        if f.status != "parsed" or f.source_total is None:
            continue
        got = sum(r.effective_amount or 0 for r in gas_recs if r.source_file_id == f.pk)
        checks.append({"file": f, "ok": got == f.source_total, "got": got, "total": f.source_total})
    unknown_cards = [r for r in gas_recs if r.status == "excluded" and r.card_code and not r.effective_member]

    tr_recs = _month_expense_records(month, codes={"transport"})
    tr_by = {row["member"].pk: row for row in _person_rows(tr_recs) if row["member"]}
    tr_item = PayrollItemDefinition.objects.filter(code="transport_contractor").first()
    no_deduct = set((tr_item.params or {}).get("no_subtract_members") or []) if tr_item else set()
    contractors, interns = [], []
    for m in members:
        row = tr_by.pop(m.pk, None)
        amount = row["amount"] if row else 0
        item = {"member": m, "amount": amount, "row": row}
        if m.employment_type == EmploymentType.CONTRACTOR:
            deduct = 0 if m.pk in no_deduct else TRANSPORT_DEDUCTION
            item["deduct"] = deduct
            item["net"] = max(amount - deduct, 0)
            item["short"] = 0 < amount < deduct
            contractors.append(item)
        else:
            item["net"] = amount
            if amount:
                interns.append(item)
    # 正社員の交通費は差し引きなしで全額（明細は作らず、正社員の給与の画面の合計に入る）
    employees = [{"member": row["member"], "amount": row["amount"], "net": row["amount"], "row": row}
                 for row in tr_by.values() if row["member"].employment_type == EmploymentType.EMPLOYEE]
    tr_unknown = [row for row in _person_rows(tr_recs) if not row["member"]]

    other_recs = _month_expense_records(month, exclude_codes={"gasoline", "transport"})
    other_rows = _person_rows(other_recs)

    def status(rows, has_any):
        if not has_any:
            return "empty"
        if any(r["state"] == "attn" for r in rows):
            return "attn"
        if any(r["open"] for r in rows):
            return "open"
        return "ok"

    gas = {"rows": gas_rows, "total": sum(r["amount"] for r in gas_rows), "checks": checks, "unknown_cards": unknown_cards,
           "files": gas_files, "open": sum(r["open"] for r in gas_rows),
           "empty": [f for f in gas_files if f.status == "parsed" and not f.row_count],
           "processing": [f for f in processing if f.document_kind in ("gasoline", "unknown", "")],
           "errors": [f for f in errors if f.document_kind in ("gasoline", "unknown", "")]}
    gas["status"] = "processing" if gas["processing"] else status(gas_rows, bool(gas_rows))
    tr = {"contractors": contractors, "interns": interns, "employees": employees, "unknown": tr_unknown, "files": [f for f in files if f.document_kind == "transport"],
          "open": sum(r["row"]["open"] for r in contractors + interns + employees if r["row"]) + sum(r["open"] for r in tr_unknown),
          "total": sum(r["amount"] for r in contractors + interns), "net_total": sum(r["net"] for r in contractors + interns),
          "processing": [f for f in processing if f.document_kind == "transport"],
          "needs": [f for f in files if f.status in ("needs_mapping", "needs_kind") and f.document_kind in ("transport", "unknown", "")],
          "empty": [f for f in files if f.document_kind == "transport" and f.status == "parsed" and not f.row_count],
          "errors": [f for f in errors if f.document_kind == "transport"]}
    tr_rows = [r["row"] for r in contractors + interns + employees if r["row"]] + tr_unknown
    tr["status"] = "processing" if tr["processing"] else status(tr_rows, bool(tr_rows))
    other = {"rows": other_rows, "total": sum(r["amount"] for r in other_rows), "open": sum(r["open"] for r in other_rows),
             "files": [f for f in files if f.document_kind == "other_expense" or (f.document_kind not in ("gasoline", "transport") and f.file)],
             "processing": [f for f in processing if f.document_kind == "other_expense"]}
    other["status"] = status(other_rows, bool(other_rows))
    return {"gas": gas, "tr": tr, "other": other, "open_total": gas["open"] + tr["open"] + other["open"]}


@payroll_view
@require_POST
def receipts_upload(request):
    """その他の経費：人と項目を選んでから、レシートの写真を何枚でも取り込む。"""
    from apps.expenses import receipts
    from apps.expenses.models import ExpenseCategory

    month = month_from_request(request)
    member = Member.objects.filter(pk=request.POST.get("member") or 0).first()
    category = ExpenseCategory.objects.filter(pk=request.POST.get("category") or 0).first()
    files = request.FILES.getlist("files")
    if not member or not category or not files:
        messages.error(request, "人・項目・レシートの写真を選んでください。")
    else:
        added, skipped = receipts.add_receipts(files, member=member, category=category, month=month, user=request.user)
        if added:
            messages.success(request, f"{member.name}さんのレシートを {added}枚 読み取っています（1枚ずつ順番に）。")
        for x in skipped[:5]:
            messages.warning(request, f"取り込みませんでした：{x}")
    return redirect(f"/payroll/?month={month:%Y-%m}&step=2#other")


@payroll_view
@require_POST
def expenses_approve_all(request):
    """給与の画面から、ガソリン代・交通費・その他の確認待ちをまとめて承認する。"""
    from apps.expenses import importer

    month = month_from_request(request)
    group = request.POST.get("group")
    if group == "gasoline":
        recs = _month_expense_records(month, codes={"gasoline"})
    elif group == "transport":
        recs = _month_expense_records(month, codes={"transport"})
    else:
        recs = _month_expense_records(month, exclude_codes={"gasoline", "transport"})
    recs = [r for r in recs if r.status in OPEN_EXPENSE]
    with transaction.atomic():
        ok, skipped = importer.approve(recs, user=request.user, confirm_soft_issues=True)
    if ok:
        calc.refresh_for_expenses(month, user=request.user)
        messages.success(request, f"{ok}件を承認しました。給与に入れて計算し直しました。")
    for msg in skipped[:5]:
        messages.warning(request, f"承認できませんでした：{msg}（「名前・金額を直す」から直してください）")
    return redirect(f"/payroll/?month={month:%Y-%m}&step=2")



GROUP_LABELS = {"transport": "交通費", "gasoline": "ガソリン代", "other": "その他の経費"}


def _group_records(month, group):
    if group in ("transport", "gasoline"):
        return _month_expense_records(month, codes={group})
    return _month_expense_records(month, exclude_codes={"gasoline", "transport"})


def _fix_changed(r, post, by_id) -> bool:
    """「名前・金額を直す」でこの行に変更があるか（確定の取り消しが必要か判断する）。"""
    if post.get(f"delete_{r.pk}") or post.get(f"exclude_{r.pk}"):
        return True
    raw = (post.get(f"amount_{r.pk}") or "").replace(",", "").replace("円", "").strip()
    amount = _int_or_none(raw) if raw else None
    mid = post.get(f"member_{r.pk}")
    member = by_id.get(int(mid)) if mid and mid.isdigit() else None
    return (amount is not None and amount != r.effective_amount) or (member is not None and member != r.effective_member)


@payroll_view
def expenses_fix(request):
    """名前と金額を手で直すための画面（給与の画面の「金額・名前を直す」）。"""
    from django.utils import timezone

    from apps.expenses import importer
    from apps.expenses.models import ExpenseCategory, SourceFile

    month = month_from_request(request)
    group = request.GET.get("group") or request.POST.get("group") or "transport"
    if group not in GROUP_LABELS:
        group = "transport"
    back = f"/payroll/?month={month:%Y-%m}&step=2#{'gas' if group == 'gasoline' else group}"
    recs = _group_records(month, group)
    members = list(Member.objects.order_by("status", "display_order", "id"))  # 退職した人も選べる
    by_id = {m.pk: m for m in members}

    if request.method == "POST":
        changed, errors, reopened = 0, [], set()
        touched = {r.effective_member.pk for r in recs if r.effective_member}  # 名前を付け替えた時は前の人も計算し直す
        with transaction.atomic():
            for r in recs:
                if f"amount_{r.pk}" not in request.POST:
                    continue
                label = r.name_text or (f"カード {r.card_code}" if r.card_code else f"{r.row_number}行目")
                want_excluded = bool(request.POST.get(f"exclude_{r.pk}"))
                try:
                    if r.status == "reflected" and _fix_changed(r, request.POST, by_id):
                        # 確定した給与に入っている行を直す時は、その人の確定を取り消してから直す（もう一度確定してもらう）
                        st = r.reflected_statement
                        if st and st.is_confirmed:
                            calc.reopen(st, user=request.user, reason="経費の名前・金額を直すため取り消し")
                            reopened.add(st.member.name)
                        r.refresh_from_db()
                    if request.POST.get(f"delete_{r.pk}"):
                        # 間違えて取り込んだ行を消す
                        if r.status == "reflected":
                            raise ValueError("確定済みの給与に入っているため消せません（給与の確定を取り消してから）")
                        sf = r.source_file
                        audit.log("expenses.record_delete", target=r, before={"対象者": str(r.effective_member or r.name_text),
                                                                              "金額": r.effective_amount, "状態": r.get_status_display()},
                                  user=request.user, reason="給与の画面で削除（間違えて取り込んだ）")
                        r.issues.all().delete()
                        r.delete()
                        if sf and not sf.records.exists():
                            sf.issues.all().delete()
                            sf.delete()
                        changed += 1
                        continue
                    if want_excluded and r.status != "excluded":
                        importer.exclude([r], user=request.user, reason="給与の画面で対象外にした")
                        changed += 1
                        continue
                    if want_excluded:
                        continue
                    mid = request.POST.get(f"member_{r.pk}")
                    member = by_id.get(int(mid)) if mid and mid.isdigit() else None
                    amount = _int_or_none(request.POST.get(f"amount_{r.pk}", "").replace(",", "").replace("円", ""))
                    if amount is None:
                        errors.append(f"{label}: 金額を数字で入れてください")
                        continue
                    new_member = member if member and member != r.effective_member else None
                    new_amount = amount if amount != r.effective_amount else None
                    if new_member is None and new_amount is None and r.status != "excluded":
                        continue
                    if r.status == "excluded" and new_member is None and new_amount is None:
                        new_amount = amount  # 対象外を戻す
                    importer.update_record(r, user=request.user, reason="給与の画面で修正", member=new_member, amount=new_amount,
                                           save_alias=bool(new_member) and bool(request.POST.get(f"alias_{r.pk}")))
                    changed += 1
                except (ValueError, importer.RecordLocked) as e:
                    errors.append(f"{label}: {e}")
            # 資料にない人を追加
            add_mid, add_amt = request.POST.get("add_member"), _int_or_none(request.POST.get("add_amount", "").replace(",", ""))
            if add_mid and add_mid.isdigit() and add_amt:
                cat = ExpenseCategory.objects.filter(code=group).first() if group != "other" else None
                sf = next((x.source_file for x in recs), None)
                if sf is None:
                    sf = SourceFile.objects.create(original_name=f"{GROUP_LABELS[group]}（手入力）", sha256=__import__("hashlib").sha256(f"manual-{group}-{month}-{timezone.now().isoformat()}".encode()).hexdigest(),
                                                   file_format=SourceFile.Format.MANUAL, document_kind=group if group != "other" else "unknown",
                                                   target_month=month, status=SourceFile.Status.PARSED, uploaded_by=request.user)
                if cat is None:
                    cat = ExpenseCategory.objects.filter(is_active=True).exclude(code__in=["gasoline", "transport"]).first()
                try:
                    importer.add_manual_record(sf, user=request.user, member=by_id[int(add_mid)], category=cat, amount=add_amt,
                                               description=f"{GROUP_LABELS[group]}（手入力）", target_month=month,
                                               reason="給与の画面で追加")
                    changed += 1
                except (ValueError, KeyError, importer.RecordLocked) as e:
                    errors.append(f"追加: {e}")
            if request.POST.get("then") != "approve":
                # その他の経費は自分で入れたものなので、保存したらそのまま給与に入れる
                importer.auto_approve_added([r for r in _group_records(month, group)], user=request.user)
            if request.POST.get("then") == "approve" and not errors:
                # 誰の分か決まっていない行（対象外にしなかった行）は承認せずに残す
                fresh = [r for r in _group_records(month, group) if r.status in OPEN_EXPENSE]
                ok, skipped = importer.approve([r for r in fresh if r.effective_member], user=request.user, confirm_soft_issues=True)
                left = [importer.record_label(r) for r in fresh if not r.effective_member]
                if left:
                    errors.append(f"誰の分か選ばれていないため承認していません：{'、'.join(left)}（選ぶか「給与に入れない」にしてください）")
                if ok:
                    messages.success(request, f"{ok}件を承認しました。")
                for msg in skipped[:5]:
                    errors.append(f"承認できませんでした：{msg}")
        if reopened:
            messages.warning(request, f"確定していた {'、'.join(sorted(reopened))} さんの確定を取り消して直しました。もう一度確定してください。")
        if changed:
            calc.refresh_for_expenses(month, user=request.user, member_ids=touched)
            calc.refresh_for_expenses(month, user=request.user)
            messages.success(request, f"{changed}件を保存しました。")
        for e in errors[:10]:
            messages.error(request, e)
        if errors:
            return redirect(f"/payroll/expenses/fix/?month={month:%Y-%m}&group={group}")
        return redirect(back)

    rows = []
    for r in recs:
        issues = [i.message for i in r.issues.all() if not i.resolved]
        m = r.effective_member
        rows.append({"r": r, "member": m, "issues": issues, "excluded": r.status == "excluded",
                     "approved": r.status in ("approved", "reflected"),
                     "attn": (m is None and r.status != "excluded") or bool(issues)})
    rows.sort(key=lambda x: (not x["attn"], x["excluded"]))
    return render(request, "payroll/expenses_fix.html", {
        **month_context(month), "group": group, "label": GROUP_LABELS[group], "rows": rows, "members": members,
        "back": back, "attn_count": sum(1 for x in rows if x["attn"]),
    })



def _monthly_items(member, month):
    """この人に毎月入る固定額の項目（コンサル代など）。"""
    out = []
    for item in PayrollItemDefinition.objects.filter(is_active=True, scope=PayrollItemDefinition.Scope.MEMBER,
                                                     method=PayrollItemDefinition.Method.FIXED, members=member):
        if item.applies_to(member, month):
            out.append(item)
    return out


def _member_products(st):
    """この人の明細に関係する商材（個人専用＋全員共通）と、今入っている件数。"""
    personal, common = _product_members(st.month)
    products = list(personal.get(st.member_id, [])) + [p for p in common if p not in personal.get(st.member_id, [])]
    counts = {c.product_id: c.count for c in SalesCount.objects.filter(member=st.member, month=st.month,
                                                                       kind=SalesCount.Kind.CONFIRMED, product__in=products)}
    return [{"p": p, "count": counts.get(p.pk), "personal": p in personal.get(st.member_id, [])} for p in products]



STATEMENT_CHECKS = (
    ("leader", "リーダー手当が入っているか"),
    ("gas", "プロパン・都市ガスなどが入っているか"),
    ("deduct", "ほかに引くもの（控除）はないか"),
)


def checks_for(st):
    """その人に必要な確認チェック。リーダー手当はチームのリーダー（リーダー手当がある人）だけ。"""
    is_leader = st.member.led_teams.filter(is_active=True).exists()
    return [(k, label) for k, label in STATEMENT_CHECKS if k != "leader" or is_leader]


def statement_check_items(st):
    """1人ずつ確認の「確認チェック」。今の明細の中身をヒントとして出す。"""
    lines = list(st.lines.all())
    yen = lambda v: f"{v:,}円"
    leader = [l for l in lines if l.code in ("team_bonus", "intern_leader")]
    gas = [l for l in lines if (l.code or "").startswith("product_")]
    ded = [l for l in lines if l.kind == "deduction" and l.amount]
    hints = {
        "leader": "・".join(f"{l.name} {yen(l.amount or 0)}" for l in leader) or "この月は入っていません",
        "gas": "・".join(f"{l.name} {l.detail or ''} {yen(l.amount or 0)}".replace("  ", " ") for l in gas) or "件数は入っていません",
        "deduct": "・".join(f"{l.name} {yen(l.amount or 0)}" for l in ded) or "引くものはありません",
    }
    checks = st.checks or {}
    return [{"key": k, "label": label, "hint": hints[k], "checked": bool(checks.get(k))} for k, label in checks_for(st)]


def _why_zero(st, open_count, late=0):
    """支給額が0円以下の時、なぜそうなったかを短く出す（決まり通りか、承認待ちか、確定した後に入れたか）。"""
    if late:
        return f"確定した後に経費 {late:,}円 が入りました（確定を取り消すと入ります）"
    if open_count:
        return f"確認待ちの経費 {open_count}件（② 経費で承認すると入ります）"
    if st.net_amount is None or st.net_amount > 0:
        return ""
    lines = {l.code: l for l in st.lines.all()}
    tr = lines.get("transport_contractor")
    if tr and not tr.amount and tr.detail:
        return f"交通費 {tr.detail}＝0円（35,000円以下）"
    if not any(l.amount for l in lines.values() if l.kind == "earning"):
        return "支給する項目がありません（件数・経費が入っていません）"
    return "差し引きが支給より多いため0円以下"


def confirm_checks(st):
    """確定する前のチェック。(止める理由, 確認が必要な注意) を返す。"""
    from django.db.models import Q

    from apps.expenses.models import ExpenseRecord

    blocks, cautions = [], []
    open_recs = (ExpenseRecord.objects.filter(status__in=OPEN_EXPENSE)
                 .filter(Q(target_month=st.month) | Q(target_month__isnull=True, auto_target_month=st.month))
                 .filter(Q(member=st.member) | Q(member__isnull=True, auto_member=st.member)).count())
    if open_recs:
        blocks.append(f"承認していない経費が {open_recs}件 あります（給与の画面の「経費」で承認か対象外に）。")
    need = checks_for(st)
    left = [label for k, label in need if not (st.checks or {}).get(k)]
    if left:
        blocks.append(f"確認チェックが終わっていません（{len(need) - len(left)}/{len(need)}）。")
    prev = (PayrollStatement.objects.filter(member=st.member, month=prev_month(st.month), status=S.CONFIRMED)
            .values_list("net_amount", flat=True).first())
    if prev and st.net_amount is not None and abs(st.net_amount - prev) > max(abs(prev) * 0.3, 30000):
        cautions.append(f"先月（{prev:,}円）から {st.net_amount - prev:+,}円 変わっています。")
    return blocks, cautions


@payroll_view
def review(request):
    """1人ずつ確認：明細のプレビュー＋その人の件数・当月の項目の修正＋確定。"""
    month = month_from_request(request)
    calc.refresh_month(month, user=request.user)
    sts = list(PayrollStatement.objects.filter(month=month).select_related("member")
               .order_by("member__display_order", "member_id"))
    if not sts:
        messages.info(request, "先に件数を取り込んでください。")
        return redirect(f"/payroll/?month={month:%Y-%m}")
    cur = None
    if request.GET.get("st", "").isdigit():
        cur = next((x for x in sts if x.pk == int(request.GET["st"])), None)
    if cur is None:
        cur = next((x for x in sts if not x.is_confirmed), sts[0])
    i = sts.index(cur)
    snap, draft = _snapshot_for(cur)
    from .pdf import slip_rows

    lines = {l.name: l for l in cur.lines.all()}
    rows = []
    for name, detail, amount in slip_rows(snap):
        l = lines.get(name)
        rows.append({"name": name, "detail": detail, "amount": amount, "line": l,
                     "editable": bool(l) and not cur.is_confirmed and not l.is_adhoc,
                     "adhoc": bool(l) and l.is_adhoc})
    errors = [m["text"] for m in (cur.calc_messages or []) if m.get("level") == "error"]
    warns = [m["text"] for m in (cur.calc_messages or []) if m.get("level") == "warning"]
    products = _member_products(cur)
    inp = {i.key: i for i in cur.inputs.all()}
    base_inputs = []
    for key, label in ((PayrollInput.Key.PREV_ATTENDANCE_DAYS, f"{prev_month(month).month}月の出勤日数"),
                       (PayrollInput.Key.PREV_ACQUIRED_COUNT, f"{prev_month(month).month}月の獲得件数"),
                       (PayrollInput.Key.CONFIRMED_COUNT, f"{month.month}月の入金確定件数")):
        if key == PayrollInput.Key.CONFIRMED_COUNT and calc.is_product_member(cur.member):
            continue  # 商品別の人は下の「商品別の件数」で入れる
        bi = inp.get(key)
        v = bi.value if bi else None
        base_inputs.append({"key": key, "label": label, "value": "" if v is None else f"{v.normalize():f}",
                            "overridden": bool(bi and bi.override_value is not None),
                            "auto": None if not bi or bi.auto_value is None else f"{bi.auto_value.normalize():f}"})
    unit_inp = inp.get(PayrollInput.Key.UNIT_PRICE)
    return render(request, "payroll/review.html", {
        # 商品別の人は全部の商品、それ以外の人は件数が入っている商品（都市ガスなど）だけ出す。ほかは「追加」から
        "shown_products": [x for x in products if x["personal"] or calc.is_product_member(cur.member) or x["count"] is not None],
        "addable_products": [x for x in products if not (x["personal"] or calc.is_product_member(cur.member) or x["count"] is not None)],
        "share_files": [(reverse("payroll:statement_pdf", args=[cur.pk]) + "?download=1",
                         slip_filename(cur) if cur.is_confirmed else slip_filename(cur).replace(".pdf", "_確認用.pdf"))],
        "monthly_items": _monthly_items(cur.member, month),
        "check_items": statement_check_items(cur),
        "base_inputs": base_inputs, "unit_price": unit_inp.value if unit_inp else None,
        "unit_auto": unit_inp.auto_value if unit_inp else None,
        "unit_override": unit_inp.override_value if unit_inp else None,
        "blocks": confirm_checks(cur)[0] if not cur.is_confirmed else [], "cautions": confirm_checks(cur)[1] if not cur.is_confirmed else [],
        # 入力欄はふだん閉じておき、足りない数字がある時だけ開く
        "open_base": any(("前月" in e or "入金確定件数" in e or "単価" in e) for e in errors),
        "open_products": any("商品別" in e for e in errors),
        **month_context(month), "sts": sts, "st": cur, "i": i, "prev": sts[i - 1] if i > 0 else None,
        "next": sts[i + 1] if i + 1 < len(sts) else None, "snap": snap, "draft": draft, "rows": rows,
        "pay_date": date.fromisoformat(snap["payment_date"]),
        "expense_only": __import__("apps.payroll.pdf", fromlist=["is_expense_only"]).is_expense_only(snap["lines"]),
        "total": sum(r["amount"] for r in rows), "errors": errors, "warns": warns, "products": products,
        "is_product_member": calc.is_product_member(cur.member),
        "kind_choices": PayrollItemDefinition.Kind.choices, "confirmed_count": sum(1 for x in sts if x.is_confirmed),
    })


@payroll_view
@require_POST
def review_action(request, pk):
    st = get_object_or_404(PayrollStatement.objects.select_related("member"), pk=pk)
    p, user = request.POST, request.user
    action = p.get("action")
    go = f"/payroll/review/?month={st.month:%Y-%m}&st={st.pk}"
    try:
        with transaction.atomic():
            if st.is_confirmed and action not in ("reopen", "checks"):
                raise ImmutableAfterConfirmError("確定済みです。直す時は「確定を取り消す」を押してください。")
            if action == "products":
                changed = []
                for x in _member_products(st):
                    raw = p.get(f"count_{x['p'].pk}", "").strip()
                    value = _int_or_none(raw) if raw else None
                    if value == x["count"]:
                        continue
                    row = SalesCount.objects.filter(member=st.member, month=st.month, kind=SalesCount.Kind.CONFIRMED, product=x["p"]).first()
                    if value is None:
                        if row:
                            row.delete()
                    elif row:
                        row.count, row.updated_by = value, user
                        row.save()
                    else:
                        SalesCount.objects.update_or_create(member=st.member, month=st.month, kind=SalesCount.Kind.CONFIRMED,
                                                            product=x["p"], defaults={"count": value, "updated_by": user})
                    audit.log("payroll.sales_count", target=st.member, before={"count": x["count"]},
                              after={"month": st.month, "kind": f"入金確定件数（{x['p'].name}）", "count": value}, user=user)
                    changed.append(x["p"].name)
                calc.calculate(st, user=user, log=False)
                messages.success(request, f"{'・'.join(changed)}の件数を保存して計算し直しました。" if changed else "計算し直しました。")
            elif action == "base":
                # 計算のもとの数字：獲得件数・入金確定件数は件数のデータとして保存、出勤日数はこの明細だけの修正
                pm = prev_month(st.month)
                for key, kind, target in ((PayrollInput.Key.PREV_ACQUIRED_COUNT, SalesCount.Kind.ACQUIRED, pm),
                                          (PayrollInput.Key.CONFIRMED_COUNT, SalesCount.Kind.CONFIRMED, st.month)):
                    if key not in p:
                        continue
                    raw = p.get(key, "").strip()
                    value = _int_or_none(raw) if raw else None
                    if raw and value is None:
                        raise ValueError("件数は数字で入れてください。")
                    row = SalesCount.objects.filter(member=st.member, month=target, kind=kind, product__isnull=True).first()
                    before = row.count if row else None
                    if before == value:
                        continue
                    if value is None:
                        if row:
                            row.delete()
                    elif row:
                        row.count, row.source, row.updated_by = value, SalesCount.Source.MANUAL, user
                        row.save()
                    else:
                        SalesCount.objects.update_or_create(member=st.member, month=target, kind=kind, product=None,
                                                            defaults={"count": value, "source": SalesCount.Source.MANUAL, "updated_by": user})
                    audit.log("payroll.sales_count", target=st.member, before={"count": before},
                              after={"month": target, "kind": SalesCount.Kind(kind).label, "count": value}, user=user)
                key = PayrollInput.Key.PREV_ATTENDANCE_DAYS
                if key in p:
                    raw = p.get(key, "").strip()
                    cur_inp = st.inputs.filter(key=key).first()
                    auto = cur_inp.auto_value if cur_inp else None
                    value = _dec_or_none(raw) if raw else None
                    if raw and value is None:
                        raise ValueError("出勤日数は数字で入れてください。")
                    new_override = None if value is None or value == auto else value
                    if (cur_inp.override_value if cur_inp else None) != new_override:
                        calc.set_input_override(st, key, new_override, reason="1人ずつ確認で入力" if new_override is not None else "", user=user)
                # 単価：空欄なら単価表の自動単価。数字を入れたらこの月だけその単価（出勤日数・獲得件数はそのまま）
                key = PayrollInput.Key.UNIT_PRICE
                if key in p:
                    raw = p.get(key, "").replace(",", "").replace("円", "").strip()
                    value = _int_or_none(raw) if raw else None
                    if raw and (value is None or value < 0):
                        raise ValueError("単価は数字で入れてください。")
                    cur_inp = st.inputs.filter(key=key).first()
                    auto = cur_inp.auto_value if cur_inp else None
                    new_override = None if value is None or (auto is not None and value == auto) else value
                    if (cur_inp.override_value if cur_inp else None) != new_override:
                        calc.set_input_override(st, key, new_override, user=user,
                                                reason="この月の事情で単価を手入力" if new_override is not None else "")
                st.refresh_from_db()
                calc.calculate(st, user=user, log=False)
                messages.success(request, "保存して計算し直しました。")
            elif action == "line":
                line = get_object_or_404(PayrollLine, pk=p.get("line_id"), statement=st)
                amount = _int_or_none(p.get("amount", "").replace(",", ""))
                if amount is None:
                    raise ValueError("金額を数字で入れてください。")
                calc.set_line_override(line, amount if amount != line.auto_amount else None,
                                       reason=p.get("reason", "").strip() or "1人ずつ確認で修正", user=user)
                messages.success(request, f"{line.name}を{amount:,}円にしました。")
            elif action == "dismiss":
                text = p.get("text", "")[:500]
                checks = dict(st.checks or {})
                checks["_dismissed"] = sorted(set(checks.get("_dismissed") or []) | {text})
                PayrollStatement.objects.filter(pk=st.pk).update(checks=checks)
                st.refresh_from_db()
                audit.log("payroll.dismiss_message", target=st, after={"注意": text}, user=user)
                calc.calculate(st, user=user, log=False)
                messages.success(request, "対応済みにしました。この表示はもう出ません。")
            elif action == "checks":
                checks = {k: True for k, _ in STATEMENT_CHECKS if p.get(f"chk_{k}")}
                if (st.checks or {}).get("_dismissed"):
                    checks["_dismissed"] = st.checks["_dismissed"]
                PayrollStatement.objects.filter(pk=st.pk).update(checks=checks)  # 確定後でも記録できるよう直接保存
                if request.headers.get("x-requested-with") == "fetch":
                    from django.http import JsonResponse

                    return JsonResponse({"ok": True, "done": sum(1 for k, _ in checks_for(st) if checks.get(k)), "total": len(checks_for(st))})
                messages.success(request, "確認チェックを保存しました。")
            elif action == "adhoc_add" and p.get("monthly"):
                # 毎月入れる項目（例：コンサル代）：この人専用の固定額の項目にして、この月から毎月自動で入れる
                amount = _int_or_none(p.get("amount", "").replace(",", ""))
                name = p.get("name", "").strip()
                if amount is None or amount < 0 or not name:
                    raise ValueError("項目名と金額を入れてください。")
                kind = p.get("kind") if p.get("kind") in ("earning", "deduction") else "earning"
                import secrets

                item = PayrollItemDefinition.objects.create(
                    code=f"monthly_{st.member_id}_{secrets.token_hex(3)}", name=name[:100], kind=kind,
                    method=PayrollItemDefinition.Method.FIXED, default_amount=amount, scope=PayrollItemDefinition.Scope.MEMBER,
                    effective_from=st.month, display_order=25 if kind == "earning" else 70, params={"monthly_for_member": True})
                item.members.set([st.member])
                audit.log("payroll.monthly_item_add", target=st.member, after={"項目": name, "金額": amount, "開始": st.month}, user=user)
                calc.calculate(st, user=user, log=False)
                messages.success(request, f"「{name}」を{st.month.month}月から毎月入れるようにしました。")
            elif action in ("monthly_update", "monthly_stop"):
                item = get_object_or_404(PayrollItemDefinition, pk=p.get("item_id"), members=st.member, scope=PayrollItemDefinition.Scope.MEMBER)
                if action == "monthly_update":
                    amount = _int_or_none(p.get("amount", "").replace(",", ""))
                    if amount is None or amount < 0:
                        raise ValueError("金額を数字で入れてください。")
                    before = item.default_amount
                    item.default_amount = amount
                    item.save(update_fields=["default_amount"])
                    audit.log("payroll.monthly_item_update", target=st.member, before={"項目": item.name, "金額": before},
                              after={"金額": amount}, user=user)
                    messages.success(request, f"「{item.name}」を毎月 {amount:,}円にしました（確定前の月に反映）。")
                else:
                    item.effective_to = prev_month(st.month)  # この月から入れない（前の月までの記録は残す）
                    item.save(update_fields=["effective_to"])
                    audit.log("payroll.monthly_item_stop", target=st.member, after={"項目": item.name, "最後の月": item.effective_to},
                              user=user)
                    messages.success(request, f"「{item.name}」は{st.month.month}月から入れません。")
                calc.refresh_month(st.month, user=user)
            elif action == "adhoc_add":
                amount = _int_or_none(p.get("amount", "").replace(",", ""))
                if amount is None or not p.get("name", "").strip():
                    raise ValueError("項目名と金額を入れてください。")
                calc.add_adhoc_line(st, name=p.get("name", "").strip(), kind=p.get("kind") or "earning", amount=amount,
                                    detail=p.get("detail", "").strip(), reason="1人ずつ確認で追加", user=user)
                messages.success(request, f"「{p.get('name').strip()}」を追加しました。")
            elif action == "adhoc_remove":
                line = get_object_or_404(PayrollLine, pk=p.get("line_id"), statement=st)
                calc.remove_adhoc_line(line, user=user, reason="1人ずつ確認で削除")
                messages.success(request, "項目を削除しました。")
            elif action == "recalc":
                calc.calculate(st, user=user, log=False)
                messages.success(request, "計算し直しました。")
            elif action == "confirm":
                blocks, cautions = confirm_checks(st)
                if blocks:
                    raise ValueError("確定できません：" + " ".join(blocks))
                if cautions and not p.get("ack"):
                    raise ValueError("先月と大きく違うので、内容を確かめて「確認した」にチェックしてから確定してください。")
                calc.confirm(st, user=user)
                nxt = (PayrollStatement.objects.filter(month=st.month).exclude(status=S.CONFIRMED)
                       .order_by("member__display_order", "member_id").first())
                messages.success(request, f"{st.member.name}さんを確定しました。")
                if nxt:
                    go = f"/payroll/review/?month={st.month:%Y-%m}&st={nxt.pk}"
                else:
                    messages.success(request, "全員の確定が終わりました。明細PDFをダウンロードできます。")
                    go = f"/payroll/?month={st.month:%Y-%m}&step=5"
            elif action == "reopen":
                calc.reopen(st, user=user, reason=p.get("reason", "").strip() or "1人ずつ確認で取り消し")
                messages.success(request, "確定を取り消しました。")
            else:
                raise ValueError("不明な操作です。")
    except ImmutableAfterConfirmError as e:
        messages.error(request, str(e))
    except (ValueError, KeyError) as e:
        messages.error(request, str(e) or "入力内容が正しくありません。")
    return redirect(go)



@payroll_view
def payroll_settings(request):
    fee = PayrollItemDefinition.objects.filter(code="app_fee").first()
    return render(request, "payroll/settings.html", {
        "fee": fee, "fee_until": (fee.params or {}).get("only_members_until") if fee else None,
    })


@payroll_view
def transport_settings(request):
    """交通費から35,000円を引かない人（個人事業主）を選ぶ。"""
    item = get_object_or_404(PayrollItemDefinition, code="transport_contractor")
    contractors = list(Member.objects.filter(status=Member.Status.ACTIVE, employment_type=EmploymentType.CONTRACTOR)
                       .order_by("display_order", "id"))
    current = set((item.params or {}).get("no_subtract_members") or [])
    if request.method == "POST":
        chosen = [m for m in contractors if request.POST.get(f"m_{m.pk}")]
        keep = [pk for pk in current if pk not in {m.pk for m in contractors}]  # 退職した人の設定は残す
        params = dict(item.params or {})
        params["no_subtract_members"] = sorted(keep + [m.pk for m in chosen])
        with transaction.atomic():
            before = "・".join(m.name for m in contractors if m.pk in current)
            item.params = params
            item.save(update_fields=["params"])
            audit.log("payroll.transport_no_subtract", target_type="payroll.PayrollItemDefinition", target_id=str(item.pk),
                      target_repr=item.name, before={"引かない人": before}, after={"引かない人": "・".join(m.name for m in chosen)},
                      user=request.user)
            n = 0
            for st in PayrollStatement.objects.filter(employment_type=EmploymentType.CONTRACTOR).exclude(status=S.CONFIRMED):
                calc.calculate(st, user=request.user, log=False)
                n += 1
        messages.success(request, f"保存しました（未確定の給与 {n}人分を計算し直しました）。")
        return redirect("payroll:settings")
    return render(request, "payroll/transport_settings.html", {"contractors": contractors, "chosen": current})


@payroll_view
def app_fee_settings(request):
    """アプリ手数料：「この月まで」は選んだ人だけにかける（それ以降は個人事業主全員）。"""
    fee = get_object_or_404(PayrollItemDefinition, code="app_fee")
    until = (fee.params or {}).get("only_members_until")
    contractors = list(Member.objects.filter(status=Member.Status.ACTIVE, employment_type=EmploymentType.CONTRACTOR)
                       .order_by("display_order", "id"))
    if request.method == "POST":
        chosen = [m for m in contractors if request.POST.get(f"m_{m.pk}")]
        before = sorted(fee.members.values_list("name", flat=True))
        with transaction.atomic():
            fee.members.set(chosen)
            audit.log("payroll.app_fee_members", target_type="payroll.PayrollItemDefinition", target_id=str(fee.pk),
                      target_repr=fee.name, before={"対象者": "・".join(before)},
                      after={"対象者": "・".join(m.name for m in chosen), "期間": f"{until}まで"}, user=request.user)
            # 対象の月の未確定の給与を計算し直す
            n = 0
            if until:
                y, mo = map(int, until.split("-"))
                for st in PayrollStatement.objects.filter(month__lte=date(y, mo, 1)).exclude(status=S.CONFIRMED):
                    calc.calculate(st, user=request.user, log=False)
                    n += 1
        messages.success(request, f"保存しました（未確定の給与 {n}人分を計算し直しました）。")
        return redirect("payroll:settings")
    chosen = set(fee.members.values_list("pk", flat=True))
    return render(request, "payroll/app_fee.html", {"fee": fee, "until": until, "contractors": contractors, "chosen": chosen})


@payroll_view
def transfers(request):
    """振込一覧：確定した人の支払額と、振込済み・明細送付済みのチェック。"""
    from .models import StatementDelivery

    month = month_from_request(request)
    if request.method == "POST" and request.POST.get("action") == "bank":
        m = get_object_or_404(Member, pk=request.POST.get("member"))
        before = m.bank
        m.bank = request.POST.get("bank", "").strip()[:500]
        m.save(update_fields=["bank"])
        audit.log("members.bank", target=m, before={"振込先": "登録あり" if before else ""}, after={"振込先": "登録あり" if m.bank else ""},
                  user=request.user)
        messages.success(request, f"{m.name}さんの振込先を保存しました。")
        return redirect(f"/payroll/transfers/?month={month:%Y-%m}")
    sts = list(PayrollStatement.objects.filter(month=month, status=S.CONFIRMED).select_related("member")
               .order_by("member__display_order", "member_id"))
    deliveries = {d.statement_id: d for d in StatementDelivery.objects.filter(statement__in=sts)}
    if request.GET.get("format") == "csv":
        buf = io.StringIO()
        w = csv.writer(buf)
        w.writerow(["名前", "支払額", "振込済み", "明細送付済み"])
        for st in sts:
            d = deliveries.get(st.pk)
            w.writerow([st.member.name, st.net_amount or 0, "済" if d and d.paid_at else "", "済" if d and d.sent_at else ""])
        resp = HttpResponse("\ufeff" + buf.getvalue(), content_type="text/csv; charset=utf-8")
        from django.utils.http import content_disposition_header

        resp["Content-Disposition"] = content_disposition_header(True, f"{month.month}月分_振込一覧.csv")
        return resp
    rows = [{"st": st, "d": deliveries.get(st.pk)} for st in sts]
    total = sum(st.net_amount or 0 for st in sts)
    paid = [r for r in rows if r["d"] and r["d"].paid_at]
    unconfirmed = PayrollStatement.objects.filter(month=month).exclude(status=S.CONFIRMED).count()
    return render(request, "payroll/transfers.html", {
        **month_context(month), "rows": rows, "total": total, "paid_count": len(paid),
        "remaining": total - sum(r["st"].net_amount or 0 for r in paid),
        "sent_count": sum(1 for r in rows if r["d"] and r["d"].sent_at), "unconfirmed": unconfirmed,
    })


@payroll_view
@require_POST
def transfer_toggle(request):
    """振込済み・送付済みのチェックを付け外しする（画面はそのまま、結果だけ返す）。"""
    from django.http import JsonResponse
    from django.utils import timezone

    from .models import StatementDelivery

    st = get_object_or_404(PayrollStatement, pk=request.POST.get("st"), status=S.CONFIRMED)
    field = request.POST.get("field")
    if field not in ("paid", "sent"):
        return JsonResponse({"detail": "不明な操作です。"}, status=400)
    on = request.POST.get("on") == "1"
    d, _ = StatementDelivery.objects.get_or_create(statement=st)
    setattr(d, f"{field}_at", timezone.now() if on else None)
    setattr(d, f"{field}_by", request.user if on else None)
    d.save()
    audit.log(f"payroll.{field}_check", target=st, after={"振込済み" if field == "paid" else "明細送付済み": "済" if on else "取り消し"},
              user=request.user)
    return JsonResponse({"ok": True, "on": on, "at": timezone.localtime(getattr(d, f"{field}_at")).strftime("%-m/%-d %H:%M") if on else ""})


@payroll_view
def month_home(request):
    """今月の給与（4ステップ）: ①件数 ②経費 ③計算結果の確認 ④確定・明細。"""
    from apps.core.models import SiteSetting
    from apps.expenses.models import ExpenseCategory, ExpenseRecord, SourceFile

    month = month_from_request(request)
    pm = prev_month(month)
    from apps.expenses import importer as _imp

    # 自分で追加したその他の経費（確認待ちのまま残っているもの）は承認し、承認・追加された経費は開いた時に自動で計算に入れる
    _imp.auto_approve_added([r for r in _month_expense_records(month) if r.status in OPEN_EXPENSE],
                            user=request.user)
    calc.refresh_month(month, user=request.user)  # 件数・経費・勤怠が変わった人は自動で計算し直す
    members = list(calc.paid_members(month))  # その月に給与が出る人だけ（入りたてなど何もない人は出さない）
    acq = set(SalesCount.objects.filter(month=pm, kind="acquired", member__in=members).values_list("member", flat=True))
    conf = set(SalesCount.objects.filter(month=month, kind="confirmed", count__gt=0, member__in=members).values_list("member", flat=True))
    unit_manual = set(PayrollInput.objects.filter(statement__month=month, key=PayrollInput.Key.UNIT_PRICE, override_value__isnull=False)
                      .values_list("statement__member_id", flat=True))
    need_acq = [m for m in members if m.pk in conf and m.pk not in acq and m.pk not in unit_manual
                and m.employment_type != EmploymentType.AGENCY]  # 代理店は単価の判定をしない  # 単価を出すのに獲得件数が必要
    no_pay = [m for m in calc.payroll_members(month) if m.pk not in {x.pk for x in members}]  # メンバーだが今月は給与なし
    sts = list(PayrollStatement.objects.filter(month=month).select_related("member").prefetch_related("lines", "inputs")
               .order_by("member__display_order", "member_id"))
    prev_net = dict(PayrollStatement.objects.filter(month=pm, status=S.CONFIRMED).values_list("member_id", "net_amount"))
    open_by_member, late_by_member = {}, {}
    for r in _month_expense_records(month):
        if r.status in OPEN_EXPENSE and r.effective_member:
            open_by_member[r.effective_member.pk] = open_by_member.get(r.effective_member.pk, 0) + 1
        if r.status == "approved" and r.effective_member:  # 承認済みだが、まだどの確定明細にも入っていない
            late_by_member[r.effective_member.pk] = late_by_member.get(r.effective_member.pk, 0) + (r.effective_amount or 0)
    rows = []
    for st in sts:
        lines = {l.code: l.amount for l in st.lines.all()}
        inputs = {i.key: i.value for i in st.inputs.all()}
        notes = [m["text"] for m in (st.calc_messages or []) if m.get("level") == "error"]
        warns = [m["text"] for m in (st.calc_messages or []) if m.get("level") == "warning"]
        pn = prev_net.get(st.member_id)
        if pn and st.net_amount is not None and abs(st.net_amount - pn) > max(abs(pn) * 0.3, 30000):
            warns.append(f"先月（{pn:,}円）から大きく変わっています")
        commission = lines.get("sales_commission", 0) + sum(v for k, v in lines.items() if k.startswith("product_"))
        slip = []
        from .pdf import EXPENSE_CODES, is_expense_only

        ordered = sorted(st.lines.all(), key=lambda x: (x.display_order, x.pk))
        expense_only = is_expense_only([{"amount": l.amount, "code": l.code, "show_on_slip": l.show_on_slip} for l in ordered])
        for l in ordered:
            amt = l.amount or 0
            if not l.show_on_slip or (amt == 0 and (expense_only or not l.always_show)):
                continue
            slip.append({"name": l.name, "detail": l.detail, "amount": amt if l.kind == "earning" else -amt,
                         "missing": l.amount is None, "deduction": l.kind != "earning"})
        slip.sort(key=lambda x: x["deduction"])
        rows.append({"st": st, "slip": slip, "unit": inputs.get("unit_price"), "conf": inputs.get("confirmed_count"),
                     "commission": commission, "transport": lines.get("transport_contractor", lines.get("transport_intern", 0)),
                     "gas": lines.get("gasoline", 0), "errors": notes, "warns": warns,
                     "chk_done": len([k for k, _ in checks_for(st) if (st.checks or {}).get(k)]), "chk_total": len(checks_for(st)),
                     "late": late_by_member.get(st.member_id, 0) if st.is_confirmed else 0,
                     "why_zero": _why_zero(st, open_by_member.get(st.member_id, 0),
                                           late_by_member.get(st.member_id, 0) if st.is_confirmed else 0)})
    # 経費は給与の画面から扱う（給与のパスワードで守られている）
    exp = _expense_panels(month, members)
    open_recs = exp["open_total"]
    errors = sum(1 for r in rows if r["errors"])
    confirmable = [st for st in sts if st.status in (S.CALCULATED, S.REVIEW) and not st.blocking_errors]
    contractors = [st for st in sts if st.employment_type == "contractor"]
    # 次にやること（上から順に、まだ終わっていない最初の1つだけを出す）
    from . import staff as staff_svc
    from .models import StatementDelivery

    q = f"?month={month:%Y-%m}"
    step1 = bool(conf) and not need_acq  # 人数がそろわなくてよい。件数がある人の獲得件数が入っていれば次へ
    n_conf = sum(1 for st in sts if st.is_confirmed)
    pay_sts = [st for st in sts if st.is_confirmed and (st.net_amount or 0) > 0]
    n_paid = StatementDelivery.objects.filter(statement__in=pay_sts, paid_at__isnull=False).count()
    staff_unsaved = sum(1 for r in staff_svc.staff_rows(month) if not r["saved"])
    exp_busy = bool(exp["open_total"] or exp["tr"]["processing"] or exp["gas"]["processing"] or exp["other"]["processing"])
    # まとめて確定できる人（入力不足・未承認の経費・先月と大きく違う、がない人）
    bulk = [st for st in sts if st.status in (S.CALCULATED, S.REVIEW) and not st.blocking_errors
            and not any(confirm_checks(st))]
    # 手順：①件数 ②経費 ③確認・確定 ④振込。終わった手順は閉じ、今の手順だけ開く
    pmonth = calc.ensure_month(month)
    all_conf = bool(sts) and n_conf == len(sts)
    # 1画面に1つの作業。①件数 ②経費 ③代表に確認 ④確定 ⑤送る・振込
    steps = [
        {"no": 1, "title": "件数", "done": step1},
        {"no": 2, "title": "経費", "done": not exp_busy},
        {"no": 3, "title": "代表に確認", "done": all_conf or bool(pmonth.review_sent_at)},
        {"no": 4, "title": "確定", "done": all_conf},
        {"no": 5, "title": "送る・振込", "done": all_conf and bool(pmonth.slips_sent_at) and n_paid == len(pay_sts) and not staff_unsaved},
    ]
    cur = next((x["no"] for x in steps if not x["done"]), 5)
    try:
        step = int(request.GET.get("step") or cur)
    except ValueError:
        step = cur
    step = min(max(step, 1), 5)
    nxt = None
    checklist = [
        ("全員分の給与データがある", bool(sts) and len(sts) >= len(members)),
        ("全員の計算が終わり、入力不足がない", bool(sts) and errors == 0 and all(st.status != S.NOT_CALCULATED for st in sts)),
        ("交通費から35,000円を引いた（個人事業主）", all("transport_contractor" in {l.code for l in st.lines.all()} for st in contractors)),
        ("アプリ手数料4,000円を引いた（個人事業主）", all("app_fee" in {l.code for l in st.lines.all()} for st in contractors)),
        ("ガソリン代・交通費の確認待ちがない", open_recs == 0),
    ]
    sent_ids = set(StatementDelivery.objects.filter(statement__in=sts, sent_at__isnull=False).values_list("statement_id", flat=True))
    return render(request, "payroll/month_home.html", {
        **month_context(month), "prev": pm, "members": members, "acq": len(acq), "conf": len(conf), "rows": rows,
        "exp": exp, "open_recs": open_recs, "errors": errors, "nxt": nxt, "steps": steps, "cur": cur, "step": step, "need_acq": need_acq, "no_pay": no_pay,
        "late_rows": [r for r in rows if r.get("late")],
        "sheet_confirmed": SiteSetting.get("counts_sheet_confirmed"), "cur_step": steps[step - 1], "next_step": steps[step] if step < 5 else None,
        "bulk": bulk, "rest": len(sts) - n_conf - len(bulk), "n_conf": n_conf, "pmonth": pmonth, "all_conf": all_conf,
        "pay_total": sum(st.net_amount or 0 for st in sts if (st.net_amount or 0) > 0),
        "n_paid": n_paid, "pay_count": len(pay_sts), "staff_unsaved": staff_unsaved,
        # 代表に送って確認してもらう用：全員分のPDF（確定前は「確認用」）。支給なしの人は除く
        "zip_all_url": reverse("payroll:month_pdf") + f"?month={month:%Y-%m}&all=1",
        "zip_confirmed_url": reverse("payroll:month_pdf") + f"?month={month:%Y-%m}",
        # 確定した明細だけ（1人1つのPDF）。LINEなどでまとめて送る用
        "person_files": [(st, [(reverse("payroll:statement_pdf", args=[st.pk]) + "?download=1",
                                slip_filename(st) if st.is_confirmed else slip_filename(st).replace(".pdf", "_確認用.pdf"))],
                          st.pk in sent_ids)
                         for st in sts if (st.net_amount or 0) > 0],
        "share_confirmed": [(reverse("payroll:statement_pdf", args=[st.pk]) + "?download=1", slip_filename(st))
                            for st in sts if st.is_confirmed and (st.net_amount or 0) > 0],
        "share_files": [(reverse("payroll:statement_pdf", args=[st.pk]) + "?download=1",
                         slip_filename(st) if st.is_confirmed else slip_filename(st).replace(".pdf", "_確認用.pdf"))
                        for st in sts if (st.net_amount or 0) > 0],
        "last_calc": max((st.calculated_at for st in sts if st.calculated_at), default=None),
        # 今月は支給なし（0円・マイナス）の人は、まとめて閉じておく
        "none_rows": [r for r in rows if r["st"].net_amount is not None and r["st"].net_amount <= 0],
        "confirmable": len(confirmable), "confirmed": sum(1 for st in sts if st.is_confirmed), "sts": sts,
        "checklist": checklist, "step1_done": members and len(acq) >= len(members) and len(conf) >= len(members),
        "categories": ExpenseCategory.objects.filter(is_active=True).exclude(code__in=["gasoline", "transport"]),
        "receipt_members": Member.objects.order_by("status", "display_order", "id"),
        "adjust_lines": PayrollLine.objects.filter(statement__month=month, is_adhoc=True).select_related("statement__member")
                        .order_by("statement__member__display_order", "pk"),
        "adjust_members": Member.objects.filter(status=Member.Status.ACTIVE, employment_type__in=calc.PAYROLL_TYPES)
                          .order_by("display_order", "id"),
        "transport_category": ExpenseCategory.objects.filter(code="transport").first(),
    })


@payroll_view
@require_POST
def month_action(request):
    month = month_from_request(request)
    action = request.POST.get("action")
    if action == "prepare":
        n = calc.prepare_month(month, user=request.user, everyone=True)
        messages.success(request, f"{n}人分の給与データを作成しました。")
    elif action == "calculate_all":
        calc.prepare_month(month, user=request.user, everyone=True)  # 後から加わった人の分も作る
        n = errors = 0
        for st in PayrollStatement.objects.filter(month=month).exclude(status=S.CONFIRMED):
            st = calc.calculate(st, user=request.user)
            n += 1
            errors += bool(st.blocking_errors)
        msg = f"{n}人分を計算しました。"
        if errors:
            messages.warning(request, msg + f"うち{errors}人は入力が足りないため「入力途中」です。")
        else:
            messages.success(request, msg)
    elif action == "confirm_all":
        # 問題のない人だけまとめて確定する。入力不足・未承認の経費・先月と大きく違う人は1人ずつ確認で
        calc.refresh_month(month, user=request.user)
        ok, skipped = 0, []
        for st in PayrollStatement.objects.filter(month=month, status__in=[S.CALCULATED, S.REVIEW]).select_related("member"):
            blocks, cautions = confirm_checks(st)
            if st.blocking_errors or blocks or cautions:
                skipped.append(st.member.name)
                continue
            calc.confirm(st, user=request.user)
            ok += 1
        messages.success(request, f"{ok}人を確定しました。")
        if skipped:
            messages.warning(request, f"確認が必要なので確定していません：{'、'.join(skipped)}（1人ずつ確認から）")
    elif action == "check_all":
        # 代表に送って見てもらった後：全員分の確認チェックをまとめて付ける（1人ずつ押さなくてよい）
        n = 0
        for st in PayrollStatement.objects.filter(month=month).exclude(status=S.CONFIRMED).select_related("member"):
            checks = dict(st.checks or {})
            for k, _ in checks_for(st):
                checks[k] = True
            PayrollStatement.objects.filter(pk=st.pk).update(checks=checks)
            n += 1
        audit.log("payroll.check_all", target_type="payroll_month", target_id=month.isoformat(), after={"人数": n}, user=request.user)
        messages.success(request, f"{n}人分の確認チェックを付けました。")
    elif action == "reopen_late":
        # 確定した後に経費が入った人：確定を取り消して計算し直す（もう一度確定する）
        st = get_object_or_404(PayrollStatement, pk=request.POST.get("st"), month=month)
        calc.reopen(st, user=request.user, reason="確定した後に経費が入ったため取り消して計算し直し")
        calc.calculate(st, user=request.user, log=False)
        messages.success(request, f"{st.member.name}さんの確定を取り消して計算し直しました。内容を見てもう一度確定してください。")
    elif action in ("mark_review_sent", "mark_slips_sent"):
        from django.utils import timezone

        pm = calc.ensure_month(month)
        field = "review_sent_at" if action == "mark_review_sent" else "slips_sent_at"
        setattr(pm, field, timezone.now())
        pm.save(update_fields=[field])
        audit.log(f"payroll.{action}", target=pm, user=request.user)
    elif action == "payment_date":
        pm = calc.ensure_month(month)
        try:
            new = date.fromisoformat(request.POST.get("payment_date", ""))
        except ValueError:
            messages.error(request, "支払日が正しくありません。")
        else:
            audit.log("payroll.payment_date", target=pm, before={"payment_date": pm.payment_date},
                      after={"payment_date": new}, user=request.user)
            pm.payment_date = new
            pm.save()
            messages.success(request, "支払日を変更しました（確定済みの明細は確定時の支払日のままです）。")
    nxt = request.POST.get("next", "")
    if nxt.startswith("/") and not nxt.startswith("//"):
        return redirect(nxt)
    return redirect(f"/payroll/?month={month:%Y-%m}")


# ---------------------------------------------------------------------------
# 個人別
# ---------------------------------------------------------------------------
@payroll_view
def detail(request, pk):
    st = get_object_or_404(PayrollStatement.objects.select_related("member"), pk=pk)
    audit.log("payroll.view", target=st, user=request.user)
    inputs = {i.key: i for i in st.inputs.all()}
    input_rows = [(k, label, inputs.get(k)) for k, label in PayrollInput.Key.choices]
    lines = list(st.lines.all())
    history = list(
        AuditLog.objects.filter(target_type="payroll.PayrollStatement", target_id=str(st.pk))
        .exclude(action="payroll.view").order_by("-at")[:50]
    )
    prev_st = PayrollStatement.objects.filter(member=st.member, month__lt=st.month).order_by("-month").first()
    next_st = PayrollStatement.objects.filter(member=st.member, month__gt=st.month).order_by("month").first()
    _, common_products = _product_members(st.month)
    common_counts = [(p, SalesCount.objects.filter(member=st.member, month=st.month, kind=SalesCount.Kind.CONFIRMED,
                                                     product=p).values_list("count", flat=True).first()) for p in common_products]
    return render(request, "payroll/detail.html", {
        "st": st, "input_rows": input_rows, "lines": lines, "history": history, "common_counts": common_counts,
        "earnings": [l for l in lines if l.kind == "earning"], "deductions": [l for l in lines if l.kind == "deduction"],
        "kind_choices": PayrollItemDefinition.Kind.choices, "prev_st": prev_st, "next_st": next_st,
        "snapshot": st.snapshot if st.is_confirmed else None,
    })


@payroll_view
@require_POST
def detail_action(request, pk):
    st = get_object_or_404(PayrollStatement, pk=pk)
    p, user = request.POST, request.user
    action = p.get("action")
    try:
        with transaction.atomic():
            if action == "calculate":
                st = calc.calculate(st, user=user)
                if st.blocking_errors:
                    messages.warning(request, "計算しましたが、入力が足りない項目があります。")
                else:
                    messages.success(request, "再計算しました。")
            elif action == "input":
                calc.set_input_override(st, p["key"], _dec_or_none(p.get("value")), reason=p.get("reason", "").strip(), user=user)
                messages.success(request, "修正して再計算しました。")
            elif action == "input_clear":
                calc.set_input_override(st, p["key"], None, reason="", user=user)
                messages.success(request, "自動取得値に戻して再計算しました。")
            elif action == "line":
                line = get_object_or_404(PayrollLine, pk=p["line_id"], statement=st)
                calc.set_line_override(line, _int_or_none(p.get("amount")), reason=p.get("reason", "").strip(), user=user)
                messages.success(request, "金額を修正しました。")
            elif action == "line_clear":
                line = get_object_or_404(PayrollLine, pk=p["line_id"], statement=st)
                calc.set_line_override(line, None, reason="", user=user)
                messages.success(request, "自動計算額に戻しました。")
            elif action == "adhoc_add":
                amount = _int_or_none(p.get("amount"))
                if amount is None:
                    raise ValueError("金額を入力してください。")
                calc.add_adhoc_line(st, name=p.get("name", "").strip(), kind=p.get("kind"), amount=amount,
                                    detail=p.get("detail", "").strip(), reason=p.get("reason", "").strip(), user=user)
                messages.success(request, "当月のみの項目を追加しました。")
            elif action == "adhoc_remove":
                line = get_object_or_404(PayrollLine, pk=p["line_id"], statement=st)
                calc.remove_adhoc_line(line, user=user, reason=p.get("reason", ""))
                messages.success(request, "項目を削除しました。")
            elif action == "product_count":
                # 都市ガスなど全員共通の商材の件数を、この月だけ追加・変更・削除する
                if st.is_confirmed:
                    raise ImmutableAfterConfirmError("確定済みの給与は変更できません。")
                product = get_object_or_404(Product, code=p.get("product"))
                value = _int_or_none(p.get("count"))
                row = SalesCount.objects.filter(member=st.member, month=st.month, kind=SalesCount.Kind.CONFIRMED, product=product).first()
                before = row.count if row else None
                if value is None:
                    if row:
                        row.delete()
                elif row:
                    row.count, row.updated_by = value, user
                    row.save()
                else:
                    SalesCount.objects.update_or_create(member=st.member, month=st.month, kind=SalesCount.Kind.CONFIRMED, product=product,
                                                        defaults={"count": value, "updated_by": user})
                audit.log("payroll.sales_count", target=st.member, before={"count": before},
                          after={"month": st.month, "kind": f"入金確定件数（{product.name}）", "count": value}, user=user)
                calc.calculate(st, user=user, log=False)
                messages.success(request, f"{product.name}を{'削除' if value is None else f'{value}件にして再計算'}しました。")
            elif action == "review":
                calc.mark_review(st, user=user)
                messages.success(request, "確認待ちにしました。")
            elif action == "confirm":
                blocks, cautions = confirm_checks(st)
                if blocks:
                    raise ValueError("確定できません：" + " ".join(blocks))
                if cautions and not p.get("ack"):
                    raise ValueError("先月と大きく違うので、内容を確かめて「確認した」にチェックしてから確定してください。")
                calc.confirm(st, user=user)
                messages.success(request, "確定しました。以後、この給与は変更されません。")
            elif action == "reopen":
                calc.reopen(st, user=user, reason=p.get("reason", "").strip())
                messages.success(request, "確定を取り消しました。修正後、再計算して確定してください。")
            else:
                raise ValueError("不明な操作です。")
    except ImmutableAfterConfirmError as e:
        messages.error(request, str(e))
    except (ValueError, KeyError) as e:
        messages.error(request, str(e) or "入力内容が正しくありません。")
    return redirect("payroll:detail", pk=st.pk)


# ---------------------------------------------------------------------------
# PDF・CSV・Excel
# ---------------------------------------------------------------------------
def _snapshot_for(st: PayrollStatement) -> tuple[dict, bool]:
    if st.is_confirmed and st.snapshot:
        return st.snapshot, False
    return calc.build_snapshot(st), True


@payroll_view
def statement_pdf(request, pk):
    st = get_object_or_404(PayrollStatement, pk=pk)
    snap, draft = _snapshot_for(st)
    download = request.GET.get("download") == "1"
    audit.log("payroll.pdf", target=st, after={"draft": draft, "download": download}, user=request.user)
    name = slip_filename(st) if not draft else slip_filename(st).replace(".pdf", "_確認用.pdf")
    return _pdf_response(render_pdf([(snap, draft)]), name, download=download)


def slip_filename(st) -> str:
    """明細PDFのファイル名：「10月分明細書_山田太郎.pdf」（名前の空白は詰める）。"""
    name = re.sub(r"\s+", "", st.member.name)
    name = re.sub(r'[\\/:*?"<>|]', "", name)
    return f"{st.month.month}月分明細書_{name}.pdf"


def _pdf_response(data: bytes, filename: str, *, download: bool) -> HttpResponse:
    from django.utils.http import content_disposition_header

    resp = HttpResponse(data, content_type="application/pdf")
    resp["Content-Disposition"] = content_disposition_header(download, filename)
    return resp


@payroll_view
def month_pdf(request):
    """一括ダウンロード：1人1つのPDF（「〇月分明細書_名前.pdf」）をZIPにまとめる。"""
    import zipfile

    month = month_from_request(request)
    only_confirmed = request.GET.get("all") != "1"
    qs = PayrollStatement.objects.filter(month=month).select_related("member").order_by("member__display_order", "member_id")
    if only_confirmed:
        qs = qs.filter(status=S.CONFIRMED)
    sts = list(qs)
    if not sts:
        messages.error(request, "出力できる明細がありません（確定済みの給与がありません）。")
        return redirect(f"/payroll/?month={month:%Y-%m}")
    buf = io.BytesIO()
    used = set()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for st in sts:
            fname = slip_filename(st)
            if fname in used:  # 同姓同名の時は番号を付ける
                fname = fname.replace(".pdf", f"_{st.member.member_no}.pdf")
            used.add(fname)
            zf.writestr(fname, render_pdf([_snapshot_for(st)]))
    audit.log("payroll.pdf_bulk", target_type="payroll_month", target_id=month.isoformat(),
              after={"count": len(sts), "only_confirmed": only_confirmed, "format": "zip"}, user=request.user)
    from django.utils.http import content_disposition_header

    resp = HttpResponse(buf.getvalue(), content_type="application/zip")
    resp["Content-Disposition"] = content_disposition_header(True, f"{month.month}月分明細書.zip")
    return resp


def _export_table(month):
    sts = list(PayrollStatement.objects.filter(month=month).select_related("member").prefetch_related("inputs", "lines")
               .order_by("member__display_order", "member_id"))
    line_names: list[str] = []
    for st in sts:
        for l in (st.snapshot["lines"] if st.is_confirmed and st.snapshot else st.lines.all()):
            name = l["name"] if isinstance(l, dict) else l.name
            if name not in line_names:
                line_names.append(name)
    header = ["メンバー番号", "氏名", "雇用区分", "前月出勤日数", "前月獲得件数", "入金確定件数", "単価",
              *line_names, "支給合計", "控除合計", "差引支給額", "計算状況"]
    rows = []
    for st in sts:
        inputs = {i.key: i.value for i in st.inputs.all()}
        amounts: dict[str, int] = {}
        src = st.snapshot["lines"] if st.is_confirmed and st.snapshot else [
            {"name": l.name, "kind": l.kind, "amount": l.amount} for l in st.lines.all()]
        for l in src:
            sign = 1 if l["kind"] == "earning" else -1
            amounts[l["name"]] = amounts.get(l["name"], 0) + sign * int(l["amount"] or 0)
        g = lambda k: "" if inputs.get(k) is None else calc.num(inputs[k])  # noqa: E731
        rows.append([st.member.member_no, st.member.name, st.get_employment_type_display(),
                     g("prev_attendance_days"), g("prev_acquired_count"), g("confirmed_count"),
                     g("unit_price"), *[amounts.get(n, "") for n in line_names],
                     st.earnings_total or 0, st.deductions_total or 0, st.net_amount or 0, st.get_status_display()])
    return header, rows


@payroll_view
def export(request, fmt):
    if fmt not in ("csv", "xlsx"):
        from django.http import Http404

        raise Http404
    month = month_from_request(request)
    header, rows = _export_table(month)
    audit.log("payroll.export", target_type="payroll_month", target_id=month.isoformat(), after={"format": fmt, "rows": len(rows)},
              user=request.user)
    if fmt == "csv":
        buf = io.StringIO()
        w = csv.writer(buf)
        w.writerow(header)
        w.writerows(rows)
        resp = HttpResponse(buf.getvalue().encode("utf-8-sig"), content_type="text/csv; charset=utf-8")
        resp["Content-Disposition"] = f'attachment; filename="payroll-{month:%Y-%m}.csv"'
        return resp
    import openpyxl
    from openpyxl.styles import Font

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = f"{month:%Y-%m}"
    ws.append(header)
    for c in ws[1]:
        c.font = Font(bold=True)
    for r in rows:
        ws.append(r)
    ws.freeze_panes = "C2"
    buf = io.BytesIO()
    wb.save(buf)
    resp = HttpResponse(buf.getvalue(), content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
    resp["Content-Disposition"] = f'attachment; filename="payroll-{month:%Y-%m}.xlsx"'
    return resp


# ---------------------------------------------------------------------------
# 営業件数の入力
# ---------------------------------------------------------------------------
_NUM = re.compile(r"\d+")


def parse_counts_text(text: str):
    """『青木一郎 12』や、表をコピーした『青木一郎\t0\t4\t…\t12』を読み取る（行末の数字＝件数）。"""
    results = []
    for raw in text.splitlines():
        line = unicodedata.normalize("NFKC", raw).strip()
        if not line or line.split()[0].endswith("合計") or line.startswith(("営業", "■")):
            continue
        m = re.match(r"^([^\d\s,:：]+(?:[ \u3000][^\d\s,:：]+)?)[\s,:：]*(.*)$", line)
        if not m:
            continue
        name, rest = m.group(1).strip(), m.group(2)
        nums = _NUM.findall(rest)
        if not name or not nums:
            continue
        match = match_member(name)
        results.append({"text": raw.strip(), "name": name, "count": int(nums[-1]), "member": match.member,
                        "candidates": match.candidates, "method": match.method})
    return results


def _product_members(month):
    """(個人専用の商材 {member_id: [Product]}, 全員共通の商材 [Product]) を返す。

    全員共通の商材（例: 都市ガス）は、その月に件数を入れた人にだけ給与の行が付く。
    """
    items = list(PayrollItemDefinition.objects.filter(is_active=True, method=PayrollItemDefinition.Method.PRODUCT_COMMISSION)
                 .prefetch_related("members"))
    products = {p.code: p for p in Product.objects.filter(code__in={i.params.get("product") for i in items})}
    personal: dict[int, list[Product]] = {}
    common: list[Product] = []
    for item in items:
        p = products.get(item.params.get("product"))
        if not p:
            continue
        if item.scope == PayrollItemDefinition.Scope.ALL:
            if p not in common:
                common.append(p)
            continue
        for m in item.members.all():
            if p not in personal.setdefault(m.pk, []):
                personal[m.pk].append(p)
    for v in personal.values():
        v.sort(key=lambda p: p.display_order)
    common.sort(key=lambda p: p.display_order)
    return personal, common


def _flag_confirmed(member, month, note, user):
    st = PayrollStatement.objects.filter(member=member, month=month, status=S.CONFIRMED).first()
    if st:
        PayrollStatement.objects.filter(pk=st.pk).update(
            needs_review=True, review_note=(st.review_note + "\n" if st.review_note else "") + note)
        audit.log("payroll.flag_review", target=st, after={"note": note}, user=user)


@payroll_view
def sales(request):
    """件数の一覧（手で直す）。この月の給与に使う「前月の獲得件数」と「この月の入金確定件数」を1つの表で直す。"""
    from apps.attendance import services as attendance_services

    month = month_from_request(request)
    pm = prev_month(month)
    members = list(members_for_month(month))
    members += [m for m in calc.payroll_members(month) if m not in members]  # 退職後に報酬がある人も
    prod_map, common_products = _product_members(month)
    existing = {(s.member_id, s.kind, s.product_id): s for s in SalesCount.objects.filter(month=month, kind=SalesCount.Kind.CONFIRMED)}
    existing.update({(s.member_id, s.kind, s.product_id): s for s in
                     SalesCount.objects.filter(month=pm, kind=SalesCount.Kind.ACQUIRED, product__isnull=True)})

    if request.method == "POST":
        try:
            with transaction.atomic():
                changed = 0
                for m in members:
                    fields = [("acq", SalesCount.Kind.ACQUIRED, None, pm), ("conf", SalesCount.Kind.CONFIRMED, None, month)]
                    own = prod_map.get(m.pk, [])
                    fields += [(f"prod_{p.code}", SalesCount.Kind.CONFIRMED, p, month) for p in own + [c for c in common_products if c not in own]]
                    for prefix, kind, product, target in fields:
                        name = f"{prefix}_{m.pk}"
                        if name not in request.POST:
                            continue
                        value = _int_or_none(request.POST.get(name))
                        if value is not None and value < 0:
                            raise ValueError(f"{m.name}: 件数に負の数は入力できません。")
                        row = existing.get((m.pk, kind, product.pk if product else None))
                        before = row.count if row else None
                        if before == value:
                            continue
                        if value is None:
                            SalesCount.objects.filter(member=m, month=target, kind=kind, product=product).delete()
                        else:
                            # 2回押した時など、同時に保存しても重複エラーにならないよう「あれば更新・なければ作成」
                            SalesCount.objects.update_or_create(
                                member=m, month=target, kind=kind, product=product,
                                defaults={"count": value, "source": SalesCount.Source.MANUAL, "updated_by": request.user})
                        label = f"{SalesCount.Kind(kind).label}{'（' + product.name + '）' if product else ''}"
                        audit.log("payroll.sales_count", target=m, before={"count": before},
                                  after={"month": target, "kind": label, "count": value}, user=request.user)
                        for am in ([target] if kind == SalesCount.Kind.CONFIRMED else [target, next_month(target)]):
                            _flag_confirmed(m, am, f"{target:%Y年%m月}の{label}が {before} → {value} に変更", request.user)
                        changed += 1
                # 保存したら計算し直す（確定済みの人は変えない）
                calc.prepare_month(month, user=request.user)
                # 単価を直接入れた人：その月だけその単価（出勤日数・件数から出す人は空欄のまま＝自動）
                for m in members:
                    name = f"unit_{m.pk}"
                    if name not in request.POST or m.employment_type not in calc.PAYROLL_TYPES:
                        continue
                    raw = request.POST.get(name, "").replace(",", "").replace("円", "").strip()
                    value = _int_or_none(raw) if raw else None
                    if raw and (value is None or value < 0):
                        raise ValueError(f"{m.name}: 単価は数字で入れてください。")
                    st, _ = PayrollStatement.objects.get_or_create(
                        member=m, month=month, defaults={"employment_type": m.employment_type, "auto_created": True})
                    if st.is_confirmed:
                        continue
                    cur = st.inputs.filter(key=PayrollInput.Key.UNIT_PRICE).first()
                    if (cur.override_value if cur else None) != (Decimal(value) if value is not None else None):
                        calc.set_input_override(st, PayrollInput.Key.UNIT_PRICE, value, user=request.user,
                                                reason="この月の事情で単価を手入力" if value is not None else "")
                        changed += 1
                for st in PayrollStatement.objects.filter(month=month).exclude(status=S.CONFIRMED):
                    calc.calculate(st, user=request.user, log=False)
        except ValueError as e:
            messages.error(request, str(e))
        else:
            messages.success(request, f"{changed}件を保存して、計算し直しました。")
            return redirect(f"/payroll/?month={month:%Y-%m}&step=3")

    rows = []
    tables: dict = {}
    unit_overrides = dict(PayrollInput.objects.filter(statement__month=month, key=PayrollInput.Key.UNIT_PRICE,
                                                      override_value__isnull=False).values_list("statement__member_id", "override_value"))
    for m in members:
        def val(kind, product=None):
            row = existing.get((m.pk, kind, product.pk if product else None))
            return row.count if row else ""
        own = prod_map.get(m.pk, [])
        att, _ = attendance_services.actual_attendance_days(m, pm)
        payroll = m.employment_type in calc.PAYROLL_TYPES
        # 前月の出勤日数と獲得件数から、単価表でインセンティブ単価を出す（参考表示）
        unit = None
        acq_val = val(SalesCount.Kind.ACQUIRED)
        if payroll and att is not None and acq_val != "":
            table = tables.get(m.employment_type)
            if table is None and m.employment_type not in tables:
                table = tables[m.employment_type] = RateTable.for_month(m.employment_type, month)
            if table:
                try:
                    unit = table.lookup(att, acq_val)
                except ValueError:
                    unit = None
        manual_unit = unit_overrides.get(m.pk)
        auto_unit = unit
        if manual_unit is not None:
            unit = int(manual_unit)  # 手入力した単価を優先
        rows.append({
            "member": m, "att": att, "acq": val(SalesCount.Kind.ACQUIRED), "conf": val(SalesCount.Kind.CONFIRMED), "unit": unit,
            "unit_manual": manual_unit is not None, "auto_unit": auto_unit,
            "unit_value": int(manual_unit) if manual_unit is not None else "",
            "payroll": payroll, "product_based": bool(own),
            # 商品別の人は全部の商品（全員共通の都市ガスなども含む）、それ以外の人は件数が入っている都市ガスなどだけ
            "products": [(p, val(SalesCount.Kind.CONFIRMED, p)) for p in own + ([c for c in common_products if c not in own] if own else [])],
            "common_with_count": [(p, val(SalesCount.Kind.CONFIRMED, p)) for p in common_products
                                  if not own and val(SalesCount.Kind.CONFIRMED, p) != ""] if payroll else [],
            # まだ件数のない商品（プロパン電気など）も、ここから追加できるように
            "common_rest": [p for p in common_products if not own and val(SalesCount.Kind.CONFIRMED, p) == ""] if payroll else [],
        })
    for r in rows:
        prod_counts = [v for _, v in r["products"] + r["common_with_count"] if v not in ("", None)]
        r["has_any"] = any(v not in ("", None) for v in (r["acq"], r["conf"])) or bool(prod_counts)
        r["prod_total"] = sum(int(v) for v in prod_counts)
    # 上に出す合計（何の件数が全部で何件か）
    totals = {"conf": sum(int(r["conf"]) for r in rows if r["payroll"] and r["conf"] not in ("", None)),
              "acq": sum(int(r["acq"]) for r in rows if r["acq"] not in ("", None)),
              "people": sum(1 for r in rows if r["payroll"] and r["has_any"])}
    prod_totals = {}
    for r in rows:
        for p_, v in r["products"] + r["common_with_count"]:
            if v not in ("", None):
                prod_totals[p_.name] = prod_totals.get(p_.name, 0) + int(v)
    return render(request, "payroll/sales.html", {
        **month_context(month), "prev": pm, "rows": rows, "common_products": common_products,
        "pay_rows": [r for r in rows if r["payroll"] and r["has_any"]],
        "empty_rows": [r for r in rows if r["payroll"] and not r["has_any"]],
        "staff_rows": [r for r in rows if not r["payroll"]],
        "totals": totals, "prod_totals": sorted(prod_totals.items(), key=lambda x: -x[1]),
    })

@payroll_view
def evidence_file(request, pk):
    ev = get_object_or_404(SalesEvidence, pk=pk)
    audit.log("payroll.evidence_view", target=ev, user=request.user)
    from django.http import FileResponse

    return FileResponse(ev.file.open("rb"), filename=ev.file.name.rsplit("/", 1)[-1])


# ---------------------------------------------------------------------------
# 正社員（明細なし。前月出勤日数・獲得件数・基本給の参照）
# ---------------------------------------------------------------------------
@payroll_view
def employees(request):
    month = month_from_request(request)
    if request.method == "POST":
        try:
            m = get_object_or_404(Member, pk=request.POST.get("member_id"), employment_type=EmploymentType.EMPLOYEE)
            eff = date.fromisoformat(request.POST.get("effective_from", "") + "-01")
            amount = _int_or_none(request.POST.get("amount"))
            if amount is None or amount <= 0:
                raise ValueError("基本給を入力してください。")
            with transaction.atomic():
                old = BaseSalary.objects.filter(member=m, effective_from=eff).first()
                BaseSalary.objects.update_or_create(member=m, effective_from=eff, defaults={"amount": amount,
                                                    "note": request.POST.get("note", "")[:255]})
                audit.log("payroll.base_salary", target=m, before={"amount": old.amount if old else None},
                          after={"effective_from": eff, "amount": amount}, user=request.user)
            messages.success(request, f"{m.name}の基本給を登録しました。")
        except ValueError as e:
            messages.error(request, str(e) or "入力内容が正しくありません。")
        return redirect(f"/payroll/employees/?month={month:%Y-%m}")
    pm = prev_month(month)
    rows = []
    for m in members_for_month(month, EmploymentType.EMPLOYEE):
        days, src = attendance.actual_attendance_days(m, pm)
        bs = BaseSalary.for_month(m, month)
        third = m.joined_on and (m.joined_on.year * 12 + m.joined_on.month + 2) == (month.year * 12 + month.month)
        rows.append({"member": m, "prev_days": days, "prev_src": src, "prev_acq": calc.sales_total(m, pm, SalesCount.Kind.ACQUIRED),
                     "base": bs, "third_month": third, "history": m.base_salaries.all()[:5]})
    audit.log("payroll.employees_view", target_type="payroll_month", target_id=month.isoformat(), user=request.user)
    return render(request, "payroll/employees.html", {**month_context(month), "rows": rows, "prev": pm})


# ---------------------------------------------------------------------------
# チーム（チーム達成ボーナス・インターンリーダー手当）
# ---------------------------------------------------------------------------
@payroll_view
def teams(request):
    from django.utils import timezone

    from apps.core.months import month_start

    from .models import Team, TeamMembership

    this_month = month_start(timezone.localdate())
    if request.method == "POST":
        p, user = request.POST, request.user
        action = p.get("action")
        try:
            with transaction.atomic():
                if action == "create":
                    leader = get_object_or_404(Member, pk=p.get("leader"))
                    name = p.get("name", "").strip() or f"{leader.name.split()[0]}チーム"
                    team = Team.objects.create(name=name, leader=leader, kind=p.get("kind", Team.Kind.SALES))
                    audit.log("team.create", target=team, after={"leader": leader.name, "kind": team.get_kind_display()}, user=user)
                    messages.success(request, f"チーム「{team.name}」を作りました。メンバーを追加してください。")
                else:
                    team = get_object_or_404(Team, pk=p.get("team"))
                    if action == "leader":
                        leader = get_object_or_404(Member, pk=p.get("leader"))
                        audit.log("team.leader", target=team, before={"leader": team.leader.name}, after={"leader": leader.name}, user=user)
                        team.leader = leader
                        team.save()
                        messages.success(request, f"リーダーを{leader.name}さんに変更しました（未確定の給与は再計算で反映されます）。")
                    elif action == "add":
                        m = get_object_or_404(Member, pk=p.get("member"))
                        start = parse_month_input(p.get("start_month")) or this_month
                        if TeamMembership.objects.filter(team=team, member=m, end_month__isnull=True).exists():
                            raise ValueError(f"{m.name}さんはすでにメンバーです。")
                        TeamMembership.objects.create(team=team, member=m, start_month=start)
                        audit.log("team.member_add", target=team, after={"member": m.name, "start": start}, user=user)
                        messages.success(request, f"{m.name}さんを{start:%Y年%m月}からメンバーにしました。")
                    elif action == "end":
                        ms = get_object_or_404(TeamMembership, pk=p.get("membership"), team=team)
                        end = parse_month_input(p.get("end_month")) or this_month
                        if end < ms.start_month:
                            raise ValueError("脱退月は加入月以降にしてください。")
                        ms.end_month = end
                        ms.save()
                        audit.log("team.member_end", target=team, after={"member": ms.member.name, "end": end}, user=user)
                        messages.success(request, f"{ms.member.name}さんは{end:%Y年%m月}までのメンバーにしました。")
                    elif action == "rename":
                        audit.log("team.rename", target=team, before={"name": team.name}, after={"name": p.get("name")}, user=user)
                        team.name = p.get("name", "").strip() or team.name
                        team.save()
                        messages.success(request, "チーム名を変更しました。")
                    elif action == "toggle":
                        team.is_active = not team.is_active
                        team.save()
                        audit.log("team.toggle", target=team, after={"is_active": team.is_active}, user=user)
                        messages.success(request, "チームを" + ("有効" if team.is_active else "停止") + "にしました。")
                    else:
                        raise ValueError("不明な操作です。")
        except ValueError as e:
            messages.error(request, str(e))
        return redirect("payroll:teams")

    rows = []
    for team in Team.objects.select_related("leader").order_by("-is_active", "kind", "name"):
        current = [ms for ms in team.memberships.select_related("member").order_by("start_month")
                   if ms.end_month is None or ms.end_month >= this_month]
        past = [ms for ms in team.memberships.select_related("member") if ms.end_month and ms.end_month < this_month]
        rows.append({"team": team, "current": current, "past": past})
    return render(request, "payroll/teams.html", {
        "rows": rows, "members": Member.objects.filter(status=Member.Status.ACTIVE), "kinds": Team.Kind.choices,
        "month_param": f"{this_month:%Y-%m}",
    })


def parse_month_input(text):
    from apps.core.months import parse_month

    return parse_month(text) if text else None


# ---------------------------------------------------------------------------
# 営業件数の取り込み（LINEの文・スクショ・表のコピペ）→ 確認 → 保存
# ---------------------------------------------------------------------------
def _resolve_year(month_no: int, base: date) -> date:
    y = base.year if month_no <= base.month else base.year - 1
    return date(y, month_no, 1)



CONFIRMED_SHEET_PRODUCT = "houmon_denki"  # 入金確定シートの件数は「訪問電気」の件数


def confirmed_product_for(member, month):
    """商品別に報酬を計算する人なら、入金確定シートの件数を入れる商品（訪問電気）。それ以外は None（通常の入金確定件数）。"""
    if not calc.is_product_member(member):
        return None
    personal, common = _product_members(month)
    for p in personal.get(member.pk, []) + common:
        if p.code == CONFIRMED_SHEET_PRODUCT:
            return p
    return None


def _known_names():
    """メンバー（退職した人も含む）と別名（資料の表記）。名前の読み取り・照合に使う。"""
    from apps.members.models import MemberAlias

    active = list(Member.objects.all())
    aliases = list(MemberAlias.objects.filter(member__in=active))
    known = [m.name for m in active] + [m.name.split()[0] for m in active if " " in m.name] + [a.alias for a in aliases]
    return active, aliases, known


def build_counts_plan(kind: str, text: str, payroll_month: date, products: dict | None = None,
                      product_warnings: list | None = None) -> dict:
    """読み取った文から、確認画面の内容（誰に何件か）を作る。名前は自動で照合し、OCRの1〜2文字違いも推定する。"""
    from apps.core.text import normalize_name
    from apps.members.models import MemberAlias

    from . import ingest
    from .models import IgnoredName

    active, aliases, known = _known_names()
    is_ranking = kind == "acquired" and ingest.RANKING_MARK in text
    if is_ranking:
        parsed = ingest.parse_ranking_text(text)  # 月別ランキングの画面には月が書かれていないので前月として扱う
    elif kind == "acquired":
        parsed = ingest.parse_dashboard(text, known)
    else:
        parsed = ingest.parse_count_table(text)
    if kind == "acquired":
        target = _resolve_year(parsed.month, payroll_month) if parsed.month else prev_month(payroll_month)
    else:
        target = payroll_month
    ignored = set(IgnoredName.objects.values_list("name_normalized", flat=True))
    candidates = [(m.pk, m.name) for m in active]
    candidates += [(a.member_id, a.alias) for a in aliases]
    # スクショが2枚で同じ行が重なって写っている時は1つにまとめる（件数が違えば両方残して確認してもらう）
    entries, seen = [], {}
    for e in parsed.entries:
        k = normalize_name(e.name)
        if k in seen and seen[k] == e.count:
            continue
        if k in seen:
            e.note = (e.note + "・" if e.note else "") + "同じ名前が別の件数でもう1行あります（どちらか選ぶ）"
        seen[k] = e.count
        entries.append(e)
    rows, taken = [], set()
    for i, e in enumerate(entries):
        res = match_member(e.name, include_retired=True)  # 退職した人にも報酬が出ることがある（在籍中を優先）
        member_id, method, note = (res.member.pk if res.ok else None), res.method, e.note
        is_ignored = normalize_name(e.name) in ignored
        if member_id is None and not is_ignored and res.method != "ambiguous":
            member_id = ingest.guess_member(e.readings or e.name, candidates, None if is_ranking else taken)
            if member_id:
                method = "guess"
                note = (note + "・" if note else "") + "名前を推定しました（合っているか確認）"
        if member_id and member_id in taken:
            prev = next(r for r in rows if r["member_id"] == member_id)
            if prev["count"] == e.count:
                continue  # 2枚のスクショに同じ人が写っている
            note = (note + "・" if note else "") + "同じ人がもう1行あります（どちらか選ぶ）"
        if member_id:
            taken.add(member_id)
        rows.append({"i": i, "name": e.name, "count": e.count, "att": e.attendance, "line": e.line, "note": note,
                     "member_id": member_id, "method": method, "ignored": is_ignored})
    warnings = list(parsed.warnings) + list(product_warnings or [])
    if products:
        # 商品別のタブ（LP・LP電気・奪回ガス・奪回電気）の件数を、上の表の同じ人に付ける（名前の表記ゆれも推定）
        cands = [(r["i"], r["name"]) for r in rows]
        by_norm = {normalize_name(r["name"]): r for r in rows}
        for who, counts in products.items():
            r = by_norm.get(normalize_name(who))
            if r is None:
                idx = ingest.guess_member(who, cands, None)
                r = next((x for x in rows if x["i"] == idx), None)
            if r is None:
                warnings.append(f"商品別のタブの「{who}」が上の表に見つかりません（{_product_text(counts)}）。")
                continue
            merged = dict(r.get("products") or {})
            for c, n in counts.items():
                merged[c] = merged.get(c, 0) + n
            r["products"] = merged
            r["products_text"] = _product_text(merged)
    return {"kind": kind, "month": target.isoformat(), "payroll_month": payroll_month.isoformat(),
            "rows": rows, "total": parsed.total, "warnings": warnings, "text": text[:8000], "has_products": bool(products)}


def _product_text(counts: dict) -> str:
    from .ingest import PRODUCT_LABELS

    return "・".join(f"{PRODUCT_LABELS.get(c, c)} {n}件" for c, n in counts.items() if n)


def _start_counts_ocr(pk: int, payroll_month: date) -> None:
    import threading

    def run():
        from django.db import close_old_connections

        close_old_connections()
        try:
            _counts_ocr(pk, payroll_month)
        finally:
            close_old_connections()

    threading.Thread(target=run, daemon=True).start()


def _counts_ocr(pk: int, payroll_month: date) -> None:
    from . import ingest

    try:
        ev = SalesEvidence.objects.get(pk=pk)

        class _F:
            def __init__(self, field):
                self.field, self.name = field, field.name

            def read(self):
                with self.field.open("rb") as fh:
                    return fh.read()

        texts = [ev.text] if ev.text else []
        for e in [ev, *ev.parts.order_by("pk")]:
            texts.append(ingest.text_from_upload(_F(e.file), ev.kind, _known_names()[2]))
        text = "\n".join(texts)
        plan = build_counts_plan(ev.kind, text, payroll_month)
        SalesEvidence.objects.filter(pk=pk).update(status="done", plan=plan, text=text[:5000],
                                                   month=date.fromisoformat(plan["month"]))
    except Exception as e:  # noqa: BLE001
        SalesEvidence.objects.filter(pk=pk).update(status="error", error_message=f"読み取れませんでした: {e}")




def _sheet_id_gid(url):
    import urllib.parse

    m = re.search(r"/spreadsheets/d/([A-Za-z0-9_\-]+)", url or "")
    if not m:
        raise ValueError("GoogleスプレッドシートのURLを入れてください。")
    q = urllib.parse.urlparse(url)
    gid = (urllib.parse.parse_qs(q.fragment).get("gid") or urllib.parse.parse_qs(q.query).get("gid") or ["0"])[0]
    return m.group(1), gid


def _fetch(export: str) -> bytes:
    import urllib.request

    try:
        with urllib.request.urlopen(export, timeout=30) as res:
            data = res.read(20_000_000)
    except Exception as e:  # noqa: BLE001
        raise ValueError("スプレッドシートを読み込めませんでした。共有を「リンクを知っている全員（閲覧者）」にしてください。") from e
    if b"<html" in data[:300].lower():
        raise ValueError("スプレッドシートを読み込めませんでした（ログインが必要な設定です）。共有を「リンクを知っている全員（閲覧者）」にしてください。")
    return data


def sheet_xlsx(url: str) -> bytes:
    """スプレッドシート全体（全部のタブ）をExcelの形で読む。"""
    sid, _ = _sheet_id_gid(url)
    return _fetch(f"https://docs.google.com/spreadsheets/d/{sid}/export?format=xlsx")


def _xlsx_summary_text(data: bytes) -> str:
    """Excelの一番左のタブ（まとめの表）を、貼り付けた時と同じ文にする。"""
    from apps.expenses.parsers import read_table_rows

    return "\n".join("\t".join("" if c is None else str(c) for c in r) for r in read_table_rows(data, "xlsx"))


def sheet_text(url: str) -> str:
    """リンク共有されたGoogleスプレッドシート（そのタブ）を、貼り付けた時と同じタブ区切りの文にする。"""
    import csv

    sid, gid = _sheet_id_gid(url)
    data = _fetch(f"https://docs.google.com/spreadsheets/d/{sid}/export?format=csv&gid={gid}")
    rows = csv.reader(io.StringIO(data.decode("utf-8-sig", errors="replace")))
    return "\n".join("\t".join(c.strip() for c in r) for r in rows if any(c.strip() for c in r))


@payroll_view
def counts_import(request):
    from django.utils import timezone

    from apps.core.months import month_start
    from apps.core.text import normalize_name

    from . import ingest
    from .models import IgnoredName

    from django.conf import settings as dj_settings

    payroll_month = month_from_request(request)
    back = f"/payroll/counts/?month={payroll_month:%Y-%m}"
    ev_id = request.GET.get("ev")
    if ev_id and request.method == "GET":
        ev = SalesEvidence.objects.filter(pk=ev_id).first()
        if ev is None:
            return redirect(back)
        if ev.status == "processing":
            elapsed = int((timezone.now() - ev.uploaded_at).total_seconds())
            if elapsed > 240:
                # サーバーの再起動などで読み取りが止まった時に、ずっと待ち画面にならないようにする
                SalesEvidence.objects.filter(pk=ev.pk, status="processing").update(
                    status="error", error_message="読み取りに時間がかかりすぎたため中止しました。もう一度選ぶか、LINEの文をコピーして貼り付けてください。")
                ev.refresh_from_db()
            else:
                return render(request, "payroll/counts_wait.html", {**month_context(payroll_month), "ev": ev, "elapsed": elapsed})
        if ev.status == "error":
            messages.error(request, ev.error_message or "読み取れませんでした。")
            return redirect(back)
        if ev.plan:
            request.session["counts_import"] = ev.plan
            SalesEvidence.objects.filter(pk=ev.pk).update(plan=None)
        return redirect(back)
    plan = request.session.get("counts_import")
    if request.method == "POST" and request.POST.get("step") == "parse":
        kind = request.POST.get("kind", "acquired")
        text = request.POST.get("text", "")
        files = request.FILES.getlist("file")
        if not files and not text.strip():
            messages.error(request, "文を貼り付けるか、ファイルを選んでください。")
            return redirect(back)
        if len(files) > 10:
            messages.error(request, "ファイルは一度に10個までです。")
            return redirect(back)
        if any(ingest.is_slow_upload(x.name) for x in files):
            # スクショ・PDFは裏で読み取り、待ち画面を出す（画面が固まらないように）。2枚目以降は1枚目にぶら下げる
            ev = SalesEvidence.objects.create(month=payroll_month, kind=kind, text=text[:5000], uploaded_by=request.user,
                                              file=files[0], status="processing")
            for x in files[1:]:
                SalesEvidence.objects.create(month=payroll_month, kind=kind, uploaded_by=request.user, file=x,
                                             status="part", parent=ev)
            if dj_settings.OCR_IN_BACKGROUND:
                transaction.on_commit(lambda: _start_counts_ocr(ev.pk, payroll_month))
            else:
                _counts_ocr(ev.pk, payroll_month)
            return redirect(f"{back}&ev={ev.pk}")
        try:
            products, pwarn = {}, []
            for x in files:
                if kind == "confirmed" and x.name.lower().endswith(".xlsx"):
                    data = x.read()
                    x.seek(0)
                    p_, w_ = ingest.parse_product_sheets(data)
                    for who, c in p_.items():
                        for k2, n2 in c.items():
                            products.setdefault(who, {})[k2] = products.get(who, {}).get(k2, 0) + n2
                    pwarn += w_
                text = (text + "\n" if text else "") + ingest.text_from_upload(x, kind, _known_names()[2])
            new_plan = build_counts_plan(kind, text, payroll_month, products, pwarn)
        except Exception as e:  # noqa: BLE001
            messages.error(request, f"読み取れませんでした: {e}")
            return redirect(back)
        SalesEvidence.objects.create(month=date.fromisoformat(new_plan["month"]), kind=kind, text=text[:5000], uploaded_by=request.user)
        request.session["counts_import"] = new_plan
        return redirect(back)
    if request.method == "POST" and request.POST.get("step") == "sheet":
        # 登録したGoogleスプレッドシートから読み込む（スクショの読み取りより正確）。リンクは次回のために保存
        from apps.core.models import SiteSetting

        kind = "confirmed" if request.POST.get("kind") == "confirmed" else "acquired"
        key = f"counts_sheet_{kind}"
        url = (request.POST.get("url") or "").strip() or SiteSetting.get(key)
        try:
            if kind == "confirmed":
                data = sheet_xlsx(url)  # 全部のタブ（上の表＋LP・奪回など）を読む
                products, pwarn = ingest.parse_product_sheets(data)
                text = _xlsx_summary_text(data)
                new_plan = build_counts_plan(kind, text, payroll_month, products, pwarn)
            else:
                text = sheet_text(url)
                new_plan = build_counts_plan(kind, text, payroll_month)
        except ValueError as e:
            messages.error(request, str(e))
            return redirect(back)
        if request.POST.get("url"):
            SiteSetting.objects.update_or_create(key=key, defaults={"value": url})
        SalesEvidence.objects.create(month=date.fromisoformat(new_plan["month"]), kind=kind, text=text[:5000], uploaded_by=request.user)
        request.session["counts_import"] = new_plan
        return redirect(back)
    if request.method == "POST" and request.POST.get("step") == "cancel":
        request.session.pop("counts_import", None)
        return redirect(f"/payroll/counts/?month={payroll_month:%Y-%m}")
    if request.method == "POST" and request.POST.get("step") == "apply" and plan:
        target = date.fromisoformat(plan["month"])
        kind = plan["kind"]
        saved = 0
        with transaction.atomic():
            for r in plan["rows"]:
                choice = request.POST.get(f"member_{r['i']}", "skip")
                if choice == "skip":
                    if request.POST.get(f"ignore_{r['i']}"):
                        IgnoredName.objects.get_or_create(name_normalized=normalize_name(r["name"]), defaults={"name": r["name"]})
                    continue
                m = get_object_or_404(Member, pk=int(choice))
                count = _int_or_none(request.POST.get(f"count_{r['i']}"))
                if count is None or count < 0:
                    continue
                if r["method"] != "exact" or r["member_id"] != m.pk:
                    from apps.members.models import MemberAlias

                    MemberAlias.objects.get_or_create(member=m, alias=r["name"], defaults={"note": "営業件数の資料の表記"})
                if kind == SalesCount.Kind.CONFIRMED and plan.get("has_products"):
                    # LP・LP電気・奪回ガス・奪回電気は商品別の件数にして、上の表の合計からは引く（二重に払わない）
                    prods = r.get("products") or {}
                    for code in ingest.PRODUCT_LABELS:
                        prod = Product.objects.filter(code=code).first()
                        if not prod:
                            continue
                        n = prods.get(code, 0)
                        if n:
                            SalesCount.objects.update_or_create(member=m, month=target, kind=kind, product=prod,
                                                                defaults={"count": n, "source": SalesCount.Source.IMPORT, "updated_by": request.user})
                        else:
                            SalesCount.objects.filter(member=m, month=target, kind=kind, product=prod, source=SalesCount.Source.IMPORT).delete()
                    count = max(count - sum(prods.values()), 0)
                # 商品別に計算する人（堀田さんなど）の入金確定件数は、入金確定シートの数＝訪問電気の件数として入れる
                product = confirmed_product_for(m, target) if kind == SalesCount.Kind.CONFIRMED else None
                row = SalesCount.objects.filter(member=m, month=target, kind=kind, product=product).first()
                before = row.count if row else None
                if row:
                    row.count, row.source, row.updated_by = count, SalesCount.Source.IMAGE, request.user
                    row.save()
                else:
                    SalesCount.objects.update_or_create(member=m, month=target, kind=kind, product=product,
                                                        defaults={"count": count, "source": SalesCount.Source.IMAGE, "updated_by": request.user})
                if before != count:
                    label = SalesCount.Kind(kind).label
                    audit.log("payroll.sales_count", target=m, before={"count": before}, after={"month": target, "kind": label, "count": count},
                              user=request.user, reason="資料から取り込み")
                    for am in ([target] if kind == SalesCount.Kind.CONFIRMED else [target, next_month(target)]):
                        _flag_confirmed(m, am, f"{target:%Y年%m月}の{label}が {before} → {count} に変更", request.user)
                saved += 1
        request.session.pop("counts_import", None)
        messages.success(request, f"{target:%Y年%m月}の{SalesCount.Kind(kind).label}を {saved}人分 保存しました。")
        return redirect(f"/payroll/?month={payroll_month:%Y-%m}")

    ctx = {**month_context(payroll_month), "prev": prev_month(payroll_month)}
    if plan:
        target = date.fromisoformat(plan["month"])
        from apps.attendance import services as attendance_services

        members = Member.objects.order_by("status", "display_order", "id")  # 在籍中→退職の順
        existing = {s.member_id: s.count for s in SalesCount.objects.filter(month=target, kind=plan["kind"], product__isnull=True)}
        rows = []
        for r in plan["rows"]:
            sys_att = None
            if plan["kind"] == "acquired" and r["member_id"]:
                m = Member.objects.filter(pk=r["member_id"]).first()
                if m:
                    d, _ = attendance_services.actual_attendance_days(m, target)
                    sys_att = float(d) if d is not None else None
            rows.append({**r, "existing": existing.get(r["member_id"]), "sys_att": sys_att,
                         "att_mismatch": sys_att is not None and r["att"] is not None and abs(sys_att - r["att"]) >= 0.5})
        listed = {r["member_id"] for r in plan["rows"] if r["member_id"]}
        missing = [m for m in members.filter(employment_type__in=calc.PAYROLL_TYPES) if m.pk not in listed]
        total_sum = sum(r["count"] for r in plan["rows"])
        ctx.update({"plan": plan, "rows": rows, "members": members, "target": target, "missing": missing,
                    "total_sum": total_sum, "kind_label": SalesCount.Kind(plan["kind"]).label})
    from apps.core.models import SiteSetting

    ctx["sheet_urls"] = {"acquired": SiteSetting.get("counts_sheet_acquired"), "confirmed": SiteSetting.get("counts_sheet_confirmed")}
    return render(request, "payroll/counts_import.html", ctx)


@payroll_view
def staff(request):
    """正社員の給与（明細は作らない）。給与の額を入れると、交通費・経費と合わせた合計が支出に入る。"""
    from . import staff as staff_svc
    from .models import EmployeePay

    month = month_from_request(request)
    if request.method == "POST" and request.POST.get("officer_toggle"):
        pk_, _, on = request.POST["officer_toggle"].partition(":")
        m = get_object_or_404(Member, pk=pk_, employment_type=EmploymentType.EMPLOYEE)
        m.is_officer = on == "1"
        m.save(update_fields=["is_officer"])
        audit.log("members.officer", target=m, after={"役員": m.is_officer}, user=request.user)
        messages.success(request, f"{m.name}さんを{'役員（固定額）' if m.is_officer else '制度で自動計算'}にしました。")
        return redirect(f"/payroll/staff/?month={month:%Y-%m}")
    if request.method == "POST":
        n, bad = 0, []
        with transaction.atomic():
            for r in staff_svc.staff_rows(month):
                m = r["member"]
                if r.get("officer") and f"fixed_{m.pk}" in request.POST:
                    raw = (request.POST.get(f"fixed_{m.pk}") or "").replace(",", "").replace("円", "").strip()
                    fixed = _int_or_none(raw) if raw else 0
                    if fixed is None or fixed < 0:
                        bad.append(f"{m.name}の役員報酬")
                        continue
                    staff_svc.save_officer(m, month, fixed, {"base": True} if request.POST.get(f"chk_base_{m.pk}") else {})
                    n += 1
                    continue
                if f"count_{m.pk}" not in request.POST:
                    continue
                P_ = request.POST

                def num(key, cast=int, allow_blank=True):
                    raw = (P_.get(f"{key}_{m.pk}") or "").replace(",", "").replace("円", "").replace("件", "").replace("日", "").strip()
                    if raw == "":
                        return None if allow_blank else 0
                    try:
                        v = cast(raw)
                    except (ValueError, InvalidOperation):
                        bad.append(f"{m.name}の{key}")
                        return None
                    return v

                inp = {"count": num("count"), "days": num("days", Decimal),
                       "sauna": num("sauna") or 0, "book": num("book") or 0, "adjust": num("adjust") or 0,
                       "prorate_days": num("prorate_days", Decimal) if P_.get(f"prorate_{m.pk}") else None}
                checks = {k: True for k, _ in staff_svc.PARTS if P_.get(f"chk_{k}_{m.pk}")}
                old = EmployeePay.objects.filter(member=m, month=month).first()
                before = {"給与": old.salary} if old else None
                sp = staff_svc.save_row(m, month, inp, checks)
                if not old or old.salary != sp.salary:
                    audit.log("payroll.employee_pay", target=m, before=before, after={"month": month, "給与": sp.salary}, user=request.user)
                n += 1
        for name in bad:
            messages.error(request, f"{name}：金額を数字で入れてください。")
        messages.success(request, "保存しました。支出の合計にも入ります。")
        return redirect(f"/payroll/staff/?month={month:%Y-%m}")
    rows = staff_svc.staff_rows(month)
    return render(request, "payroll/staff.html", {
        **month_context(month), "rows": rows, "total": sum(r["total"] for r in rows), "roles": staff_svc.ROLES,
        "prev": prev_month(month),
        "unsaved": sum(1 for r in rows if not r["saved"]), "open": sum(r["open"] for r in rows),
    })


@payroll_view
@require_POST
def month_adjust(request):
    """その月だけの差し引き・追加（キャンセル・クレームなど）。名目は自由に書ける。明細にその名前で載る。"""
    month = month_from_request(request)
    go = f"/payroll/?month={month:%Y-%m}&step=2#other"
    try:
        if request.POST.get("delete"):
            line = get_object_or_404(PayrollLine, pk=request.POST["delete"], is_adhoc=True, statement__month=month)
            calc.remove_adhoc_line(line, user=request.user, reason="その月だけの足し引きを削除")
            messages.success(request, f"「{line.name}」を消しました。")
            return redirect(go)
        from apps.expenses.importer import parse_line_text

        name = (request.POST.get("name") or "").strip()[:100]
        if not name:
            raise ValueError("名目を入れてください（例：キャンセル分）。")
        rows, bad = parse_line_text(request.POST.get("text", "").replace("−", "-"))
        if not rows:
            raise ValueError("「名前 金額」の形で入れてください（例：関 5000）。")
        done, errs = [], list(bad)
        for who, amount, raw, _rest in rows:
            res = match_member(who, include_retired=True)
            if not res.ok or not amount:
                errs.append(f"{raw}（{'誰か分かりません' if not res.ok else '金額がありません'}）")
                continue
            m = res.member
            kind = "deduction" if request.POST.get("sign") != "plus" or amount < 0 else "earning"
            st, _ = PayrollStatement.objects.get_or_create(member=m, month=month,
                                                           defaults={"employment_type": m.employment_type, "auto_created": True})
            if st.is_confirmed:
                errs.append(f"{m.name}さんは確定済み（確定を取り消してから）")
                continue
            calc.add_adhoc_line(st, name=name, kind=kind, amount=abs(amount), reason="その月だけの足し引き（自由記入）", user=request.user)
            done.append(f"{m.name} {'−' if kind == 'deduction' else '+'}{abs(amount):,}円")
        if done:
            messages.success(request, f"「{name}」を入れました：" + "、".join(done))
        for e in errs[:5]:
            messages.error(request, f"入れられませんでした：{e}")
    except (ValueError, ImmutableAfterConfirmError) as e:
        messages.error(request, str(e))
    return redirect(go)


@payroll_view
@require_POST
def mark_slip_sent(request, pk):
    """1人ずつLINEで送った時の記録（明細送付済み）。"""
    from django.http import JsonResponse
    from django.utils import timezone

    from .models import StatementDelivery

    st = get_object_or_404(PayrollStatement, pk=pk)
    d, _ = StatementDelivery.objects.get_or_create(statement=st)
    d.sent_at, d.sent_by = timezone.now(), request.user
    d.save(update_fields=["sent_at", "sent_by"])
    audit.log("payroll.slip_sent", target=st, user=request.user)
    return JsonResponse({"ok": True})
