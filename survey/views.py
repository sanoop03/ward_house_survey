import base64
import uuid
from django.core.files.base import ContentFile
from rest_framework import status
from rest_framework.views import APIView
from rest_framework.response import Response
from rest_framework.permissions import IsAuthenticated
from rest_framework.parsers import MultiPartParser, FormParser, JSONParser

from .models import HouseSurvey, HousePhoto, FamilyMember
from .serializers import (
    HouseSurveyListSerializer,
    HouseSurveyDetailSerializer,
    HouseSurveyCreateUpdateSerializer,
    HousePhotoSerializer,
    FamilyMemberSerializer,
    normalize_url_list,
)
from accounts.permissions import IsAdminRole


# ─────────────────────────────────────────────
#  Helper: get house and enforce ownership
# ─────────────────────────────────────────────

def get_house_for_user(pk, user):
    """
    Return HouseSurvey if:
    - user is admin → any house
    - user is field_agent → only their own houses
    """
    try:
        if user.role == 'admin':
            return HouseSurvey.objects.prefetch_related('photos', 'family_members').select_related('field_agent').get(pk=pk)
        else:
            return HouseSurvey.objects.prefetch_related('photos', 'family_members').select_related('field_agent').get(pk=pk, field_agent=user)
    except HouseSurvey.DoesNotExist:
        return None


def _save_base64_image(b64_str, house, caption, prefix):
    """Decode a data:image/...;base64,... string and save as HousePhoto."""
    try:
        if ';base64,' in b64_str:
            header, data = b64_str.split(';base64,', 1)
            ext = header.split('/')[-1].split(';')[0] or 'jpg'
        else:
            data = b64_str
            ext = 'jpg'
        decoded = base64.b64decode(data)
        filename = f"{prefix}_{uuid.uuid4().hex[:8]}.{ext}"
        photo_obj = HousePhoto(house=house, caption=caption)
        photo_obj.photo.save(filename, ContentFile(decoded), save=True)
        return photo_obj
    except Exception:
        return None


def attach_uploaded_files_to_house(request, house):
    """
    Supports MULTIPLE image uploads for every photo section:
    1) Multipart files (multiple files per key):
       - 'house_photo' / 'house_photos' / 'photos' / 'photo' -> house.photo_url (list of URLs)
       - 'public_land_photo' / 'public_land_photos'          -> house.public_land_photo_url (list of URLs)
       - 'vacant_property_photo' / 'vacant_property_photos'  -> house.vacant_property_photo_url (list of URLs)
    2) Base64 image strings inside the lists:
       - photo_url: ["data:image/jpeg;base64,...", "data:image/jpeg;base64,..."]
       - public_land_photo_url: [...]
       - vacant_property_photo_url: [...]
    Saves all files inside media/house_photos/<house_id>/ and stores the list of absolute URLs.
    """
    updated_fields = []

    # 1. Handle lists of URLs / Base64 strings in JSON
    for field_name, caption, prefix in [
        ('photo_url', 'House Photo', 'house'),
        ('public_land_photo_url', 'Public Land Photo', 'public_land'),
        ('vacant_property_photo_url', 'Vacant Property Photo', 'vacant_property'),
    ]:
        items = normalize_url_list(getattr(house, field_name, None))
        new_items = []
        changed = False
        for item in items:
            if isinstance(item, str) and item.strip() and not item.startswith(('http://', 'https://', '/media/')):
                p = _save_base64_image(item.strip(), house, caption, prefix)
                if p:
                    new_items.append(request.build_absolute_uri(p.photo.url))
                    changed = True
                else:
                    new_items.append(item)
            else:
                new_items.append(item)
        if changed:
            setattr(house, field_name, new_items)
            updated_fields.append(field_name)

    # 2. Handle MULTIPLE multipart uploaded files per section
    captions = request.data.getlist('captions') if hasattr(request.data, 'getlist') else []

    house_files = (
        request.FILES.getlist('house_photo')
        + request.FILES.getlist('house_photos')
        + request.FILES.getlist('photos')
        + request.FILES.getlist('photo')
    )
    if house_files:
        uploaded_urls = []
        for idx, photo_file in enumerate(house_files):
            cap = captions[idx] if idx < len(captions) else f'House Photo {idx + 1}'
            p = HousePhoto.objects.create(house=house, photo=photo_file, caption=cap)
            uploaded_urls.append(request.build_absolute_uri(p.photo.url))
        existing = [u for u in normalize_url_list(house.photo_url) if 'example.com' not in u]
        house.photo_url = existing + uploaded_urls
        updated_fields.append('photo_url')

    public_land_files = (
        request.FILES.getlist('public_land_photo')
        + request.FILES.getlist('public_land_photos')
    )
    if public_land_files:
        uploaded_urls = []
        for idx, photo_file in enumerate(public_land_files):
            p = HousePhoto.objects.create(house=house, photo=photo_file, caption=f'Public Land Photo {idx + 1}')
            uploaded_urls.append(request.build_absolute_uri(p.photo.url))
        existing = [u for u in normalize_url_list(house.public_land_photo_url) if 'example.com' not in u]
        house.public_land_photo_url = existing + uploaded_urls
        updated_fields.append('public_land_photo_url')

    vacant_prop_files = (
        request.FILES.getlist('vacant_property_photo')
        + request.FILES.getlist('vacant_property_photos')
    )
    if vacant_prop_files:
        uploaded_urls = []
        for idx, photo_file in enumerate(vacant_prop_files):
            p = HousePhoto.objects.create(house=house, photo=photo_file, caption=f'Vacant Property Photo {idx + 1}')
            uploaded_urls.append(request.build_absolute_uri(p.photo.url))
        existing = [u for u in normalize_url_list(house.vacant_property_photo_url) if 'example.com' not in u]
        house.vacant_property_photo_url = existing + uploaded_urls
        updated_fields.append('vacant_property_photo_url')

    if updated_fields:
        house.save(update_fields=list(set(updated_fields)))


# ─────────────────────────────────────────────
#  Haritha Kerala Household Survey — List & Create
#  GET  /api/survey/houses/   (or /api/survey/surveys/) → Admin sees all; Agent sees own
#  POST /api/survey/houses/   (or /api/survey/surveys/) → Field Agent submits full survey
# ─────────────────────────────────────────────

class HouseSurveyListCreateView(APIView):
    permission_classes = [IsAuthenticated]
    parser_classes = [JSONParser, MultiPartParser, FormParser]

    def get(self, request):
        if request.user.role == 'admin':
            houses = HouseSurvey.objects.all().select_related('field_agent').prefetch_related('photos', 'family_members')
        else:
            houses = HouseSurvey.objects.filter(field_agent=request.user).select_related('field_agent').prefetch_related('photos', 'family_members')

        serializer = HouseSurveyListSerializer(houses, many=True, context={'request': request})
        return Response(
            {
                "count": houses.count(),
                "houses": serializer.data,
            }
        )

    def post(self, request):
        if request.user.role != 'field_agent':
            return Response(
                {"error": "Only field agents can submit house surveys."},
                status=status.HTTP_403_FORBIDDEN,
            )

        serializer = HouseSurveyCreateUpdateSerializer(data=request.data, context={'request': request})
        if serializer.is_valid():
            house = serializer.save()
            attach_uploaded_files_to_house(request, house)
            detail_serializer = HouseSurveyDetailSerializer(house, context={'request': request})
            return Response(
                {
                    "message": "Household survey submitted successfully.",
                    "id": house.id,
                    "house": detail_serializer.data,
                    "survey": detail_serializer.data['survey'],
                },
                status=status.HTTP_201_CREATED,
            )
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)


# ─────────────────────────────────────────────
#  House Survey — Detail, Update, Delete
#  GET    /api/survey/houses/<id>/
#  PATCH  /api/survey/houses/<id>/
#  PUT    /api/survey/houses/<id>/
#  DELETE /api/survey/houses/<id>/  (Admin only)
# ─────────────────────────────────────────────

class HouseSurveyDetailView(APIView):
    permission_classes = [IsAuthenticated]
    parser_classes = [JSONParser, MultiPartParser, FormParser]

    def get(self, request, pk):
        house = get_house_for_user(pk, request.user)
        if not house:
            return Response({"error": "House survey not found."}, status=status.HTTP_404_NOT_FOUND)
        serializer = HouseSurveyDetailSerializer(house, context={'request': request})
        return Response(serializer.data)

    def patch(self, request, pk):
        return self._update(request, pk, partial=True)

    def put(self, request, pk):
        return self._update(request, pk, partial=True)

    def _update(self, request, pk, partial=True):
        house = get_house_for_user(pk, request.user)
        if not house:
            return Response({"error": "House survey not found."}, status=status.HTTP_404_NOT_FOUND)

        if request.user.role == 'admin':
            return Response(
                {"error": "Admins cannot edit house surveys. Only the field agent who created it can."},
                status=status.HTTP_403_FORBIDDEN,
            )

        serializer = HouseSurveyCreateUpdateSerializer(
            house, data=request.data, partial=partial, context={'request': request}
        )
        if serializer.is_valid():
            house = serializer.save()
            attach_uploaded_files_to_house(request, house)
            detail_serializer = HouseSurveyDetailSerializer(house, context={'request': request})
            return Response(
                {
                    "message": "Household survey updated successfully.",
                    "id": house.id,
                    "house": detail_serializer.data,
                    "survey": detail_serializer.data['survey'],
                }
            )
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

    def delete(self, request, pk):
        if request.user.role != 'admin':
            return Response(
                {"error": "Only admins can delete house surveys."},
                status=status.HTTP_403_FORBIDDEN,
            )
        house = get_house_for_user(pk, request.user)
        if not house:
            return Response({"error": "House survey not found."}, status=status.HTTP_404_NOT_FOUND)
        house.delete()
        return Response({"message": "House survey deleted successfully."}, status=status.HTTP_204_NO_CONTENT)


# ─────────────────────────────────────────────
#  Standalone Photo Upload (Supports MULTIPLE images -> returns photo_urls list)
#  POST /api/survey/upload-photo/
# ─────────────────────────────────────────────

class StandalonePhotoUploadView(APIView):
    """
    Upload one or multiple photos before or during survey filling to get 'photo_urls'
    (for household_details.photo_url, public_land_photo_url, or vacant_property_photo_url).
    Accepts multiple files under key 'photos' or 'photo'.
    """
    permission_classes = [IsAuthenticated]
    parser_classes = [MultiPartParser, FormParser]

    def post(self, request):
        photo_files = request.FILES.getlist('photos') + request.FILES.getlist('photo')
        if not photo_files:
            return Response(
                {"error": "No images provided. Send one or more files under key 'photos' or 'photo'."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        captions = request.data.getlist('captions') if hasattr(request.data, 'getlist') else []
        default_caption = request.data.get('caption', 'Survey Photo')
        house_id = request.data.get('house_id')
        house = get_house_for_user(house_id, request.user) if house_id else None

        created_photos = []
        for idx, photo_file in enumerate(photo_files):
            cap = captions[idx] if idx < len(captions) else default_caption
            photo_obj = HousePhoto.objects.create(house=house, photo=photo_file, caption=cap)
            created_photos.append(photo_obj)

        serializer = HousePhotoSerializer(created_photos, many=True, context={'request': request})
        photo_urls = [item['photo_url'] for item in serializer.data]
        return Response(
            {
                "message": f"{len(created_photos)} photo(s) uploaded successfully.",
                "count": len(created_photos),
                "photo_urls": photo_urls,
                "photos": serializer.data,
            },
            status=status.HTTP_201_CREATED,
        )


# ─────────────────────────────────────────────
#  House Photos — Add & List multiple photos for a specific house
#  POST / GET /api/survey/houses/<id>/photos/
# ─────────────────────────────────────────────

class HousePhotoUploadView(APIView):
    permission_classes = [IsAuthenticated]
    parser_classes = [MultiPartParser, FormParser]

    def post(self, request, pk):
        house = get_house_for_user(pk, request.user)
        if not house:
            return Response({"error": "House survey not found."}, status=status.HTTP_404_NOT_FOUND)

        if request.user.role == 'admin':
            return Response(
                {"error": "Only the assigned field agent can add photos."},
                status=status.HTTP_403_FORBIDDEN,
            )

        photos = request.FILES.getlist('photos') + request.FILES.getlist('photo')
        if not photos:
            return Response(
                {"error": "No photos provided. Send one or more files under key 'photos' or 'photo'."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        captions = request.data.getlist('captions') if hasattr(request.data, 'getlist') else []
        default_caption = request.data.get('caption', '')
        created_photos = []
        for idx, photo_file in enumerate(photos):
            caption = captions[idx] if idx < len(captions) else default_caption
            photo_obj = HousePhoto.objects.create(house=house, photo=photo_file, caption=caption)
            created_photos.append(photo_obj)

        serializer = HousePhotoSerializer(created_photos, many=True, context={'request': request})
        new_urls = [item['photo_url'] for item in serializer.data]
        existing = [u for u in normalize_url_list(house.photo_url) if 'example.com' not in u]
        house.photo_url = existing + new_urls
        house.save(update_fields=['photo_url'])

        return Response(
            {
                "message": f"{len(created_photos)} photo(s) uploaded successfully.",
                "count": len(created_photos),
                "photo_urls": new_urls,
                "photos": serializer.data,
            },
            status=status.HTTP_201_CREATED,
        )

    def get(self, request, pk):
        house = get_house_for_user(pk, request.user)
        if not house:
            return Response({"error": "House survey not found."}, status=status.HTTP_404_NOT_FOUND)
        serializer = HousePhotoSerializer(house.photos.all(), many=True, context={'request': request})
        return Response({"count": house.photos.count(), "photos": serializer.data})


# ─────────────────────────────────────────────
#  Single Photo Delete
#  DELETE /api/survey/photos/<id>/
# ─────────────────────────────────────────────

class HousePhotoDeleteView(APIView):
    permission_classes = [IsAuthenticated]

    def delete(self, request, pk):
        try:
            photo = HousePhoto.objects.select_related('house__field_agent').get(pk=pk)
        except HousePhoto.DoesNotExist:
            return Response({"error": "Photo not found."}, status=status.HTTP_404_NOT_FOUND)

        if request.user.role == 'field_agent' and photo.house and photo.house.field_agent != request.user:
            return Response({"error": "You can only delete photos from your own surveys."}, status=status.HTTP_403_FORBIDDEN)

        photo.photo.delete(save=False)
        photo.delete()
        return Response({"message": "Photo deleted successfully."}, status=status.HTTP_204_NO_CONTENT)


# ─────────────────────────────────────────────
#  Family Members — Add & List
#  POST / GET /api/survey/houses/<id>/family/
# ─────────────────────────────────────────────

class FamilyMemberListCreateView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request, pk):
        house = get_house_for_user(pk, request.user)
        if not house:
            return Response({"error": "House survey not found."}, status=status.HTTP_404_NOT_FOUND)
        serializer = FamilyMemberSerializer(house.family_members.all(), many=True)
        return Response({"count": house.family_members.count(), "family_members": serializer.data})

    def post(self, request, pk):
        if request.user.role == 'admin':
            return Response(
                {"error": "Only field agents can add family members."},
                status=status.HTTP_403_FORBIDDEN,
            )
        house = get_house_for_user(pk, request.user)
        if not house:
            return Response({"error": "House survey not found."}, status=status.HTTP_404_NOT_FOUND)

        many = isinstance(request.data, list)
        serializer = FamilyMemberSerializer(data=request.data, many=many)
        if serializer.is_valid():
            if many:
                members = [FamilyMember(house=house, **m) for m in serializer.validated_data]
                FamilyMember.objects.bulk_create(members)
                saved = FamilyMemberSerializer(house.family_members.all(), many=True)
            else:
                serializer.save(house=house)
                saved = serializer

            return Response(
                {
                    "message": "Family member(s) added successfully.",
                    "family_members": saved.data,
                },
                status=status.HTTP_201_CREATED,
            )
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)


# ─────────────────────────────────────────────
#  Family Member — Detail, Update, Delete
#  GET / PATCH / DELETE /api/survey/family/<id>/
# ─────────────────────────────────────────────

class FamilyMemberDetailView(APIView):
    permission_classes = [IsAuthenticated]

    def get_member(self, pk, user):
        try:
            member = FamilyMember.objects.select_related('house__field_agent').get(pk=pk)
            if user.role == 'admin' or member.house.field_agent == user:
                return member
            return None
        except FamilyMember.DoesNotExist:
            return None

    def get(self, request, pk):
        member = self.get_member(pk, request.user)
        if not member:
            return Response({"error": "Family member not found."}, status=status.HTTP_404_NOT_FOUND)
        return Response(FamilyMemberSerializer(member).data)

    def patch(self, request, pk):
        if request.user.role == 'admin':
            return Response({"error": "Only field agents can edit family members."}, status=status.HTTP_403_FORBIDDEN)
        member = self.get_member(pk, request.user)
        if not member:
            return Response({"error": "Family member not found."}, status=status.HTTP_404_NOT_FOUND)
        serializer = FamilyMemberSerializer(member, data=request.data, partial=True)
        if serializer.is_valid():
            serializer.save()
            return Response({"message": "Family member updated.", "family_member": serializer.data})
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

    def delete(self, request, pk):
        member = self.get_member(pk, request.user)
        if not member:
            return Response({"error": "Family member not found."}, status=status.HTTP_404_NOT_FOUND)
        if request.user.role == 'field_agent' and member.house.field_agent != request.user:
            return Response({"error": "You can only delete members from your own surveys."}, status=status.HTTP_403_FORBIDDEN)
        member.delete()
        return Response({"message": "Family member deleted successfully."}, status=status.HTTP_204_NO_CONTENT)


# ─────────────────────────────────────────────
#  Admin: Full Report — all houses with full nested "survey" details
#  GET /api/survey/admin/report/
# ─────────────────────────────────────────────

class AdminFullReportView(APIView):
    permission_classes = [IsAuthenticated, IsAdminRole]

    def get(self, request):
        houses = HouseSurvey.objects.all().select_related('field_agent').prefetch_related('photos', 'family_members')
        serializer = HouseSurveyDetailSerializer(houses, many=True, context={'request': request})
        return Response(
            {
                "total_houses": houses.count(),
                "houses": serializer.data,
            }
        )
