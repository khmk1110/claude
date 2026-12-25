"""メールで届いた請求書を自動で「確認待ち」に入れる。

Gmail に置いた小さなスクリプト（Google Apps Script）が、「請求書」が入ったメールの添付（なければ本文）を
ここへ送る。合言葉（トークン）が合う時だけ受け取る。読み取りは画面から読み込んだ時と同じ仕組み。
同じメールの同じ添付は二重に入れない。
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import secrets

from django.conf import settings
from django.core.files.base import ContentFile
from django.db import transaction
from django.http import JsonResponse
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST

from apps.core import audit
from apps.core.models import SiteSetting

from .models import Payee, Payment

TOKEN_KEY = "invoice_inbox_token"
OK_EXT = (".pdf", ".png", ".jpg", ".jpeg")
MAX_FILES = 10
MAX_BYTES = 15 * 1024 * 1024


def get_token(create: bool = False) -> str:
    t = SiteSetting.get(TOKEN_KEY)
    if not t and create:
        t = secrets.token_urlsafe(32)
        SiteSetting.objects.update_or_create(key=TOKEN_KEY, defaults={"value": t})
    return t


def reset_token() -> str:
    t = secrets.token_urlsafe(32)
    SiteSetting.objects.update_or_create(key=TOKEN_KEY, defaults={"value": t})
    return t


def _month_now():
    d = timezone.localdate()
    return d.replace(day=1)


def pay_month(received=None, due=None):
    """どの月の支払いに入れるか：メールが届いた月（当月払いの請求書が多いため）。違う時は画面で直す。"""
    from datetime import date

    d = received or timezone.localdate()
    return date(d.year, d.month, 1)


def _received(data):
    from datetime import datetime

    try:
        return timezone.localtime(datetime.fromisoformat(str(data.get("date", "")).replace("Z", "+00:00"))).date()
    except (ValueError, TypeError):
        return None


def month_from_text(text: str, today=None):
    """件名・本文・請求書に「11月分」「2026年11月分」とあれば、その月（年は今に一番近い年）。なければ None。"""
    import re
    import unicodedata
    from datetime import date

    t = unicodedata.normalize("NFKC", text or "")
    m = re.search(r"(?:(20\d\d)\s*年\s*)?(1[0-2]|0?[1-9])\s*月\s*分", t)
    if not m:
        return None
    today = today or timezone.localdate()
    mo = int(m.group(2))
    if m.group(1):
        return date(int(m.group(1)), mo, 1)
    year = today.year
    if mo - today.month > 6:  # 1月に「12月分」が届いた時などは去年
        year -= 1
    elif today.month - mo > 6:  # 12月に「1月分」が届いた時は来年
        year += 1
    return date(year, mo, 1)


def _norm(t: str) -> str:
    import re
    import unicodedata

    t = unicodedata.normalize("NFKC", t or "").lower()
    return re.sub(r"(株式会社|有限会社|合同会社|\(株\)|\s)", "", t)


def _reminder_for(sender: str, subject: str, month=None):
    """毎月自動で出している「金額は毎回入れる」支払いのうち、差出人・件名に支払先の名前があるもの（請求書をそこに付ける）。"""
    from .views import P

    text = _norm(sender) + " " + _norm(subject)
    for p in Payment.objects.filter(month=month or _month_now(), status=P.DRAFT, file="", payee__monthly_variable=True).select_related("payee"):
        key = _norm(p.payee_name)
        if key and key in text:
            return p
    return None


@csrf_exempt
@require_POST
def receive(request):
    expected = get_token()
    given = request.headers.get("X-Inbox-Token", "")
    if not expected or not hmac.compare_digest(given.encode(), expected.encode()):
        return JsonResponse({"detail": "forbidden"}, status=403)
    try:
        data = json.loads(request.body.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return JsonResponse({"detail": "bad json"}, status=400)
    # 最後に届いた日時（設定の画面で「つながっているか」を見られるように）
    SiteSetting.objects.update_or_create(key="invoice_inbox_last", defaults={"value": timezone.now().isoformat()})
    if data.get("ping"):
        return JsonResponse({"ok": True, "created": 0})
    msg_id = str(data.get("message_id", ""))[:80]
    subject = str(data.get("subject", ""))[:120]
    sender = str(data.get("from", ""))[:120]
    body = str(data.get("body", ""))[:20000]
    memo = f"メール：{subject}（{sender}）"[:255]
    from .views import P, _start_read, _apply_payee

    created = []
    files = [a for a in (data.get("attachments") or []) if str(a.get("name", "")).lower().endswith(OK_EXT)][:MAX_FILES]
    for a in files:
        try:
            raw = base64.b64decode(a.get("data", ""), validate=False)
        except (ValueError, TypeError):
            continue
        if not raw or len(raw) > MAX_BYTES:
            continue
        key = f"mail:{msg_id}:{hashlib.sha256(raw).hexdigest()[:16]}"
        if Payment.objects.filter(source_key=key).exists():
            continue
        name = str(a.get("name"))[:255]
        month = pay_month(_received(data))
        p = _reminder_for(sender, subject, month) or Payment(month=month, status=P.PROCESSING)
        p.status, p.original_name, p.memo, p.source_key = P.PROCESSING, name, memo, key
        p.file.save(f"mail_{key[-16:]}_{name[-60:]}", ContentFile(raw), save=False)
        p.save()
        created.append(p.pk)
        if getattr(settings, "OCR_IN_BACKGROUND", True):
            transaction.on_commit(lambda pk=p.pk: _start_read(pk))
        else:
            from .views import _read_invoice

            _read_invoice(p.pk)
    if not files and body.strip():
        # 添付がないメール：本文から請求元・金額・期限・振込先を読む
        key = f"mail:{msg_id}:body"
        if not Payment.objects.filter(source_key=key).exists():
            from . import invoice

            g = invoice.guess(body, own_company=settings.COMPANY_NAME,
                              known_payees=list(Payee.objects.values_list("name", flat=True)), today=timezone.localdate())
            p = Payment(month=pay_month(_received(data)), status=P.DRAFT, ocr_text=body[:8000], payee_name=(g.payee or sender)[:200],
                        amount=g.amount, due_date=g.due_date, bank=g.bank, memo=memo, source_key=key,
                        error_message="メールの本文から読み取りました。金額などを確認してください。")
            _apply_payee(p)
            p.save()
            created.append(p.pk)
    if created:
        audit.log("payments.mail_inbox", target_type="payments.Payment", target_id=",".join(map(str, created)),
                  target_repr=subject, after={"件数": len(created), "差出人": sender})
    return JsonResponse({"ok": True, "created": len(created)})
