"""会社の支払い管理の画面。給与のパスワードで守る（/payments/）。"""

from __future__ import annotations

import csv
import io
import re
import threading
from datetime import date, timedelta

from django.conf import settings
from django.contrib import messages
from django.db import close_old_connections, transaction
from django.http import FileResponse, Http404, HttpResponse, JsonResponse
from django.template.loader import render_to_string
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.http import require_POST

from apps.accounts import stepup
from apps.accounts.decorators import stepup_denied_response
from apps.core import audit
from apps.core.monthnav import month_context, month_from_request
from apps.core.months import month_start, prev_month

from . import invoice
from .models import CATEGORY_CHOICES, Payee, Payment, Sale

P = Payment.Status
IMAGE_EXT = (".png", ".jpg", ".jpeg", ".webp", ".pdf")


def payments_view(view):
    """会社の支払いは給与のパスワードで守る（ミドルウェアと二重）。"""
    from functools import wraps

    @wraps(view)
    def wrapped(request, *args, **kwargs):
        if not stepup.is_verified(request, "payroll"):
            return stepup_denied_response(request, "payroll")
        return view(request, *args, **kwargs)

    wrapped.stepup_scope = "payroll"
    return wrapped


def _back(month, anchor=""):
    return redirect(f"/payments/?month={month:%Y-%m}{anchor}")


def _int(v):
    try:
        return int(re.sub(r"[,，円¥￥\s]", "", str(v)))
    except (TypeError, ValueError):
        return None


def _apply_payee(p: Payment) -> None:
    """登録済みの支払先なら、分類と振込先を入れる（読み取った振込先がある時はそちらを優先）。"""
    payee = Payee.objects.filter(name=p.payee_name).first() if p.payee_name else None
    if payee:
        p.payee = payee
        p.category = p.category or payee.category
        p.bank = p.bank or payee.bank


def _read_invoice(pk: int) -> None:
    p = Payment.objects.get(pk=pk)
    try:
        with p.file.open("rb") as fh:
            data = fh.read()
        if (p.original_name or "").lower().endswith(".pdf") and b"/Encrypt" in data[:200000]:
            raise ValueError("encrypted")  # パスワード付きPDFは読めない
        text = invoice.text_from_file(data, p.original_name or p.file.name)
        g = invoice.guess(text, own_company=settings.COMPANY_NAME, known_payees=list(Payee.objects.values_list("name", flat=True)),
                          today=timezone.localdate())
        p.ocr_text = text[:8000]
        p.payee_name = g.payee[:200]
        p.amount = g.amount
        p.due_date = g.due_date
        p.bank = g.bank
        _apply_payee(p)
        p.status = P.DRAFT
        p.error_message = "" if (g.amount and g.payee) else "読み取れなかった項目があります。確認して入力してください。"
        if p.amount and p.payee_name and Payment.objects.filter(month=p.month, payee_name=p.payee_name, amount=p.amount).exclude(pk=p.pk).exists():
            # 漏れを防ぐため取り込みはするが、同じ支払いがもうありそうな時は知らせる（重複なら削除してもらう）
            p.error_message = "同じ支払先・金額の支払いがこの月にもうあります。重複なら削除してください。"
    except Exception as e:  # noqa: BLE001
        p.status, p.error_message = P.DRAFT, f"読み取れませんでした（{type(e).__name__}）。手で入力してください。"
        if (p.original_name or "").lower().endswith(".pdf") and b"/Encrypt" in (data if "data" in locals() else b""):
            p.error_message = "パスワード付きのPDFです。メールのPDFを開いて、請求元・金額を入力してください。"
    p.save()


# 読み取りは1件ずつ順番に行う（何枚も同時に読むと、無料サーバーの小さいCPU・メモリでは全部止まってしまうため）
import queue as _queue

_jobs: "_queue.Queue" = _queue.Queue()
_worker_lock = threading.Lock()
_worker = None


def _worker_loop():
    while True:
        kind, pk = _jobs.get()
        close_old_connections()
        try:
            (_read_invoice if kind == "payment" else _read_sale)(pk)
        except Exception:  # noqa: BLE001 — 1件失敗しても次へ
            pass
        finally:
            close_old_connections()
            _jobs.task_done()


def _enqueue(kind: str, pk: int) -> None:
    """読み取りを順番待ちに入れる（経費の読み取りと同じ1本の順番待ち。同じものは二重に入れない）。"""
    from apps.core import jobs

    jobs.submit((kind, pk), _read_invoice if kind == "payment" else _read_sale, pk)


def recover_reading(month) -> int:
    """読み取りが終わっていない請求書を読み直す（サーバーの再起動で止まった分や、メールから入ってまだ読めていない分）。"""
    from datetime import timedelta

    from apps.core import jobs

    if not getattr(settings, "OCR_IN_BACKGROUND", True):
        return 0
    n = 0
    old = timezone.now() - timedelta(minutes=2)
    for p in Payment.objects.filter(month=month).exclude(file=""):
        stuck = p.status == P.PROCESSING and p.created_at < old
        unread = (p.status == P.DRAFT and not p.ocr_text and not p.amount
                  and not p.error_message.startswith(("読み取れませんでした", "パスワード")))
        if (stuck or unread) and not jobs.is_queued(("payment", p.pk)):
            if p.status != P.PROCESSING:
                Payment.objects.filter(pk=p.pk).update(status=P.PROCESSING)
            _enqueue("payment", p.pk)
            n += 1
    return n


def _start_read(pk: int) -> None:
    _enqueue("payment", pk)


def payroll_row(month):
    """給与（個人事業主・インターン）の合計。給与の画面で計算した額から自動で出す（手で入れない）。

    確定前でも計算済みなら含める（支出の見込みが分かるように）。支給なし（0円以下）の人は数えない。
    """
    from apps.payroll.models import PayrollStatement, StatementDelivery

    sts = [st for st in PayrollStatement.objects.filter(month=month, net_amount__isnull=False) if (st.net_amount or 0) > 0]
    if not sts:
        return None
    if Payment.objects.filter(month=month, payee_name__regex=r"(個人事業主|インターン).*給与", amount__gt=0).exclude(status=P.DRAFT).exists():
        return None  # シートから取り込んだ・手で入れた給与の行がある月は、二重に数えない
    confirmed = [st for st in sts if st.status == "confirmed"]
    paid = StatementDelivery.objects.filter(statement__in=sts, paid_at__isnull=False).count()
    return {"amount": sum(st.net_amount for st in sts), "count": len(sts), "paid_count": paid,
            "paid": paid == len(sts), "confirmed": len(confirmed), "unconfirmed": len(sts) - len(confirmed)}


def staff_row(month):
    """正社員の給与（給与＋交通費＋経費）の合計。支払いに「〇〇給与」と手で入れた人は二重に数えない。"""
    from apps.payroll.staff import staff_rows

    rows = staff_rows(month)
    if not rows:
        return None
    manual = [p.payee_name for p in Payment.objects.filter(month=month, payee_name__contains="給与").exclude(status=P.DRAFT)]
    counted, skipped = [], []
    for r in rows:
        family = r["member"].name.replace("\u3000", " ").split(" ")[0]
        (skipped if family and any(family in n for n in manual) else counted).append(r)
    return {"amount": sum(r["total"] for r in counted), "count": len(counted), "skipped": [r["member"].name for r in skipped],
            "unsaved": sum(1 for r in counted if not r["saved"])}


def month_totals(month):
    """その月の売上・支払い・差引（支払いには給与の確定額を含む）。"""
    pays = Payment.objects.filter(month=month, status__in=[P.UNPAID, P.PAID])
    pr = payroll_row(month)
    sr = staff_row(month)
    pay_total = sum(p.amount or 0 for p in pays) + (pr["amount"] if pr else 0) + (sr["amount"] if sr else 0)
    sales = Sale.objects.filter(month=month, state=Sale.State.OK)
    sale_total = sum(x.amount or 0 for x in sales)
    return {"sales": sale_total, "payments": pay_total, "diff": sale_total - pay_total,
            "unpaid": sum(p.amount or 0 for p in pays if p.status == P.UNPAID) + (pr["amount"] if pr and not pr["paid"] else 0),
            "unreceived": sum(x.amount or 0 for x in sales if not x.received)}


@payments_view
def index(request):
    month = month_from_request(request)
    # 止まったままの読み取り（サーバーの再起動など）は、確認待ちにして手で入力できるようにする
    stale = timezone.now() - timedelta(minutes=20)  # 順番に読むので、枚数が多い時は時間がかかる
    Payment.objects.filter(status=P.PROCESSING, created_at__lt=stale).update(
        status=P.DRAFT, error_message="読み取りが終わりませんでした。手で入力してください。")
    ensure_monthly_reminders(month)
    recover_reading(month)  # まだ読めていない請求書（メールから入った分など）を読む
    items = list(Payment.objects.filter(month=month).select_related("payee"))
    if request.GET.get("format") == "csv":
        buf = io.StringIO()
        w = csv.writer(buf)
        w.writerow(["支払先", "金額", "分類", "支払期限", "状態", "支払った日", "振込先", "メモ"])
        for p in items:
            w.writerow([p.payee_name, p.amount or 0, p.category, p.due_date or "", p.get_status_display(),
                        timezone.localtime(p.paid_at).strftime("%Y-%m-%d") if p.paid_at else "", p.bank.replace("\n", " "), p.memo])
        from django.utils.http import content_disposition_header

        resp = HttpResponse("﻿" + buf.getvalue(), content_type="text/csv; charset=utf-8")
        resp["Content-Disposition"] = content_disposition_header(True, f"{month.month}月_会社の支払い.csv")
        return resp
    drafts = [p for p in items if p.status in (P.PROCESSING, P.DRAFT)]
    unpaid = [p for p in items if p.status == P.UNPAID]
    paid = [p for p in items if p.status == P.PAID]
    pr = payroll_row(month)
    totals = month_totals(month)
    total = totals["payments"]
    by_cat: dict[str, int] = {}
    for p in unpaid + paid:
        by_cat[p.category or "未分類"] = by_cat.get(p.category or "未分類", 0) + (p.amount or 0)
    monthly = Payee.objects.filter(monthly=True, monthly_variable=False).exclude(payments__month=month)
    sr = staff_row(month)
    if pr:
        by_cat["給与"] = by_cat.get("給与", 0) + pr["amount"]
    if sr:
        by_cat["給与"] = by_cat.get("給与", 0) + sr["amount"]
    prefill = request.GET.get("add", "")[:2000]
    share_text = _share_text(month, drafts, unpaid, paid, pr, sr, totals)
    return render(request, "payments/index.html", {
        "prefill": prefill, "share_text": share_text,
        **month_context(month), "drafts": drafts, "unpaid": unpaid, "paid": paid, "total": total, "pr": pr, "sr": sr, "totals": totals,
        "tab": "pay", "unpaid_total": totals["unpaid"], "by_cat": sorted(by_cat.items(), key=lambda x: -x[1]),
        "monthly_missing": list(monthly), "processing": any(p.status == P.PROCESSING for p in drafts),
        "processing_count": sum(1 for p in drafts if p.status == P.PROCESSING),
        "retry_count": sum(1 for p in drafts if p.status == P.DRAFT and p.file and p.error_message),
        "categories": CATEGORY_CHOICES, "payees": Payee.objects.all(),
    })


@payments_view
@require_POST
def upload(request):
    month = month_from_request(request)
    files = request.FILES.getlist("files")
    n = 0
    for f in files[:10]:
        if not f.name.lower().endswith(IMAGE_EXT):
            messages.error(request, f"{f.name}: 写真（PNG/JPEG）かPDFを選んでください。")
            continue
        p = Payment.objects.create(month=month, status=P.PROCESSING, file=f, original_name=f.name[:255], created_by=request.user)
        audit.log("payments.upload", target=p, after={"file": f.name}, user=request.user)
        if getattr(settings, "OCR_IN_BACKGROUND", True):
            transaction.on_commit(lambda pk=p.pk: _start_read(pk))
        else:
            _read_invoice(p.pk)
        n += 1
    if n:
        messages.success(request, f"{n}件の請求書を読み取っています。終わったら「確認待ち」に出ます。")
    return _back(month)


@payments_view
def edit(request, pk=None):
    p = get_object_or_404(Payment, pk=pk) if pk else Payment(month=month_from_request(request), status=P.UNPAID)
    if request.method == "POST":
        before = {"支払先": p.payee_name, "金額": p.amount, "状態": p.get_status_display()} if p.pk else None
        if request.POST.get("action") == "delete" and p.pk:
            if p.status == P.PAID:
                messages.error(request, "支払い済みの支払いは消せません（先に「未払いに戻す」）。")
                return redirect("payments:edit", pk=p.pk)
            audit.log("payments.delete", target=p, before=before, user=request.user)
            month = p.month
            p.delete()
            messages.success(request, "削除しました。")
            return _back(month)
        name = request.POST.get("payee_name", "").strip()
        amount = _int(request.POST.get("amount"))
        if not name or amount is None:
            messages.error(request, "支払先と金額を入れてください。")
        else:
            p.payee_name = name[:200]
            p.amount = amount
            p.category = request.POST.get("category", "").strip()[:50]
            p.bank = request.POST.get("bank", "").strip()[:500]
            p.memo = request.POST.get("memo", "").strip()[:255]
            due = request.POST.get("due_date") or None
            p.due_date = date.fromisoformat(due) if due else None
            m = request.POST.get("month")
            if m:
                p.month = month_start(date.fromisoformat(m + "-01"))
            if p.status in (P.DRAFT, P.PROCESSING):
                p.status = P.UNPAID
            p.error_message = ""
            if not p.created_by_id:
                p.created_by = request.user
            # 支払先を覚える（次回から分類・振込先を自動で入れる）
            payee, _ = Payee.objects.get_or_create(name=p.payee_name)
            payee.category = p.category or payee.category
            payee.bank = p.bank or payee.bank
            if request.POST.get("monthly_variable"):
                # 毎月この支払先を「確認待ち」に自動で出す。金額は毎回、請求書を見て入れる
                payee.monthly, payee.monthly_variable, payee.monthly_amount = True, True, None
            elif request.POST.get("monthly"):
                payee.monthly, payee.monthly_variable, payee.monthly_amount = True, False, p.amount
            elif request.POST.get("monthly_shown"):
                payee.monthly, payee.monthly_variable = False, False
            payee.save()
            p.payee = payee
            p.save()
            audit.log("payments.save", target=p, before=before,
                      after={"支払先": p.payee_name, "金額": p.amount, "分類": p.category, "状態": p.get_status_display()}, user=request.user)
            messages.success(request, f"{p.payee_name} {p.amount:,}円 を保存しました。")
            return _back(p.month)
    return render(request, "payments/edit.html", {
        "p": p, "categories": CATEGORY_CHOICES, "payees": Payee.objects.all(),
        "month": p.month, "month_param": f"{p.month:%Y-%m}",
        "is_monthly": bool(p.payee and p.payee.monthly and not p.payee.monthly_variable),
        "is_monthly_variable": bool(p.payee and p.payee.monthly_variable),
    })


@payments_view
@require_POST
def toggle_paid(request, pk):
    p = get_object_or_404(Payment, pk=pk)
    if p.status not in (P.UNPAID, P.PAID):
        return JsonResponse({"detail": "先に内容を確認して保存してください。"}, status=400)
    on = request.POST.get("on") == "1"
    p.status = P.PAID if on else P.UNPAID
    p.paid_at, p.paid_by = (timezone.now(), request.user) if on else (None, None)
    p.save()
    audit.log("payments.paid" if on else "payments.unpaid", target=p, after={"支払先": p.payee_name, "金額": p.amount}, user=request.user)
    return JsonResponse({"ok": True, "on": on, "at": timezone.localtime(p.paid_at).strftime("%-m/%-d") if on else ""})


@payments_view
@require_POST
def quick_edit(request, pk):
    """一覧から金額・振込先をその場で直す（支払い済みでも直せる）。"""
    p = get_object_or_404(Payment, pk=pk)
    before = {"支払先": p.payee_name, "金額": p.amount, "振込先": p.bank, "状態": p.get_status_display()}
    if request.POST.get("delete") == "1":
        audit.log("payments.delete", target=p, before=before, user=request.user)
        p.delete()
        return JsonResponse({"ok": True, "deleted": True})
    if "amount" in request.POST:
        amount = _int(request.POST.get("amount"))
        if amount is None or amount < 0:
            return JsonResponse({"detail": "金額を数字で入れてください。"}, status=400)
        p.amount = amount
    if "bank" in request.POST:
        p.bank = request.POST.get("bank", "").strip()[:500]
        if p.payee_id:
            Payee.objects.filter(pk=p.payee_id).update(bank=p.bank)  # 次回から同じ振込先を自動で入れる
    if p.status in (P.DRAFT, P.PROCESSING) and p.amount:
        p.status = P.UNPAID
    p.save()
    audit.log("payments.quick_edit", target=p, before=before, after={"金額": p.amount, "振込先": p.bank}, user=request.user)
    return JsonResponse({"ok": True, "amount": p.amount})


def _share_text(month, drafts, unpaid, paid, pr, sr, totals) -> str:
    """代表の支払いを、LINEなどにそのまま貼れる文にする（どこに・何の支払いが・いくら・合計）。"""
    def yen(v):
        return f"{(v or 0):,}円"

    def line(p):
        extra = []
        if p.due_date:
            extra.append(f"期限 {p.due_date.month}/{p.due_date.day}")
        if p.category:
            extra.append(p.category)
        return f"・{p.payee_name or '（請求元未確認）'} {yen(p.amount) if p.amount else '金額未入力'}" + (f"（{'・'.join(extra)}）" if extra else "")

    today = timezone.localdate()
    out = [f"【{month.month}月の支払い】{today.month}/{today.day}時点"]
    unpaid_total = sum(p.amount or 0 for p in unpaid)
    out += ["", f"■未払い {len(unpaid)}件 {yen(unpaid_total)}"] + [line(p) for p in unpaid]
    if drafts:
        out += ["", f"■確認待ち {len(drafts)}件 {yen(sum(p.amount or 0 for p in drafts))}"] + [line(p) for p in drafts]
    if paid:
        out += ["", f"■支払い済 {len(paid)}件 {yen(sum(p.amount or 0 for p in paid))}"] + [line(p) for p in paid]
    if pr or sr:
        out += ["", "■給与"]
        if pr:
            out.append(f"・個人事業主・インターン・代理店 {pr['count']}人 {yen(pr['amount'])}（振込 {pr['paid_count']}/{pr['count']}人）")
        if sr:
            out.append(f"・正社員 {sr['count']}人 {yen(sr['amount'])}（交通費・経費込み）")
    out += ["", "━━━━━━━━", f"支出合計 {yen(totals['payments'])}", f"うち未払い {yen(totals['unpaid'])}"]
    if drafts:
        out.append(f"※確認待ち {len(drafts)}件は合計に入っていません")
    return "\n".join(out)


def ensure_monthly_reminders(month):
    """毎月の支払いを、その月に自動で入れる（今月以降だけ。入れ忘れ防止）。"""
    if month < timezone.localdate().replace(day=1):
        return 0
    n = 0
    for payee in Payee.objects.filter(monthly=True).exclude(payments__month=month):
        if payee.monthly_variable or payee.monthly_amount is None:
            # 金額が毎月変わる（パスワード付きの請求書など）→ 確認待ちに出して、金額を入れてもらう
            Payment.objects.create(month=month, payee=payee, payee_name=payee.name, category=payee.category, bank=payee.bank,
                                   status=P.DRAFT, error_message="毎月の請求書です。請求書を見て金額を入れてください。")
        else:
            # 毎月同じ金額（家賃・返済など）→ そのまま未払いに入れる
            Payment.objects.create(month=month, payee=payee, payee_name=payee.name, amount=payee.monthly_amount,
                                   category=payee.category, bank=payee.bank, status=P.UNPAID, memo="毎月の支払い（自動）")
        n += 1
    return n


@payments_view
@require_POST
def add_monthly(request):
    """毎月の支払い（家賃など）を、この月の分としてまとめて入れる。"""
    month = month_from_request(request)
    n = 0
    for payee in Payee.objects.filter(monthly=True, monthly_variable=False).exclude(payments__month=month):
        Payment.objects.create(month=month, payee=payee, payee_name=payee.name, amount=payee.monthly_amount,
                               category=payee.category, bank=payee.bank, status=P.UNPAID, created_by=request.user)
        n += 1
    audit.log("payments.add_monthly", target_type="payments_month", target_id=month.isoformat(), after={"件数": n}, user=request.user)
    messages.success(request, f"毎月の支払いを {n}件 入れました。金額が違う月は押して直してください。")
    return _back(month)


@payments_view
def invoice_file(request, pk):
    p = get_object_or_404(Payment, pk=pk)
    if not p.file:
        raise Http404
    return FileResponse(p.file.open("rb"), filename=p.original_name or "invoice", as_attachment=False)


@payments_view
@require_POST
def import_sheet(request):
    """今まで使っていた収支表（Excel）の「支払い入力」を取り込む。同じ月・同じ支払先・同じ金額は二重に入れない。"""
    import openpyxl

    f = request.FILES.get("file")
    month = month_from_request(request)
    if not f or not f.name.lower().endswith(".xlsx"):
        messages.error(request, "Excel（.xlsx）を選んでください。")
        return _back(month)
    wb = openpyxl.load_workbook(f, data_only=True, read_only=True)
    added = 0
    with transaction.atomic():
        for ws in wb.worksheets:
            title = str(ws.cell(1, 1).value or "")
            m = re.search(r"(20\d{2})年\s*(\d{1,2})月", title)
            if not m or "収支" not in title:
                continue
            sheet_month = date(int(m[1]), int(m[2]), 1)
            for row in ws.iter_rows(min_row=9, min_col=1, max_col=3, values_only=True):
                client, amount, status = (list(row) + [None] * 3)[:3]
                amount = _int(amount)
                if not client or amount is None or Sale.objects.filter(month=sheet_month, client=str(client).strip(), amount=amount).exists():
                    continue
                done = "済" in str(status or "")
                Sale.objects.create(month=sheet_month, client=str(client).strip()[:200], amount=amount, received=done,
                                    received_at=timezone.now() if done else None, created_by=request.user)
                added += 1
            for row in ws.iter_rows(min_row=9, min_col=4, max_col=8, values_only=True):
                name, amount, status, cat, note = (list(row) + [None] * 5)[:5]
                amount = _int(amount)
                if not name or amount is None:
                    continue
                name = str(name).strip()
                if Payment.objects.filter(month=sheet_month, payee_name=name, amount=amount).exists():
                    continue
                payee, _ = Payee.objects.get_or_create(name=name, defaults={"category": str(cat or "")[:50]})
                paid = "済" in str(status or "")
                Payment.objects.create(month=sheet_month, payee=payee, payee_name=name, amount=amount,
                                       category=str(cat or payee.category or "")[:50], memo=str(note or "")[:255],
                                       status=P.PAID if paid else P.UNPAID, paid_at=timezone.now() if paid else None,
                                       created_by=request.user)
                added += 1
    audit.log("payments.import_sheet", target_type="payments", target_id="sheet", after={"file": f.name, "件数": added}, user=request.user)
    messages.success(request, f"シートから {added}件 取り込みました。")
    return _back(month)



def _read_sale(pk: int) -> None:
    x = Sale.objects.get(pk=pk)
    try:
        with x.file.open("rb") as fh:
            data = fh.read()
        text = invoice.text_from_file(data, x.original_name or x.file.name)
        clients = sorted(set(Sale.objects.exclude(client="").values_list("client", flat=True)))
        g = invoice.guess_sale(text, own_company=settings.COMPANY_NAME, known_clients=clients, today=timezone.localdate())
        x.ocr_text, x.client, x.amount, x.due_date = text[:8000], g.payee[:200], g.amount, g.due_date
        x.error_message = "" if (g.amount and g.payee) else "読み取れなかった項目があります。確認して入力してください。"
    except Exception as e:  # noqa: BLE001
        x.error_message = f"読み取れませんでした（{type(e).__name__}）。手で入力してください。"
    x.state = Sale.State.DRAFT
    x.save()


def _start_sale_read(pk: int) -> None:
    _enqueue("sale", pk)


@payments_view
@require_POST
def sale_upload(request):
    month = month_from_request(request)
    n = 0
    for f in request.FILES.getlist("files")[:10]:
        if not f.name.lower().endswith(IMAGE_EXT):
            messages.error(request, f"{f.name}: 写真（PNG/JPEG）かPDFを選んでください。")
            continue
        x = Sale.objects.create(month=month, state=Sale.State.PROCESSING, file=f, original_name=f.name[:255], created_by=request.user)
        audit.log("payments.sale_upload", target=x, after={"file": f.name}, user=request.user)
        if getattr(settings, "OCR_IN_BACKGROUND", True):
            transaction.on_commit(lambda pk=x.pk: _start_sale_read(pk))
        else:
            _read_sale(x.pk)
        n += 1
    if n:
        messages.success(request, f"{n}件を読み取っています。終わったら「確認待ち」に出ます。")
    return redirect(f"/payments/sales/?month={month:%Y-%m}")


@payments_view
def sale_file(request, pk):
    x = get_object_or_404(Sale, pk=pk)
    if not x.file:
        raise Http404
    return FileResponse(x.file.open("rb"), filename=x.original_name or "file", as_attachment=False)


@payments_view
def sales(request):
    month = month_from_request(request)
    stale = timezone.now() - timedelta(minutes=20)
    Sale.objects.filter(state=Sale.State.PROCESSING, created_at__lt=stale).update(
        state=Sale.State.DRAFT, error_message="読み取りが終わりませんでした。手で入力してください。")
    items = list(Sale.objects.filter(month=month))
    ok = [x for x in items if x.state == Sale.State.OK]
    drafts = [x for x in items if x.state != Sale.State.OK]
    return render(request, "payments/sales.html", {
        **month_context(month), "tab": "sales", "totals": month_totals(month), "drafts": drafts,
        "processing": any(x.state == Sale.State.PROCESSING for x in drafts),
        "waiting": [x for x in ok if not x.received], "received": [x for x in ok if x.received],
    })


@payments_view
def sale_edit(request, pk=None):
    x = get_object_or_404(Sale, pk=pk) if pk else Sale(month=month_from_request(request))
    if request.method == "POST":
        if request.POST.get("action") == "delete" and x.pk:
            audit.log("payments.sale_delete", target=x, before={"取引先": x.client, "金額": x.amount}, user=request.user)
            month = x.month
            x.delete()
            messages.success(request, "削除しました。")
            return redirect(f"/payments/sales/?month={month:%Y-%m}")
        client = request.POST.get("client", "").strip()
        amount = _int(request.POST.get("amount"))
        if not client or amount is None:
            messages.error(request, "取引先と金額を入れてください。")
        else:
            before = {"取引先": x.client, "金額": x.amount} if x.pk else None
            x.client, x.amount, x.memo = client[:200], amount, request.POST.get("memo", "").strip()[:255]
            due = request.POST.get("due_date") or None
            x.due_date = date.fromisoformat(due) if due else None
            x.state, x.error_message = Sale.State.OK, ""
            m = request.POST.get("month")
            if m:
                x.month = month_start(date.fromisoformat(m + "-01"))
            received = bool(request.POST.get("received"))
            if received and not x.received:
                x.received_at = timezone.now()
            if not received:
                x.received_at = None
            x.received = received
            if not x.created_by_id:
                x.created_by = request.user
            x.save()
            audit.log("payments.sale_save", target=x, before=before, after={"取引先": x.client, "金額": x.amount,
                                                                            "入金": "済" if x.received else "未"}, user=request.user)
            messages.success(request, f"{x.client} {x.amount:,}円 を保存しました。")
            return redirect(f"/payments/sales/?month={x.month:%Y-%m}")
    return render(request, "payments/sale_edit.html", {"x": x, "month": x.month, "month_param": f"{x.month:%Y-%m}",
                                                       "clients": sorted(set(Sale.objects.values_list("client", flat=True)))})


@payments_view
@require_POST
def sale_toggle(request, pk):
    x = get_object_or_404(Sale, pk=pk)
    on = request.POST.get("on") == "1"
    x.received, x.received_at = on, (timezone.now() if on else None)
    x.save()
    audit.log("payments.sale_received" if on else "payments.sale_unreceived", target=x,
              after={"取引先": x.client, "金額": x.amount}, user=request.user)
    return JsonResponse({"ok": True, "on": on})


@payments_view
def yearly(request):
    """年間収支：月ごとの売上・支払い・差引（直近12か月）。"""
    month = month_from_request(request)
    months = [month]
    for _ in range(11):
        months.append(prev_month(months[-1]))
    months.reverse()
    rows = [{"month": m, **month_totals(m)} for m in months]
    rows = [r for r in rows if r["sales"] or r["payments"]] or rows[-1:]
    return render(request, "payments/yearly.html", {
        **month_context(month), "tab": "year", "rows": rows,
        "sum": {k: sum(r[k] for r in rows) for k in ("sales", "payments", "diff")},
    })



@payments_view
@require_POST
def reread(request, pk):
    """読み取りが止まった・うまく読めなかった請求書を、もう一度読み取る。"""
    p = get_object_or_404(Payment, pk=pk, status__in=[P.DRAFT, P.PROCESSING, P.UNPAID])
    if not p.file:
        messages.error(request, "請求書のファイルがありません。")
        return _back(p.month)
    Payment.objects.filter(pk=p.pk).update(status=P.PROCESSING, error_message="", created_at=timezone.now())
    if getattr(settings, "OCR_IN_BACKGROUND", True):
        _start_read(p.pk)
    else:
        _read_invoice(p.pk)
    messages.success(request, "もう一度読み取っています。")
    return _back(p.month)


@payments_view
@require_POST
def reread_all(request):
    """この月の、読み取れなかった請求書をまとめて読み直す。"""
    month = month_from_request(request)
    targets = list(Payment.objects.filter(month=month, status=P.DRAFT).exclude(file="").exclude(error_message=""))
    for p in targets:
        Payment.objects.filter(pk=p.pk).update(status=P.PROCESSING, error_message="", created_at=timezone.now())
        if getattr(settings, "OCR_IN_BACKGROUND", True):
            _start_read(p.pk)
        else:
            _read_invoice(p.pk)
    messages.success(request, f"{len(targets)}件を順番に読み直しています。")
    return _back(month)


def _save_payee(name, category, bank):
    payee, _ = Payee.objects.get_or_create(name=name)
    changed = False
    if category and payee.category != category:
        payee.category, changed = category, True
    if bank and not payee.bank:
        payee.bank, changed = bank, True
    if changed:
        payee.save()
    return payee


@payments_view
def bulk_edit(request):
    """一覧のまま、支払先・金額・分類・期限をまとめて直す。確認待ちは保存すると確認済み（未払い）になる。"""
    month = month_from_request(request)
    items = list(Payment.objects.filter(month=month).exclude(status=P.PROCESSING).order_by("status", "due_date", "id"))
    if request.method == "POST":
        saved, errors = 0, []
        with transaction.atomic():
            for p in items:
                key = str(p.pk)
                if f"name_{key}" not in request.POST:
                    continue
                if request.POST.get(f"del_{key}") and p.status != P.PAID:
                    audit.log("payments.delete", target=p, before={"支払先": p.payee_name, "金額": p.amount}, user=request.user)
                    p.delete()
                    saved += 1
                    continue
                name = request.POST.get(f"name_{key}", "").strip()
                amount = _int(request.POST.get(f"amount_{key}"))
                cat = request.POST.get(f"cat_{key}", "").strip()[:50]
                due = request.POST.get(f"due_{key}") or None
                if not name or amount is None:
                    if p.status == P.DRAFT and not name and amount is None:
                        continue  # 何も入れていない確認待ちはそのまま
                    errors.append(f"{p.payee_name or p.original_name}: 支払先と金額を入れてください")
                    continue
                new_due = date.fromisoformat(due) if due else None
                if (name, amount, cat, new_due) == (p.payee_name, p.amount, p.category, p.due_date) and p.status != P.DRAFT:
                    continue
                before = {"支払先": p.payee_name, "金額": p.amount, "分類": p.category}
                p.payee_name, p.amount, p.category, p.due_date = name[:200], amount, cat, new_due
                p.payee = _save_payee(p.payee_name, p.category, p.bank)
                p.bank = p.bank or p.payee.bank
                if p.status == P.DRAFT:
                    p.status, p.error_message = P.UNPAID, ""
                p.save()
                audit.log("payments.save", target=p, before=before, after={"支払先": p.payee_name, "金額": p.amount, "分類": p.category},
                          user=request.user)
                saved += 1
        if saved:
            messages.success(request, f"{saved}件を保存しました。")
        for e in errors[:10]:
            messages.error(request, e)
        return redirect(f"/payments/bulk/?month={month:%Y-%m}" if errors else f"/payments/?month={month:%Y-%m}")
    return render(request, "payments/bulk.html", {
        **month_context(month), "items": items, "categories": CATEGORY_CHOICES, "payees": Payee.objects.all(), "kind": "pay",
    })


@payments_view
def sales_bulk_edit(request):
    """売上を一覧のまままとめて直す。"""
    month = month_from_request(request)
    items = list(Sale.objects.filter(month=month).exclude(state=Sale.State.PROCESSING).order_by("state", "received", "id"))
    if request.method == "POST":
        saved, errors = 0, []
        with transaction.atomic():
            for x in items:
                key = str(x.pk)
                if f"name_{key}" not in request.POST:
                    continue
                if request.POST.get(f"del_{key}"):
                    audit.log("payments.sale_delete", target=x, before={"取引先": x.client, "金額": x.amount}, user=request.user)
                    x.delete()
                    saved += 1
                    continue
                name = request.POST.get(f"name_{key}", "").strip()
                amount = _int(request.POST.get(f"amount_{key}"))
                due = request.POST.get(f"due_{key}") or None
                if not name or amount is None:
                    if x.state == Sale.State.DRAFT and not name and amount is None:
                        continue
                    errors.append(f"{x.client or x.original_name}: 取引先と金額を入れてください")
                    continue
                new_due = date.fromisoformat(due) if due else None
                if (name, amount, new_due) == (x.client, x.amount, x.due_date) and x.state == Sale.State.OK:
                    continue
                before = {"取引先": x.client, "金額": x.amount}
                x.client, x.amount, x.due_date = name[:200], amount, new_due
                x.state, x.error_message = Sale.State.OK, ""
                x.save()
                audit.log("payments.sale_save", target=x, before=before, after={"取引先": x.client, "金額": x.amount}, user=request.user)
                saved += 1
        if saved:
            messages.success(request, f"{saved}件を保存しました。")
        for e in errors[:10]:
            messages.error(request, e)
        return redirect(f"/payments/sales/bulk/?month={month:%Y-%m}" if errors else f"/payments/sales/?month={month:%Y-%m}")
    clients = sorted(set(Sale.objects.exclude(client="").values_list("client", flat=True)))
    return render(request, "payments/bulk.html", {**month_context(month), "items": items, "clients": clients, "kind": "sale"})


@payments_view
@require_POST
def text_import(request):
    """口頭・LINEで言われた支払い（「家賃 30,000円 支払い済」など）を、1行1件で取り込む。"""
    month = month_from_request(request)
    # 「毎月」と書いた行は、毎月の支払い（家賃など）として覚える（次の月から「毎月の支払いを入れる」で自動）
    lines, monthly = [], set()
    for raw in request.POST.get("text", "").splitlines():
        is_monthly = "毎月" in raw
        for t in invoice.parse_text_lines(raw.replace("毎月", " ")):
            lines.append(t)
            if is_monthly:
                monthly.add(id(t))
    if not lines:
        messages.error(request, "「名前 金額」の行が見つかりませんでした（例：家賃 30,000円 支払い済）。")
        return _back(month)
    with transaction.atomic():
        for t in lines:
            if id(t) in monthly:
                Payee.objects.update_or_create(name=t.name, defaults={"monthly": True, "monthly_variable": False,
                                                                       "monthly_amount": t.amount})
            payee = Payee.objects.filter(name=t.name).first()
            cat = t.category or (payee.category if payee else "")
            p = Payment.objects.create(month=month, payee_name=t.name, amount=t.amount, category=cat,
                                       bank=payee.bank if payee else "", payee=_save_payee(t.name, cat, ""),
                                       status=P.PAID if t.done else P.UNPAID, paid_at=timezone.now() if t.done else None,
                                       paid_by=request.user if t.done else None, created_by=request.user, memo="文で入力")
            audit.log("payments.text_import", target=p, after={"支払先": p.payee_name, "金額": p.amount, "状態": p.get_status_display()},
                      user=request.user)
    messages.success(request, f"{len(lines)}件を入れました。" + (f"うち{len(monthly)}件は毎月の支払いとして覚えました。" if monthly else "")
                     + "違う所は金額の✎で直せます。")
    return _back(month)


@payments_view
@require_POST
def sales_text_import(request):
    month = month_from_request(request)
    lines = invoice.parse_text_lines(request.POST.get("text", ""))
    if not lines:
        messages.error(request, "「取引先 金額」の行が見つかりませんでした（例：〇〇株式会社 146,000円 入金済）。")
        return redirect(f"/payments/sales/?month={month:%Y-%m}")
    with transaction.atomic():
        for t in lines:
            x = Sale.objects.create(month=month, client=t.name, amount=t.amount, received=t.done,
                                    received_at=timezone.now() if t.done else None, memo="文で入力", created_by=request.user)
            audit.log("payments.sale_text_import", target=x, after={"取引先": x.client, "金額": x.amount}, user=request.user)
    messages.success(request, f"{len(lines)}件を入れました。")
    return redirect(f"/payments/sales/?month={month:%Y-%m}")


@payments_view
def statement(request):
    """収支表：その月の売上と支出の一覧（スプレッドシートと同じ形）。支出には給与の確定額を自動で入れる。"""
    month = month_from_request(request)
    sales = list(Sale.objects.filter(month=month, state=Sale.State.OK).order_by("id"))
    pays = list(Payment.objects.filter(month=month, status__in=[P.UNPAID, P.PAID]).order_by("id"))
    pr = payroll_row(month)
    return render(request, "payments/statement.html", {
        **month_context(month), "tab": "list", "totals": month_totals(month), "sales": sales, "pays": pays, "pr": pr,
        "sr": staff_row(month),
    })


@payments_view
def mail_setup(request):
    """メールの請求書を自動で取り込む設定（Gmail のスクリプトに貼る内容を出す）。"""
    from . import inbox

    if request.method == "POST" and request.POST.get("action") == "reset":
        inbox.reset_token()
        audit.log("payments.mail_token_reset", target_type="payments", target_id="inbox", user=request.user)
        messages.success(request, "合言葉を作り直しました。Gmail のスクリプトも新しい内容に貼り替えてください。")
        return redirect("payments:mail_setup")
    token = inbox.get_token(create=True)
    url = request.build_absolute_uri("/inbox/invoices/")
    if url.startswith("http://") and not settings.DEBUG:
        url = "https://" + url[len("http://"):]
    script = render_to_string("payments/mail_script.gs", {"url": url, "token": token})
    recent = Payment.objects.filter(source_key__startswith="mail:").order_by("-created_at")[:10]
    from datetime import datetime

    from apps.core.models import SiteSetting

    last = SiteSetting.get("invoice_inbox_last")
    last_at = timezone.localtime(datetime.fromisoformat(last)) if last else None
    return render(request, "payments/mail_setup.html", {"script": script, "recent": recent, "tab": "pay", "last_at": last_at,
                                                         **month_context(timezone.localdate().replace(day=1))})
