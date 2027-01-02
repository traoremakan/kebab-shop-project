import csv
import datetime
import json
import stripe

from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import user_passes_test
from django.db import IntegrityError, transaction
from django.db.models import Avg, Count, Q, Sum
from django.http import HttpResponse, HttpResponseBadRequest, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST
from decimal import Decimal
from django.db.models import Sum

from .models import (
    Coupon,
    DettaglioOrdine,
    DettaglioOrdineModificatore,
    Ingrediente,
    MembroStaff,
    OpzioneModificatore,
    Ordine,
    OrdineAuditLog,
    Prodotto,
    RicettaIngrediente,
    Ristorante,
    StripeEventLog,
    User,
)

stripe.api_key = settings.STRIPE_SECRET_KEY


# -------------------------------------------------------------
# GESTIONE RUOLI E DECORATORI DI ACCESSO
# -------------------------------------------------------------
def is_cucina(user):
    return user.is_authenticated and (user.groups.filter(name='Cucina').exists() or user.is_superuser)


def is_rider(user):
    return user.is_authenticated and (user.groups.filter(name='Rider').exists() or user.is_superuser)


def is_cassa_o_gestore(user):
    return user.is_authenticated and (user.groups.filter(name='Cassa').exists() or user.is_superuser)


def solo_cucina_required(view_func):
    return user_passes_test(is_cucina, login_url='/accounts/login/')(view_func)


def solo_cassa_required(view_func):
    return user_passes_test(is_cassa_o_gestore, login_url='/accounts/login/')(view_func)


def _registra_audit_ordine(ordine, user, stato_prec, stato_nuovo, rider_prec, rider_nuovo, note=''):
    if stato_prec == stato_nuovo and rider_prec == rider_nuovo:
        return
    OrdineAuditLog.objects.create(
        ordine=ordine,
        utente=user if getattr(user, 'is_authenticated', False) else None,
        stato_precedente=stato_prec or '',
        stato_nuovo=stato_nuovo or '',
        rider_precedente=rider_prec or '',
        rider_nuovo=rider_nuovo or '',
        note=note[:255],
    )


# -------------------------------------------------------------
# 1. MENU MULTI-TENANT
# -------------------------------------------------------------
def menu_view(request, ristorante_slug=None):
    if ristorante_slug:
        ristorante = get_object_or_404(Ristorante, slug=ristorante_slug, attivo=True)
    else:
        ristorante = Ristorante.objects.filter(attivo=True).first()
        if not ristorante:
            return render(request, 'shop/errore.html', {'messaggio': 'Nessun ristorante attivo trovato.'})

    prodotti = Prodotto.objects.filter(ristorante=ristorante)
    ingredienti = Ingrediente.objects.filter(ristorante=ristorante)

    categoria_selezionata = request.GET.get('cat', 'kebab').lower()

    if categoria_selezionata == 'bibite':
        categoria_filtrata = 'bevande'
    elif categoria_selezionata == 'contorni':
        categoria_filtrata = 'contorni'
    elif categoria_selezionata == 'pizze':
        categoria_filtrata = 'pizza'
    else:
        categoria_filtrata = categoria_selezionata

    tavolo_param = request.GET.get('tavolo')
    if tavolo_param:
        request.session['numero_tavolo_qr'] = tavolo_param

    prodotti = prodotti.filter(categoria__iexact=categoria_filtrata)

    context = {
        'ristorante': ristorante,
        'prodotti': prodotti,
        'ingredienti': ingredienti,
        'categoria_selezionata': categoria_selezionata,
    }
    return render(request, 'shop/menu.html', context)


# -------------------------------------------------------------
# 2. DASHBOARD CUCINA & RIDER
# -------------------------------------------------------------
def cucina_dashboard_view(request):
    ora_locale = timezone.localtime()
    ora_attuale = ora_locale.hour
    oggi = ora_locale.date()

    ristorante = Ristorante.objects.filter(attivo=True).first()

    # Dalle 06:00 alle 16:59 mostra la squadra della mattina, altrimenti la sera
    if 6 <= ora_attuale < 17:
        staff_qs = MembroStaff.objects.filter(attivo_in_servizio=True, turno_tipo='mattina')
        turno_attivo_nome = "Squadra Mattina"
    else:
        staff_qs = MembroStaff.objects.filter(attivo_in_servizio=True, turno_tipo='sera')
        turno_attivo_nome = "Squadra Sera"

    if ristorante:
        staff_attivo = staff_qs.filter(Q(ristorante=ristorante) | Q(ristorante__isnull=True))
        ordini_qs = Ordine.objects.filter(ristorante=ristorante)
        ingredienti = Ingrediente.objects.filter(ristorante=ristorante)
    else:
        staff_attivo = staff_qs
        ordini_qs = Ordine.objects.all()
        ingredienti = Ingrediente.objects.all()

    if request.method == 'POST':
        ordine_id = request.POST.get('ordine_id')
        nuovo_stato = request.POST.get('stato')
        rider_val = request.POST.get('rider_id')

        if ordine_id:
            with transaction.atomic():
                ordine = get_object_or_404(ordini_qs.select_for_update(), id=ordine_id)
                stato_prec = ordine.stato
                rider_prec = ordine.rider

                if nuovo_stato:
                    ordine.stato = nuovo_stato

                ordine.rider = rider_val.strip() if (rider_val and rider_val.strip()) else None
                ordine.save(update_fields=['stato', 'rider', 'aggiornato_il'])

                if nuovo_stato == 'completato' and stato_prec != 'completato':
                    scala_magazzino_per_ordine(ordine)

                _registra_audit_ordine(
                    ordine=ordine,
                    user=request.user,
                    stato_prec=stato_prec,
                    stato_nuovo=ordine.stato,
                    rider_prec=rider_prec,
                    rider_nuovo=ordine.rider,
                    note='Aggiornamento da cucina_dashboard',
                )

            messages.success(
                request,
                f"Ordine #{ordine.id} aggiornato: Stato '{ordine.stato}', Rider '{ordine.rider or 'nessuno'}'"
            )
            return redirect('cucina_dashboard')

    ordini = (
        ordini_qs
        .filter(creato_il__date=oggi)
        .exclude(stato__in=['completato', 'annullato'])
        .order_by('-creato_il', '-id')
    )

    ordini_completati_oggi_count = ordini_qs.filter(
        creato_il__date=oggi,
        stato='completato',
    ).count()

    context = {
        'staff_attivo': staff_attivo,
        'turno_attivo_nome': turno_attivo_nome,
        'ordini': ordini,
        'ingredienti': ingredienti,
        'ordini_completati_oggi_count': ordini_completati_oggi_count,
    }
    return render(request, 'shop/cucina.html', context)


def dashboard_rider_view(request, ristorante_slug=None):
    ristorante, risposta = _risolvi_ristorante_staff(
        request,
        ristorante_slug=ristorante_slug,
        solo_admin=False,
    )
    if risposta:
        return risposta

    ordini_qs = Ordine.objects.filter(
        ristorante=ristorante,
        tipo_consegna='domicilio',
    ).exclude(stato='completato').order_by('-creato_il', '-id')

    context = {
        'ristorante': ristorante,
        'ordini': ordini_qs,
    }
    return render(request, 'shop/dashboard_rider.html', context)


# -------------------------------------------------------------
# 3. STATISTICHE E ANALYTICS MULTI-TENANT
# -------------------------------------------------------------
from decimal import Decimal
from django.db.models import Sum

def statistiche_view(request, ristorante_slug=None):
    ristorante, risposta = _risolvi_ristorante_staff(
        request,
        ristorante_slug=ristorante_slug,
        solo_admin=True,
    )
    if risposta:
        return risposta

    ordini_qs = Ordine.objects.filter(ristorante=ristorante)

    ora_locale = timezone.localtime()
    oggi = ora_locale.date()
    inizio_settimana = oggi - datetime.timedelta(days=oggi.weekday())
    inizio_mese = oggi.replace(day=1)

    ordini_oggi_qs = ordini_qs.filter(creato_il__date=oggi).order_by('-creato_il', '-id')
    ordini_completati_qs = ordini_qs.filter(stato='completato')

    def _somma_ordini(qs):
        tot = qs.aggregate(totale=Sum('prezzo_totale'))['totale']
        return tot if tot is not None else Decimal('0.00')

    incasso_oggi = _somma_ordini(ordini_completati_qs.filter(creato_il__date=oggi))
    incasso_settimana = _somma_ordini(ordini_completati_qs.filter(creato_il__date__gte=inizio_settimana))
    incasso_mese = _somma_ordini(ordini_completati_qs.filter(creato_il__date__gte=inizio_mese))
    totale_cumulato = _somma_ordini(ordini_completati_qs)

    totale_ordini_count = ordini_completati_qs.count()
    scontrino_medio = (totale_cumulato / totale_ordini_count) if totale_ordini_count > 0 else Decimal('0.00')

    # Ripartizione pagamenti (adatta i nomi campo se sul tuo modello Ordine si chiamano diversamente)
    ordini_pagati_qs = ordini_completati_qs.filter(pagato=True)
    incasso_carte = _somma_ordini(ordini_pagati_qs)
    incasso_contanti = _somma_ordini(ordini_completati_qs.filter(pagato=False))

    # Conteggi per modalità di consegna
    asporto_count = ordini_qs.filter(tipo_consegna='asporto').count()
    domicilio_count = ordini_qs.filter(tipo_consegna='domicilio').count()
    ritiro_count = ordini_qs.filter(tipo_consegna='ritiro').count()
    tavolo_count = ordini_qs.filter(tipo_consegna='tavolo').count()

    # Top 5 prodotti più venduti (se esiste il reverse/m2m articoli)
    prodotti_piu_venduti = []
    try:
        from .models import ArticoloOrdine  # se presente
        prodotti_piu_venduti = list(
        DettaglioOrdine.objects.filter(
            ordine__ristorante=ristorante,
            ordine__stato='completato',
        )
        .values('prodotto__nome')
        .annotate(
            quantita_totale=Sum('quantita'),
            incasso_totale=Sum('prezzo_totale_articolo'),
        )
        .order_by('-quantita_totale')[:5]
    )
        
    except Exception:
        prodotti_piu_venduti = []

    context = {
        'ristorante': ristorante,
        'incasso_oggi': incasso_oggi,
        'incasso_settimana': incasso_settimana,
        'incasso_mese': incasso_mese,
        'totale_cumulato': totale_cumulato,
        'scontrino_medio': scontrino_medio,
        'totale_ordini_count': totale_ordini_count,
        'incasso_carte': incasso_carte,
        'incasso_contanti': incasso_contanti,
        'asporto_count': asporto_count,
        'domicilio_count': domicilio_count,
        'ritiro_count': ritiro_count,
        'tavolo_count': tavolo_count,
        'prodotti_piu_venduti': prodotti_piu_venduti,
        'registro_ordini_oggi': ordini_oggi_qs,
    }
    return render(request, 'shop/statistiche.html', context)

def statistiche_view(request, ristorante_slug=None):
    ristorante, risposta = _risolvi_ristorante_staff(
        request,
        ristorante_slug=ristorante_slug,
        solo_admin=True,
    )
    if risposta:
        return risposta

    ordini_qs = Ordine.objects.filter(ristorante=ristorante)

    ora_locale = timezone.localtime()
    oggi = ora_locale.date()
    inizio_settimana = oggi - datetime.timedelta(days=oggi.weekday())
    inizio_mese = oggi.replace(day=1)

    ordini_oggi_qs = ordini_qs.filter(creato_il__date=oggi).order_by('-creato_il', '-id')
    ordini_completati_qs = ordini_qs.filter(stato='completato')

    def _somma_ordini(qs):
        tot = qs.aggregate(totale=Sum('prezzo_totale'))['totale']
        return tot if tot is not None else Decimal('0.00')

    incasso_oggi = _somma_ordini(ordini_completati_qs.filter(creato_il__date=oggi))
    incasso_settimana = _somma_ordini(ordini_completati_qs.filter(creato_il__date__gte=inizio_settimana))
    incasso_mese = _somma_ordini(ordini_completati_qs.filter(creato_il__date__gte=inizio_mese))
    totale_cumulato = _somma_ordini(ordini_completati_qs)

    totale_ordini_count = ordini_completati_qs.count()
    scontrino_medio = (totale_cumulato / totale_ordini_count) if totale_ordini_count > 0 else Decimal('0.00')

    # Ripartizione pagamenti (adatta i nomi campo se sul tuo modello Ordine si chiamano diversamente)
    ordini_pagati_qs = ordini_completati_qs.filter(pagato=True)
    incasso_carte = _somma_ordini(ordini_pagati_qs)
    incasso_contanti = _somma_ordini(ordini_completati_qs.filter(pagato=False))

    # Conteggi per modalità di consegna
    asporto_count = ordini_qs.filter(tipo_consegna='asporto').count()
    domicilio_count = ordini_qs.filter(tipo_consegna='domicilio').count()
    ritiro_count = ordini_qs.filter(tipo_consegna='ritiro').count()
    tavolo_count = ordini_qs.filter(tipo_consegna='tavolo').count()

    # Top 5 prodotti più venduti (se esiste il reverse/m2m articoli)
    prodotti_piu_venduti = list(
        DettaglioOrdine.objects.filter(
            ordine__ristorante=ristorante,
            ordine__stato='completato',
        )
        .values('prodotto__nome')
        .annotate(
            quantita_totale=Sum('quantita'),
            incasso_totale=Sum('prezzo_totale_articolo'),
        )
        .order_by('-quantita_totale')[:5]
    )

    context = {
        'ristorante': ristorante,
        'incasso_oggi': incasso_oggi,
        'incasso_settimana': incasso_settimana,
        'incasso_mese': incasso_mese,
        'totale_cumulato': totale_cumulato,
        'scontrino_medio': scontrino_medio,
        'totale_ordini_count': totale_ordini_count,
        'incasso_carte': incasso_carte,
        'incasso_contanti': incasso_contanti,
        'asporto_count': asporto_count,
        'domicilio_count': domicilio_count,
        'ritiro_count': ritiro_count,
        'tavolo_count': tavolo_count,
        'prodotti_piu_venduti': prodotti_piu_venduti,
        'registro_ordini_oggi': ordini_oggi_qs,
    }
    return render(request, 'shop/statistiche.html', context)
def statistiche_ristorante_view(request, ristorante_slug):
    ristorante, risposta = _risolvi_ristorante_staff(
        request,
        ristorante_slug=ristorante_slug,
        solo_admin=True,
    )
    if risposta:
        return risposta

    ordini_qs = Ordine.objects.filter(ristorante=ristorante)
    oggi = timezone.localdate()
    ordini_oggi = ordini_qs.filter(creato_il__date=oggi)

    totale_incasso_oggi = sum(
        (o.prezzo_totale or 0) for o in ordini_oggi if o.pagato or o.stato == 'completato'
    )
    ordini_completati_oggi = ordini_oggi.filter(stato='completato').count()
    ordini_attivi_count = ordini_qs.exclude(stato='completato').count()

    context = {
        'ristorante': ristorante,
        'ordini_oggi_count': ordini_oggi.count(),
        'ordini_completati_oggi': ordini_completati_oggi,
        'ordini_attivi_count': ordini_attivi_count,
        'totale_incasso_oggi': totale_incasso_oggi,
    }
    return render(request, 'shop/statistiche.html', context)


# -------------------------------------------------------------
# 4. DASHBOARD GENERALE E ALTRE FUNZIONI UTILI
# -------------------------------------------------------------
def dashboard_view(request):
    ristoranti = Ristorante.objects.filter(attivo=True)
    return render(request, 'shop/dashboard.html', {'ristoranti': ristoranti})


def carrello_view(request):
    carrello = request.session.get('carrello', {})
    coupon_code = request.session.get('coupon_code')
    sconto_percentuale = request.session.get('sconto_percentuale', 0)

    totale_prodotti = 0.0

    if isinstance(carrello, dict):
        for item in carrello.values():
            if isinstance(item, dict):
                totale_prodotti += float(item.get('prezzo', 0)) * int(item.get('quantita', 1))
    elif isinstance(carrello, list):
        for item in carrello:
            if isinstance(item, dict):
                totale_prodotti += float(item.get('prezzo', 0)) * int(item.get('quantita', 1))

    sconto_valore = (totale_prodotti * sconto_percentuale) / 100
    totale_finale = max(0.0, totale_prodotti - sconto_valore)

    context = {
        'carrello': carrello,
        'coupon_code': coupon_code,
        'sconto_percentuale': sconto_percentuale,
        'sconto_valore': sconto_valore,
        'totale_prodotti': totale_prodotti,
        'totale_finale': totale_finale,
    }
    return render(request, 'shop/carrello.html', context)


def svuota_carrello(request):
    for key in ('carrello', 'coupon_code', 'sconto_percentuale'):
        if key in request.session:
            del request.session[key]
    request.session.modified = True
    messages.success(request, "Carrello svuotato.")
    return redirect('menu')


def personalizza_prodotto_view(request, prodotto_id):
    prodotto = get_object_or_404(Prodotto, id=prodotto_id)
    ingredienti = Ingrediente.objects.filter(ristorante=prodotto.ristorante)

    if request.method == 'POST':
        ingredienti_selezionati_ids = request.POST.getlist('ingredienti')
        ingredienti_validi = Ingrediente.objects.filter(
            id__in=ingredienti_selezionati_ids,
            ristorante=prodotto.ristorante,
            disponibile=True
        )

        nomi_ingredienti = [ing.nome for ing in ingredienti_validi]
        if len(ingredienti_validi) == ingredienti.count():
            dettaglio_custom = "Al Menù"
        elif nomi_ingredienti:
            dettaglio_custom = ", ".join(nomi_ingredienti)
        else:
            dettaglio_custom = "Senza ingredienti"

        carrello = request.session.get('carrello', [])
        if not isinstance(carrello, list):
            carrello = []
        carrello.append({
            'prodotto_id': prodotto.id,
            'nome': prodotto.nome,
            'prezzo': float(prodotto.prezzo),
            'ingredienti': dettaglio_custom,
            'quantita': 1
        })
        request.session['carrello'] = carrello
        request.session.modified = True

        return redirect('carrello')

    return render(request, 'shop/personalizza.html', {
        'prodotto': prodotto,
        'ingredienti': ingredienti
    })


def applica_coupon_ajax(request):
    if request.method == 'POST':
        codice = request.POST.get('coupon', '').strip()
        try:
            coupon = Coupon.objects.get(codice__iexact=codice, attivo=True)
            request.session['coupon_code'] = coupon.codice
            request.session['sconto_percentuale'] = coupon.sconto_percentuale
            request.session.modified = True

            return JsonResponse({
                'success': True,
                'codice': coupon.codice,
                'sconto_percentuale': coupon.sconto_percentuale,
                'message': f"Coupon '{coupon.codice}' applicato! Sconto del {coupon.sconto_percentuale}%."
            })
        except Coupon.DoesNotExist:
            return JsonResponse({
                'success': False,
                'message': "Codice coupon non valido o scaduto."
            })
    return JsonResponse({'success': False, 'message': 'Metodo non consentito.'}, status=400)


def checkout_view(request):
    carrello = request.session.get('carrello', {})
    totale_lordo = 0.0

    if isinstance(carrello, dict):
        for item in carrello.values():
            if isinstance(item, dict):
                prezzo = float(item.get('prezzo', 0))
                quantita = int(item.get('quantita', 1))
                item['totale_articolo'] = round(prezzo * quantita, 2)
                totale_lordo += item['totale_articolo']
    elif isinstance(carrello, list):
        for item in carrello:
            if isinstance(item, dict):
                prezzo = float(item.get('prezzo', 0))
                quantita = int(item.get('quantita', 1))
                totale_lordo += round(prezzo * quantita, 2)

    totale_lordo = round(totale_lordo, 2)
    sconto_percentuale = request.session.get('sconto_percentuale', 0)
    sconto_valore = round((totale_lordo * sconto_percentuale) / 100, 2)
    totale_complessivo = max(0.0, round(totale_lordo - sconto_valore, 2))

    if request.method == 'POST':
        if not carrello:
            return redirect('menu')

        ristorante_attivo = Ristorante.objects.filter(attivo=True).first()
        nome_cliente = request.POST.get('nome_cliente', 'Cliente')
        tipo_consegna = request.POST.get('tipo_consegna', 'ritiro')

        telefono = request.POST.get('telefono', '') if tipo_consegna != 'tavolo' else ''
        indirizzo = request.POST.get('indirizzo', '') if tipo_consegna == 'domicilio' else ''
        numero_tavolo = request.POST.get('numero_tavolo', '') if tipo_consegna == 'tavolo' else ''

        testo_dettagli = ''
        items_iterable = carrello.values() if isinstance(carrello, dict) else carrello
        for item in items_iterable:
            if isinstance(item, dict):
                nome_prod = item.get('nome', 'Prodotto')
                qta = item.get('quantita', 1)
                prezzo_art = item.get('totale_articolo', 0)
                ingredienti_nomi = item.get('ingredienti_nomi', [])
                if not ingredienti_nomi:
                    ing_ids = item.get('ingredienti', [])
                    if isinstance(ing_ids, list):
                        for ing_id in ing_ids:
                            ing_obj = Ingrediente.objects.filter(id=ing_id).first()
                            if ing_obj:
                                ingredienti_nomi.append(ing_obj.nome)

                ing_str = ', '.join(ingredienti_nomi) if ingredienti_nomi else 'Standard / Nessuna modifica'
                testo_dettagli += f'- {qta}x {nome_prod} (€{prezzo_art:.2f})\n  Ingredienti: {ing_str}\n\n'
        if sconto_percentuale > 0:
            testo_dettagli += f"🎟️ Coupon applicato: -{sconto_percentuale}% (-€{sconto_valore:.2f})\n"

        with transaction.atomic():
            ordine = Ordine.objects.create(
                ristorante=ristorante_attivo,
                nome_cliente=nome_cliente,
                telefono=telefono,
                tipo_consegna=tipo_consegna,
                indirizzo=indirizzo,
                numero_tavolo=numero_tavolo,
                prezzo_totale=totale_complessivo,
                dettagli_articoli=testo_dettagli,
                pagato=False,
                stato='ricevuto'
            )

            for item in items_iterable:
                if isinstance(item, dict):
                    prodotto_id = item.get('prodotto_id')
                    if prodotto_id:
                        prodotto_obj = Prodotto.objects.filter(id=prodotto_id).first()
                        if prodotto_obj:
                            qta = int(item.get('quantita', 1))
                            prezzo_unita = float(item.get('prezzo', prodotto_obj.prezzo))
                            totale_art = round(prezzo_unita * qta, 2)

                            DettaglioOrdine.objects.create(
                                ordine=ordine,
                                prodotto=prodotto_obj,
                                quantita=qta,
                                prezzo_unitario=prezzo_unita,
                                prezzo_totale_articolo=totale_art
                            )

        try:
            session = stripe.checkout.Session.create(
                line_items=[{
                    'price_data': {
                        'currency': 'eur',
                        'product_data': {
                            'name': f'Ordine #{ordine.id} - Kebab Shop',
                        },
                        'unit_amount': int(round(ordine.prezzo_totale * 100)),
                    },
                    'quantity': 1,
                }],
                mode='payment',
                metadata={
                    'ordine_id': str(ordine.id),
                    'ristorante_slug': ristorante_attivo.slug if ristorante_attivo else '',
                },
                success_url=request.build_absolute_uri(
                    reverse('pagamento_successo', args=[ordine.id])
                ),
                cancel_url=request.build_absolute_uri(
                    reverse('pagamento_annullato', args=[ordine.id])
                ),
            )

            for key in ('carrello', 'coupon_code', 'sconto_percentuale'):
                if key in request.session:
                    del request.session[key]
            request.session.modified = True

            return redirect(session.url, code=303)

        except Exception as e:
            return render(request, 'shop/errore.html', {'errore': str(e)})

    context = {
        'carrello': carrello,
        'totale_lordo': totale_lordo,
        'sconto_percentuale': sconto_percentuale,
        'sconto_valore': sconto_valore,
        'totale_complessivo': totale_complessivo,
    }
    return render(request, 'shop/checkout.html', context)


def ordine_successo_view(request, ordine_id):
    ordine = get_object_or_404(Ordine, id=ordine_id)
    return render(request, 'shop/successo.html', {'ordine': ordine})


@require_POST
def aggiorna_stato_ordine(request, ordine_id):
    if not _utente_staff_base(request):
        return redirect('/accounts/login/' if not request.user.is_authenticated else 'menu')

    ordine = get_object_or_404(Ordine, id=ordine_id)
    if not request.user.is_superuser and ordine.ristorante_id:
        ristorante, risposta = _risolvi_ristorante_staff(request)
        if risposta or ordine.ristorante_id != ristorante.id:
            return redirect('menu')

    nuovo_stato = request.POST.get('stato')
    if nuovo_stato in {'ricevuto', 'in_preparazione', 'pronto', 'completato'}:
        with transaction.atomic():
            ordine_bloccato = Ordine.objects.select_for_update().get(id=ordine.id)
            stato_precedente = ordine_bloccato.stato
            ordine_bloccato.stato = nuovo_stato
            ordine_bloccato.save(update_fields=['stato'])

            if nuovo_stato == 'completato' and stato_precedente != 'completato':
                scala_magazzino_per_ordine(ordine_bloccato)

            _registra_audit_ordine(
                ordine_bloccato,
                request.user,
                f"Stato aggiornato da '{stato_precedente}' a '{nuovo_stato}'",
            )
        messages.success(request, f"Ordine #{ordine.id} aggiornato a {nuovo_stato}.")

    return redirect('cucina_dashboard')

def stato_ordine_view(request, ordine_id):
    ordine = get_object_or_404(Ordine, id=ordine_id)
    return render(request, 'shop/stato_ordine.html', {'ordine': ordine})


def stampa_comanda_view(request, ordine_id):
    ordine = get_object_or_404(Ordine, id=ordine_id)
    return render(request, 'shop/comanda_singola.html', {'ordine': ordine})


def stampa_comanda(request, ordine_id):
    return stampa_comanda_view(request, ordine_id)

def toggle_ingrediente(request, ingrediente_id):
    if not _utente_staff_base(request):
        return redirect('/accounts/login/' if not request.user.is_authenticated else 'menu')

    ingrediente = get_object_or_404(Ingrediente, id=ingrediente_id)
    if not request.user.is_superuser and getattr(ingrediente, 'ristorante_id', None):
        ristorante, risposta = _risolvi_ristorante_staff(request)
        if risposta or ingrediente.ristorante_id != ristorante.id:
            return redirect('menu')

    ingrediente.disponibile = not ingrediente.disponibile
    ingrediente.save(update_fields=['disponibile'])
    stato_txt = "disponibile" if ingrediente.disponibile else "esaurito"
    messages.success(request, f"Ingrediente '{ingrediente.nome}' impostato come {stato_txt}.")

    return redirect(request.META.get('HTTP_REFERER') or 'cucina_dashboard')

def applica_coupon(request):
    if request.method == 'POST':
        codice = request.POST.get('coupon', '').strip()
        try:
            coupon = Coupon.objects.get(codice__iexact=codice, attivo=True)
            request.session['coupon_code'] = coupon.codice
            request.session['sconto_percentuale'] = coupon.sconto_percentuale
            messages.success(request, f"Coupon '{coupon.codice}' applicato! Sconto del {coupon.sconto_percentuale}%.")
        except Coupon.DoesNotExist:
            messages.error(request, "Codice coupon non valido o scaduto.")
    return redirect('carrello')


def stato_ordine(request, ordine_id):
    ordine = get_object_or_404(Ordine, id=ordine_id)
    return render(request, 'shop/stato_ordine.html', {'ordine': ordine})


# -------------------------------------------------------------
# 5. PAGAMENTI STRIPE & CARRELLO
# -------------------------------------------------------------
def crea_checkout_session(request, ordine_id):
    ordine = get_object_or_404(Ordine, id=ordine_id)

    try:
        session = stripe.checkout.Session.create(
            payment_method_types=['card'],
            line_items=[{
                'price_data': {
                    'currency': 'eur',
                    'product_data': {
                        'name': f'Ordine #{ordine.id} - Kebab Shop',
                    },
                    'unit_amount': int(round(ordine.prezzo_totale * 100)),
                },
                'quantity': 1,
            }],
            mode='payment',
            metadata={
                'ordine_id': str(ordine.id),
                'ristorante_slug': ordine.ristorante.slug if ordine.ristorante else '',
            },
            success_url=request.build_absolute_uri(
                reverse('pagamento_successo', args=[ordine.id])
            ),
            cancel_url=request.build_absolute_uri(
                reverse('pagamento_annullato', args=[ordine.id])
            ),
        )
        return redirect(session.url, code=303)
    except Exception as e:
        return render(request, 'shop/errore.html', {'errore': str(e)})


def pagamento_successo(request, ordine_id):
    ordine = get_object_or_404(Ordine, id=ordine_id)
    ordine.pagato = True
    if not ordine.stato or ordine.stato == 'da_pagare':
        ordine.stato = 'ricevuto'
    ordine.save(update_fields=['pagato', 'stato', 'aggiornato_il'])
    request.session['ultimo_ordine_id'] = ordine.id

    template_map = {
        'domicilio': 'shop/conferma_domicilio.html',
        'ritiro': 'shop/conferma_ritiro.html',
        'tavolo': 'shop/conferma_tavolo.html',
    }
    template_name = template_map.get(ordine.tipo_consegna, 'shop/conferma_ritiro.html')
    return render(request, template_name, {'ordine': ordine})


def pagamento_annullato(request, ordine_id):
    return render(request, 'shop/annullato.html')


@csrf_exempt
@require_POST
def stripe_webhook(request):
    payload = request.body
    sig_header = request.META.get('HTTP_STRIPE_SIGNATURE', '')
    endpoint_secret = getattr(settings, 'STRIPE_WEBHOOK_SECRET', '')

    if endpoint_secret:
        try:
            event = stripe.Webhook.construct_event(payload, sig_header, endpoint_secret)
        except (ValueError, stripe.error.SignatureVerificationError):
            return HttpResponseBadRequest("Firma webhook non valida.")
    else:
        try:
            data = json.loads(payload.decode('utf-8'))
            event = stripe.Event.construct_from(data, stripe.api_key)
        except Exception:
            return HttpResponseBadRequest("Payload JSON non valido.")

    event_id = event.get('id')
    event_type = event.get('type', '')

    if not event_id:
        return HttpResponseBadRequest("Evento senza ID.")

    try:
        log, created = StripeEventLog.objects.get_or_create(
            event_id=event_id,
            defaults={
                'tipo_evento': event_type,
                'processato': False,
            },
        )
    except IntegrityError:
        return HttpResponse(status=200)

    if not created and log.processato:
        return HttpResponse(status=200)

    obj = event.get('data', {}).get('object', {})
    metadata = obj.get('metadata') or {}
    ordine_id = metadata.get('ordine_id')
    ristorante_slug = metadata.get('ristorante_slug')

    ristorante = None
    if ristorante_slug:
        ristorante = Ristorante.objects.filter(slug=ristorante_slug).first()

    ordine = None
    if ordine_id:
        try:
            ordine = Ordine.objects.filter(pk=int(ordine_id)).first()
        except (TypeError, ValueError):
            ordine = None

    if not ristorante and ordine and ordine.ristorante_id:
        ristorante = ordine.ristorante

    try:
        with transaction.atomic():
            if event_type in ('checkout.session.completed', 'payment_intent.succeeded'):
                if ordine:
                    ordine_locked = Ordine.objects.select_for_update().get(pk=ordine.pk)
                    if not ordine_locked.pagato:
                        ordine_locked.pagato = True
                        ordine_locked.save(update_fields=['pagato', 'aggiornato_il'])

            elif event_type in ('charge.refunded', 'payment_intent.canceled'):
                if ordine:
                    ordine_locked = Ordine.objects.select_for_update().get(pk=ordine.pk)
                    ordine_locked.pagato = False
                    ordine_locked.save(update_fields=['pagato', 'aggiornato_il'])

            log.ristorante = ristorante
            log.ordine = ordine
            log.processato = True
            log.errore = ''
            log.save(update_fields=['ristorante', 'ordine', 'processato', 'errore'])

    except Exception as exc:
        log.ristorante = ristorante
        log.ordine = ordine
        log.errore = str(exc)
        log.save(update_fields=['ristorante', 'ordine', 'errore'])
        return HttpResponse(status=500)

    return HttpResponse(status=200)


def aggiungi_al_carrello(request, prodotto_id):
    prodotto = get_object_or_404(Prodotto, id=prodotto_id)
    carrello = request.session.get('carrello', {})
    if not isinstance(carrello, dict):
        carrello = {}

    quantita = 1
    ingredienti_ids = []
    ingredienti_nomi = []

    if request.method == 'POST':
        quantita = int(request.POST.get('quantita', 1))
        ingredienti_ids = request.POST.getlist('ingredienti')
        if ingredienti_ids:
            ing_objs = Ingrediente.objects.filter(id__in=ingredienti_ids)
            ingredienti_nomi = [ing.nome for ing in ing_objs]

    ing_key = "-".join(sorted([str(i) for i in ingredienti_ids])) if ingredienti_ids else "standard"
    item_key = f"{prodotto.id}_{ing_key}"
    prezzo_unitario = float(prodotto.prezzo)

    if item_key in carrello:
        carrello[item_key]['quantita'] += quantita
        carrello[item_key]['totale_articolo'] = round(carrello[item_key]['quantita'] * prezzo_unitario, 2)
    else:
        carrello[item_key] = {
            'prodotto_id': prodotto.id,
            'nome': prodotto.nome,
            'prezzo': prezzo_unitario,
            'quantita': quantita,
            'totale_articolo': round(quantita * prezzo_unitario, 2),
            'ingredienti': ingredienti_ids,
            'ingredienti_nomi': ingredienti_nomi
        }

    request.session['carrello'] = carrello
    request.session.modified = True

    messages.success(request, f"{quantita}x {prodotto.nome} aggiunto al carrello!")

    if request.method == 'POST':
        prossima_azione = request.POST.get('prossima_azione', 'checkout')
        if prossima_azione == 'continua':
            return redirect('personalizza_prodotto', prodotto_id=prodotto.id)

    return redirect('checkout')


@transaction.atomic
def crea_ordine_con_modificatori(request, ristorante_slug):
    ristorante = get_object_or_404(Ristorante, slug=ristorante_slug)

    if request.method == 'POST':
        nome_cliente = request.POST.get('nome_cliente', 'Cliente')
        telefono = request.POST.get('telefono', '')
        tipo_consegna = request.POST.get('tipo_consegna', 'ritiro')
        indirizzo = request.POST.get('indirizzo', '')
        numero_tavolo = request.POST.get('numero_tavolo', '')

        Ordine.objects.create(
            ristorante=ristorante,
            nome_cliente=nome_cliente,
            telefono=telefono,
            tipo_consegna=tipo_consegna,
            indirizzo=indirizzo,
            numero_tavolo=numero_tavolo,
            prezzo_totale=0.00
        )

    return redirect('menu_ristorante', slug=ristorante_slug)


def dettaglio_prodotto_vista(request, ristorante_slug, prodotto_id):
    ristorante = get_object_or_404(Ristorante, slug=ristorante_slug)
    prodotto = get_object_or_404(Prodotto, id=prodotto_id, ristorante=ristorante)
    gruppi_modificatori = prodotto.gruppi_modificatori.filter(attivo=True).prefetch_related('opzioni')

    context = {
        'ristorante': ristorante,
        'prodotto': prodotto,
        'gruppi_modificatori': gruppi_modificatori,
    }
    return render(request, 'kebab/dettaglio_prodotto.html', context)


@solo_cucina_required
def kds_cucina_view(request, ristorante_slug):
    ristorante, risposta = _risolvi_ristorante_staff(
        request,
        ristorante_slug=ristorante_slug,
        solo_admin=False,
    )
    if risposta:
        return risposta

    ordini_attivi = (
        Ordine.objects.filter(ristorante=ristorante, archiviato=False)
        .exclude(stato='completato')
        .order_by('creato_il', 'id')
    )
    ingredienti = Ingrediente.objects.filter(ristorante=ristorante).order_by('nome')

    context = {
        'ristorante': ristorante,
        'ordini': ordini_attivi,
        'ingredienti': ingredienti,
        'modalita_storico': False,
    }
    return render(request, 'shop/cucina.html', context)


def scala_magazzino_per_ordine(ordine):
    if getattr(ordine, 'scorte_scaricate', False):
        return

    with transaction.atomic():
        ordine_locked = (
            Ordine.objects.select_for_update()
            .select_related('ristorante')
            .get(pk=ordine.pk)
        )
        if ordine_locked.scorte_scaricate:
            return

        for dettaglio in ordine_locked.articoli.select_related('prodotto').all():
            if not dettaglio.prodotto:
                continue

            ricette = (
                RicettaIngrediente.objects.filter(prodotto=dettaglio.prodotto)
                .select_related('ingrediente')
            )

            for riga in ricette:
                ingrediente = riga.ingrediente
                if (
                    ordine_locked.ristorante_id
                    and ingrediente.ristorante_id
                    and ingrediente.ristorante_id != ordine_locked.ristorante_id
                ):
                    continue

                totale_da_scalare = riga.quantita_richiesta * Decimal(dettaglio.quantita)
                if totale_da_scalare <= Decimal('0'):
                    continue

                ingrediente_locked = Ingrediente.objects.select_for_update().get(pk=ingrediente.pk)
                ingrediente_locked.applica_movimento(
                    delta=-totale_da_scalare,
                    causale='scarico_ordine',
                    ordine=ordine_locked,
                    note=f"Scarico per {dettaglio.quantita}x {dettaglio.prodotto.nome}",
                )

        ordine_locked.scorte_scaricate = True
        ordine_locked.save(update_fields=['scorte_scaricate', 'aggiornato_il'])

def gestisci_ricetta_prodotto(request, prodotto_id):
    prodotto = get_object_or_404(Prodotto, id=prodotto_id)
    ristorante = prodotto.ristorante

    ricetta_items = RicettaIngrediente.objects.filter(prodotto=prodotto).select_related('ingrediente')
    ingredienti_disponibili = Ingrediente.objects.filter(ristorante=ristorante) if ristorante else Ingrediente.objects.all()

    if request.method == 'POST':
        ingrediente_id = request.POST.get('ingrediente_id')
        quantita_richiesta = request.POST.get('quantita_richiesta', '1')
        if ingrediente_id:
            ingrediente = get_object_or_404(ingredienti_disponibili, id=ingrediente_id)
            RicettaIngrediente.objects.update_or_create(
                prodotto=prodotto,
                ingrediente=ingrediente,
                defaults={'quantita_richiesta': quantita_richiesta},
            )
            messages.success(request, f"Ricetta aggiornata per {prodotto.nome}.")
        return redirect('gestisci_ricetta_prodotto', prodotto_id=prodotto.id)

    return render(request, 'shop/gestisci_ricetta.html', {
        'prodotto': prodotto,
        'ristorante': ristorante,
        'ricetta_items': ricetta_items,
        'ingredienti_disponibili': ingredienti_disponibili,
    })

def rimuovi_dal_carrello(request, item_key):
    carrello = request.session.get('carrello', {})
    if isinstance(carrello, dict):
        carrello.pop(str(item_key), None)
    elif isinstance(carrello, list):
        carrello = [
            item for i, item in enumerate(carrello)
            if str(i) != str(item_key) and str(item.get('prodotto_id')) != str(item_key)
        ]
    request.session['carrello'] = carrello
    request.session.modified = True
    messages.success(request, "Articolo rimosso dal carrello.")
    return redirect('carrello')


def modifica_quantita_carrello(request, item_key, azione):
    carrello = request.session.get('carrello', {})
    if isinstance(carrello, dict) and str(item_key) in carrello:
        item = carrello[str(item_key)]
        qta = int(item.get('quantita', 1))
        if azione in ('piu', 'incrementa', 'add'):
            qta += 1
        elif azione in ('meno', 'decrementa', 'sub'):
            qta -= 1

        if qta <= 0:
            del carrello[str(item_key)]
        else:
            item['quantita'] = qta
            prezzo = float(item.get('prezzo', 0))
            item['totale_articolo'] = round(qta * prezzo, 2)

        request.session['carrello'] = carrello
        request.session.modified = True
    return redirect('carrello')


def conferma_ordine_view(request, ordine_id):
    ordine = get_object_or_404(Ordine, id=ordine_id)
    return render(request, 'shop/successo.html', {'ordine': ordine})


def _risolvi_ristorante_staff(request, ristorante_slug=None, solo_admin=False):
    if not request.user.is_authenticated:
        return None, redirect('/accounts/login/')

    if ristorante_slug:
        ristorante = get_object_or_404(Ristorante, slug=ristorante_slug, attivo=True)
    else:
        ristorante = Ristorante.objects.filter(attivo=True).first()
        if not ristorante:
            return None, redirect('menu')

    if request.user.is_superuser:
        return ristorante, None

    if solo_admin:
        return None, redirect('menu')

    ha_ruolo_staff = request.user.groups.filter(name__in=['Cucina', 'Rider', 'Cassa']).exists()
    if not ha_ruolo_staff:
        return None, redirect('menu')

    return ristorante, None


def storico_ordini_view(request):
    ristorante = _risolvi_ristorante_staff(request)
    if ristorante is None and not request.user.is_superuser:
        return redirect('menu')

    ordini = Ordine.objects.all()
    if ristorante:
        ordini = ordini.filter(ristorante=ristorante)
    ordini = ordini.order_by('-creato_il', '-id')
    return render(request, 'shop/storico_ordini.html', {'ristorante': ristorante, 'ordini': ordini})


@require_POST
def archivia_ordini_vecchi_view(request, ristorante_slug=None):
    ristorante, risposta = _risolvi_ristorante_staff(
        request,
        ristorante_slug=ristorante_slug,
        solo_admin=True,
    )
    if risposta:
        return risposta

    limite = timezone.now() - datetime.timedelta(days=1)
    aggiornati = Ordine.objects.filter(
        ristorante=ristorante,
        creato_il__lt=limite,
        stato='completato',
        archiviato=False,
    ).update(archiviato=True)

    messages.success(request, f"Archiviati {aggiornati} ordini completati per {ristorante.nome}.")
    return redirect('storico_ordini')

def storico_cucina_view(request, ristorante_slug=None):
    ristorante, risposta = _risolvi_ristorante_staff(
        request,
        ristorante_slug=ristorante_slug,
        solo_admin=False,
    )
    if risposta:
        return risposta

    ora_locale = timezone.localtime()
    oggi = ora_locale.date()
    ora_attuale = ora_locale.hour

    if 6 <= ora_attuale < 17:
        staff_qs = MembroStaff.objects.filter(attivo_in_servizio=True, turno_tipo='mattina')
        turno_attivo_nome = "Squadra Mattina"
    else:
        staff_qs = MembroStaff.objects.filter(attivo_in_servizio=True, turno_tipo='sera')
        turno_attivo_nome = "Squadra Sera"

    ordini_qs = Ordine.objects.filter(creato_il__date=oggi, stato='completato')
    ingredienti_qs = Ingrediente.objects.all()

    if ristorante:
        staff_qs = staff_qs.filter(Q(ristorante=ristorante) | Q(ristorante__isnull=True))
        ordini_qs = ordini_qs.filter(ristorante=ristorante)
        ingredienti_qs = ingredienti_qs.filter(ristorante=ristorante)
    elif not request.user.is_superuser:
        ordini_qs = Ordine.objects.none()
        ingredienti_qs = Ingrediente.objects.none()

    ordini = ordini_qs.order_by('-creato_il', '-id')

    context = {
        'ristorante': ristorante,
        'ordini': ordini,
        'ingredienti': ingredienti_qs,
        'staff_attivo': staff_qs,
        'turno_attivo_nome': turno_attivo_nome,
        'ordini_completati_oggi_count': ordini.count(),
        'ora_locale': ora_locale,
        'oggi': oggi,
        'modalita_storico': True,
    }
    return render(request, 'shop/cucina.html', context)

def storico_registro_view(request):
    if not request.user.is_superuser and not (hasattr(request.user, 'profile') and request.user.profile.is_owner):
        return redirect('menu')

    ristorante = Ristorante.objects.filter(attivo=True).first()
    ordini = Ordine.objects.all()
    if ristorante:
        ordini = ordini.filter(ristorante=ristorante)
    ordini = ordini.order_by('-creato_il', '-id')
    return render(request, 'shop/storico_registro.html', {'ristorante': ristorante, 'ordini': ordini})


def esporta_storico_csv_view(request):
    if not request.user.is_superuser and not (hasattr(request.user, 'profile') and request.user.profile.is_owner):
        return redirect('menu')

    ristorante = Ristorante.objects.filter(attivo=True).first()
    ordini = Ordine.objects.all()
    if ristorante:
        ordini = ordini.filter(ristorante=ristorante)
    ordini = ordini.order_by('-creato_il', '-id')

    response = HttpResponse(content_type='text/csv; charset=utf-8')
    nome_file = f"storico_ordini_{ristorante.slug if ristorante else 'tutti'}.csv"
    response['Content-Disposition'] = f'attachment; filename="{nome_file}"'

    writer = csv.writer(response, delimiter=';')
    writer.writerow(['ID', 'Data/Ora', 'Cliente', 'Modalita', 'Stato', 'Pagato', 'Totale'])
    for ordine in ordini:
        writer.writerow([
            ordine.id,
            timezone.localtime(ordine.creato_il).strftime('%Y-%m-%d %H:%M'),
            ordine.nome_cliente,
            ordine.tipo_consegna,
            ordine.stato,
            'Si' if ordine.pagato else 'No',
            f"{ordine.prezzo_totale:.2f}",
        ])
    return response


def _risolvi_ristorante_autorizzato(request, ristorante_slug=None, richiede_owner=False):
    if not request.user.is_authenticated:
        return None, redirect('/accounts/login/')

    if ristorante_slug:
        ristorante = get_object_or_404(Ristorante, slug=ristorante_slug, attivo=True)
    else:
        ristorante = Ristorante.objects.filter(attivo=True).first()
        if not ristorante:
            return None, redirect('menu')

    if request.user.is_superuser:
        return ristorante, None

    is_owner = hasattr(request.user, 'profile') and getattr(request.user.profile, 'is_owner', False)
    if richiede_owner:
        if not is_owner:
            return None, redirect('menu')
        # Se il profilo ha un campo ristorante collegato, vincolalo a quello
        user_rist = getattr(request.user.profile, 'ristorante', None)
        if user_rist and user_rist != ristorante:
            return None, redirect('menu')
        return ristorante, None

    ha_ruolo_staff = request.user.groups.filter(name__in=['Cucina', 'Rider', 'Cassa']).exists()
    if not (is_owner or ha_ruolo_staff):
        return None, redirect('menu')

    # Se hai una relazione MembroStaff collegata all'utente, blocca l'accesso incrociato
    membro = MembroStaff.objects.filter(user=request.user, attivo_in_servizio=True).first() if hasattr(MembroStaff, 'user') else None
    if membro and membro.ristorante_id and membro.ristorante_id != ristorante.id:
        return None, redirect('menu')

    return ristorante, None

def _utente_staff_base(request):
    if not request.user.is_authenticated:
        return False
    if request.user.is_superuser:
        return True
    return request.user.groups.filter(name__in=['Cucina', 'Rider', 'Cassa']).exists()