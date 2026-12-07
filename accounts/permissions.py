from rest_framework.permissions import BasePermission


class IsSuperAdminRole(BasePermission):
    """Allow access only to super_admin users."""

    message = "Access restricted to super admin users only."

    def has_permission(self, request, view):
        return bool(
            request.user
            and request.user.is_authenticated
            and request.user.is_active
            and request.user.is_super_admin
        )


class IsAdminRole(BasePermission):
    """Allow access to both super_admin and admin users."""

    message = "Access restricted to admin users only."

    def has_permission(self, request, view):
        return bool(
            request.user
            and request.user.is_authenticated
            and request.user.is_active
            and request.user.is_admin
        )


class IsFieldAgentRole(BasePermission):
    """Allow access only to field_agent users."""

    message = "Access restricted to field agents only."

    def has_permission(self, request, view):
        return bool(
            request.user
            and request.user.is_authenticated
            and request.user.is_active
            and request.user.is_field_agent
        )
