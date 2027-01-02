from decimal import Decimal, ROUND_HALF_UP

from cloudinary.models import CloudinaryField
from django.contrib.auth.models import User
from django.core.validators import MinValueValidator
from django.db import models
from django.db.models.signals import post_save
from django.dispatch import receiver
from django.utils import timezone


def _quantize_money(valore):
    return valore.quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)


class Ristorante(models.Model):
    nome = models.CharField(max_length=100)
    slug = models.SlugField(unique=True, help_text="Identificativo unico nell'URL (es. istanbul-kebab)")
    indirizzo = models.CharField(max_length=255, blank=True)
    telefono = models.CharField(max_length=20, blank=True)
    attivo = models.BooleanField(default=True)
    creato_il = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return self.nome


class UserProfile(models.Model):
    ROLE_CHOICES = [
        ('owner', 'Proprietario / Gestore'),
        ('cook', 'Cuoco / Pizzaiolo'),
        ('rider', 'Fattorino / Rider'),
        ('staff', 'Personale di Sala / Altro'),
    ]

    user = models.OneToOneField(User, on_delete=models.CASCADE, related_name='profile')
    ristoranti = models.ManyToManyField(Ristorante, blank=True, related_name='utenti_autorizzati')
    role = models.CharField(max_length=20, choices=ROLE_CHOICES, default='cook')

    # Foto tessera/profilo gestita con Cloudinary (persistente al 100%)
    photo = CloudinaryField('image', blank=True, null=True)

    # Informazioni sui turni
    shift_details = models.CharField(max_length=255, blank=True, null=True, help_text="Orario o dettagli dei turni")

    # Flag rapido per capire se è il proprietario
    is_owner = models.BooleanField(default=False)

    def __str__(self):
        return f"{self.user.get_full_name() or self.user.username} - {self.get_role_display()}"


# --- I SIGNAL PER LA CREAZIONE AUTOMATICA DEL PROFILO ---

@receiver(post_save, sender=User)
def create_user_profile(sender, instance, created, **kwargs):
    if created:
        is_owner_status = instance.is_superuser
        UserProfile.objects.get_or_create(
            user=instance,
            defaults={'is_owner': is_owner_status}
        )


class Ingrediente(models.Model):
    ristorante = models.ForeignKey(Ristorante, on_delete=models.CASCADE, related_name='ingredienti', null=True, blank=True)
    TIPO_SCELTA = (
        ('verdura', 'Verdura'),
        ('salsa', 'Salsa'),
        ('extra', 'Extra'),
    )
    UNITA_SCELTA = (
        ('g', 'Grammi (g)'),
        ('kg', 'Chilogrammi (kg)'),
        ('ml', 'Millilitri (ml)'),
        ('l', 'Litri (l)'),
        ('pz', 'Pezzi (pz)'),
    )

    nome = models.CharField(max_length=100)
    tipo = models.CharField(max_length=20, choices=TIPO_SCELTA, default='verdura')
    disponibile = models.BooleanField(default=True)
    sovrapprezzo = models.DecimalField(
        max_digits=5, decimal_places=2, default=Decimal('0.00'),
        validators=[MinValueValidator(Decimal('0.00'))]
    )

    # Gestione Magazzino e Food Cost (Blocco 3)
    giacenza_attuale = models.DecimalField(
        max_digits=10, decimal_places=3, default=Decimal('0.000'),
        validators=[MinValueValidator(Decimal('0.000'))],
        help_text="Quantità attualmente disponibile in magazzino"
    )
    unita_misura = models.CharField(
        max_length=10, choices=UNITA_SCELTA, default='g'
    )
    soglia_minima = models.DecimalField(
        max_digits=10, decimal_places=3, default=Decimal('0.000'),
        validators=[MinValueValidator(Decimal('0.000'))],
        help_text="Sotto questa soglia l'ingrediente entra in scorta bassa"
    )
    costo_unitario = models.DecimalField(
        max_digits=10, decimal_places=4, default=Decimal('0.0000'),
        validators=[MinValueValidator(Decimal('0.0000'))],
        help_text="Costo per unità di misura (es. €/g, €/ml, €/pz)"
    )

    @property
    def is_scorta_bassa(self):
        return self.soglia_minima > Decimal('0') and self.giacenza_attuale <= self.soglia_minima

    @property
    def is_esaurito(self):
        return self.giacenza_attuale <= Decimal('0')

    @property
    def valore_magazzino(self):
        return _quantize_money(self.giacenza_attuale * self.costo_unitario)

    def applica_movimento(self, delta, causale='rettifica', ordine=None, note=''):
        """
        Aggiorna giacenza_attuale (delta positivo = carico, negativo = scarico),
        registra un MovimentoMagazzino e sincronizza la disponibilità se esaurito.
        """
        delta_dec = Decimal(str(delta))
        nuova_giacenza = self.giacenza_attuale + delta_dec
        if nuova_giacenza < Decimal('0'):
            nuova_giacenza = Decimal('0.000')

        self.giacenza_attuale = nuova_giacenza.quantize(Decimal('0.001'), rounding=ROUND_HALF_UP)
        update_fields = ['giacenza_attuale']

        if self.giacenza_attuale <= Decimal('0') and self.disponibile:
            self.disponibile = False
            update_fields.append('disponibile')

        self.save(update_fields=update_fields)

        MovimentoMagazzino.objects.create(
            ristorante=self.ristorante,
            ingrediente=self,
            ordine=ordine,
            causale=causale,
            delta=delta_dec.quantize(Decimal('0.001'), rounding=ROUND_HALF_UP),
            giacenza_dopo=self.giacenza_attuale,
            costo_unitario_snapshot=self.costo_unitario,
            note=note,
        )

    def __str__(self):
        return f'{self.nome} (+€{self.sovrapprezzo})' if self.sovrapprezzo > 0 else self.nome


# ==========================================
# GRUPPI E OPZIONI MODIFICATORI
# ==========================================

class GruppoModificatore(models.Model):
    """
    Raggruppa le opzioni di personalizzazione (es. "Scegli le Salse", "Aggiunte Extra").
    """
    ristorante = models.ForeignKey(
        Ristorante,
        on_delete=models.CASCADE,
        related_name='gruppi_modificatori',
        null=True, blank=True
    )
    nome = models.CharField(max_length=100, help_text="Es. Scegli Salse, Extra Carne, Rimuovi Ingredienti")
    descrizione = models.CharField(max_length=255, blank=True, null=True, help_text="Es. Seleziona fino a 2 salse")

    # Regole di vincolo
    min_selezioni = models.PositiveIntegerField(default=0, help_text="0 se facoltativo, 1 o più se obbligatorio")
    max_selezioni = models.PositiveIntegerField(default=1, help_text="Numero massimo di opzioni selezionabili")
    obbligatorio = models.BooleanField(default=False)

    attivo = models.BooleanField(default=True)
    ordine = models.PositiveIntegerField(default=0, help_text="Ordine di visualizzazione nel menu")

    class Meta:
        ordering = ['ordine', 'nome']
        verbose_name = "Gruppo Modificatore"
        verbose_name_plural = "Gruppi Modificatori"

    def __str__(self):
        return f"{self.nome} ({self.ristorante.nome if self.ristorante else 'Globale'})"


class OpzioneModificatore(models.Model):
    """
    La singola scelta all'interno di un gruppo (es. "Salsa Piccante", "Doppio Formaggio").
    """
    gruppo = models.ForeignKey(
        GruppoModificatore,
        on_delete=models.CASCADE,
        related_name='opzioni'
    )
    nome = models.CharField(max_length=100)
    prezzo_aggiuntivo = models.DecimalField(
        max_digits=6, decimal_places=2, default=Decimal('0.00'),
        validators=[MinValueValidator(Decimal('0.00'))]
    )
    ingrediente = models.ForeignKey(
        Ingrediente,
        on_delete=models.SET_NULL,
        null=True, blank=True,
        related_name='opzioni_modificatore',
        help_text="Collegamento opzionale alla gestione scorte"
    )
    disponibile = models.BooleanField(default=True)
    ordine = models.PositiveIntegerField(default=0)

    class Meta:
        ordering = ['ordine', 'nome']
        verbose_name = "Opzione Modificatore"
        verbose_name_plural = "Opzioni Modificatori"

    def __str__(self):
        prezzo_str = f" (+€{self.prezzo_aggiuntivo})" if self.prezzo_aggiuntivo > 0 else ""
        return f"{self.nome}{prezzo_str}"


class Prodotto(models.Model):
    ristorante = models.ForeignKey(Ristorante, on_delete=models.CASCADE, related_name='prodotti', null=True, blank=True)
    nome = models.CharField(max_length=200)
    descrizione = models.TextField(blank=True, null=True)
    prezzo = models.DecimalField(max_digits=6, decimal_places=2, validators=[MinValueValidator(Decimal('0.00'))])
    categoria = models.CharField(max_length=100)
    immagine = models.ImageField(upload_to='prodotti/', blank=True, null=True)

    # Ingredienti base associati al prodotto
    ingredienti = models.ManyToManyField(
        Ingrediente, blank=True, related_name='prodotti_collegati'
    )

    # Gruppi di modificatori abilitati per questo specifico prodotto
    gruppi_modificatori = models.ManyToManyField(
        GruppoModificatore, blank=True, related_name='prodotti_collegati'
    )

    @property
    def food_cost(self):
        totale = Decimal('0.0000')
        for riga in self.ricetta.select_related('ingrediente').all():
            totale += riga.quantita_richiesta * riga.ingrediente.costo_unitario
        return _quantize_money(totale)

    @property
    def food_cost_percentuale(self):
        if not self.prezzo or self.prezzo <= Decimal('0'):
            return Decimal('0.00')
        perc = (self.food_cost / self.prezzo) * Decimal('100')
        return _quantize_money(perc)

    @property
    def margine_lordo(self):
        return _quantize_money(self.prezzo - self.food_cost)

    def __str__(self):
        return self.nome


RIDER_CHOICES = (
    ('nessuno', 'Non Assegnato'),
    ('rider_1', 'Rider 1 (Marco)'),
    ('rider_2', 'Rider 2 (Luca)'),
)


class Ordine(models.Model):
    archiviato = models.BooleanField(default=False)
    scorte_scaricate = models.BooleanField(default=False)
    ristorante = models.ForeignKey(Ristorante, on_delete=models.CASCADE, related_name='ordini', null=True, blank=True)
    dettagli_articoli = models.TextField(blank=True, null=True)

    TIPO_CONSEGNA_CHOICES = [
        ('ritiro', 'Ritiro al Locale'),
        ('domicilio', 'Consegna a Domicilio'),
        ('tavolo', 'Consumazione al Tavolo'),
    ]

    STATO_CHOICES = [
        ('ricevuto', 'Ricevuto'),
        ('in_preparazione', 'In Preparazione'),
        ('pronto', 'Pronto'),
        ('completato', 'Completato'),
    ]

    nome_cliente = models.CharField(max_length=100, default='Cliente')
    telefono = models.CharField(max_length=20, blank=True, null=True)
    tipo_consegna = models.CharField(
        max_length=20, choices=TIPO_CONSEGNA_CHOICES, default='ritiro'
    )
    indirizzo = models.CharField(max_length=255, blank=True, null=True)
    numero_tavolo = models.CharField(max_length=20, blank=True, null=True)

    prezzo_totale = models.DecimalField(max_digits=8, decimal_places=2, default=Decimal('0.00'))
    creato_il = models.DateTimeField(auto_now_add=True)
    aggiornato_il = models.DateTimeField(auto_now=True)
    stato = models.CharField(
        max_length=20, choices=STATO_CHOICES, default='ricevuto'
    )
    pagato = models.BooleanField(default=False)
    rider = models.CharField(max_length=20, choices=RIDER_CHOICES, default='nessuno', blank=True, null=True)

    @property
    def minuti_trascorsi(self):
        if not self.creato_il:
            return 0
        diff = timezone.now() - self.creato_il
        return int(diff.total_seconds() / 60)

    @property
    def livello_urgenza(self):
        minuti = self.minuti_trascorsi
        if minuti < 5:
            return 'verde'
        elif 5 <= minuti <= 10:
            return 'giallo'
        else:
            return 'rosso'

    def __str__(self):
        return f"Ordine #{self.id} - {self.nome_cliente}"


class OrdineAuditLog(models.Model):
    ordine = models.ForeignKey(Ordine, on_delete=models.CASCADE, related_name='audit_logs')
    utente = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True)
    stato_precedente = models.CharField(max_length=20, blank=True)
    stato_nuovo = models.CharField(max_length=20, blank=True)
    rider_precedente = models.CharField(max_length=20, blank=True, null=True)
    rider_nuovo = models.CharField(max_length=20, blank=True, null=True)
    note = models.CharField(max_length=255, blank=True)
    creato_il = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-creato_il', '-id']

    def __str__(self):
        return f"Audit Ordine #{self.ordine_id}: {self.stato_precedente} -> {self.stato_nuovo}"


class StripeEventLog(models.Model):
    event_id = models.CharField(max_length=255, unique=True)
    tipo_evento = models.CharField(max_length=120)
    ristorante = models.ForeignKey(Ristorante, on_delete=models.SET_NULL, null=True, blank=True)
    ordine = models.ForeignKey(Ordine, on_delete=models.SET_NULL, null=True, blank=True, related_name='stripe_events')
    processato = models.BooleanField(default=False)
    errore = models.TextField(blank=True)
    ricevuto_il = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-ricevuto_il']

    def __str__(self):
        return f"{self.event_id} ({self.tipo_evento})"


class DettaglioOrdine(models.Model):
    """
    Rappresenta il singolo articolo acquistato all'interno di un ordine.
    """
    ordine = models.ForeignKey(Ordine, on_delete=models.CASCADE, related_name='articoli')
    prodotto = models.ForeignKey(Prodotto, on_delete=models.SET_NULL, null=True)
    quantita = models.PositiveIntegerField(default=1)
    prezzo_unitario = models.DecimalField(max_digits=6, decimal_places=2)
    prezzo_totale_articolo = models.DecimalField(max_digits=8, decimal_places=2)

    def __str__(self):
        return f"{self.quantita}x {self.prodotto.nome if self.prodotto else 'Prodotto eliminato'} (Ordine #{self.ordine.id})"


class DettaglioOrdineModificatore(models.Model):
    """
    Memorizza le opzioni e salse specifiche scelte dal cliente per quel determinato articolo.
    """
    dettaglio_ordine = models.ForeignKey(DettaglioOrdine, on_delete=models.CASCADE, related_name='modificatori_scelti')
    gruppo_nome = models.CharField(max_length=100)
    opzione_nome = models.CharField(max_length=100)
    prezzo_applicato = models.DecimalField(max_digits=6, decimal_places=2, default=Decimal('0.00'))

    def __str__(self):
        return f"-> {self.gruppo_nome}: {self.opzione_nome} (+€{self.prezzo_applicato})"


class Coupon(models.Model):
    ristorante = models.ForeignKey(Ristorante, on_delete=models.CASCADE, related_name='coupon', null=True, blank=True)
    codice = models.CharField(max_length=50, unique=True)
    sconto_percentuale = models.IntegerField(help_text="Inserisci la percentuale di sconto (es. 10 per 10%)", default=0)
    attivo = models.BooleanField(default=True)

    def __str__(self):
        return f"Coupon: {self.codice} ({self.sconto_percentuale}%)"


class RicettaIngrediente(models.Model):
    """
    Definisce la quantità di un ingrediente necessaria per preparare un singolo prodotto (Distinta Base).
    """
    prodotto = models.ForeignKey(
        Prodotto,
        on_delete=models.CASCADE,
        related_name='ricetta'
    )
    ingrediente = models.ForeignKey(
        Ingrediente,
        on_delete=models.CASCADE,
        related_name='utilizzato_in'
    )
    quantita_richiesta = models.DecimalField(
        max_digits=8,
        decimal_places=3,
        default=Decimal('1.000'),
        help_text="Quantità scalata (es. 1 per panini, 150 per grammi di carne)"
    )

    class Meta:
        unique_together = ('prodotto', 'ingrediente')

    @property
    def costo_riga(self):
        return _quantize_money(self.quantita_richiesta * self.ingrediente.costo_unitario)

    def __str__(self):
        return f"{self.quantita_richiesta}x {self.ingrediente.nome} per {self.prodotto.nome}"


class MovimentoMagazzino(models.Model):
    CAUSALE_CHOICES = [
        ('carico', 'Carico Fornitore'),
        ('scarico_ordine', 'Scarico Ordine'),
        ('rettifica', 'Rettifica Inventario'),
        ('scarto', 'Scarto / Reso'),
    ]

    ristorante = models.ForeignKey(
        Ristorante, on_delete=models.CASCADE, related_name='movimenti_magazzino', null=True, blank=True
    )
    ingrediente = models.ForeignKey(
        Ingrediente, on_delete=models.CASCADE, related_name='movimenti'
    )
    ordine = models.ForeignKey(
        Ordine, on_delete=models.SET_NULL, null=True, blank=True, related_name='movimenti_magazzino'
    )
    causale = models.CharField(max_length=20, choices=CAUSALE_CHOICES, default='rettifica')
    delta = models.DecimalField(max_digits=10, decimal_places=3)
    giacenza_dopo = models.DecimalField(max_digits=10, decimal_places=3)
    costo_unitario_snapshot = models.DecimalField(max_digits=10, decimal_places=4, default=Decimal('0.0000'))
    note = models.CharField(max_length=255, blank=True)
    creato_il = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-creato_il', '-id']

    def __str__(self):
        segno = '+' if self.delta > 0 else ''
        return f"{self.ingrediente.nome}: {segno}{self.delta} {self.ingrediente.unita_misura} ({self.get_causale_display()})"


class MembroStaff(models.Model):
    ROLE_CHOICES = [
        ('cook', 'Cuoco / Pizzaiolo'),
        ('rider', 'Fattorino / Rider'),
        ('staff', 'Personale di Sala / Altro'),
    ]

    TURNO_TIPO_CHOICES = [
        ('mattina', 'Squadra Mattina'),
        ('sera', 'Squadra Sera'),
    ]

    ristorante = models.ForeignKey(Ristorante, on_delete=models.CASCADE, related_name='staff', null=True, blank=True)
    nome = models.CharField(max_length=50)
    cognome = models.CharField(max_length=50)
    ruolo = models.CharField(max_length=20, choices=ROLE_CHOICES, default='cook')
    turno_tipo = models.CharField(max_length=10, choices=TURNO_TIPO_CHOICES, default='mattina')
    foto = CloudinaryField('image', blank=True, null=True)
    turni = models.CharField(max_length=255, blank=True, null=True, help_text="Es. 08:00 - 16:30")
    attivo_in_servizio = models.BooleanField(default=True, help_text="Spunta se è attualmente attivo")

    def __str__(self):
        return f"{self.nome} {self.cognome} ({self.get_turno_tipo_display()})"