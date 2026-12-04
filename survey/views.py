import base64
import csv
import os
import sqlite3
import tempfile
import uuid
import zipfile
from datetime import datetime
from urllib.parse import quote
from django.conf import settings
from django.core.files.base import ContentFile
from django.core.signing import BadSignature, SignatureExpired, TimestampSigner
from django.http import FileResponse, HttpResponse
from rest_framework import status
from rest_framework.views import APIView
from rest_framework.response import Response
from rest_framework.permissions import IsAuthenticated, AllowAny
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


# ─────────────────────────────────────────────
#  Generate CSV & Return Download Link for Android App
#  GET / POST /api/survey/export-csv/
#  GET        /api/survey/download-csv/<filename>/
# ─────────────────────────────────────────────

class ExportHouseSurveyCSVView(APIView):
    """
    Creates a CSV file of house survey records inside media/exports/
    and returns a download_url for the Android application.
    - Admin: exports all houses (or filter by ?agent_id=<id>)
    - Field Agent: exports their own uploaded houses
    """
    permission_classes = [IsAuthenticated]

    def get(self, request):
        return self._generate_csv(request)

    def post(self, request):
        return self._generate_csv(request)

    def _generate_csv(self, request):
        if request.user.role == 'admin':
            houses = HouseSurvey.objects.all().select_related('field_agent').prefetch_related('photos', 'family_members')
            agent_id = request.query_params.get('agent_id') or request.data.get('agent_id')
            if agent_id:
                houses = houses.filter(field_agent_id=agent_id)
        else:
            houses = HouseSurvey.objects.filter(field_agent=request.user).select_related('field_agent').prefetch_related('photos', 'family_members')

        export_dir = os.path.join(settings.MEDIA_ROOT, 'exports')
        os.makedirs(export_dir, exist_ok=True)

        timestamp = datetime.now().strftime('%Y%m%d_%H%M%S')
        filename = f"house_surveys_{timestamp}.csv"
        filepath = os.path.join(export_dir, filename)

        headers = [
            'Survey ID', 'Field Agent', 'Language', 'Created At',
            # Section 1: Household Details
            'Family Head Name', 'Residence Name', 'Residence Type',
            'Rented Type', 'House Owner Name',
            'House Name', 'House Number', 'House Number Type',
            'Phone Number', 'Blood Group', 'Date of Birth', 'Age', 'Gender',
            'Education', 'Occupation', 'Willing to Donate Blood',
            'Latitude', 'Longitude', 'Address', 'House Photo URLs',
            # Section 2: Family Members
            'Total Family Members', 'Family Members Details',
            # Section 3: Retired Govt Employee, Agriculture & Water
            'Has Retired Govt Employee', 'Retired Employee Name', 'Retired Department', 'Retired Sector', 'Retired Designation',
            'Currently Farming', 'Farming Type', 'Farming Crop', 'Interested in Farming', 'Interested Farming Type',
            'Water Sources', 'Other Water Source', 'Needs Pipeline Connection',
            # Section 4: Waste Management
            'Organic Waste Method', 'Other Waste Method', 'Hands Over to Haritha Karma Sena',
            # Section 5: Green Energy & EV
            'Has Solar', 'Interested in Installing Solar',
            'Has EV', 'EV Vehicle Types', 'Interested in EV', 'Other Green Initiatives',
            # Section 6: Health & Accessibility
            'Has Differently Abled Person', 'Has Bedridden Patient',
            'Is Haritha Bhavan', 'Interested in Haritha Bhavan Scheme', 'Uses Diapers',
            # Section 7: Property & Public Spaces
            'Has Vacant Public Land', 'Public Land Location', 'Public Land Photo URLs',
            'Has Vacant Property Nearby', 'Vacant Property Location', 'Vacant Property Photo URLs',
            'Is Waste Dumped in Vacant Land',
            # Section 8: Domestic Animals, Entrepreneurship & Feedback
            'Has Domestic Animals', 'Chicken Count', 'Cow Count', 'Goat Count', 'Buffalo Count',
            'Has Existing Business', 'Interested in Home Business', 'Business Details',
            'Suggestions / Feedback',
        ]

        with open(filepath, mode='w', newline='', encoding='utf-8-sig') as csvfile:
            writer = csv.writer(csvfile)
            writer.writerow(headers)

            for h in houses:
                members_list = [
                    f"{m.name} (DOB:{m.date_of_birth.strftime('%Y-%m-%d') if m.date_of_birth else ''}, Age:{m.age}, {m.gender}, BG:{m.blood_group}, Donate:{'Yes' if m.willing_to_donate_blood else 'No'}, Edu:{m.education}, Occ:{m.occupation})"
                    for m in h.family_members.all()
                ]
                animals = h.animals if isinstance(h.animals, dict) else {}
                writer.writerow([
                    h.id,
                    h.field_agent.username if h.field_agent else '',
                    h.language,
                    h.created_at.strftime('%Y-%m-%d %H:%M:%S') if h.created_at else '',
                    # Section 1
                    h.family_head_name,
                    h.residence_name,
                    h.residence_type,
                    h.rented_type or '',
                    h.house_owner_name or '',
                    h.house_name,
                    h.house_number,
                    h.house_number_type,
                    h.phone_number,
                    h.blood_group,
                    h.date_of_birth.strftime('%Y-%m-%d') if h.date_of_birth else '',
                    h.age if h.age is not None else '',
                    h.gender,
                    h.education,
                    h.occupation,
                    'Yes' if h.willing_to_donate_blood else 'No',
                    h.latitude if h.latitude is not None else '',
                    h.longitude if h.longitude is not None else '',
                    h.address,
                    ' | '.join(normalize_url_list(h.photo_url)),
                    # Section 2
                    len(members_list),
                    ' ; '.join(members_list),
                    # Section 3
                    'Yes' if h.has_retired_employee else 'No',
                    h.retired_employee_name or '',
                    h.retired_department or '',
                    h.retired_sector or '',
                    h.retired_designation or '',
                    'Yes' if h.currently_farming else 'No',
                    h.farming_type or '',
                    h.farming_crop or '',
                    'Yes' if h.interested_in_farming else 'No',
                    h.interested_farming_type or '',
                    ', '.join(h.water_sources or []),
                    h.other_water_source or '',
                    'Yes' if h.needs_pipeline_connection else 'No',
                    # Section 4
                    h.organic_waste_method or '',
                    h.other_waste_method or '',
                    'Yes' if h.hands_over_non_organic_waste_to_haritha_karma_sena else 'No',
                    # Section 5
                    'Yes' if h.has_solar else 'No',
                    'Yes' if h.interested_in_installing_solar else 'No',
                    'Yes' if h.has_ev else 'No',
                    ', '.join(h.ev_vehicle_types or []),
                    'Yes' if h.interested_in_ev else 'No',
                    h.other_green_initiatives or '',
                    # Section 6
                    'Yes' if h.has_differently_abled_person else 'No',
                    'Yes' if h.has_bedridden_patient else 'No',
                    'Yes' if h.is_haritha_bhavan else 'No',
                    'Yes' if h.interested_in_haritha_bhavan_scheme else 'No',
                    'Yes' if h.uses_diapers else 'No',
                    # Section 7
                    'Yes' if h.has_vacant_public_land else 'No',
                    h.public_land_location or '',
                    ' | '.join(normalize_url_list(h.public_land_photo_url)),
                    'Yes' if h.has_vacant_house_or_land_nearby else 'No',
                    h.vacant_property_location or '',
                    ' | '.join(normalize_url_list(h.vacant_property_photo_url)),
                    'Yes' if h.is_waste_dumped_in_vacant_land else 'No',
                    # Section 8
                    'Yes' if h.has_animals else 'No',
                    animals.get('chicken', 0),
                    animals.get('cow', 0),
                    animals.get('goat', 0),
                    animals.get('buffalo', 0),
                    'Yes' if h.has_existing_business else 'No',
                    'Yes' if h.interested_in_starting_home_business else 'No',
                    h.business_details or '',
                    h.suggestions or '',
                ])

        # If ?direct=true is requested, immediately stream the file download
        if request.query_params.get('direct') == 'true':
            return FileResponse(
                open(filepath, 'rb'),
                as_attachment=True,
                filename=filename,
                content_type='text/csv; charset=utf-8',
            )

        download_url = request.build_absolute_uri(f"/api/survey/download-csv/{filename}/")
        media_url = request.build_absolute_uri(f"{settings.MEDIA_URL}exports/{filename}")

        return Response(
            {
                "message": "CSV file generated successfully.",
                "total_houses": houses.count(),
                "file_name": filename,
                "download_url": download_url,
                "media_download_url": media_url,
            },
            status=status.HTTP_200_OK,
        )


class DownloadGeneratedCSVView(APIView):
    """
    Streams the generated CSV file as a downloadable attachment for Android DownloadManager / Browser.
    GET /api/survey/download-csv/<filename>/
    """
    permission_classes = [AllowAny]

    def get(self, request, filename):
        safe_name = os.path.basename(filename)
        filepath = os.path.join(settings.MEDIA_ROOT, 'exports', safe_name)
        if not os.path.exists(filepath):
            return Response({"error": "CSV file not found."}, status=status.HTTP_404_NOT_FOUND)
        return FileResponse(
            open(filepath, 'rb'),
            as_attachment=True,
            filename=safe_name,
            content_type='text/csv; charset=utf-8',
        )


# ─────────────────────────────────────────────
#  Admin Backup: SQL Database + Images Download
#  GET / POST /api/survey/admin/backup/?type=full|db|sql|images(&direct=true)
#  GET        /api/survey/admin/backup/download/<filename>/?sig=<signed>
# ─────────────────────────────────────────────

BACKUP_SIGNER_SALT = 'ward-survey-admin-backup-download'
BACKUP_LINK_MAX_AGE_SECONDS = 1800  # 30 minutes


def _create_sqlite_snapshot(src_db_path, dst_db_path):
    """Create a live, consistent SQLite snapshot using sqlite3's online backup API."""
    src_conn = sqlite3.connect(src_db_path)
    dst_conn = sqlite3.connect(dst_db_path)
    try:
        src_conn.backup(dst_conn)
    finally:
        dst_conn.close()
        src_conn.close()


def _create_sql_dump(src_db_path, dst_sql_path):
    """Export the full SQLite database as a UTF-8 .sql text dump."""
    conn = sqlite3.connect(src_db_path)
    try:
        with open(dst_sql_path, 'w', encoding='utf-8') as f:
            for line in conn.iterdump():
                f.write(f"{line}\n")
    finally:
        conn.close()


def _cleanup_old_backups(backup_dir, keep=10):
    """Keep only the most recent backup files so disk space does not grow unbounded."""
    try:
        entries = [
            os.path.join(backup_dir, name)
            for name in os.listdir(backup_dir)
            if os.path.isfile(os.path.join(backup_dir, name))
        ]
        entries.sort(key=os.path.getmtime, reverse=True)
        for old_file in entries[keep:]:
            try:
                os.remove(old_file)
            except OSError:
                pass
    except OSError:
        pass


class AdminBackupView(APIView):
    """
    Admin-only backup API for downloading the SQLite database, SQL dump, and all uploaded images.
    - type=full   (default): ZIP containing db.sqlite3 + database_dump.sql + house_photos/ images
    - type=db              : Consistent SQLite .sqlite3 file snapshot
    - type=sql             : Plain-text .sql database dump
    - type=images          : ZIP containing all uploaded images in media/house_photos/
    - direct=true          : Immediately stream the file download instead of returning JSON
    """
    permission_classes = [IsAuthenticated, IsAdminRole]

    def get(self, request):
        return self._generate_backup(request)

    def post(self, request):
        return self._generate_backup(request)

    def _generate_backup(self, request):
        backup_type = (request.query_params.get('type') or request.data.get('type') or 'full').lower().strip()
        if backup_type not in ('full', 'db', 'sql', 'images'):
            return Response(
                {"error": "Invalid backup type. Use 'full', 'db', 'sql', or 'images'."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        db_path = str(settings.DATABASES['default']['NAME'])
        if backup_type in ('full', 'db', 'sql') and not os.path.exists(db_path):
            return Response({"error": "SQLite database file not found."}, status=status.HTTP_404_NOT_FOUND)

        backup_dir = os.path.join(settings.BASE_DIR, 'backups')
        os.makedirs(backup_dir, exist_ok=True)
        photos_root = os.path.join(settings.MEDIA_ROOT, 'house_photos')

        timestamp = datetime.now().strftime('%Y%m%d_%H%M%S')
        total_images = 0

        if backup_type == 'db':
            filename = f"db_backup_{timestamp}.sqlite3"
            filepath = os.path.join(backup_dir, filename)
            _create_sqlite_snapshot(db_path, filepath)
            content_type = 'application/x-sqlite3'

        elif backup_type == 'sql':
            filename = f"database_dump_{timestamp}.sql"
            filepath = os.path.join(backup_dir, filename)
            _create_sql_dump(db_path, filepath)
            content_type = 'application/sql; charset=utf-8'

        elif backup_type == 'images':
            filename = f"images_backup_{timestamp}.zip"
            filepath = os.path.join(backup_dir, filename)
            with zipfile.ZipFile(filepath, 'w', zipfile.ZIP_DEFLATED) as zf:
                if os.path.exists(photos_root):
                    for root, _, files in os.walk(photos_root):
                        for fname in files:
                            abs_path = os.path.join(root, fname)
                            rel_path = os.path.relpath(abs_path, settings.MEDIA_ROOT)
                            zf.write(abs_path, arcname=rel_path)
                            total_images += 1
            content_type = 'application/zip'

        else:  # backup_type == 'full'
            filename = f"full_backup_{timestamp}.zip"
            filepath = os.path.join(backup_dir, filename)
            with tempfile.TemporaryDirectory() as tmpdir:
                tmp_db = os.path.join(tmpdir, 'db.sqlite3')
                tmp_sql = os.path.join(tmpdir, 'database_dump.sql')
                _create_sqlite_snapshot(db_path, tmp_db)
                _create_sql_dump(db_path, tmp_sql)

                with zipfile.ZipFile(filepath, 'w', zipfile.ZIP_DEFLATED) as zf:
                    zf.write(tmp_db, arcname='db.sqlite3')
                    zf.write(tmp_sql, arcname='database_dump.sql')
                    if os.path.exists(photos_root):
                        for root, _, files in os.walk(photos_root):
                            for fname in files:
                                abs_path = os.path.join(root, fname)
                                rel_path = os.path.relpath(abs_path, settings.MEDIA_ROOT)
                                zf.write(abs_path, arcname=rel_path)
                                total_images += 1
            content_type = 'application/zip'

        _cleanup_old_backups(backup_dir, keep=10)

        # Direct stream download if ?direct=true
        if request.query_params.get('direct') == 'true':
            return FileResponse(
                open(filepath, 'rb'),
                as_attachment=True,
                filename=filename,
                content_type=content_type,
            )

        signer = TimestampSigner(salt=BACKUP_SIGNER_SALT)
        sig = signer.sign(filename)
        download_url = request.build_absolute_uri(
            f"/api/survey/admin/backup/download/{filename}/?sig={quote(sig)}"
        )

        return Response(
            {
                "message": "Backup created successfully.",
                "backup_type": backup_type,
                "file_name": filename,
                "file_size_bytes": os.path.getsize(filepath),
                "total_houses": HouseSurvey.objects.count(),
                "total_images": total_images,
                "includes": (
                    ["db.sqlite3", "database_dump.sql", "house_photos/"]
                    if backup_type == 'full'
                    else [filename]
                ),
                "link_expires_in_seconds": BACKUP_LINK_MAX_AGE_SECONDS,
                "download_url": download_url,
            },
            status=status.HTTP_200_OK,
        )


class AdminBackupDownloadView(APIView):
    """
    Streams a generated backup file.
    Authorized via EITHER:
    1) Valid Admin Token header (Authorization: Token <admin_token>), OR
    2) Valid unexpired signed query parameter (?sig=...) returned by /api/survey/admin/backup/.
    """
    permission_classes = [AllowAny]

    def get(self, request, filename):
        safe_name = os.path.basename(filename)
        is_admin_header = (
            request.user
            and request.user.is_authenticated
            and getattr(request.user, 'role', None) == 'admin'
        )

        if not is_admin_header:
            sig = request.query_params.get('sig')
            if not sig:
                return Response(
                    {"error": "Admin authorization or valid signed download link is required."},
                    status=status.HTTP_403_FORBIDDEN,
                )
            signer = TimestampSigner(salt=BACKUP_SIGNER_SALT)
            try:
                unsigned_name = signer.unsign(sig, max_age=BACKUP_LINK_MAX_AGE_SECONDS)
            except SignatureExpired:
                return Response(
                    {"error": "Backup download link has expired. Generate a new backup."},
                    status=status.HTTP_403_FORBIDDEN,
                )
            except BadSignature:
                return Response(
                    {"error": "Invalid backup download signature."},
                    status=status.HTTP_403_FORBIDDEN,
                )
            if unsigned_name != safe_name:
                return Response(
                    {"error": "Signature does not match requested backup file."},
                    status=status.HTTP_403_FORBIDDEN,
                )

        filepath = os.path.join(settings.BASE_DIR, 'backups', safe_name)
        if not os.path.exists(filepath):
            return Response({"error": "Backup file not found."}, status=status.HTTP_404_NOT_FOUND)

        if safe_name.endswith('.zip'):
            content_type = 'application/zip'
        elif safe_name.endswith('.sql'):
            content_type = 'application/sql; charset=utf-8'
        else:
            content_type = 'application/x-sqlite3'

        return FileResponse(
            open(filepath, 'rb'),
            as_attachment=True,
            filename=safe_name,
            content_type=content_type,
        )
