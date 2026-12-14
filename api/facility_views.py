from django.contrib.auth import get_user_model
from django.db.models import Count
from django.utils import timezone

from rest_framework import serializers, status
from rest_framework.authtoken.models import Token
from rest_framework.decorators import api_view, permission_classes
from rest_framework.exceptions import NotFound, PermissionDenied, ValidationError
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from django_ratelimit.decorators import ratelimit

from registry.models import (
    Employer,
    FacilityDepartment,
    FacilityInvitation,
    FacilityMembership,
)
from registry.services import (
    DuplicateFacility,
    accept_facility_invitation,
    admin_delete_facility,
    admin_save_facility,
    approve_facility,
    delete_facility_department,
    invite_facility_member,
    register_facility,
    reject_facility,
    remove_facility_member,
    request_facility_changes,
    require_facility_admin,
    require_facility_member,
    resend_facility_email,
    revoke_facility_invitation,
    save_facility_department,
    update_facility_profile,
    verify_facility_email,
)
from registry.permissions import is_staff_reviewer
from registry.views import public_verify_rate


class FacilityDepartmentSerializer(serializers.ModelSerializer):
    class Meta:
        model = FacilityDepartment
        fields = ["id", "name", "kind", "is_active", "created_at"]
        read_only_fields = ["id", "created_at"]


class FacilityMemberSerializer(serializers.ModelSerializer):
    email = serializers.EmailField(source="user.email", read_only=True)
    full_name = serializers.SerializerMethodField()
    user_id = serializers.IntegerField(read_only=True)

    class Meta:
        model = FacilityMembership
        fields = ["id", "email", "full_name", "user_id", "role", "status", "invited_at", "accepted_at"]

    def get_full_name(self, obj):
        return obj.user.get_full_name() or obj.user.username


class FacilityInvitationSerializer(serializers.ModelSerializer):
    class Meta:
        model = FacilityInvitation
        fields = ["id", "email", "role", "status", "expires_at", "created_at", "accepted_at"]
        read_only_fields = fields


class FacilitySerializer(serializers.ModelSerializer):
    departments = FacilityDepartmentSerializer(many=True, read_only=True)
    members = serializers.SerializerMethodField()
    invitations = serializers.SerializerMethodField()
    can_access_nurse_data = serializers.BooleanField(source="approved", read_only=True)
    is_facility_admin = serializers.SerializerMethodField()
    onboarding_missing = serializers.SerializerMethodField()

    class Meta:
        model = Employer
        fields = [
            "id", "name", "type", "lga", "address", "contact_email",
            "primary_phone", "primary_contact_name", "registration_number",
            "email_domain", "email_verified_at", "onboarding_status",
            "onboarding_completed_at", "approved", "can_access_nurse_data",
            "is_facility_admin", "onboarding_missing", "rejection_reason", "reviewed_at", "created_at",
            "departments", "members", "invitations",
        ]
        read_only_fields = fields

    def _actor_is_facility_admin(self, obj):
        actor = self.context.get("actor")
        if not actor or not actor.is_authenticated:
            return False
        return obj.memberships.filter(
            user=actor,
            status=FacilityMembership.Status.ACTIVE,
            role=FacilityMembership.Role.FACILITY_ADMIN,
        ).exists()

    def get_is_facility_admin(self, obj):
        return self._actor_is_facility_admin(obj)

    def get_onboarding_missing(self, obj):
        from registry.services import facility_onboarding_missing_fields

        return facility_onboarding_missing_fields(obj)

    def get_members(self, obj):
        if not self._actor_is_facility_admin(obj):
            return []
        members = obj.memberships.select_related("user").filter(
            status=FacilityMembership.Status.ACTIVE
        )
        return FacilityMemberSerializer(members, many=True).data

    def get_invitations(self, obj):
        if not self._actor_is_facility_admin(obj):
            return []
        rows = obj.invitations.filter(status=FacilityInvitation.Status.PENDING)
        return FacilityInvitationSerializer(rows, many=True).data


class FacilityRegistrationSerializer(serializers.Serializer):
    name = serializers.CharField(max_length=255)
    hospital_email = serializers.EmailField()
    registrant_name = serializers.CharField(max_length=255)
    registrant_role = serializers.CharField(max_length=120, allow_blank=True, required=False)
    lga = serializers.CharField(max_length=120)
    type = serializers.ChoiceField(choices=Employer.Type.choices, default=Employer.Type.HOSPITAL, required=False)
    work_email = serializers.EmailField()
    password = serializers.CharField(write_only=True, min_length=8)
    terms_accepted = serializers.BooleanField()
    claim_facility_id = serializers.IntegerField(required=False, allow_null=True)


class FacilityProfileUpdateSerializer(serializers.Serializer):
    name = serializers.CharField(max_length=255, required=False)
    type = serializers.ChoiceField(choices=Employer.Type.choices, required=False)
    lga = serializers.CharField(max_length=120, required=False)
    address = serializers.CharField(required=False)
    contact_email = serializers.EmailField(required=False)
    primary_phone = serializers.CharField(max_length=32, required=False)
    primary_contact_name = serializers.CharField(max_length=255, allow_blank=True, required=False)
    registration_number = serializers.CharField(max_length=120, allow_blank=True, required=False)


class AdminFacilitySerializer(serializers.ModelSerializer):
    department_count = serializers.IntegerField(source="departments.count", read_only=True)
    member_count = serializers.SerializerMethodField()
    admin_emails = serializers.SerializerMethodField()
    similar_facilities = serializers.SerializerMethodField()

    class Meta:
        model = Employer
        fields = [
            "id", "name", "type", "lga", "contact_email", "primary_phone",
            "primary_contact_name", "address", "registration_number",
            "onboarding_status", "approved", "email_verified_at", "created_at",
            "reviewed_at", "rejection_reason", "department_count",
            "member_count", "admin_emails", "similar_facilities",
        ]

    def get_member_count(self, obj):
        return obj.memberships.filter(status=FacilityMembership.Status.ACTIVE).count()

    def get_admin_emails(self, obj):
        return list(
            obj.memberships.filter(
                role=FacilityMembership.Role.FACILITY_ADMIN,
                status=FacilityMembership.Status.ACTIVE,
            ).values_list("user__email", flat=True)
        )

    def get_similar_facilities(self, obj):
        from registry.services import get_similar_facilities
        return get_similar_facilities(obj)


class FacilityClaimSerializer(FacilityRegistrationSerializer):
    claim_facility_id = serializers.IntegerField(required=True)


def _facility_payload(facility, actor=None):
    facility = Employer.objects.prefetch_related(
        "departments", "memberships__user", "invitations"
    ).get(pk=facility.pk)
    return FacilitySerializer(facility, context={"actor": actor}).data


def _register_response(facility, user, created=True):
    token, _ = Token.objects.get_or_create(user=user)
    payload = _facility_payload(facility, actor=user)
    return Response(
        {"token": token.key, "facility": payload},
        status=status.HTTP_201_CREATED if created else status.HTTP_200_OK,
    )


@api_view(["POST"])
@permission_classes([AllowAny])
@ratelimit(key="ip", rate=public_verify_rate, method=["POST"], block=True)
def register_facility_view(request):
    serializer = FacilityRegistrationSerializer(data=request.data)
    serializer.is_valid(raise_exception=True)
    data = serializer.validated_data
    try:
        facility, user = register_facility(
            name=data["name"],
            facility_type=data.get("type", Employer.Type.HOSPITAL),
            lga=data["lga"],
            contact_email=data["hospital_email"],
            primary_contact_name=data["registrant_name"],
            registration_number="",
            registrant_role=data.get("registrant_role", ""),
            email=data["work_email"],
            password=data["password"],
            terms_accepted=data["terms_accepted"],
        )
    except DuplicateFacility as exc:
        return Response(
            {"detail": exc.messages[0], "code": "duplicate_facility", "facility_id": exc.facility_id},
            status=status.HTTP_409_CONFLICT,
        )
    return _register_response(facility, user)


@api_view(["POST"])
@permission_classes([AllowAny])
@ratelimit(key="ip", rate=public_verify_rate, method=["POST"], block=True)
def claim_facility_view(request):
    serializer = FacilityClaimSerializer(data=request.data)
    serializer.is_valid(raise_exception=True)
    data = serializer.validated_data
    try:
        facility, user = register_facility(
            name=data["name"],
            facility_type=data.get("type", Employer.Type.HOSPITAL),
            lga=data["lga"],
            contact_email=data["hospital_email"],
            primary_contact_name=data["registrant_name"],
            registration_number="",
            registrant_role=data.get("registrant_role", ""),
            email=data["work_email"],
            password=data["password"],
            terms_accepted=data["terms_accepted"],
            claim_facility_id=data["claim_facility_id"],
        )
    except DuplicateFacility as exc:
        return Response(
            {"detail": exc.messages[0], "code": "duplicate_facility", "facility_id": exc.facility_id},
            status=status.HTTP_409_CONFLICT,
        )
    return _register_response(facility, user)


@api_view(["POST"])
@permission_classes([AllowAny])
def verify_facility_email_view(request, token):
    facility = verify_facility_email(token)
    return Response({"detail": "Email verified.", "facility": _facility_payload(facility)})


@api_view(["GET", "PATCH"])
@permission_classes([IsAuthenticated])
def facility_me(request):
    if request.method == "PATCH":
        serializer = FacilityProfileUpdateSerializer(data=request.data, partial=True)
        serializer.is_valid(raise_exception=True)
        facility = update_facility_profile(request.user, serializer.validated_data)
        return Response(_facility_payload(facility, actor=request.user))

    membership = FacilityMembership.objects.select_related("facility").filter(
        user=request.user,
        status=FacilityMembership.Status.ACTIVE,
    ).first()
    if membership is None:
        raise PermissionDenied("You are not attached to a facility.")
    return Response(_facility_payload(membership.facility, actor=request.user))


@api_view(["GET", "POST"])
@permission_classes([IsAuthenticated])
def facility_departments(request):
    membership = require_facility_member(request.user)
    if request.method == "GET":
        rows = membership.facility.departments.all()
        return Response(FacilityDepartmentSerializer(rows, many=True).data)
    serializer = FacilityDepartmentSerializer(data=request.data)
    serializer.is_valid(raise_exception=True)
    department = save_facility_department(request.user, payload=serializer.validated_data)
    return Response(FacilityDepartmentSerializer(department).data, status=status.HTTP_201_CREATED)


@api_view(["PATCH", "DELETE"])
@permission_classes([IsAuthenticated])
def facility_department_detail(request, pk):
    department = FacilityDepartment.objects.filter(pk=pk).first()
    if department is None:
        raise NotFound("Department not found.")
    membership = require_facility_member(request.user)
    if department.facility_id != membership.facility_id:
        raise PermissionDenied("This department does not belong to your facility.")
    if request.method == "DELETE":
        delete_facility_department(request.user, department)
        return Response(status=status.HTTP_204_NO_CONTENT)
    serializer = FacilityDepartmentSerializer(department, data=request.data, partial=True)
    serializer.is_valid(raise_exception=True)
    department = save_facility_department(request.user, department=department, payload=serializer.validated_data)
    return Response(FacilityDepartmentSerializer(department).data)


@api_view(["GET", "POST"])
@permission_classes([IsAuthenticated])
def facility_members(request):
    membership = require_facility_admin(request.user)
    if request.method == "GET":
        rows = membership.facility.memberships.select_related("user").filter(
            status=FacilityMembership.Status.ACTIVE
        )
        return Response(FacilityMemberSerializer(rows, many=True).data)
    invitation = invite_facility_member(
        request.user,
        request.data.get("email", ""),
    )
    return Response(FacilityInvitationSerializer(invitation).data, status=status.HTTP_201_CREATED)


@api_view(["DELETE"])
@permission_classes([IsAuthenticated])
def facility_member_detail(request, pk):
    member = FacilityMembership.objects.filter(pk=pk).first()
    if member is None:
        raise NotFound("Team member not found.")
    remove_facility_member(request.user, member)
    return Response(status=status.HTTP_204_NO_CONTENT)


@api_view(["GET", "POST"])
@permission_classes([IsAuthenticated])
def facility_invitations(request):
    membership = require_facility_admin(request.user)
    if request.method == "GET":
        rows = membership.facility.invitations.filter(status=FacilityInvitation.Status.PENDING)
        return Response(FacilityInvitationSerializer(rows, many=True).data)
    invitation = invite_facility_member(
        request.user,
        request.data.get("email", ""),
    )
    return Response(FacilityInvitationSerializer(invitation).data, status=status.HTTP_201_CREATED)


@api_view(["DELETE"])
@permission_classes([IsAuthenticated])
def facility_invitation_detail(request, pk):
    invitation = FacilityInvitation.objects.filter(pk=pk).first()
    if invitation is None:
        raise NotFound("Invitation not found.")
    revoke_facility_invitation(request.user, invitation)
    return Response(status=status.HTTP_204_NO_CONTENT)


@api_view(["POST"])
@permission_classes([AllowAny])
def accept_facility_invitation_view(request, token):
    user = accept_facility_invitation(
        token,
        request.data.get("full_name", ""),
        request.data.get("password", ""),
    )
    token, _ = Token.objects.get_or_create(user=user)
    return Response({"token": token.key, "detail": "Invitation accepted."}, status=status.HTTP_201_CREATED)


@api_view(["GET", "POST"])
@permission_classes([IsAuthenticated])
def admin_facilities(request):
    if not (is_staff_reviewer(request.user) or request.user.is_superuser):
        raise PermissionDenied
    if request.method == "POST":
        facility = admin_save_facility(request.user, request.data)
        return Response(_facility_payload(facility), status=status.HTTP_201_CREATED)
    queryset = Employer.objects.prefetch_related("departments", "memberships__user").annotate(
        department_total=Count("departments", distinct=True)
    )
    status_filter = request.query_params.get("status")
    if status_filter:
        queryset = queryset.filter(onboarding_status=status_filter)
    search = (request.query_params.get("q") or "").strip()
    if search:
        queryset = queryset.filter(name__icontains=search)
    return Response(AdminFacilitySerializer(queryset.order_by("-created_at"), many=True).data)


@api_view(["GET", "POST", "PATCH", "DELETE"])
@permission_classes([IsAuthenticated])
def admin_facility_detail(request, pk):
    if not (is_staff_reviewer(request.user) or request.user.is_superuser):
        raise PermissionDenied
    facility = Employer.objects.filter(pk=pk).first()
    if facility is None:
        raise NotFound("Facility not found.")
    if request.method == "GET":
        return Response(_facility_payload(facility))
    if request.method == "PATCH":
        facility = admin_save_facility(request.user, request.data, facility=facility)
        return Response(_facility_payload(facility))
    if request.method == "DELETE":
        admin_delete_facility(request.user, facility)
        return Response(status=status.HTTP_204_NO_CONTENT)

    action = request.data.get("action")
    reason = (request.data.get("reason") or "").strip()
    if action == "approve":
        facility = approve_facility(request.user, facility, notes=request.data.get("notes", ""))
    elif action == "reject":
        facility = reject_facility(request.user, facility, reason)
    elif action == "request_changes":
        facility = request_facility_changes(request.user, facility, reason)
    elif action in {"resend_email", "resend_verification"}:
        recipients = resend_facility_email(request.user, facility)
        payload = _facility_payload(facility, actor=request.user)
        payload["detail"] = f"Email sent to {', '.join(recipients)}."
        return Response(payload)
    else:
        raise ValidationError({"action": "Choose approve, reject, request_changes, or resend_email."})
    return Response(_facility_payload(facility))


@api_view(["POST"])
@permission_classes([IsAuthenticated])
def facility_ownership_transfer(request, pk):
    """Transfer facility admin ownership to another member."""
    membership = require_facility_admin(request.user)
    if membership.facility_id != pk:
        raise PermissionDenied("You can only manage your own facility.")
    from registry.services import transfer_facility_ownership
    user_id = request.data.get("user_id")
    if not user_id:
        raise ValidationError({"user_id": "Target user ID is required."})
    from django.contrib.auth import get_user_model
    User = get_user_model()
    target_user = User.objects.filter(pk=user_id).first()
    if not target_user:
        raise NotFound("Target user not found.")
    facility = transfer_facility_ownership(request.user, target_user)
    return Response(_facility_payload(facility))


@api_view(["POST"])
@permission_classes([IsAuthenticated])
def facility_leave(request):
    """Allow a facility member to leave (self-leave)."""
    from registry.services import leave_facility
    facility = leave_facility(request.user)
    return Response({"detail": "You have left the facility."})


@api_view(["PATCH"])
@permission_classes([IsAuthenticated])
def facility_member_update(request, pk):
    """Update a facility member (e.g., job_title)."""
    membership = require_facility_admin(request.user)
    member = FacilityMembership.objects.filter(pk=pk).first()
    if not member:
        raise NotFound("Team member not found.")
    if member.facility_id != membership.facility_id:
        raise PermissionDenied("This member does not belong to your facility.")
    job_title = request.data.get("job_title")
    if job_title is not None:
        member.job_title = job_title
        member.save(update_fields=["job_title"])
    return Response({"detail": "Member updated."})
