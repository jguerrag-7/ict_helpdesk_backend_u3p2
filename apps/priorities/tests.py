from django.core.cache import cache
from rest_framework import status
from rest_framework.test import APITestCase

from apps.accounts.models import Role, User
from apps.priorities.models import Priority


class PriorityTests(APITestCase):
    """Pruebas del CRUD de prioridades según el rol."""

    def setUp(self):
        cache.clear()
        self.user = User.objects.create_user("usuario", "usuario@test.local", "Clave-Segura#2026", role=Role.USER)
        self.technician = User.objects.create_user(
            "tecnico", "tecnico@test.local", "Clave-Segura#2026", role=Role.TECHNICIAN
        )
        self.supervisor = User.objects.create_user(
            "supervisor", "supervisor@test.local", "Clave-Segura#2026", role=Role.SUPERVISOR
        )
        self.active = Priority.objects.create(name="Alta")
        self.inactive = Priority.objects.create(name="Antigua", is_active=False)

    def test_user_lists_only_active_priorities(self):
        self.client.force_authenticate(self.user)
        response = self.client.get("/api/priorities/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual([item["name"] for item in response.data["results"]], ["Alta"])

    def test_technician_sees_inactive_priorities(self):
        self.client.force_authenticate(self.technician)
        self.assertEqual(self.client.get("/api/priorities/").data["count"], 2)

    def test_user_cannot_create(self):
        self.client.force_authenticate(self.user)
        response = self.client.post("/api/priorities/", {"name": "Media"}, format="json")
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_technician_creates_and_updates_with_audit(self):
        self.client.force_authenticate(self.technician)
        created = self.client.post("/api/priorities/", {"name": "  Muy   alta "}, format="json")
        self.assertEqual(created.status_code, status.HTTP_201_CREATED)
        self.assertEqual(created.data["name"], "Muy alta")
        priority = Priority.objects.get(pk=created.data["id"])
        self.assertEqual(priority.created_by, self.technician)
        updated = self.client.patch(f"/api/priorities/{priority.pk}/", {"description": "Urgente"}, format="json")
        self.assertEqual(updated.status_code, status.HTTP_200_OK)

    def test_duplicate_name_is_rejected_case_insensitive(self):
        self.client.force_authenticate(self.supervisor)
        response = self.client.post("/api/priorities/", {"name": "ALTA"}, format="json")
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("Ya existe", str(response.data["name"]))

    def test_only_supervisor_deletes(self):
        self.client.force_authenticate(self.technician)
        self.assertEqual(
            self.client.delete(f"/api/priorities/{self.active.pk}/").status_code, status.HTTP_403_FORBIDDEN
        )
        self.client.force_authenticate(self.supervisor)
        self.assertEqual(
            self.client.delete(f"/api/priorities/{self.active.pk}/").status_code, status.HTTP_204_NO_CONTENT
        )
        self.assertFalse(Priority.objects.filter(pk=self.active.pk).exists())

    def test_anonymous_is_rejected(self):
        self.assertEqual(self.client.get("/api/priorities/").status_code, status.HTTP_401_UNAUTHORIZED)
