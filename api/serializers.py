from urllib.parse import urlencode

from django.core import signing
from django.core.exceptions import ValidationError as DjangoValidationError
from django.urls import reverse
from rest_framework import serializers

from registry.crypto import hash_nin
from registry.forms import PHONE_PATTERN, _validate_upload
from registry.models import Employer, Nurse

NURSE_PHOTO_SALT = "registry.nurse.photo"


def signed_nurse_photo_token(nurse):
    return signing.dumps({"nurse_id": nurse.pk}, salt=NURSE_PHOTO_SALT)


def _nurse_photo_url(obj, request=None):
    if obj.nanm_id:
        photo_path = reverse("verify_nurse_photo", args=[obj.nanm_id])
    else:
        photo_path = reverse("signed_nurse_photo", args=[signed_nurse_photo_token(obj)])
    version = int(obj.updated_at.timestamp() * 1_000_000)
    photo_path = f"{photo_path}?{urlencode({'v': version})}"
    if request is not None:
        return request.build_absolute_uri(photo_path)
    return photo_path


class PublicNurseSerializer(serializers.ModelSerializer):
    licence_status = serializers.SerializerMethodField()
    photo_url = serializers.SerializerMethodField()
    qr_url = serializers.SerializerMethodField()
    employer = serializers.SerializerMethodField()
    public_state = serializers.SerializerMethodField()

    class Meta:
        model = Nurse
        fields = (
            "nanm_id",
            "full_name",
            "photo_url",
            "qr_url",
            "licence_status",
            "public_state",
            "licence_expiry",
            "employer",
        )

    def to_representation(self, obj):
        data = super().to_representation(obj)
        if obj.public_state == "not_public":
            return {"nanm_id": obj.nanm_id, "public_state": "not_public"}
        return data

    def get_public_state(self, obj):
        return obj.public_state

    def get_licence_status(self, obj):
        return obj.public_licence_status

    def get_photo_url(self, obj):
        if not obj.photo:
            return ""
        return _nurse_photo_url(obj, self.context.get("request"))

    def get_qr_url(self, obj):
        if not obj.nanm_id:
            return ""
        qr_path = reverse("registry:nurse_qr", args=[obj.nanm_id])
        request = self.context.get("request")
        if request is not None:
            return request.build_absolute_uri(qr_path)
        return qr_path

    def get_employer(self, obj):
        return obj.employer.name if obj.employer else ""


class NurseProfileSerializer(serializers.ModelSerializer):
    licence_status = serializers.CharField(source="public_licence_status", read_only=True)
    employer = serializers.CharField(source="employer.name", read_only=True)
    employer_id = serializers.IntegerField(read_only=True)
    employment_confirmed = serializers.SerializerMethodField()
    employment_status = serializers.SerializerMethodField()
    flagged_fields = serializers.SerializerMethodField()
    photo = serializers.SerializerMethodField()

    class Meta:
        model = Nurse
        fields = (
            "id", "nanm_id", "full_name", "email", "phone", "photo", "licence_number",
            "licence_expiry", "licence_status", "specialty", "cadre", "employer", "ward",
            "employer_id", "record_status", "general_comment", "flagged_fields",
            "employer_confirmed_at", "employment_confirmed", "employment_status",
            "practice_status", "employer_rejection_reason", "created_at",
        )

    def get_employment_confirmed(self, obj):
        return obj.employer_confirmed_at is not None

    def get_employment_status(self, obj):
        if obj.employer_confirmed_at:
            return "Confirmed"
        if obj.employer_rejected_at:
            return "Rejected"
        return "Pending"

    def get_flagged_fields(self, obj):
        return [
            {"field_name": field_name, "comment": review.get("comment", "")}
            for field_name, review in (obj.review_feedback or {}).items()
            if review.get("status") == "needs_correction"
        ]

    def get_photo(self, obj):
        if not obj.photo:
            return ""
        return _nurse_photo_url(obj, self.context.get("request"))


class NurseProfileUpdateSerializer(serializers.Serializer):
    full_name = serializers.CharField(required=False, max_length=255)
    phone = serializers.CharField(required=False, max_length=32)
    ward = serializers.CharField(required=False, max_length=120, allow_blank=True)
    cadre = serializers.CharField(required=False, max_length=120, allow_blank=True)
    photo = serializers.ImageField(required=False)

    def validate(self, attrs):
        if not attrs:
            raise serializers.ValidationError("Provide at least one profile detail to update.")
        return attrs

    def validate_photo(self, value):
        try:
            return _validate_upload(value, "Passport photo", allow_pdf=False)
        except DjangoValidationError as exc:
            raise serializers.ValidationError(exc.messages) from exc


class NurseResubmissionSerializer(serializers.Serializer):
    full_name = serializers.CharField(required=False, max_length=255)
    phone = serializers.CharField(required=False, max_length=32)
    nin = serializers.CharField(required=False, min_length=11, max_length=11)
    licence_number = serializers.CharField(required=False, max_length=120)
    licence_expiry = serializers.DateField(required=False)
    specialty = serializers.CharField(required=False, max_length=120, allow_blank=True)
    cadre = serializers.CharField(required=False, max_length=120, allow_blank=True)
    employer = serializers.CharField(required=False, allow_blank=True)
    custom_employer_name = serializers.CharField(
        required=False,
        max_length=255,
        allow_blank=True,
    )
    ward = serializers.CharField(required=False, max_length=120, allow_blank=True)
    licence_scan = serializers.FileField(required=False)
    selfie = serializers.ImageField(required=False)

    def validate(self, attrs):
        if not attrs:
            raise serializers.ValidationError("Provide at least one correction to submit.")
        return attrs

    def validate_phone(self, value):
        value = value.strip()
        if not PHONE_PATTERN.fullmatch(value):
            raise serializers.ValidationError(
                "Enter a valid phone number with 10 to 15 digits."
            )
        return value

    def validate_nin(self, value):
        value = value.strip()
        if not value.isdigit() or len(value) != 11:
            raise serializers.ValidationError("NIN must be exactly 11 digits.")
        nurse = self.context["nurse"]
        if Nurse.objects.exclude(pk=nurse.pk).filter(nin_hash=hash_nin(value)).exists():
            raise serializers.ValidationError(
                "This NIN is already associated with another record."
            )
        return value

    def validate_employer(self, value):
        if value and not value.isdigit():
            raise serializers.ValidationError("Choose a listed employer.")
        nurse = self.context["nurse"]
        current_employer = str(nurse.employer_id)
        if value and str(value) != current_employer and not Employer.objects.filter(
            pk=value,
            approved=True,
        ).exists():
            raise serializers.ValidationError("Choose an approved employer.")
        return value

    def validate_licence_scan(self, value):
        try:
            return _validate_upload(value, "Licence document", allow_pdf=True)
        except DjangoValidationError as exc:
            raise serializers.ValidationError(exc.messages) from exc

    def validate_selfie(self, value):
        try:
            return _validate_upload(value, "Identity photo", allow_pdf=False)
        except DjangoValidationError as exc:
            raise serializers.ValidationError(exc.messages) from exc


class AdminEmployerSerializer(serializers.ModelSerializer):
    nurses_count = serializers.IntegerField(read_only=True)

    class Meta:
        model = Employer
        fields = (
            "id",
            "name",
            "type",
            "lga",
            "contact_email",
            "approved",
            "nurses_count",
        )
