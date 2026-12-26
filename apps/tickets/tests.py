import os
from io import StringIO
from unittest.mock import patch

from django.core.cache import cache
from django.core.management import call_command
from django.test import override_settings
from django.urls import reverse
from rest_framework import status
from rest_framework.test import APITestCase

from apps.accounts.models import Role, User
from apps.categories.models import Category
from apps.priorities.models import Priority
from apps.tickets.models import Comment, Ticket, TicketStatus

PASSWORD = "Clave-Segura#2026"


class TicketTestCase(APITestCase):
    """Prepara cuentas, catálogos y un ticket abierto."""

    def setUp(self):
        cache.clear()
        self.user = self.create_account("usuario", Role.USER)
        self.other_user = self.create_account("otra", Role.USER)
        self.technician = self.create_account("tecnico", Role.TECHNICIAN)
        self.other_technician = self.create_account("soporte", Role.TECHNICIAN)
        self.supervisor = self.create_account("supervisor", Role.SUPERVISOR)
        self.category = Category.objects.create(name="Equipos")
        self.priority = Priority.objects.create(name="Alta")
        self.ticket = self.create_ticket()

    def create_account(self, username, role):
        return User.objects.create_user(username, f"{username}@test.local", PASSWORD, role=role)

    def create_ticket(self, **data):
        defaults = {
            "title": "La pantalla no enciende",
            "description": "No muestra imagen.",
            "category": self.category,
            "priority": self.priority,
            "requester": self.user,
        }
        return Ticket.objects.create(**{**defaults, **data})

    def patch(self, account, data, ticket=None):
        self.client.force_authenticate(account)
        return self.client.patch(f"/api/tickets/{(ticket or self.ticket).pk}/", data, format="json")


class TicketAccessTests(TicketTestCase):
    """Pruebas de lo que puede ver y crear cada rol."""

    def payload(self, **data):
        return {
            "title": "  Sin   conexión ",
            "description": "No hay red.",
            "category": self.category.pk,
            "priority": self.priority.pk,
            **data,
        }

    def test_user_creates_open_ticket_as_requester(self):
        self.client.force_authenticate(self.user)
        data = self.payload(status="closed", assigned_to=self.technician.pk, requester=self.other_user.pk)
        response = self.client.post("/api/tickets/", data, format="json")
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertEqual(response.data["title"], "Sin conexión")
        self.assertEqual(response.data["status"], "open")
        self.assertEqual(response.data["requester"]["id"], self.user.pk)
        self.assertIsNone(response.data["assigned_to"])

    def test_only_user_role_creates_tickets(self):
        for account in (self.technician, self.supervisor):
            self.client.force_authenticate(account)
            response = self.client.post("/api/tickets/", self.payload(), format="json")
            self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_create_reports_errors_by_field(self):
        inactive = Category.objects.create(name="Antigua", is_active=False)
        self.client.force_authenticate(self.user)
        response = self.client.post("/api/tickets/", {"title": "abc", "category": inactive.pk}, format="json")
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(set(response.data), {"title", "description", "category", "priority"})

    def test_list_shows_only_visible_tickets(self):
        assigned = self.create_ticket(requester=self.other_user, assigned_to=self.technician)
        for account, expected in (
            (self.user, {self.ticket.pk}),
            (self.other_user, {assigned.pk}),
            (self.technician, {assigned.pk}),
            (self.other_technician, set()),
            (self.supervisor, {self.ticket.pk, assigned.pk}),
        ):
            self.client.force_authenticate(account)
            results = self.client.get("/api/tickets/").data["results"]
            self.assertEqual({item["id"] for item in results}, expected)

    def test_detail_and_comments_require_access_to_the_ticket(self):
        for account, expected in (
            (self.user, status.HTTP_200_OK),
            (self.other_user, status.HTTP_403_FORBIDDEN),
            (self.technician, status.HTTP_403_FORBIDDEN),
            (self.supervisor, status.HTTP_200_OK),
        ):
            self.client.force_authenticate(account)
            for path in ("", "comments/"):
                self.assertEqual(self.client.get(f"/api/tickets/{self.ticket.pk}/{path}").status_code, expected)

    def test_account_without_role_and_anonymous_are_rejected(self):
        self.assertEqual(self.client.get("/api/tickets/").status_code, status.HTTP_401_UNAUTHORIZED)
        self.user.groups.clear()
        self.client.force_authenticate(self.user)
        self.assertEqual(self.client.get("/api/tickets/").status_code, status.HTTP_403_FORBIDDEN)

    def test_filters(self):
        assigned = self.create_ticket(assigned_to=self.technician, status=TicketStatus.IN_PROGRESS)
        self.client.force_authenticate(self.supervisor)
        for params, expected in (
            ({"status": "in_progress"}, {assigned.pk}),
            ({"assigned_to": self.technician.pk}, {assigned.pk}),
            ({"assigned_to": "none"}, {self.ticket.pk}),
            ({"priority": self.priority.pk, "status": "x", "category": "x"}, {self.ticket.pk, assigned.pk}),
        ):
            results = self.client.get("/api/tickets/", params).data["results"]
            self.assertEqual({item["id"] for item in results}, expected)


class TicketFlowTests(TicketTestCase):
    """Pruebas de la asignación y del flujo de estados."""

    def test_full_flow(self):
        assigned = self.patch(self.supervisor, {"assigned_to": self.technician.pk})
        self.assertEqual(assigned.status_code, status.HTTP_200_OK)
        self.assertEqual(assigned.data["assigned_to"]["id"], self.technician.pk)
        self.assertIsNone(assigned.data["next_status"])
        started = self.patch(self.technician, {"status": "in_progress"})
        self.assertEqual((started.status_code, started.data["next_status"]), (200, "resolved"))
        self.assertIsNone(started.data["resolved_at"])
        resolved = self.patch(self.technician, {"status": "resolved"})
        self.assertIsNotNone(resolved.data["resolved_at"])
        closed = self.patch(self.supervisor, {"status": "closed"})
        self.assertEqual((closed.status_code, closed.data["status_label"]), (200, "Cerrado"))
        self.assertEqual(closed.data["resolved_at"], resolved.data["resolved_at"])
        self.assertIsNotNone(closed.data["closed_at"])

    def test_jumps_and_setbacks_are_rejected(self):
        flow = list(TicketStatus)
        for current in flow:
            for target in flow:
                if target == current.next:
                    continue
                for account in (self.technician, self.supervisor):
                    ticket = self.create_ticket(status=current, assigned_to=self.technician)
                    response = self.patch(account, {"status": target}, ticket)
                    self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST, (current, target))
                    self.assertIn("status", response.data)
                    ticket.refresh_from_db()
                    self.assertEqual(ticket.status, current)

    def test_each_step_belongs_to_one_role(self):
        for current, account in (
            (TicketStatus.OPEN, self.supervisor),
            (TicketStatus.IN_PROGRESS, self.supervisor),
            (TicketStatus.RESOLVED, self.technician),
            (TicketStatus.OPEN, self.user),
            (TicketStatus.OPEN, self.other_technician),
        ):
            ticket = self.create_ticket(status=current, assigned_to=self.technician)
            response = self.patch(account, {"status": current.next}, ticket)
            self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
            self.assertIn("detail", response.data)

    def test_only_supervisor_assigns(self):
        ticket = self.create_ticket(assigned_to=self.technician)
        response = self.patch(self.technician, {"assigned_to": self.other_technician.pk}, ticket)
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_assignment_requires_active_technician_and_unresolved_ticket(self):
        self.other_technician.is_active = False
        self.other_technician.save()
        for value in (self.user.pk, self.supervisor.pk, self.other_technician.pk, None, "x"):
            response = self.patch(self.supervisor, {"assigned_to": value})
            self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
            self.assertIn("assigned_to", response.data)
        resolved = self.create_ticket(status=TicketStatus.RESOLVED, assigned_to=self.technician)
        response = self.patch(self.supervisor, {"assigned_to": self.technician.pk}, resolved)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_update_without_changes_is_rejected(self):
        response = self.patch(self.supervisor, {"title": "Otro título"})
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)


class CommentTests(TicketTestCase):
    """Pruebas de los comentarios."""

    def comment(self, account, body="Reviso el equipo."):
        self.client.force_authenticate(account)
        return self.client.post(f"/api/tickets/{self.ticket.pk}/comments/", {"body": body}, format="json")

    def test_participants_comment(self):
        self.ticket.assigned_to = self.technician
        self.ticket.save()
        for account in (self.user, self.technician, self.supervisor):
            response = self.comment(account)
            self.assertEqual(response.status_code, status.HTTP_201_CREATED)
            self.assertEqual(response.data["author"]["id"], account.pk)
        self.assertEqual(self.client.get(f"/api/tickets/{self.ticket.pk}/comments/").data["count"], 3)

    def test_outsiders_cannot_comment(self):
        for account in (self.other_user, self.other_technician):
            self.assertEqual(self.comment(account).status_code, status.HTTP_403_FORBIDDEN)
        self.assertFalse(Comment.objects.exists())

    def test_blank_comment_and_closed_ticket_are_rejected(self):
        self.assertIn("body", self.comment(self.user, "  ").data)
        self.ticket.status = TicketStatus.CLOSED
        self.ticket.save()
        response = self.comment(self.user)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(response.data["detail"], "El ticket está cerrado y ya no admite comentarios.")

    def test_missing_ticket_returns_spanish_message(self):
        self.client.force_authenticate(self.supervisor)
        response = self.client.get("/api/tickets/99999/")
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)
        self.assertIn("No encontramos", response.data["detail"])


class CatalogInUseTests(TicketTestCase):
    """Pruebas de que no se elimina un catálogo en uso."""

    def test_used_category_and_priority_are_not_deleted(self):
        self.client.force_authenticate(self.supervisor)
        for path in (f"/api/categories/{self.category.pk}/", f"/api/priorities/{self.priority.pk}/"):
            response = self.client.delete(path)
            self.assertEqual(response.status_code, status.HTTP_409_CONFLICT)
            self.assertIn("en uso", response.data["detail"])


@override_settings(STORAGES={"staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"}})
class TicketAdminTests(TicketTestCase):
    """Pruebas de que los tickets solo se consultan en el admin."""

    def test_admin_is_read_only(self):
        self.client.force_login(User.objects.create_superuser("raiz", "raiz@test.local", PASSWORD))
        detail = self.client.get(reverse("admin:tickets_ticket_change", args=[self.ticket.pk]))
        self.assertContains(detail, "La pantalla no enciende")
        for url in (
            reverse("admin:tickets_ticket_add"),
            reverse("admin:tickets_ticket_delete", args=[self.ticket.pk]),
        ):
            self.assertEqual(self.client.get(url).status_code, status.HTTP_403_FORBIDDEN)


class SeedTests(APITestCase):
    """Pruebas de los datos iniciales."""

    ENVIRONMENT = {
        "SUPERVISOR_EMAIL": "jefe@test.local",
        "SUPERVISOR_PASSWORD": PASSWORD,
        "SEED_DEMO_USERS": "true",
        "DEMO_TECHNICIAN_EMAIL": "tec@test.local",
        "DEMO_USER_EMAIL": "usu@test.local",
        "DEMO_USERS_PASSWORD": PASSWORD,
    }

    def seed(self, **changes):
        with patch.dict(os.environ, {**self.ENVIRONMENT, **changes}):
            call_command("seed_initial_data", stdout=StringIO())

    def test_seed_is_repeatable_and_covers_every_status(self):
        self.seed()
        total = Ticket.objects.count()
        self.seed()
        self.assertEqual(Ticket.objects.count(), total)
        self.assertEqual(Priority.objects.count(), 4)
        self.assertEqual(set(Ticket.objects.values_list("status", flat=True)), set(TicketStatus.values))
        for ticket in Ticket.objects.filter(resolved_at__isnull=False):
            self.assertLess(ticket.created_at, ticket.resolved_at)

    def test_without_demo_data_there_are_no_tickets(self):
        self.seed(SEED_DEMO_USERS="false")
        self.assertEqual(Priority.objects.count(), 4)
        self.assertFalse(Ticket.objects.exists())
