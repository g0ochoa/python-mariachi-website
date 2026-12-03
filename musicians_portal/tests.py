from datetime import date, time as datetime_time, timedelta
from decimal import Decimal
from unittest import mock

from django.contrib.auth import get_user_model
from django.core import mail
from django.test import TestCase
from django.urls import reverse

from .models import Contract, ContractTemplate, Event, Gig, MusicianPay

User = get_user_model()


class GuestMusicianTests(TestCase):
    def setUp(self):
        self.admin = User.objects.create_user(
            username='gerry', password='pw', role='admin', first_name='Gerry')
        self.musician = User.objects.create_user(
            username='juan', password='pw', role='musician', first_name='Juan')
        self.event = Event.objects.create(
            title='Quince', event_type='gig', date=date.today())
        self.later_event = Event.objects.create(
            title='Wedding', event_type='gig', date=date.today() + timedelta(days=14))
        self.client.login(username='gerry', password='pw')

    def _add_guest(self, **overrides):
        data = {
            'first_name': 'Ramiro',
            'last_name': 'Sub',
            'instrument': 'Guitarrón',
            'default_hourly_rate': '90',
        }
        data.update(overrides)
        return self.client.post(
            reverse('portal_guest_create', args=[self.event.id]), data)

    def test_guest_created_and_appears_on_event(self):
        resp = self._add_guest()
        self.assertRedirects(resp, reverse('portal_event_detail', args=[self.event.id]))
        guest = User.objects.get(is_guest=True)
        self.assertEqual(guest.username, 'guest-ramiro-sub')
        self.assertEqual(guest.role, 'musician')
        self.assertEqual(guest.active_from, self.event.date)
        self.assertIsNone(guest.active_until)
        self.assertFalse(guest.has_usable_password())

        detail = self.client.get(reverse('portal_event_detail', args=[self.event.id]))
        self.assertIn(guest, detail.context['all_musicians'])
        self.assertContains(detail, 'guest-deact-%d' % guest.id)

    def test_guest_appears_on_later_events_until_deactivated(self):
        self._add_guest()
        guest = User.objects.get(is_guest=True)

        later = self.client.get(reverse('portal_event_detail', args=[self.later_event.id]))
        self.assertIn(guest, later.context['all_musicians'])

        # Paid on the original event -> it was the last gig; stays there only
        MusicianPay.objects.create(event=self.event, musician=guest, amount=Decimal('90'))
        self.client.post(reverse('portal_guest_deactivate', args=[self.event.id, guest.id]))
        guest.refresh_from_db()
        self.assertEqual(guest.active_until, self.event.date)

        later = self.client.get(reverse('portal_event_detail', args=[self.later_event.id]))
        self.assertNotIn(guest, later.context['all_musicians'])
        original = self.client.get(reverse('portal_event_detail', args=[self.event.id]))
        self.assertIn(guest, original.context['all_musicians'])

    def test_end_stint_on_unpaid_event_removes_guest_from_it(self):
        self._add_guest()
        guest = User.objects.get(is_guest=True)
        # Played the first event, then stint ended from the later one (no pay)
        MusicianPay.objects.create(event=self.event, musician=guest, amount=Decimal('90'))
        self.client.post(reverse('portal_guest_deactivate', args=[self.later_event.id, guest.id]))
        guest.refresh_from_db()
        self.assertEqual(guest.active_until, self.later_event.date - timedelta(days=1))

        later = self.client.get(reverse('portal_event_detail', args=[self.later_event.id]))
        self.assertNotIn(guest, later.context['all_musicians'])
        original = self.client.get(reverse('portal_event_detail', args=[self.event.id]))
        self.assertIn(guest, original.context['all_musicians'])

    def test_paid_musician_stays_on_event_outside_active_window(self):
        self._add_guest()
        guest = User.objects.get(is_guest=True)
        MusicianPay.objects.create(event=self.later_event, musician=guest, amount=Decimal('50'))
        guest.active_until = self.event.date
        guest.save()
        later = self.client.get(reverse('portal_event_detail', args=[self.later_event.id]))
        self.assertIn(guest, later.context['all_musicians'])

    def test_returning_guest_reuses_record(self):
        self._add_guest()
        guest = User.objects.get(is_guest=True)
        MusicianPay.objects.create(event=self.event, musician=guest, amount=Decimal('90'))
        self.client.post(reverse('portal_guest_deactivate', args=[self.event.id, guest.id]))
        # Comes back weeks later, typed with different case and a new instrument
        self.client.post(reverse('portal_guest_create', args=[self.later_event.id]),
                         {'first_name': 'ramiro', 'last_name': 'SUB', 'instrument': 'Violin'})
        self.assertEqual(User.objects.filter(is_guest=True).count(), 1)
        guest.refresh_from_db()
        self.assertEqual(guest.active_from, self.later_event.date)
        self.assertIsNone(guest.active_until)
        self.assertEqual(guest.instrument, 'Violin')
        self.assertEqual(guest.default_hourly_rate, Decimal('90'))
        # Still on the earlier paid gig, and on the new one
        for ev in (self.event, self.later_event):
            page = self.client.get(reverse('portal_event_detail', args=[ev.id]))
            self.assertIn(guest, page.context['all_musicians'])

    def test_same_name_as_member_still_creates_guest(self):
        User.objects.create_user(username='rs', password='pw', role='musician',
                                 first_name='Ramiro', last_name='Sub')
        self._add_guest()
        self.assertEqual(User.objects.filter(is_guest=True).count(), 1)
        self.assertEqual(User.objects.filter(first_name='Ramiro').count(), 2)

    def test_guest_pay_flows_through_bulk_save(self):
        self._add_guest()
        guest = User.objects.get(is_guest=True)
        self.client.post(
            reverse('portal_musician_pay_bulk', args=[self.event.id]),
            {f'amount_{guest.id}': '90', f'notes_{guest.id}': 'cash'})
        pay = MusicianPay.objects.get(event=self.event, musician=guest)
        self.assertEqual(pay.amount, Decimal('90'))
        self.assertFalse(pay.is_paid)

    def test_deactivate_rejects_non_guests(self):
        resp = self.client.post(
            reverse('portal_guest_deactivate', args=[self.event.id, self.musician.id]))
        self.assertEqual(resp.status_code, 404)
        self.musician.refresh_from_db()
        self.assertIsNone(self.musician.active_until)

    def test_requires_finance_role(self):
        self.client.logout()
        self.client.login(username='juan', password='pw')
        resp = self._add_guest()
        self.assertEqual(resp.status_code, 403)

    def test_blank_first_name_creates_nothing(self):
        self._add_guest(first_name='')
        self.assertFalse(User.objects.filter(is_guest=True).exists())


class ContractTests(TestCase):
    def setUp(self):
        self.admin = User.objects.create_user(
            username='gerry', password='pw', role='admin', first_name='Gerry')
        self.musician = User.objects.create_user(
            username='juan', password='pw', role='musician', first_name='Juan')
        self.event = Event.objects.create(
            title='Sandra Vega', event_type='gig', date=date.today() + timedelta(days=30),
            client='Sandra Vega', total_charged=Decimal('650'))
        self.client.login(username='gerry', password='pw')

    def _create_contract(self, **overrides):
        data = {
            'client_name': 'Sandra Vega',
            'client_phone': '+14795551234',
            'client_email': 'sandra@example.com',
            'total_amount': '650',
            'deposit_amount': '150',
            'overtime_rate': '200',
            'contract_language': 'es',
        }
        data.update(overrides)
        return self.client.post(reverse('portal_contract_create', args=[self.event.id]), data)

    # ── setup / creation ────────────────────────────────────────────────

    def test_template_seeded_by_migration(self):
        self.assertTrue(ContractTemplate.objects.filter(is_active=True).exists())

    def test_gig_log_with_checkbox_creates_contract(self):
        resp = self.client.post(reverse('portal_gig_log'), {
            'client_name': 'Maria Lopez', 'client_phone': '+14795550000',
            'client_email': 'maria@example.com', 'event_type': 'wedding',
            'date': str(date.today() + timedelta(days=60)),
            'start_time': '18:00', 'end_time': '20:00',
            'venue': 'Amigos Event Center', 'city': 'Springdale, AR',
            'musicians_count': '6', 'total_charged': '1300',
            'deposit_amount': '300', 'overtime_rate': '250',
            'create_contract': 'on', 'contract_language': 'es',
        })
        contract = Contract.objects.get()
        self.assertRedirects(resp, reverse('portal_contract_detail', args=[contract.id]))
        self.assertEqual(contract.status, 'draft')
        self.assertEqual(contract.client_phone, '+14795550000')
        self.assertEqual(contract.deposit_amount, Decimal('300'))
        template = ContractTemplate.objects.get(is_active=True)
        self.assertEqual(contract.terms_es, template.terms_es)
        gig = Gig.objects.get()
        self.assertEqual(gig.client_phone, '+14795550000')
        self.assertEqual(gig.client_email, 'maria@example.com')
        self.assertEqual(contract.gig, gig)

    def test_gig_log_without_checkbox_creates_no_contract(self):
        self.client.post(reverse('portal_gig_log'), {
            'client_name': 'Maria Lopez', 'event_type': 'wedding',
            'date': str(date.today() + timedelta(days=60)),
            'start_time': '18:00', 'end_time': '20:00', 'musicians_count': '6',
        })
        self.assertFalse(Contract.objects.exists())

    def test_contract_create_from_event_detail(self):
        resp = self._create_contract()
        contract = Contract.objects.get()
        self.assertRedirects(resp, reverse('portal_contract_detail', args=[contract.id]))
        self.assertEqual(contract.event, self.event)
        self.assertEqual(contract.balance_due, Decimal('500'))

    def test_second_active_contract_blocked(self):
        self._create_contract()
        first = Contract.objects.get()
        resp = self._create_contract(client_name='Someone Else')
        self.assertRedirects(resp, reverse('portal_contract_detail', args=[first.id]))
        self.assertEqual(Contract.objects.count(), 1)

    def test_void_then_recreate_allowed(self):
        self._create_contract()
        first = Contract.objects.get()
        self.client.post(reverse('portal_contract_void', args=[first.id]))
        first.refresh_from_db()
        self.assertEqual(first.status, 'voided')
        self.assertIsNotNone(first.voided_at)
        self._create_contract()
        self.assertEqual(Contract.objects.count(), 2)

    def test_signed_snapshot_immune_to_template_edit(self):
        self._create_contract()
        contract = Contract.objects.get()
        original = contract.terms_es
        ContractTemplate.objects.filter(is_active=True).update(terms_es='NEW TERMS')
        contract.refresh_from_db()
        self.assertEqual(contract.terms_es, original)

    # ── permissions ─────────────────────────────────────────────────────

    def test_portal_contract_views_require_finance_role(self):
        self._create_contract()
        contract = Contract.objects.get()
        self.client.logout()
        self.client.login(username='juan', password='pw')
        self.assertEqual(self.client.get(
            reverse('portal_contract_detail', args=[contract.id])).status_code, 403)
        self.assertEqual(self._create_contract().status_code, 403)
        self.assertEqual(self.client.post(
            reverse('portal_contract_void', args=[contract.id])).status_code, 403)

    # ── public signing page ─────────────────────────────────────────────

    def test_public_page_renders_without_login(self):
        self._create_contract()
        contract = Contract.objects.get()
        self.client.logout()
        resp = self.client.get(reverse('contract_sign', args=[contract.token]))
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, 'Sandra Vega')
        self.assertContains(resp, 'lang-es')
        self.assertContains(resp, 'lang-en')
        self.assertEqual(resp['X-Robots-Tag'], 'noindex, nofollow')

    def test_unknown_token_404(self):
        import uuid
        resp = self.client.get(reverse('contract_sign', args=[uuid.uuid4()]))
        self.assertEqual(resp.status_code, 404)

    def test_signing_records_audit_fields(self):
        self._create_contract()
        contract = Contract.objects.get()
        self.client.logout()
        url = reverse('contract_sign', args=[contract.token])
        resp = self.client.post(url, {'signed_name': 'Sandra Vega', 'agree': 'on', 'lang': 'es'},
                                HTTP_X_FORWARDED_FOR='203.0.113.9, 10.0.0.1',
                                HTTP_USER_AGENT='TestBrowser/1.0')
        self.assertRedirects(resp, url)
        contract.refresh_from_db()
        self.assertEqual(contract.status, 'signed')
        self.assertEqual(contract.signed_name, 'Sandra Vega')
        self.assertEqual(contract.signed_ip, '203.0.113.9')
        self.assertEqual(contract.signed_user_agent, 'TestBrowser/1.0')
        self.assertEqual(contract.signed_language, 'es')
        self.assertIsNotNone(contract.signed_at)
        confirm = self.client.get(url)
        self.assertContains(confirm, 'Sandra Vega')
        self.assertContains(confirm, 'Contract signed')

    def test_signing_idempotent(self):
        self._create_contract()
        contract = Contract.objects.get()
        self.client.logout()
        url = reverse('contract_sign', args=[contract.token])
        self.client.post(url, {'signed_name': 'Sandra Vega', 'agree': 'on'})
        self.client.post(url, {'signed_name': 'Impostor', 'agree': 'on'})
        contract.refresh_from_db()
        self.assertEqual(contract.signed_name, 'Sandra Vega')

    def test_signing_requires_name_and_agree(self):
        self._create_contract()
        contract = Contract.objects.get()
        self.client.logout()
        url = reverse('contract_sign', args=[contract.token])
        self.client.post(url, {'signed_name': '', 'agree': 'on'})
        self.client.post(url, {'signed_name': 'Sandra Vega'})
        contract.refresh_from_db()
        self.assertEqual(contract.status, 'draft')
        self.assertIsNone(contract.signed_at)

    def test_voided_contract_cannot_be_signed(self):
        self._create_contract()
        contract = Contract.objects.get()
        self.client.post(reverse('portal_contract_void', args=[contract.id]))
        self.client.logout()
        url = reverse('contract_sign', args=[contract.token])
        resp = self.client.get(url)
        self.assertContains(resp, 'no longer valid')
        self.client.post(url, {'signed_name': 'Sandra Vega', 'agree': 'on'})
        contract.refresh_from_db()
        self.assertEqual(contract.status, 'voided')
        self.assertIsNone(contract.signed_at)

    # ── sending ─────────────────────────────────────────────────────────

    def test_send_email_marks_sent(self):
        self._create_contract()
        contract = Contract.objects.get()
        resp = self.client.post(reverse('portal_contract_send_email', args=[contract.id]))
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn(str(contract.token), mail.outbox[0].body)
        contract.refresh_from_db()
        self.assertEqual(contract.status, 'sent')
        self.assertEqual(contract.sent_via, 'email')
        self.assertIn('sent=email', resp.url)

    def test_mark_sent_beacon(self):
        self._create_contract()
        contract = Contract.objects.get()
        resp = self.client.post(reverse('portal_contract_mark_sent', args=[contract.id]), {'via': 'sms'})
        self.assertEqual(resp.json(), {'ok': True})
        contract.refresh_from_db()
        self.assertEqual(contract.status, 'sent')
        self.assertEqual(contract.sent_via, 'sms')

    def test_twilio_button_hidden_when_unconfigured(self):
        self._create_contract()
        contract = Contract.objects.get()
        resp = self.client.get(reverse('portal_contract_detail', args=[contract.id]))
        self.assertNotContains(resp, 'Send SMS (Twilio)')
        with mock.patch.multiple('musicians_portal.views',
                                 TWILIO_ACCOUNT_SID='ACtest', TWILIO_AUTH_TOKEN='tok',
                                 TWILIO_FROM_NUMBER='+15005550006'):
            resp = self.client.get(reverse('portal_contract_detail', args=[contract.id]))
            self.assertContains(resp, 'Send SMS (Twilio)')

    def test_twilio_send_success_and_failure(self):
        self._create_contract()
        contract = Contract.objects.get()
        url = reverse('portal_contract_send_twilio', args=[contract.id])
        with mock.patch.multiple('musicians_portal.views',
                                 TWILIO_ACCOUNT_SID='ACtest', TWILIO_AUTH_TOKEN='tok',
                                 TWILIO_FROM_NUMBER='+15005550006'):
            with mock.patch('musicians_portal.views.http_requests.post') as mock_post:
                mock_post.return_value.status_code = 201
                resp = self.client.post(url)
                called_url = mock_post.call_args[0][0]
                self.assertIn('ACtest', called_url)
                self.assertEqual(mock_post.call_args[1]['auth'], ('ACtest', 'tok'))
                self.assertIn(str(contract.token), mock_post.call_args[1]['data']['Body'])
                self.assertIn('sent=twilio', resp.url)
            contract.refresh_from_db()
            self.assertEqual(contract.status, 'sent')
            self.assertEqual(contract.sent_via, 'twilio')

            # Failure path: a fresh contract stays draft on a 400
            contract2 = Contract.objects.create(
                event=Event.objects.create(title='X', event_type='gig',
                                           date=date.today() + timedelta(days=10)),
                client_name='B', client_phone='+15550001111',
                event_date=date.today() + timedelta(days=10),
                terms_en='t', terms_es='t')
            with mock.patch('musicians_portal.views.http_requests.post') as mock_post:
                mock_post.return_value.status_code = 400
                mock_post.return_value.text = 'bad request'
                resp = self.client.post(reverse('portal_contract_send_twilio', args=[contract2.id]))
                self.assertIn('err=twilio', resp.url)
            contract2.refresh_from_db()
            self.assertEqual(contract2.status, 'draft')


ICAL_FEED = b"""BEGIN:VCALENDAR
VERSION:2.0
BEGIN:VEVENT
UID:abc123@google.com
SUMMARY:Gerry - Pager
DTSTART;TZID=America/Chicago:20261203T080000
DTEND;TZID=America/Chicago:20261210T080000
END:VEVENT
BEGIN:VEVENT
UID:late@google.com
SUMMARY:Boda
DTSTART;TZID=America/Chicago:20261205T190000
DTEND;TZID=America/Chicago:20261206T010000
END:VEVENT
END:VCALENDAR
"""


class ICalSyncTests(TestCase):
    def _sync(self):
        from . import views
        resp = mock.Mock(content=ICAL_FEED)
        resp.raise_for_status = mock.Mock()
        with mock.patch.object(views, 'GOOGLE_ICAL_URL', 'https://example.test/cal.ics'), \
             mock.patch.object(views.http_requests, 'get', return_value=resp):
            return views._do_ical_sync()

    def test_portal_event_with_api_id_is_kept_not_replaced(self):
        # Created in the portal before the fix: stored the API id, not the UID
        ev = Event.objects.create(
            title='Gerry - Pager', event_type='other', date=date(2026, 12, 3),
            end_date=date(2026, 12, 10), billed_hours=Decimal('24'),
            google_event_id='abc123')
        self._sync()
        ev.refresh_from_db()
        self.assertEqual(ev.event_type, 'other')
        self.assertEqual(ev.google_event_id, 'abc123@google.com')
        self.assertEqual(ev.billed_hours, Decimal('24'))
        self.assertEqual(Event.objects.filter(title='Gerry - Pager').count(), 1)

    def test_timed_multi_day_event_keeps_last_day(self):
        self._sync()
        pager = Event.objects.get(google_event_id='abc123@google.com')
        self.assertEqual(pager.date, date(2026, 12, 3))
        self.assertEqual(pager.end_date, date(2026, 12, 10))

    def test_gig_past_midnight_stays_single_day(self):
        self._sync()
        boda = Event.objects.get(google_event_id='late@google.com')
        self.assertIsNone(boda.end_date)


class UpcomingEstimateTests(TestCase):
    def setUp(self):
        from . import views
        self.views = views
        self.admin = User.objects.create_user(
            username='gerry', password='pw', role='admin', default_hourly_rate=Decimal('100'))
        self.musician = User.objects.create_user(
            username='juan', password='pw', role='musician', default_hourly_rate=Decimal('50'))
        self.today = date(2026, 12, 2)
        self.gig = Event.objects.create(
            title='Boda', event_type='gig', date=date(2026, 12, 12),
            start_time=datetime_time(19), end_time=datetime_time(21),
            total_charged=Decimal('600'))

    def _stats(self, user):
        with mock.patch.object(self.views.timezone, 'localtime') as lt:
            lt.return_value.time.return_value = datetime_time(12)
            return self.views._month_financial_stats(user, 2026, 12, self.today)

    def test_musician_estimate_uses_hourly_rate(self):
        s = self._stats(self.musician)
        self.assertEqual(s['my_upcoming_est'], 100.0)   # $50 × 2 h
        self.assertEqual(s['my_upcoming'], 100.0)

    def test_lead_gets_what_is_left_after_musicians(self):
        s = self._stats(self.admin)
        self.assertEqual(s['my_upcoming_est'], 500.0)   # 600 − 100
        self.assertEqual(s['biz_upcoming'], 600.0)

    def test_saved_pay_replaces_estimate(self):
        MusicianPay.objects.create(event=self.gig, musician=self.musician, amount=Decimal('80'))
        s = self._stats(self.musician)
        self.assertEqual(s['my_upcoming_est'], 0)
        self.assertEqual(s['my_upcoming'], 80.0)

    def test_cant_make_it_is_not_counted(self):
        from .models import EventAttendance
        EventAttendance.objects.create(event=self.gig, user=self.musician, status='unavailable')
        self.assertEqual(self._stats(self.musician)['my_upcoming_est'], 0)

    def test_band_estimate_from_hourly_rate_when_no_total(self):
        self.gig.total_charged = None
        self.gig.rate_per_hour = Decimal('250')
        self.gig.save()
        s = self._stats(self.admin)
        self.assertEqual(s['biz_upcoming_est'], 500.0)
        self.assertEqual(s['biz_upcoming'], 500.0)

    def test_calendar_page_shows_estimate_badge(self):
        self.client.login(username='juan', password='pw')
        resp = self.client.get(reverse('portal_calendar') + '?year=2026&month=12')
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, 'id="stat-my-upcoming-est"')


class MyPayTests(TestCase):
    def setUp(self):
        self.admin = User.objects.create_user(username='gerry', password='pw', role='admin')
        self.musician = User.objects.create_user(username='juan', password='pw', role='musician')
        self.march = Event.objects.create(
            title='Boda', event_type='gig', date=date(2025, 3, 8),
            total_charged=Decimal('1000'), is_paid=True)
        self.may = Event.objects.create(
            title='Quince', event_type='gig', date=date(2025, 5, 17))
        MusicianPay.objects.create(event=self.march, musician=self.musician,
                                   amount=Decimal('200'), is_paid=True)
        MusicianPay.objects.create(event=self.may, musician=self.musician,
                                   amount=Decimal('150'))
        MusicianPay.objects.create(event=self.march, musician=self.admin,
                                   amount=Decimal('400'), is_paid=True)

    def _get(self, user, year=2025):
        self.client.login(username=user.username, password='pw')
        return self.client.get(reverse('portal_my_pay') + f'?year={year}')

    def test_months_and_totals_are_the_viewers_own(self):
        resp = self._get(self.musician)
        self.assertEqual(resp.status_code, 200)
        months = resp.context['months']
        self.assertEqual(len(months), 12)
        self.assertEqual(months[2]['paid'], 200.0)
        self.assertEqual(months[2]['gigs'], 1)
        self.assertEqual(months[4]['owed'], 150.0)          # played, unpaid
        self.assertEqual(resp.context['totals']['paid'], 200.0)
        self.assertEqual(resp.context['totals']['to_come'], 150.0)
        self.assertEqual(resp.context['best_month']['label'], 'March')
        self.assertNotContains(resp, 'Band paid')

    def test_finance_user_sees_band_columns(self):
        resp = self._get(self.admin)
        self.assertContains(resp, 'Band paid')
        self.assertEqual(resp.context['months'][2]['paid'], 400.0)
        self.assertEqual(resp.context['months'][2]['biz_paid'], 1000.0)

    def test_bad_year_falls_back(self):
        self.client.login(username='juan', password='pw')
        resp = self.client.get(reverse('portal_my_pay') + '?year=abc')
        self.assertEqual(resp.status_code, 200)

    def test_customers_are_blocked(self):
        cust = User.objects.create_user(username='cli', password='pw', role='customer')
        self.assertEqual(self._get(cust).status_code, 403)

    def test_linked_from_dashboard(self):
        self.client.login(username='juan', password='pw')
        self.assertContains(self.client.get(reverse('portal_dashboard')),
                            reverse('portal_my_pay'))


class MyPayHoursTests(TestCase):
    def setUp(self):
        self.lead = User.objects.create_user(username='gerry', password='pw', role='admin')
        self.m1 = User.objects.create_user(username='ana', password='pw', role='musician',
                                           default_hourly_rate=Decimal('100'))
        self.m2 = User.objects.create_user(username='luis', password='pw', role='musician',
                                           default_hourly_rate=Decimal('90'))
        # Two past gigs in Feb 2025: 3 h (times) and 2 h (billed hours); one with no hours
        feb_a = Event.objects.create(title='A', event_type='gig', date=date(2025, 2, 1),
                                     start_time=datetime_time(18), end_time=datetime_time(21))
        feb_b = Event.objects.create(title='B', event_type='gig', date=date(2025, 2, 8),
                                     billed_hours=Decimal('2'))
        mar_c = Event.objects.create(title='C', event_type='gig', date=date(2025, 3, 1))
        for ev, amt in ((feb_a, 600), (feb_b, 400), (mar_c, 300)):
            MusicianPay.objects.create(event=ev, musician=self.lead, amount=Decimal(amt), is_paid=True)
        self.client.login(username='gerry', password='pw')
        self.resp = self.client.get(reverse('portal_my_pay') + '?year=2025')

    def test_hours_per_month_and_missing_hours(self):
        months = self.resp.context['months']
        self.assertEqual(months[1]['hours'], 5.0)
        self.assertEqual(months[2]['hours'], 0)
        self.assertEqual(months[2]['no_hours'], 1)
        self.assertEqual(self.resp.context['totals']['hours'], 5.0)

    def test_averages_over_a_finished_year(self):
        avg = self.resp.context['averages']
        self.assertEqual(avg['months'], 12)
        self.assertAlmostEqual(avg['hours'], 0.4)            # 5 h / 12
        self.assertEqual(avg['hours_per_gig'], 2.5)
        self.assertEqual(avg['pay_per_hour'], 200.0)         # $1000 over 5 h

    def test_planner_defaults_follow_roster(self):
        pl = self.resp.context['planner']
        self.assertEqual(pl['musician_cost'], 190.0)
        self.assertEqual(pl['leads'], 1)
        self.assertTrue(pl['is_lead'])
        self.assertEqual(pl['goal'], 2000)
        self.assertContains(self.resp, 'id="mp-planner"')

    def test_planner_leaves_out_guests(self):
        User.objects.create_user(username='guest-miguel', password='pw', role='musician',
                                 is_guest=True, default_hourly_rate=Decimal('80'))
        resp = self.client.get(reverse('portal_my_pay') + '?year=2025')
        self.assertEqual(resp.context['planner']['musician_cost'], 190.0)
        self.assertNotIn('guest-miguel', [m.username for m in resp.context['roster_musicians']])
