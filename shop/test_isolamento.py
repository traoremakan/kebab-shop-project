from decimal import Decimal
from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone
from shop.models import MembroStaff, Ordine, Ristorante, Ingrediente, Prodotto, RicettaIngrediente, DettaglioOrdine, MovimentoMagazzino
from shop.views import scala_magazzino_per_ordine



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

class MagazzinoRicettaFoodCostTest(TestCase):
    def setUp(self):
        self.locale_a = Ristorante.objects.create(nome="Locale A", slug="locale-a")
        self.locale_b = Ristorante.objects.create(nome="Locale B", slug="locale-b")

        self.ing_a = Ingrediente.objects.create(
            ristorante=self.locale_a,
            nome="Carne A",
            tipo="extra",
            disponibile=True,
            giacenza_attuale=Decimal("500.000"),
            unita_misura="g",
            soglia_minima=Decimal("200.000"),
            costo_unitario=Decimal("0.0200"),
        )
        self.ing_b = Ingrediente.objects.create(
            ristorante=self.locale_b,
            nome="Carne B",
            tipo="extra",
            disponibile=True,
            giacenza_attuale=Decimal("500.000"),
            unita_misura="g",
            soglia_minima=Decimal("200.000"),
            costo_unitario=Decimal("0.0200"),
        )

        self.prodotto_a = Prodotto.objects.create(
            ristorante=self.locale_a,
            nome="Kebab A",
            prezzo=Decimal("10.00"),
            categoria="Panini",
        )
        RicettaIngrediente.objects.create(
            prodotto=self.prodotto_a,
            ingrediente=self.ing_a,
            quantita_richiesta=Decimal("150.000"),
        )

        self.ordine_a = Ordine.objects.create(
            ristorante=self.locale_a,
            nome_cliente="Cliente A",
            prezzo_totale=Decimal("20.00"),
        )
        DettaglioOrdine.objects.create(
            ordine=self.ordine_a,
            prodotto=self.prodotto_a,
            quantita=2,
            prezzo_unitario=Decimal("10.00"),
            prezzo_totale_articolo=Decimal("20.00"),
        )

    def test_food_cost_e_percentuale(self):
        self.assertEqual(self.prodotto_a.food_cost, Decimal("3.00"))
        self.assertEqual(self.prodotto_a.food_cost_percentuale, Decimal("30.00"))

    def test_scarico_ordine_e_isolamento_tra_locali(self):
        scala_magazzino_per_ordine(self.ordine_a)

        self.ing_a.refresh_from_db()
        self.ing_b.refresh_from_db()
        self.ordine_a.refresh_from_db()

        self.assertTrue(self.ordine_a.scorte_scaricate)
        self.assertEqual(self.ing_a.giacenza_attuale, Decimal("200.000"))
        self.assertTrue(self.ing_a.is_scorta_bassa)
        self.assertEqual(self.ing_b.giacenza_attuale, Decimal("500.000"))

        movimenti_a = MovimentoMagazzino.objects.filter(ingrediente=self.ing_a, ordine=self.ordine_a)
        self.assertEqual(movimenti_a.count(), 1)
        self.assertEqual(movimenti_a.first().delta, Decimal("-300.000"))

        # Secondo richiamo: niente doppio scarico
        scala_magazzino_per_ordine(self.ordine_a)
        self.ing_a.refresh_from_db()
        self.assertEqual(self.ing_a.giacenza_attuale, Decimal("200.000"))
        self.assertEqual(MovimentoMagazzino.objects.filter(ingrediente=self.ing_a).count(), 1)