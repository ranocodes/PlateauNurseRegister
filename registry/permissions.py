from django.db.models import QuerySet

SUPERVISOR = "Supervisor"
SUPER_ADMIN = "Super Admin"
HR = "HR"

STAFF_GROUPS = (SUPERVISOR, SUPER_ADMIN)
ALL_GROUPS = (SUPERVISOR, SUPER_ADMIN, HR)

# Operational reviewer model: Supervisor and Super Admin only.


def in_group(user, group_name):
    return bool(
        user
        and user.is_authenticated
        and user.groups.filter(name=group_name).exists()
    )


def is_supervisor(user):
    return in_group(user, SUPERVISOR)


def is_super_admin(user):
    return bool(user and user.is_authenticated and (user.is_superuser or in_group(user, SUPER_ADMIN)))


def is_hr(user):
    return in_group(user, HR)


def is_staff_reviewer(user):
    return is_supervisor(user) or is_super_admin(user)


def is_reviewer(user):
    return is_staff_reviewer(user)


def can_reveal_nin(user):
    return is_staff_reviewer(user)


def can_view_documents(user):
    return is_staff_reviewer(user)


def can_view_nurse_photo(user, nurse):
    if is_staff_reviewer(user):
        return True
    return bool(
        is_hr(user)
        and nurse.employer_id
        and nurse.employer.hr_users.filter(pk=user.pk).exists()
    )


def nurses_for_user(user):
    from .models import Nurse

    if is_super_admin(user) or is_supervisor(user):
        return Nurse.objects.all()
    if is_hr(user):
        return Nurse.objects.filter(employer__hr_users=user).distinct()
    return Nurse.objects.none()


def filter_employers_for_user(user, queryset: QuerySet | None = None):
    from .models import Employer

    queryset = queryset if queryset is not None else Employer.objects.all()
    if is_hr(user):
        return queryset.filter(hr_users=user).distinct()
    if is_super_admin(user) or is_supervisor(user):
        return queryset
    return queryset.none()
