from decimal import Decimal
from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone
from shop.models import MembroStaff, Ordine, Ristorante

User = get_user_model()


class IsolamentoDueLocaliStatisticheTest(TestCase):
    def setUp(self):
        self.locale_a = Ristorante.objects.create(nome="Locale A", slug="locale-a")
        self.locale_b = Ristorante.objects.create(nome="Locale B", slug="locale-b")

        self.admin = User.objects.create_superuser(
            "admin_isolamento", "admin@test.local", "PassTest123!"
        )
        self.staff_a = User.objects.create_user(
            "staff_a", "staff_a@test.local", "PassTest123!", is_staff=True
        )
        MembroStaff.objects.create(
            ristorante=self.locale_a,
            nome="Staff",
            cognome="Locale A",
            ruolo="admin",
        )
        

        adesso = timezone.now()
        self.ordine_a = Ordine.objects.create(
            ristorante=self.locale_a,
            nome_cliente="Cliente Solo A",
            tipo_consegna="asporto",
            stato="completato",
            pagato=True,
            prezzo_totale=Decimal("25.00"),
            creato_il=adesso,
        )
        self.ordine_b = Ordine.objects.create(
            ristorante=self.locale_b,
            nome_cliente="Cliente Solo B",
            tipo_consegna="tavolo",
            stato="completato",
            pagato=True,
            prezzo_totale=Decimal("90.00"),
            creato_il=adesso,
        )

    def test_anonimo_non_entra_nelle_statistiche(self):
        url = reverse("statistiche_ristorante", args=[self.locale_a.slug])
        resp = self.client.get(url)
        self.assertIn(resp.status_code, (302, 403))

    def test_superuser_vede_solo_il_locale_richiesto(self):
        self.client.force_login(self.admin)

        url_a = reverse("statistiche_ristorante", args=[self.locale_a.slug])
        resp_a = self.client.get(url_a)
        self.assertEqual(resp_a.status_code, 200)
        self.assertContains(resp_a, "25.00")
        self.assertNotContains(resp_a, "Cliente Solo B")

        url_b = reverse("statistiche_ristorante", args=[self.locale_b.slug])
        resp_b = self.client.get(url_b)
        self.assertEqual(resp_b.status_code, 200)
        self.assertContains(resp_b, "90.00")
        self.assertNotContains(resp_b, "Cliente Solo A")

    def test_staff_locale_a_bloccato_su_locale_b(self):
        self.client.force_login(self.staff_a)

        url_b = reverse("statistiche_ristorante", args=[self.locale_b.slug])
        resp = self.client.get(url_b)
        self.assertIn(resp.status_code, (302, 403, 404))