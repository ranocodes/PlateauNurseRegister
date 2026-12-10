import mimetypes
from io import BytesIO

import qrcode
from django.conf import settings
from django.contrib.auth.decorators import login_required
from django.core import signing
from django.core.exceptions import PermissionDenied
from django.http import FileResponse, Http404, HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect
from django.views.decorators.csrf import csrf_exempt
from django_ratelimit.decorators import ratelimit

from .models import LicenceDocument, Nurse
from .permissions import can_view_documents, can_view_nurse_photo, is_staff_reviewer


def public_verify_rate(request, group=None):
    return settings.PUBLIC_VERIFY_RATE


def ratelimited(request, exception=None):
    return HttpResponse("Too many requests. Try again later.", status=429)


def _frontend_redirect(path):
    return redirect(f"{settings.FRONTEND_BASE_URL}{path}")


def home(request):
    return _frontend_redirect("/")


def register(request):
    return _frontend_redirect("/nurse/register")


def registration_success(request, pk):
    return _frontend_redirect("/nurse/dashboard")


def verify(request):
    return _frontend_redirect("/verify")


def verify_result(request, nanm_id):
    return _frontend_redirect(f"/verify/{nanm_id}")


def approval_confirmation(request, pk):
    return _frontend_redirect("/admin/nurses")


def card(request, pk):
    return _frontend_redirect("/nurse/id-card")


def signed_card(request, token):
    return _frontend_redirect(f"/card/{token}")


def hr_registration(request):
    return _frontend_redirect("/hospital/register")


def approve_hr_registration(request, pk):
    return _frontend_redirect("/admin/facilities?tab=review")


def renew_nurse(request, nurse_pk):
    return _frontend_redirect("/nurse/licence")


@login_required
def protected_document(request, pk):
    if not can_view_documents(request.user):
        raise PermissionDenied

    document = get_object_or_404(
        LicenceDocument.objects.select_related("nurse__employer"),
        pk=pk,
    )
    return _serve_media(document.file)


@login_required
def protected_nurse_photo(request, pk):
    nurse = get_object_or_404(Nurse.objects.select_related("employer"), pk=pk)
    if not can_view_nurse_photo(request.user, nurse):
        raise PermissionDenied

    return _serve_media(nurse.photo)


def _serve_media(field_file):
    if not field_file:
        raise Http404

    try:
        handle = field_file.open("rb")
    except (NotImplementedError, OSError, ValueError) as exc:
        raise Http404 from exc

    content_type = (
        mimetypes.guess_type(field_file.name)[0] or "application/octet-stream"
    )
    return FileResponse(handle, content_type=content_type)


@ratelimit(key="ip", rate=public_verify_rate, method=["GET", "POST"], block=True)
def public_nurse_photo(request, nanm_id):
    nurse = Nurse.objects.filter(nanm_id=nanm_id).first()
    if not nurse or not nurse.photo:
        raise Http404
    return _serve_media(nurse.photo)


@ratelimit(key="ip", rate=public_verify_rate, method=["GET", "POST"], block=True)
def nurse_qr(request, nanm_id):
    nurse = Nurse.objects.filter(nanm_id=nanm_id).first()
    if not nurse or not nurse.nanm_id:
        raise Http404

    qr_url = f"{settings.FRONTEND_BASE_URL}/verify/{nurse.nanm_id}"
    image = qrcode.make(qr_url)
    buffer = BytesIO()
    image.save(buffer, format="PNG")
    response = HttpResponse(buffer.getvalue(), content_type="image/png")
    response["Cache-Control"] = "no-store"
    return response


@login_required
@csrf_exempt
def email_card_link(request, pk):
    if not is_staff_reviewer(request.user):
        raise PermissionDenied

    if request.method != "POST":
        return JsonResponse({"detail": "POST required"}, status=405)

    nurse = get_object_or_404(Nurse, pk=pk)
    if nurse.record_status != Nurse.RecordStatus.APPROVED or not nurse.nanm_id:
        raise Http404

    token = signing.dumps({"nurse_id": nurse.pk}, salt=settings.CARD_LINK_SALT)
    signed_url = f"{settings.FRONTEND_BASE_URL}/card/{token}"
    send_mail = __import__("django.core.mail", fromlist=["send_mail"]).send_mail
    send_mail(
        "Nurse card link",
        f"Open the following card link: {signed_url}",
        settings.DEFAULT_FROM_EMAIL,
        [nurse.email],
        fail_silently=True,
    )
    return JsonResponse({"signed_url": signed_url, "direct_url": signed_url})
