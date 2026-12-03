import os
import calendar
import logging
import threading
from datetime import date, datetime, timedelta
from django.utils import timezone
from urllib.parse import quote
from zoneinfo import ZoneInfo

import requests as http_requests
from icalendar import Calendar as iCalendar

BAND_TZ = ZoneInfo('America/Chicago')

from django.shortcuts import render, get_object_or_404, redirect
from django.contrib import messages
from django.contrib.auth import get_user_model
from django.contrib.auth.decorators import login_required
from django.core.cache import cache
from django.core.exceptions import PermissionDenied
from django.db.models import Q, Sum, Count, Case, When, DecimalField
from django.http import JsonResponse
from django.views.decorators.http import require_POST
from .models import Song, Event, EventAttendance, Gig, MusicianPay, Contract, ContractTemplate

GCAL_SYNC_CACHE_KEY    = 'gcal_last_sync'
GCAL_SYNC_INTERVAL     = 30 * 60   # seconds — re-sync at most every 30 minutes

GOOGLE_ICAL_URL              = os.environ.get('GOOGLE_ICAL_URL', '')
GCAL_CALENDAR_ID             = os.environ.get('GCAL_CALENDAR_ID', '')
GCAL_SERVICE_ACCOUNT_JSON    = os.environ.get('GCAL_SERVICE_ACCOUNT_JSON', '')

# Twilio — automated contract SMS lights up when all three are set (see .env.example)
TWILIO_ACCOUNT_SID = os.environ.get('TWILIO_ACCOUNT_SID', '')
TWILIO_AUTH_TOKEN  = os.environ.get('TWILIO_AUTH_TOKEN', '')
TWILIO_FROM_NUMBER = os.environ.get('TWILIO_FROM_NUMBER', '')


def _detect_event_type(summary):
    lower = summary.lower()
    if any(w in lower for w in ['ensayo', 'rehearsal', 'practice', 'practica']):
        return 'rehearsal'
    return 'gig'


def _do_ical_sync():
    """Fetch Google Calendar iCal feed and sync events into the DB.
    Returns (created, updated, deleted) counts, or None if URL not configured."""
    if not GOOGLE_ICAL_URL:
        return None
    try:
        resp = http_requests.get(GOOGLE_ICAL_URL, timeout=15)
        resp.raise_for_status()
        gcal = iCalendar.from_ical(resp.content)
    except Exception:
        return None

    created = updated = deleted = 0
    seen_uids = set()

    for component in gcal.walk():
        if component.name != 'VEVENT':
            continue

        uid     = str(component.get('UID', ''))
        summary = str(component.get('SUMMARY', 'Untitled') or 'Untitled').strip()
        dtstart = component.get('DTSTART')
        dtend   = component.get('DTEND') or component.get('DTSTART')

        if dtstart is None:
            continue

        dtstart_val = dtstart.dt
        dtend_val   = dtend.dt

        if isinstance(dtstart_val, datetime):
            # Convert timezone-aware datetimes to CDT before extracting date/time
            if dtstart_val.tzinfo is not None:
                dtstart_val = dtstart_val.astimezone(BAND_TZ)
            event_date = dtstart_val.date()
            start_time = dtstart_val.time()
        else:
            event_date = dtstart_val
            start_time = None

        if isinstance(dtend_val, datetime):
            if dtend_val.tzinfo is not None:
                dtend_val = dtend_val.astimezone(BAND_TZ)
            end_time = dtend_val.time()
            # A timed event that runs past midnight is only "multi-day" when it
            # is long — a 7 PM–1 AM gig is still a one-day gig, but an 8 AM
            # Dec 3 → 8 AM Dec 10 pager shift must keep its last day.
            last_day = dtend_val.date()
            long_span = isinstance(dtstart_val, datetime) and (dtend_val - dtstart_val) > timedelta(hours=12)
            event_end_date = last_day if (last_day > event_date and long_span) else None
        else:
            end_time = None
            # iCal all-day DTEND is exclusive — subtract 1 day for the actual last day
            last_day = dtend_val - timedelta(days=1)
            event_end_date = last_day if last_day > event_date else None

        location    = str(component.get('LOCATION',    '') or '').strip()
        description = str(component.get('DESCRIPTION', '') or '').strip()

        seen_uids.add(uid)

        # Events created in the portal used to store the Calendar API event id
        # ("abc123") while the iCal feed reports the iCal UID ("abc123@google.com").
        # Without this, the sync never matched them: it created a duplicate
        # (typed 'gig', single-day) and deleted the original as "stale".
        # Upgrade those legacy rows to the UID so they match from now on.
        if uid.endswith('@google.com') and not Event.objects.filter(google_event_id=uid).exists():
            Event.objects.filter(google_event_id=uid[:-len('@google.com')]).update(google_event_id=uid)

        defaults = {
            'title':      summary[:200],
            'date':       event_date,
            'end_date':   event_end_date,
            'start_time': start_time,
            'end_time':   end_time,
            'venue':      location[:200],
            'notes':      description[:2000],
        }

        obj, was_created = Event.objects.update_or_create(
            google_event_id=uid,
            defaults=defaults,
        )
        if was_created:
            # event_type has no Google Calendar equivalent — auto-detect once
            # on creation only, so it doesn't clobber a manual reclassification
            # (e.g. Gig -> Absence) on every later re-sync.
            obj.event_type = _detect_event_type(summary)
            obj.save(update_fields=['event_type'])
            created += 1
        else:
            updated += 1

    stale_qs = Event.objects.exclude(google_event_id='').exclude(google_event_id__in=seen_uids)
    deleted  = stale_qs.count()
    stale_qs.delete()

    cache.set(GCAL_SYNC_CACHE_KEY, True, GCAL_SYNC_INTERVAL)
    return created, updated, deleted


def _build_week_events(cal, year, month, events_by_day):
    """
    For each week in `cal`, return a list of event-span dicts for CSS Grid rendering.
    Each dict: {event, col_start (1-7), col_span (1+), continues_from, continues_after}
    Multi-day events spanning a week boundary appear in both affected weeks, clamped.
    """
    from datetime import date as date_cls
    week_events = []
    for week in cal:
        col_dates = {ci: date_cls(year, month, d) for ci, d in enumerate(week) if d != 0}
        if not col_dates:
            week_events.append([])
            continue
        week_start = min(col_dates.values())
        week_end   = max(col_dates.values())
        seen_ids = set()
        spans = []
        for col_idx in sorted(col_dates):
            day_num = week[col_idx]
            for ev in events_by_day.get(day_num, []):
                if ev.id in seen_ids:
                    continue
                seen_ids.add(ev.id)
                ev_end = ev.end_date if ev.end_date else ev.date
                clamp_start = max(ev.date, week_start)
                clamp_end   = min(ev_end, week_end)
                # Find CSS grid column numbers (1-indexed)
                start_col = end_col = None
                for ci, d in col_dates.items():
                    if d == clamp_start:
                        start_col = ci + 1
                    if d == clamp_end:
                        end_col = ci + 1
                if start_col is None or end_col is None:
                    continue
                spans.append({
                    'event':           ev,
                    'col_start':       start_col,
                    'col_span':        end_col - start_col + 1,
                    'continues_from':  ev.date < week_start,
                    'continues_after': ev_end > week_end,
                })
        week_events.append(spans)
    return week_events


SCORES_BASE_PATH = '/var/www/mariachiesencia/scores/'


def _make_file_dict(display_name, relative_path, folder_name):
    AUDIO_EXTS = {'.mp3', '.wav', '.m4a', '.ogg', '.flac'}
    IMAGE_EXTS = {'.jpg', '.jpeg', '.png', '.gif', '.webp', '.tif', '.tiff'}
    ext = os.path.splitext(display_name)[1].lower()

    # URL-encode each path segment, preserving slashes
    folder_encoded   = quote(folder_name)
    relative_encoded = '/'.join(quote(part) for part in relative_path.split('/'))
    # Relative URL: nginx serves /scores/ on whichever domain fronts the app
    url = f'/scores/{folder_encoded}/{relative_encoded}'

    if ext == '.pdf':
        kind, icon, color = 'pdf',   'bi-file-earmark-music-fill', 'text-danger'
    elif ext in AUDIO_EXTS:
        kind, icon, color = 'audio', 'bi-volume-up-fill',           'text-success'
    elif ext in IMAGE_EXTS:
        kind, icon, color = 'image', 'bi-file-earmark-image-fill',  'text-info'
    else:
        kind, icon, color = 'other', 'bi-file-earmark-fill',        'text-muted'

    return {
        'name':  display_name,
        'url':   url,
        'kind':  kind,
        'icon':  icon,
        'color': color,
        'ext':   ext.lstrip('.').upper() if ext else '?',
    }


def _scan_song_folder(folder_name):
    folder_path = os.path.join(SCORES_BASE_PATH, folder_name)
    if not os.path.exists(folder_path):
        return []
    result = []
    try:
        entries = sorted(os.scandir(folder_path), key=lambda e: (e.is_dir(), e.name.lower()))
    except PermissionError:
        return []
    for entry in entries:
        if entry.is_file():
            result.append(_make_file_dict(entry.name, entry.name, folder_name))
        elif entry.is_dir():
            try:
                for sub in sorted(os.scandir(entry.path), key=lambda e: e.name.lower()):
                    if sub.is_file():
                        result.append(_make_file_dict(sub.name, f'{entry.name}/{sub.name}', folder_name))
            except PermissionError:
                pass
    return result


@login_required
def dashboard(request):
    """
    Musicians portal dashboard.
    - @login_required: Django redirects unauthenticated users to LOGIN_URL
      (set to 'login' in settings).
    - Role check: Only musicians and admins can enter. Customers get a 403.
    """
    if request.user.role not in ('musician', 'lead', 'admin'):
        raise PermissionDenied

    context = {
        'page_title': 'Musicians Portal',
    }
    return render(request, 'musicians_portal/dashboard.html', context)


@login_required
def scores(request):
    if request.user.role not in ('musician', 'lead', 'admin'):
        raise PermissionDenied

    songs = Song.objects.filter(is_active=True).order_by('title')

    available_letters = sorted(set(
        s.title[0].upper() for s in songs if s.title
    ))

    context = {
        'page_title': 'Scores Library',
        'songs':      songs,
        'total':      songs.count(),
        'query':      '',
        'available_letters': available_letters,
    }
    return render(request, 'musicians_portal/scores.html', context)


@login_required
def song_detail(request, song_id):
    if request.user.role not in ('musician', 'lead', 'admin'):
        raise PermissionDenied

    song  = get_object_or_404(Song, id=song_id, is_active=True)
    files = _scan_song_folder(song.folder_name)

    prev_song = Song.objects.filter(is_active=True, title__lt=song.title).order_by('-title').first()
    next_song = Song.objects.filter(is_active=True, title__gt=song.title).order_by('title').first()

    context = {
        'page_title': song.title,
        'song':       song,
        'files':      files,
        'prev_song':  prev_song,
        'next_song':  next_song,
    }
    return render(request, 'musicians_portal/song_detail.html', context)


# ─── Calendar ────────────────────────────────────────────────────────────────

def _require_portal(request):
    """Raise PermissionDenied if user is not musician, lead, or admin."""
    if request.user.role not in ('musician', 'lead', 'admin'):
        raise PermissionDenied


def _is_finance_user(user):
    """Returns True for users who can see/edit financial data."""
    return user.role in ('admin', 'lead')


def _event_has_played(ev, today, now_time):
    """True once the event's date/time has actually passed."""
    if ev.date < today:
        return True
    if ev.date > today:
        return False
    return ev.start_time is None or ev.start_time <= now_time


def _annotate_pay_status(events, gig_ids, is_finance):
    """Attach two calendar-marker flags to each gig Event (finance users only):
      - needs_pay:  no MusicianPay recorded yet at all
      - gig_unpaid: already played and Event.is_paid is still False
    Event.is_paid is the only settlement flag the app actually tracks
    independently — mark_event_paid() and musician_pay_bulk() always keep
    every MusicianPay.is_paid in lockstep with it, so there's no meaningful
    distinction yet between "client hasn't paid" and "musicians not paid out."
    Returns (paid_count, planned_count): gigs settled (Event.is_paid) vs.
    gigs with pay recorded but not yet settled — the three-way split with
    gig_count (paid / planned / not yet planned) drives the header badges."""
    paid_gig_ids = set()
    if is_finance and gig_ids:
        paid_gig_ids = set(
            MusicianPay.objects.filter(event_id__in=gig_ids)
            .values_list('event_id', flat=True).distinct()
        )

    today    = timezone.localdate()
    now_time = timezone.localtime().time()

    paid_count = planned_count = 0
    for ev in events:
        is_gig = is_finance and ev.event_type == 'gig'
        if is_gig:
            if ev.is_paid:
                paid_count += 1
            elif ev.id in paid_gig_ids:
                planned_count += 1
        played = is_gig and _event_has_played(ev, today, now_time)
        ev.needs_pay  = is_gig and ev.id not in paid_gig_ids
        ev.gig_unpaid = played and not ev.is_paid
    return paid_count, planned_count


def _played_q(prefix, today, now_time):
    """Q object matching events that have actually already happened (date passed,
    or today with a start_time that's already passed / no start_time on record)."""
    date_f  = f'{prefix}date'
    time_f  = f'{prefix}start_time'
    return (
        Q(**{f'{date_f}__lt': today}) |
        Q(**{date_f: today, f'{time_f}__isnull': True}) |
        Q(**{date_f: today, f'{time_f}__lte': now_time})
    )


def _carryover_label(months, year):
    """Format a list of (year, month) tuples into a short 'from X' label."""
    if not months:
        return None
    if len(months) == 1:
        cy, cm = months[0]
        fmt = '%b' if cy == year else '%b %Y'
        return date(cy, cm, 1).strftime(fmt)
    return 'prior months'


def _event_hours(ev):
    """Billable hours for an event: billed_hours if set, else the start→end
    span (past midnight wraps to the next day). None when it can't be told."""
    if ev.billed_hours:
        return float(ev.billed_hours)
    if ev.start_time and ev.end_time:
        start = datetime.combine(date.today(), ev.start_time)
        end   = datetime.combine(date.today(), ev.end_time)
        if end <= start:
            end += timedelta(days=1)
        return round((end - start).total_seconds() / 3600, 2)
    return None


def _band_potential(ev, hours):
    """What a gig should bring the band: total_charged, else rate × hours."""
    if ev.total_charged is not None:
        return float(ev.total_charged)
    if ev.rate_per_hour and hours:
        return float(ev.rate_per_hour) * hours
    return None


def _estimate_upcoming(user, year, month, today, now_time, is_finance):
    """Estimate what this month's not-yet-played, unpaid gigs are worth, for
    gigs that have no saved pay yet — the same math as Auto-Calculate on the
    event page: musicians get their hourly rate × hours; admins/leads split
    what's left of the band's take after the musicians.
    Returns (my_estimate, band_estimate)."""
    User = get_user_model()
    gigs = [
        ev for ev in Event.objects.filter(
            date__year=year, date__month=month, event_type='gig', is_paid=False,
        )
        if not _event_has_played(ev, today, now_time)
    ]
    if not gigs:
        return 0, 0

    has_my_pay = set(MusicianPay.objects.filter(
        musician=user, event__in=gigs).values_list('event_id', flat=True))
    has_band_pay = set(MusicianPay.objects.filter(
        event__in=gigs).values_list('event_id', flat=True))
    i_cant_make = set(EventAttendance.objects.filter(
        user=user, event__in=gigs, status='unavailable').values_list('event_id', flat=True))
    roster = list(User.objects.filter(
        role__in=['musician', 'lead', 'admin'], is_test_account=False))

    def on_roster(m, d):
        return ((m.active_from is None or m.active_from <= d)
                and (m.active_until is None or m.active_until >= d))

    my_est = band_est = 0.0
    for ev in gigs:
        hours = _event_hours(ev)
        band  = _band_potential(ev, hours)
        if is_finance and band and ev.total_charged is None:
            # total_charged gigs already count in the band's "upcoming" sum
            band_est += band

        if ev.id in has_my_pay or ev.id in i_cant_make or not on_roster(user, ev.date):
            continue
        if user.role in ('admin', 'lead') and band is not None and ev.id not in has_band_pay:
            players = [m for m in roster if on_roster(m, ev.date)]
            leads   = [m for m in players if m.role in ('admin', 'lead')]
            fixed   = sum(float(m.default_hourly_rate) * hours
                          for m in players
                          if m.role == 'musician' and m.default_hourly_rate and hours)
            if leads:
                my_est += max(band - fixed, 0) / len(leads)
        elif user.default_hourly_rate and hours:
            my_est += float(user.default_hourly_rate) * hours
    return round(my_est, 2), round(band_est, 2)


def _month_financial_stats(user, year, month, today):
    """Compute monthly and YTD financial stats.
    Admin/lead get personal + business totals.
    Musicians get personal totals only.
    Returns None for customers."""
    if user.role not in ('admin', 'lead', 'musician'):
        return None
    is_finance = user.role in ('admin', 'lead')
    jan_first  = date(today.year, 1, 1)
    first_day  = date(year, month, 1)
    now_time   = timezone.localtime().time()

    # A gig only counts as "owed" once it's actually been played (date/time
    # has passed) — a same-day gig scheduled for later today is still upcoming.
    played_personal = _played_q('event__', today, now_time)

    # Single query: earned, owed (played but unpaid), upcoming (not yet played, unpaid)
    personal_month = MusicianPay.objects.filter(
        musician=user,
        event__date__year=year,
        event__date__month=month,
    ).aggregate(
        earned=Sum(Case(When(is_paid=True, then='amount'), output_field=DecimalField())),
        owed=Sum(Case(When(played_personal & Q(is_paid=False), then='amount'), output_field=DecimalField())),
        upcoming=Sum(Case(When(~played_personal & Q(is_paid=False), then='amount'), output_field=DecimalField())),
    )
    my_earned   = personal_month['earned']   or 0
    my_owed     = personal_month['owed']     or 0
    my_upcoming = personal_month['upcoming'] or 0

    # Unpaid + already-played pay from before the viewed month — surfaced as a
    # carryover badge so it isn't silently invisible once you navigate away.
    my_carry_qs = MusicianPay.objects.filter(
        musician=user, event__date__lt=first_day, is_paid=False,
    ).filter(played_personal)
    my_owed_carryover = my_carry_qs.aggregate(t=Sum('amount'))['t'] or 0
    my_carry_months = sorted(set(my_carry_qs.values_list('event__date__year', 'event__date__month')))

    # Single query for YTD
    my_ytd = MusicianPay.objects.filter(
        musician=user,
        event__date__gte=jan_first,
        event__date__lte=today,
        is_paid=True,
    ).aggregate(t=Sum('amount'))['t'] or 0

    # What today's gigs could earn — whether or not they've been played yet —
    # surfaced on the "Owed to me" pill so today's money doesn't just silently
    # sit inside "Upcoming" until the day is already over.
    my_expected_today = 0
    if year == today.year and month == today.month:
        my_expected_today = MusicianPay.objects.filter(
            musician=user, event__date=today, is_paid=False,
        ).aggregate(t=Sum('amount'))['t'] or 0

    # Gigs with no pay saved yet still count — estimated (see _estimate_upcoming)
    my_upcoming_est, biz_upcoming_est = _estimate_upcoming(
        user, year, month, today, now_time, is_finance)
    my_upcoming = float(my_upcoming) + my_upcoming_est

    result = {
        'is_finance':  is_finance,
        'my_earned':   my_earned,
        'my_owed':     my_owed,
        'my_upcoming': my_upcoming,
        'my_upcoming_est': my_upcoming_est,
        'my_ytd':      my_ytd,
        'my_owed_carryover':       my_owed_carryover,
        'my_owed_carryover_label': _carryover_label(my_carry_months, year),
        'my_expected_today':       my_expected_today,
    }

    if is_finance:
        played_biz = _played_q('', today, now_time)

        # Single query: earned, owed, upcoming for band revenue this month
        biz_month = Event.objects.filter(
            date__year=year, date__month=month,
            total_charged__isnull=False,
        ).aggregate(
            earned=Sum(Case(When(is_paid=True, then='total_charged'), output_field=DecimalField())),
            owed=Sum(Case(When(played_biz & Q(is_paid=False), then='total_charged'), output_field=DecimalField())),
            upcoming=Sum(Case(When(~played_biz & Q(is_paid=False), then='total_charged'), output_field=DecimalField())),
        )
        biz_earned   = biz_month['earned']   or 0
        biz_owed     = biz_month['owed']     or 0
        biz_upcoming = biz_month['upcoming'] or 0

        biz_carry_qs = Event.objects.filter(
            date__lt=first_day, is_paid=False, total_charged__isnull=False,
        ).filter(played_biz)
        biz_owed_carryover = biz_carry_qs.aggregate(t=Sum('total_charged'))['t'] or 0
        biz_carry_months = sorted(set(biz_carry_qs.values_list('date__year', 'date__month')))

        biz_ytd = Event.objects.filter(
            date__gte=jan_first,
            date__lte=today,
            is_paid=True,
            total_charged__isnull=False,
        ).aggregate(t=Sum('total_charged'))['t'] or 0

        biz_expected_today = 0
        if year == today.year and month == today.month:
            biz_expected_today = Event.objects.filter(
                date=today, is_paid=False, total_charged__isnull=False,
            ).aggregate(t=Sum('total_charged'))['t'] or 0

        result['biz_earned']   = biz_earned
        result['biz_owed']     = biz_owed
        result['biz_upcoming'] = float(biz_upcoming) + biz_upcoming_est
        result['biz_upcoming_est'] = biz_upcoming_est
        result['biz_ytd']      = biz_ytd
        result['biz_owed_carryover']       = biz_owed_carryover
        result['biz_owed_carryover_label'] = _carryover_label(biz_carry_months, year)
        result['biz_expected_today']       = biz_expected_today

    return result


@login_required
def calendar_month_partial(request):
    """Returns just the calendar grid HTML fragment for AJAX month navigation."""
    _require_portal(request)
    today = timezone.localdate()
    year  = int(request.GET.get('year',  today.year))
    month = int(request.GET.get('month', today.month))
    if month < 1:  month = 12; year -= 1
    if month > 12: month = 1;  year += 1

    cal        = calendar.monthcalendar(year, month)
    month_name = date(year, month, 1).strftime('%B %Y')

    first_day = date(year, month, 1)
    last_day  = date(year, month, calendar.monthrange(year, month)[1])

    # Events that overlap this month (single-day or spanning)
    events_this_month = Event.objects.filter(
        Q(date__lte=last_day) & (Q(end_date__isnull=True, date__gte=first_day) | Q(end_date__gte=first_day))
    )
    events_by_day = {}
    for ev in events_this_month:
        span_end = ev.end_date if ev.end_date else ev.date
        cur = max(ev.date, first_day)
        while cur <= min(span_end, last_day):
            events_by_day.setdefault(cur.day, []).append(ev)
            cur += timedelta(days=1)

    prev_month = (date(year, month, 1) - timedelta(days=1)).replace(day=1)
    next_month = (date(year, month, 1) + timedelta(days=32)).replace(day=1)

    gig_count = sum(1 for ev in events_this_month if ev.event_type == 'gig')
    gig_ids = [ev.id for ev in events_this_month if ev.event_type == 'gig']
    paid_count, planned_count = _annotate_pay_status(events_this_month, gig_ids, _is_finance_user(request.user))
    week_events = _build_week_events(cal, year, month, events_by_day)
    cal_weeks = [{'days': w, 'event_spans': we} for w, we in zip(cal, week_events)]

    context = {
        'year': year, 'month': month, 'month_name': month_name,
        'cal': cal, 'cal_weeks': cal_weeks, 'events_by_day': events_by_day, 'today': today,
        'prev_year': prev_month.year, 'prev_month': prev_month.month,
        'next_year': next_month.year, 'next_month': next_month.month,
        'gig_count': gig_count,
        'paid_count': paid_count,
        'planned_count': planned_count,
        'month_stats': _month_financial_stats(request.user, year, month, today),
    }
    return render(request, 'musicians_portal/partials/calendar_month.html', context)


@login_required
def event_calendar(request):
    _require_portal(request)

    today = timezone.localdate()
    year  = int(request.GET.get('year',  today.year))
    month = int(request.GET.get('month', today.month))

    # Clamp to valid month range
    if month < 1:  month = 12; year -= 1
    if month > 12: month = 1;  year += 1

    # Build calendar grid (6 rows × 7 cols, None for padding)
    cal        = calendar.monthcalendar(year, month)
    month_name = date(year, month, 1).strftime('%B %Y')

    # Auto-sync Google Calendar if the cache has expired (non-blocking)
    if not cache.get(GCAL_SYNC_CACHE_KEY):
        threading.Thread(target=_do_ical_sync, daemon=True).start()

    first_day = date(year, month, 1)
    last_day  = date(year, month, calendar.monthrange(year, month)[1])

    # All events that overlap this month (handles multi-day spans)
    events_this_month = Event.objects.filter(
        Q(date__lte=last_day) & (Q(end_date__isnull=True, date__gte=first_day) | Q(end_date__gte=first_day))
    )
    events_by_day = {}
    for ev in events_this_month:
        span_end = ev.end_date if ev.end_date else ev.date
        cur = max(ev.date, first_day)
        while cur <= min(span_end, last_day):
            events_by_day.setdefault(cur.day, []).append(ev)
            cur += timedelta(days=1)

    # Upcoming events (next 60 days) for list below grid
    upcoming = list(Event.objects.filter(
        date__gte=today, date__lte=today + timedelta(days=60)
    ).order_by('date', 'start_time'))

    # Build a dict of {event_id: rsvp_status} for the current user
    user_rsvp = {
        a.event_id: a.status
        for a in EventAttendance.objects.filter(
            event__in=upcoming, user=request.user
        )
    }

    # Previous / next month links
    prev_month = date(year, month, 1) - timedelta(days=1)
    next_month = date(year, month, 1) + timedelta(days=32)
    prev_month = prev_month.replace(day=1)
    next_month = next_month.replace(day=1)

    gig_count = sum(1 for ev in events_this_month if ev.event_type == 'gig')
    gig_ids = [ev.id for ev in events_this_month if ev.event_type == 'gig']
    paid_count, planned_count = _annotate_pay_status(events_this_month, gig_ids, _is_finance_user(request.user))
    week_events = _build_week_events(cal, year, month, events_by_day)
    cal_weeks = [{'days': w, 'event_spans': we} for w, we in zip(cal, week_events)]

    context = {
        'page_title':    'Event Calendar',
        'year':          year,
        'month':         month,
        'month_name':    month_name,
        'cal':           cal,
        'cal_weeks':     cal_weeks,
        'events_by_day': events_by_day,
        'today':         today,
        'upcoming':      upcoming,
        'next_up':       upcoming[:3],
        'user_rsvp':     user_rsvp,
        'prev_year':     prev_month.year,
        'prev_month':    prev_month.month,
        'next_year':     next_month.year,
        'next_month':    next_month.month,
        'gig_count':     gig_count,
        'paid_count': paid_count,
        'planned_count': planned_count,
        'month_stats':   _month_financial_stats(request.user, year, month, today),
    }
    return render(request, 'musicians_portal/calendar.html', context)


@login_required
def event_detail(request, event_id):
    _require_portal(request)

    event = get_object_or_404(Event, id=event_id)

    # Get or create an attendance record for current user
    attendance, _ = EventAttendance.objects.get_or_create(
        event=event, user=request.user,
        defaults={'status': 'pending'},
    )

    # All attendance records for display
    all_attendance = EventAttendance.objects.filter(event=event).select_related('user').order_by('user__first_name')

    # Finance data (only queried when user has access)
    from django.contrib.auth import get_user_model
    User = get_user_model()
    pay_records    = []
    all_musicians  = []
    pay_map        = {}   # musician_id -> {'amount': ..., 'notes': ...}
    event_hours    = None
    if _is_finance_user(request.user):
        pay_records   = MusicianPay.objects.filter(event=event).select_related('musician')
        pay_map       = {p.musician_id: {'amount': p.amount, 'notes': p.notes} for p in pay_records}
        all_musicians = list(
            User.objects.filter(
                role__in=['musician', 'lead', 'admin'],
                is_test_account=False,
            ).filter(
                (
                    # active_from: not set, or on/before the event date
                    (Q(active_from__isnull=True) | Q(active_from__lte=event.date))
                    # active_until: not set, or on/after the event date
                    & (Q(active_until__isnull=True) | Q(active_until__gte=event.date))
                )
                # anyone already paid on this event always stays on its table
                | Q(id__in=list(pay_map.keys()))
            ).order_by('first_name', 'username')
        )
        # Attach existing pay data directly to each musician for easy template access
        for m in all_musicians:
            pm = pay_map.get(m.id)
            m.pay_amount = pm['amount'] if pm else ''
            m.pay_notes  = pm['notes']  if pm else ''
        event_hours = _event_hours(event)

    context = {
        'page_title':     event.title,
        'event':          event,
        'attendance':     attendance,
        'all_attendance': all_attendance,
        'pay_records':    pay_records,
        'all_musicians':  all_musicians,
        'pay_map':        pay_map,
        'event_hours':    event_hours,
        'has_pay_entered': any(p.amount > 0 for p in pay_records),
        'is_finance_user': _is_finance_user(request.user),
        'active_contract': _active_contract(event) if _is_finance_user(request.user) else None,
    }
    return render(request, 'musicians_portal/event_detail.html', context)


@login_required
@require_POST
def event_rsvp(request, event_id):
    """Musician marks themselves confirmed or unavailable."""
    _require_portal(request)

    event  = get_object_or_404(Event, id=event_id)
    status = request.POST.get('status')
    if status not in ('confirmed', 'unavailable', 'pending'):
        return JsonResponse({'error': 'invalid status'}, status=400)

    attendance, _ = EventAttendance.objects.get_or_create(event=event, user=request.user)
    attendance.status = status
    attendance.save()

    return redirect('portal_event_detail', event_id=event_id)


@login_required
def event_create(request):
    _require_portal(request)
    if not _is_finance_user(request.user):
        raise PermissionDenied

    if request.method == 'POST':
        p = request.POST
        event_type = p.get('event_type', 'gig')
        is_absence = event_type == 'absence'
        # Parse to real time objects — the in-memory event passed to
        # _push_event_to_gcal() needs datetime.time for combine()
        start_time_val = p.get('start_time') or None
        end_time_val   = p.get('end_time')   or None
        if start_time_val:
            start_time_val = datetime.strptime(start_time_val, '%H:%M').time()
        if end_time_val:
            end_time_val = datetime.strptime(end_time_val, '%H:%M').time()
        event = Event.objects.create(
            title         = p['title'],
            event_type    = event_type,
            date          = p['date'],
            end_date      = p.get('end_date') or None,
            start_time    = start_time_val,
            end_time      = end_time_val,
            venue         = p.get('venue', ''),
            client        = p.get('client', ''),
            notes         = p.get('notes', ''),
            rate_per_hour = None if is_absence else (p.get('rate_per_hour') or None),
            total_charged = None if is_absence else (p.get('total_charged') or None),
            billed_hours  = None if is_absence else (p.get('billed_hours')  or None),
            created_by    = request.user,
        )
        # Push to the shared Google Calendar so the band sees it there too
        gcal_id = _push_event_to_gcal(event)
        if gcal_id:
            event.google_event_id = gcal_id
            event.save()
        return redirect('portal_event_detail', event_id=event.id)

    selected_type = request.GET.get('type', 'gig')
    if selected_type not in dict(Event.TYPE_CHOICES):
        selected_type = 'gig'
    type_labels = {'gig': 'Gig', 'rehearsal': 'Rehearsal', 'absence': 'Absence', 'other': 'Event'}
    context = {
        'page_title': f'Add {type_labels[selected_type]}',
        'selected_type': selected_type,
    }
    return render(request, 'musicians_portal/event_form.html', context)


@login_required
def event_edit(request, event_id):
    _require_portal(request)
    if not _is_finance_user(request.user):
        raise PermissionDenied

    event = get_object_or_404(Event, id=event_id)

    if request.method == 'POST':
        p = request.POST
        event_type = p.get('event_type', 'gig')
        is_absence = event_type == 'absence'
        event.title         = p['title']
        event.event_type    = event_type
        event.date          = p['date']
        event.end_date      = p.get('end_date') or None
        event.start_time    = p.get('start_time') or None
        event.end_time      = p.get('end_time')   or None
        event.venue         = p.get('venue', '')
        event.client        = p.get('client', '')
        event.notes         = p.get('notes', '')
        event.rate_per_hour = None if is_absence else (p.get('rate_per_hour') or None)
        event.total_charged = None if is_absence else (p.get('total_charged') or None)
        event.billed_hours  = None if is_absence else (p.get('billed_hours')  or None)
        event.save()
        _update_gcal(event)
        return redirect('portal_event_detail', event_id=event.id)

    context = {'page_title': 'Edit Event', 'event': event, 'selected_type': event.event_type}
    return render(request, 'musicians_portal/event_form.html', context)


@login_required
@require_POST
def event_delete(request, event_id):
    _require_portal(request)
    if not _is_finance_user(request.user):
        raise PermissionDenied

    event = get_object_or_404(Event, id=event_id)
    year, month = event.date.year, event.date.month
    gcal_id = event.google_event_id
    event.delete()
    _delete_gcal(gcal_id)
    return redirect(f'/portal/calendar/?year={year}&month={month}')


@login_required
@require_POST
def event_type_update(request, event_id):
    """Quick event-type change (Gig/Rehearsal/Absence/Other) from the event
    detail page, without the full edit-form round-trip."""
    _require_portal(request)
    if not _is_finance_user(request.user):
        raise PermissionDenied

    event = get_object_or_404(Event, id=event_id)
    new_type = request.POST.get('event_type', '')
    if new_type not in dict(Event.TYPE_CHOICES):
        return JsonResponse({'error': 'invalid event_type'}, status=400)

    event.event_type = new_type
    if new_type == 'absence':
        event.rate_per_hour = None
        event.total_charged = None
        event.billed_hours  = None
    event.save()

    return JsonResponse({
        'event_type':         event.event_type,
        'event_type_display': event.get_event_type_display(),
    })


@login_required
@require_POST
def sync_google_calendar(request):
    """Force a manual sync (admin only), bypassing the cache cooldown."""
    _require_portal(request)
    if not _is_finance_user(request.user):
        raise PermissionDenied

    cache.delete(GCAL_SYNC_CACHE_KEY)
    result = _do_ical_sync()
    if result is None:
        return JsonResponse({'error': 'GOOGLE_ICAL_URL not configured'}, status=502)
    created, updated, deleted = result
    return JsonResponse({'created': created, 'updated': updated, 'deleted': deleted})


# ---------------------------------------------------------------------------
# Google Calendar write-back
# ---------------------------------------------------------------------------

def _gcal_service():
    """Build and return an authenticated Google Calendar service, or None."""
    if not GCAL_SERVICE_ACCOUNT_JSON or not GCAL_CALENDAR_ID:
        return None
    try:
        from google.oauth2 import service_account
        from googleapiclient.discovery import build
        credentials = service_account.Credentials.from_service_account_file(
            GCAL_SERVICE_ACCOUNT_JSON,
            scopes=['https://www.googleapis.com/auth/calendar.events'],
        )
        return build('calendar', 'v3', credentials=credentials)
    except Exception as exc:
        logging.getLogger(__name__).error('GCal auth failed: %s', exc)
        return None


def _push_to_gcal(gig, title):
    """Create an event in Google Calendar. Returns the GCal event ID or None."""
    logger = logging.getLogger(__name__)

    service = _gcal_service()
    if not service:
        logger.warning('GCal write skipped: credentials not configured')
        return None

    try:
        tz       = 'America/Chicago'
        location = ', '.join(filter(None, [gig.venue, gig.city]))
        gig_date = gig.date if isinstance(gig.date, date) else date.fromisoformat(str(gig.date))
        start_dt = datetime.combine(gig_date, gig.start_time).isoformat()
        end_dt   = datetime.combine(gig_date, gig.end_time).isoformat()

        body = {
            'summary':     title,
            'location':    location,
            'description': gig.notes,
            'start':       {'dateTime': start_dt, 'timeZone': tz},
            'end':         {'dateTime': end_dt,   'timeZone': tz},
        }

        result = service.events().insert(calendarId=GCAL_CALENDAR_ID, body=body).execute()
        # Store the iCal UID (what the read-sync keys on), not the API id —
        # _update_gcal/_delete_gcal resolve it back via an iCalUID lookup.
        return result.get('iCalUID') or result.get('id')
    except Exception as exc:
        logging.getLogger(__name__).error('GCal push failed: %s', exc)
        return None


def _push_event_to_gcal(event):
    """Create a GCal event from a Django Event (timed or all-day).
    Returns the GCal event ID or None."""
    logger = logging.getLogger(__name__)

    service = _gcal_service()
    if not service:
        logger.warning('GCal write skipped: credentials not configured')
        return None

    try:
        tz       = 'America/Chicago'
        ev_date  = event.date if isinstance(event.date, date) else date.fromisoformat(str(event.date))
        end_date = event.end_date if event.end_date else ev_date
        if not isinstance(end_date, date):
            end_date = date.fromisoformat(str(end_date))

        body = {'summary': event.title, 'location': event.venue or '', 'description': event.notes or ''}
        if event.start_time and event.end_time:
            body['start'] = {'dateTime': datetime.combine(ev_date, event.start_time).isoformat(),  'timeZone': tz}
            body['end']   = {'dateTime': datetime.combine(end_date, event.end_time).isoformat(),   'timeZone': tz}
        else:
            body['start'] = {'date': ev_date.isoformat()}
            # Google's all-day end date is exclusive (matches _update_gcal)
            body['end']   = {'date': (end_date + timedelta(days=1)).isoformat()}

        result = service.events().insert(calendarId=GCAL_CALENDAR_ID, body=body).execute()
        # Store the iCal UID (what the read-sync keys on), not the API id —
        # _update_gcal/_delete_gcal resolve it back via an iCalUID lookup.
        return result.get('iCalUID') or result.get('id')
    except Exception as exc:
        logger.error('GCal push failed: %s', exc)
        return None


def _api_event_id(raw_id):
    """For events Google itself created, the iCal UID is '<api id>@google.com',
    so the API id can be read straight off it (no lookup round-trip)."""
    return raw_id[:-len('@google.com')] if raw_id.endswith('@google.com') else raw_id


def _resolve_gcal_event_id(service, raw_id):
    """Events pulled in from the iCal read-sync store their iCal UID as
    google_event_id, which is a different ID space than the Calendar API's
    own opaque event IDs — a raw eventId call 404s for those. Resolve the
    real event ID via an iCalUID lookup so update/delete can find it."""
    result = service.events().list(calendarId=GCAL_CALENDAR_ID, iCalUID=raw_id).execute()
    items = result.get('items', [])
    return items[0]['id'] if items else None


def _update_gcal(event):
    """Update an existing GCal event to match the Django Event. No-op if no google_event_id."""
    from googleapiclient.errors import HttpError
    logger = logging.getLogger(__name__)

    if not event.google_event_id:
        return
    service = _gcal_service()
    if not service:
        return
    try:
        tz       = 'America/Chicago'
        location = ', '.join(filter(None, [event.venue or '', event.city if hasattr(event, 'city') else '']))
        ev_date  = event.date if isinstance(event.date, date) else date.fromisoformat(str(event.date))
        end_date = event.end_date if event.end_date else ev_date

        body = {'summary': event.title, 'location': location, 'description': event.notes or ''}
        if event.start_time and event.end_time:
            body['start'] = {'dateTime': datetime.combine(ev_date, event.start_time).isoformat(),  'timeZone': tz}
            body['end']   = {'dateTime': datetime.combine(end_date, event.end_time).isoformat(),    'timeZone': tz}
        else:
            body['start'] = {'date': ev_date.isoformat()}
            # Google's all-day end date is exclusive (matches the +1-day
            # adjustment the read-sync makes going the other direction).
            body['end']   = {'date': (end_date + timedelta(days=1)).isoformat()}

        event_id = _api_event_id(event.google_event_id)
        try:
            service.events().update(calendarId=GCAL_CALENDAR_ID, eventId=event_id, body=body).execute()
        except HttpError as exc:
            if exc.resp.status != 404:
                raise
            real_id = _resolve_gcal_event_id(service, event_id)
            if not real_id:
                raise
            service.events().update(calendarId=GCAL_CALENDAR_ID, eventId=real_id, body=body).execute()
        logger.info('GCal event updated: %s', event.google_event_id)
    except Exception as exc:
        logger.error('GCal update failed: %s', exc)


def _delete_gcal(google_event_id):
    """Delete a GCal event by its event ID. No-op if id is blank."""
    from googleapiclient.errors import HttpError
    logger = logging.getLogger(__name__)

    if not google_event_id:
        return
    service = _gcal_service()
    if not service:
        return
    try:
        try:
            service.events().delete(calendarId=GCAL_CALENDAR_ID, eventId=_api_event_id(google_event_id)).execute()
        except HttpError as exc:
            if exc.resp.status != 404:
                raise
            real_id = _resolve_gcal_event_id(service, google_event_id)
            if not real_id:
                raise
            service.events().delete(calendarId=GCAL_CALENDAR_ID, eventId=real_id).execute()
        logger.info('GCal event deleted: %s', google_event_id)
    except Exception as exc:
        logger.error('GCal delete failed: %s', exc)


# ---------------------------------------------------------------------------
# Log New Gig (admin only) — creates Gig + Event + GCal event
# ---------------------------------------------------------------------------

@login_required
def gig_log(request):
    """Admin/lead form to log a new gig: creates Gig record, Event for the
    calendar, and pushes the event to Google Calendar."""
    _require_portal(request)
    if not _is_finance_user(request.user):
        raise PermissionDenied

    if request.method == 'POST':
        p = request.POST

        client_name     = p.get('client_name', '').strip()
        client_phone    = p.get('client_phone', '').strip()
        client_email    = p.get('client_email', '').strip()
        event_type      = p.get('event_type', 'private')
        date_val        = p.get('date', '')
        start_time_val  = p.get('start_time') or None
        end_time_val    = p.get('end_time')   or None
        # Parse to real time objects — Gig/Event.objects.create() saves raw
        # strings to the DB fine, but the in-memory objects passed to
        # _push_to_gcal() below need actual datetime.time for combine().
        if start_time_val:
            start_time_val = datetime.strptime(start_time_val, '%H:%M').time()
        if end_time_val:
            end_time_val = datetime.strptime(end_time_val, '%H:%M').time()
        venue           = p.get('venue', '').strip()
        city            = p.get('city', '').strip()
        musicians_count = int(p.get('musicians_count') or 1)
        rate_per_hour   = p.get('rate_per_hour')  or None
        total_charged   = p.get('total_charged')  or None
        notes           = p.get('notes', '').strip()

        gig = Gig.objects.create(
            client_name     = client_name,
            client_phone    = client_phone,
            client_email    = client_email,
            event_type      = event_type,
            date            = date_val,
            start_time      = start_time_val,
            end_time        = end_time_val,
            venue           = venue,
            city            = city,
            musicians_count = musicians_count,
            rate_per_hour   = rate_per_hour,
            total_charged   = total_charged,
            notes           = notes,
        )

        # Calendar event title uses client name so it matches existing Google Cal style
        event_title = client_name
        event = Event.objects.create(
            title         = event_title,
            event_type    = 'gig',
            date          = date_val,
            start_time    = start_time_val,
            end_time      = end_time_val,
            venue         = venue,
            notes         = notes,
            rate_per_hour = rate_per_hour,
            total_charged = total_charged,
            created_by    = request.user,
        )

        # Push to Google Calendar and store the GCal event ID
        gcal_id = _push_to_gcal(gig, event_title)
        if gcal_id:
            event.google_event_id = gcal_id
            event.save()

        # Optionally create a contract for the client to sign
        if p.get('create_contract'):
            contract = _build_contract(
                event, gig, request.user,
                client_name  = client_name,
                client_phone = client_phone,
                client_email = client_email,
                total_amount   = total_charged,
                deposit_amount = p.get('deposit_amount') or None,
                overtime_rate  = p.get('overtime_rate')  or None,
                language       = p.get('contract_language', 'es'),
                event_type_label = gig.get_event_type_display(),
                city           = city,
            )
            return redirect('portal_contract_detail', contract_id=contract.id)

        return redirect('portal_event_detail', event_id=event.id)

    context = {
        'page_title':   'Log New Gig',
        'event_types':  Gig.EVENT_TYPE_CHOICES,
        'gcal_ready':   bool(GCAL_SERVICE_ACCOUNT_JSON and GCAL_CALENDAR_ID),
    }
    return render(request, 'musicians_portal/gig_log_form.html', context)


# ---------------------------------------------------------------------------
# Musician Pay
# ---------------------------------------------------------------------------

@login_required
@require_POST
def musician_pay_set(request, event_id):
    """Create or update a MusicianPay record for a musician on an event."""
    _require_portal(request)
    if not _is_finance_user(request.user):
        raise PermissionDenied

    event      = get_object_or_404(Event, id=event_id)
    musician_id = request.POST.get('musician_id')
    amount      = request.POST.get('amount', '').strip()
    notes       = request.POST.get('notes', '').strip()

    if not musician_id or not amount:
        return redirect('portal_event_detail', event_id=event_id)

    from django.contrib.auth import get_user_model
    User = get_user_model()
    musician = get_object_or_404(User, id=musician_id)

    pay, created = MusicianPay.objects.get_or_create(
        event=event,
        musician=musician,
        defaults={'amount': amount, 'notes': notes, 'created_by': request.user},
    )
    if not created:
        pay.amount = amount
        pay.notes  = notes
        pay.save()

    return redirect('portal_event_detail', event_id=event_id)


@login_required
@require_POST
def musician_pay_bulk(request, event_id):
    """Bulk create/update MusicianPay records for all musicians on an event."""
    _require_portal(request)
    if not _is_finance_user(request.user):
        raise PermissionDenied

    event = get_object_or_404(Event, id=event_id)

    from django.contrib.auth import get_user_model
    User = get_user_model()
    musicians = User.objects.filter(role__in=['musician', 'lead', 'admin'])

    for musician in musicians:
        amount_str = request.POST.get(f'amount_{musician.id}', '').strip()
        notes_str  = request.POST.get(f'notes_{musician.id}', '').strip()

        if not amount_str:
            continue
        try:
            amount = float(amount_str)
        except ValueError:
            continue
        if amount < 0:
            continue

        pay, created = MusicianPay.objects.get_or_create(
            event=event,
            musician=musician,
            defaults={
                'amount': amount,
                'notes': notes_str,
                'created_by': request.user,
                'is_paid': event.is_paid,  # inherit event paid status
            },
        )
        if not created:
            pay.amount = amount
            pay.notes  = notes_str
            if event.is_paid:
                pay.is_paid = True  # keep in sync if event already marked paid
            pay.save()

    # If event is already marked paid, ensure ALL pay records are in sync
    # (catches records that existed before mark_event_paid was called)
    if event.is_paid:
        MusicianPay.objects.filter(event=event).update(is_paid=True)

    return redirect('portal_event_detail', event_id=event_id)


@login_required
@require_POST
def mark_event_paid(request, event_id):
    """Mark all MusicianPay records for an event as is_paid=True and set Event.is_paid=True."""
    _require_portal(request)
    if not _is_finance_user(request.user):
        raise PermissionDenied

    event = get_object_or_404(Event, id=event_id)
    if not MusicianPay.objects.filter(event=event, amount__gt=0).exists():
        messages.error(request, 'Enter pay for at least one musician before marking this event as paid.')
        return redirect('portal_event_detail', event_id=event_id)

    event.is_paid = True
    event.save(update_fields=['is_paid'])
    MusicianPay.objects.filter(event=event).update(is_paid=True)

    return redirect('portal_event_detail', event_id=event_id)


@login_required
@require_POST
def guest_musician_create(request, event_id):
    """Add a temporary/substitute musician from the event page.
    Creates a login-less User (role=musician, is_guest=True) active from this
    event's date onward, so they appear in this and later events' pay tables
    until deactivated."""
    _require_portal(request)
    if not _is_finance_user(request.user):
        raise PermissionDenied

    event = get_object_or_404(Event, id=event_id)

    first_name = request.POST.get('first_name', '').strip()
    last_name  = request.POST.get('last_name', '').strip()
    instrument = request.POST.get('instrument', '').strip()
    rate_str   = request.POST.get('default_hourly_rate', '').strip()

    if not first_name:
        return redirect('portal_event_detail', event_id=event_id)

    rate = None
    if rate_str:
        try:
            rate = float(rate_str)
        except ValueError:
            rate = None

    from django.contrib.auth import get_user_model
    from django.utils.text import slugify
    User = get_user_model()

    # A returning guest (same first + last name) gets a new stint on their
    # existing record instead of a second copy, so all their pay stays in one
    # column. Earlier paid gigs keep them via the "paid stays" rule.
    returning = User.objects.filter(
        is_guest=True, is_test_account=False,
        first_name__iexact=first_name, last_name__iexact=last_name,
    ).order_by('id').first()
    if returning:
        returning.active_from  = event.date
        returning.active_until = None
        returning.is_active    = True
        fields = ['active_from', 'active_until', 'is_active']
        if instrument:
            returning.instrument = instrument
            fields.append('instrument')
        if rate is not None:
            returning.default_hourly_rate = rate
            fields.append('default_hourly_rate')
        returning.save(update_fields=fields)
        return redirect('portal_event_detail', event_id=event_id)

    base_username = slugify(f'guest-{first_name}-{last_name}'.rstrip('-')) or 'guest'
    username = base_username
    suffix = 2
    while User.objects.filter(username=username).exists():
        username = f'{base_username}-{suffix}'
        suffix += 1

    guest = User(
        username            = username,
        first_name          = first_name,
        last_name           = last_name,
        role                = 'musician',
        instrument          = instrument,
        default_hourly_rate = rate,
        is_guest            = True,
        active_from         = event.date,
    )
    guest.set_unusable_password()
    guest.save()

    return redirect('portal_event_detail', event_id=event_id)


@login_required
@require_POST
def guest_musician_deactivate(request, event_id, musician_id):
    """End a guest musician's stint from this event's pay table.

    If they were paid on this event, it was their last gig: active_until =
    this event's date, so they stay here and drop off later events.
    Otherwise they didn't play it: active_until = the day before, so they
    drop off this event too. Pay history is never touched."""
    _require_portal(request)
    if not _is_finance_user(request.user):
        raise PermissionDenied

    event = get_object_or_404(Event, id=event_id)

    from django.contrib.auth import get_user_model
    User = get_user_model()
    guest = get_object_or_404(User, id=musician_id, is_guest=True)

    played_here = MusicianPay.objects.filter(
        event=event, musician=guest, amount__gt=0).exists()
    guest.active_until = event.date if played_here else event.date - timedelta(days=1)
    guest.save(update_fields=['active_until'])

    return redirect('portal_event_detail', event_id=event_id)


# ---------------------------------------------------------------------------
# Contracts — client e-signing (clickwrap)
# ---------------------------------------------------------------------------

def _client_ip(request):
    """First hop of X-Forwarded-For (nginx sets it) or REMOTE_ADDR."""
    xff = request.META.get('HTTP_X_FORWARDED_FOR', '')
    return xff.split(',')[0].strip() or request.META.get('REMOTE_ADDR')


def _twilio_ready():
    return bool(TWILIO_ACCOUNT_SID and TWILIO_AUTH_TOKEN and TWILIO_FROM_NUMBER)


def _active_contract(event):
    """The event's current (non-voided) contract, or None."""
    return event.contracts.exclude(status='voided').first()


def _build_contract(event, gig, user, *, client_name, client_phone='', client_email='',
                    total_amount=None, deposit_amount=None, overtime_rate=None,
                    language='es', event_type_label='', city=''):
    """Snapshot event facts + the active template's terms into a new draft Contract."""
    template = ContractTemplate.objects.filter(is_active=True).first()
    return Contract.objects.create(
        event            = event,
        gig              = gig,
        client_name      = client_name,
        client_phone     = client_phone,
        client_email     = client_email,
        event_type_label = event_type_label,
        event_date       = event.date if isinstance(event.date, date) else date.fromisoformat(str(event.date)),
        start_time       = event.start_time,
        end_time         = event.end_time,
        venue            = event.venue,
        city             = city,
        total_amount     = total_amount or None,
        deposit_amount   = deposit_amount or None,
        overtime_rate    = overtime_rate or None,
        terms_en         = template.terms_en if template else '',
        terms_es         = template.terms_es if template else '',
        language         = language if language in ('en', 'es') else 'es',
        created_by       = user,
    )


def _contract_share_message(contract, url):
    """Prefilled SMS/email body, in the contract's default language."""
    if contract.language == 'es':
        return (f"Hola {contract.client_name}, le saluda Mariachi Todo Terreno. "
                f"Aquí está su contrato para el {contract.event_date.strftime('%d/%m/%Y')}. "
                f"Por favor revíselo y fírmelo aquí: {url}")
    return (f"Hi {contract.client_name}, this is Mariachi Todo Terreno. "
            f"Here is your contract for {contract.event_date.strftime('%m/%d/%Y')}. "
            f"Please review and sign it here: {url}")


def _mark_sent(contract, via):
    """Flip draft → sent; later sends update the via/timestamp but never regress status."""
    if contract.status == 'draft':
        contract.status = 'sent'
    contract.sent_via = via
    contract.sent_at  = timezone.now()
    contract.save(update_fields=['status', 'sent_via', 'sent_at'])


@login_required
@require_POST
def contract_create(request, event_id):
    """Create a contract for an existing event (from the event detail page)."""
    _require_portal(request)
    if not _is_finance_user(request.user):
        raise PermissionDenied

    event = get_object_or_404(Event, id=event_id)

    existing = _active_contract(event)
    if existing:
        return redirect('portal_contract_detail', contract_id=existing.id)

    client_name = request.POST.get('client_name', '').strip()
    if not client_name:
        return redirect('portal_event_detail', event_id=event_id)

    contract = _build_contract(
        event, None, request.user,
        client_name    = client_name,
        client_phone   = request.POST.get('client_phone', '').strip(),
        client_email   = request.POST.get('client_email', '').strip(),
        total_amount   = request.POST.get('total_amount') or event.total_charged,
        deposit_amount = request.POST.get('deposit_amount') or None,
        overtime_rate  = request.POST.get('overtime_rate') or None,
        language       = request.POST.get('contract_language', 'es'),
        event_type_label = 'Gig',
    )
    return redirect('portal_contract_detail', contract_id=contract.id)


@login_required
def contract_detail(request, contract_id):
    """Admin view of a contract: preview, send options, signature audit, void."""
    _require_portal(request)
    if not _is_finance_user(request.user):
        raise PermissionDenied

    from django.urls import reverse
    contract   = get_object_or_404(Contract, id=contract_id)
    public_url = request.build_absolute_uri(reverse('contract_sign', args=[contract.token]))
    share_message = _contract_share_message(contract, public_url)
    # `?&body=` is deliberate — the one sms: form both iOS and Android parse.
    # quote() encodes spaces as %20 (a literal '+' would render as '+' in iOS Messages).
    sms_href = f"sms:{contract.client_phone}?&body={quote(share_message)}" if contract.client_phone else ''

    context = {
        'page_title':    f'Contract — {contract.client_name}',
        'contract':      contract,
        'public_url':    public_url,
        'share_message': share_message,
        'sms_href':      sms_href,
        'twilio_ready':  _twilio_ready(),
        'email_ready':   bool(os.environ.get('EMAIL_HOST')),
        'sent_flag':     request.GET.get('sent', ''),
        'error_flag':    request.GET.get('err', ''),
    }
    return render(request, 'musicians_portal/contract_detail.html', context)


@login_required
@require_POST
def contract_send_email(request, contract_id):
    _require_portal(request)
    if not _is_finance_user(request.user):
        raise PermissionDenied

    from django.core.mail import send_mail
    from django.urls import reverse
    contract = get_object_or_404(Contract, id=contract_id)
    if not contract.client_email:
        return redirect(f"/portal/contracts/{contract.id}/?err=noemail")

    public_url = request.build_absolute_uri(reverse('contract_sign', args=[contract.token]))
    subject = ('Su contrato — Mariachi Todo Terreno' if contract.language == 'es'
               else 'Your contract — Mariachi Todo Terreno')
    try:
        send_mail(subject, _contract_share_message(contract, public_url),
                  None, [contract.client_email])
        _mark_sent(contract, 'email')
        return redirect(f"/portal/contracts/{contract.id}/?sent=email")
    except Exception as exc:
        logging.getLogger(__name__).error('Contract email failed: %s', exc)
        return redirect(f"/portal/contracts/{contract.id}/?err=email")


@login_required
@require_POST
def contract_send_twilio(request, contract_id):
    _require_portal(request)
    if not _is_finance_user(request.user):
        raise PermissionDenied

    from django.urls import reverse
    contract = get_object_or_404(Contract, id=contract_id)
    if not _twilio_ready() or not contract.client_phone:
        return redirect(f"/portal/contracts/{contract.id}/?err=twilio")

    public_url = request.build_absolute_uri(reverse('contract_sign', args=[contract.token]))
    try:
        resp = http_requests.post(
            f"https://api.twilio.com/2010-04-01/Accounts/{TWILIO_ACCOUNT_SID}/Messages.json",
            auth=(TWILIO_ACCOUNT_SID, TWILIO_AUTH_TOKEN),
            data={
                'To':   contract.client_phone,
                'From': TWILIO_FROM_NUMBER,
                'Body': _contract_share_message(contract, public_url),
            },
            timeout=10,
        )
        if resp.status_code == 201:
            _mark_sent(contract, 'twilio')
            return redirect(f"/portal/contracts/{contract.id}/?sent=twilio")
        logging.getLogger(__name__).error('Twilio send failed (%s): %s', resp.status_code, resp.text[:500])
    except Exception as exc:
        logging.getLogger(__name__).error('Twilio send failed: %s', exc)
    return redirect(f"/portal/contracts/{contract.id}/?err=twilio")


@login_required
@require_POST
def contract_mark_sent(request, contract_id):
    """Best-effort beacon fired by the Text-it / Copy-link buttons."""
    _require_portal(request)
    if not _is_finance_user(request.user):
        raise PermissionDenied

    contract = get_object_or_404(Contract, id=contract_id)
    via = request.POST.get('via', '')
    if via in ('sms', 'link'):
        _mark_sent(contract, via)
    return JsonResponse({'ok': True})


@login_required
@require_POST
def contract_void(request, contract_id):
    _require_portal(request)
    if not _is_finance_user(request.user):
        raise PermissionDenied

    contract = get_object_or_404(Contract, id=contract_id)
    contract.status    = 'voided'
    contract.voided_at = timezone.now()
    contract.save(update_fields=['status', 'voided_at'])
    return redirect('portal_event_detail', event_id=contract.event_id)


def contract_sign(request, token):
    """PUBLIC contract page — the unguessable token is the capability.
    GET renders the contract (sign form / signed confirmation / voided notice).
    POST records the clickwrap signature with an atomic conditional update."""
    contract = get_object_or_404(Contract, token=token)

    if request.method == 'POST' and contract.status != 'voided':
        if contract.signed_at:
            return redirect(request.path)          # already signed — idempotent
        name  = request.POST.get('signed_name', '').strip()
        agree = request.POST.get('agree') == 'on'
        lang  = request.POST.get('lang', contract.language)
        if name and agree:
            Contract.objects.filter(pk=contract.pk, signed_at__isnull=True).exclude(
                status='voided'
            ).update(
                signed_name       = name[:200],
                signed_at         = timezone.now(),
                signed_ip         = _client_ip(request),
                signed_user_agent = request.META.get('HTTP_USER_AGENT', '')[:500],
                signed_language   = lang if lang in ('en', 'es') else contract.language,
                status            = 'signed',
            )
            return redirect(request.path)          # PRG → confirmation view
        error = 'missing'
    else:
        error = ''

    resp = render(request, 'musicians_portal/contract_public.html', {
        'contract': contract,
        'error':    error,
        'initial_lang': request.GET.get('lang') if request.GET.get('lang') in ('en', 'es') else contract.language,
    })
    resp['X-Robots-Tag'] = 'noindex, nofollow'
    return resp


@login_required
def my_pay(request):
    """Month-by-month pay for the signed-in member (admins/leads also see the
    band's revenue). Each month reuses the same numbers as the calendar's
    stat cards, so the two pages always agree."""
    _require_portal(request)

    today = timezone.localdate()
    try:
        year = int(request.GET.get('year', today.year))
    except ValueError:
        year = today.year

    pay_years = MusicianPay.objects.filter(musician=request.user).dates('event__date', 'year')
    year_list = sorted({d.year for d in pay_years} | {today.year, year}, reverse=True)

    now_time = timezone.localtime().time()
    played   = _played_q('event__', today, now_time)
    gig_counts = dict(
        MusicianPay.objects.filter(musician=request.user, event__date__year=year)
        .filter(played)
        .values_list('event__date__month')
        .annotate(n=Count('id'))
    )

    # Hours played per month: the gigs counted above (played, with my pay on
    # them), using billed_hours or the start→end span. Gigs with neither are
    # counted separately so the hours aren't silently short.
    hours_by_m   = {m: 0.0 for m in range(1, 13)}
    no_hours_by_m = {m: 0 for m in range(1, 13)}
    pay_with_hours = hours_known = 0.0
    gigs_with_hours = 0
    played_rows = (MusicianPay.objects
                   .filter(musician=request.user, event__date__year=year)
                   .filter(played).select_related('event'))
    for mp in played_rows:
        h = _event_hours(mp.event)
        if h:
            hours_by_m[mp.event.date.month] += h
            pay_with_hours += float(mp.amount)
            hours_known    += h
            gigs_with_hours += 1
        else:
            no_hours_by_m[mp.event.date.month] += 1

    months = []
    for m in range(1, 13):
        st = _month_financial_stats(request.user, year, m, today)
        row = {
            'month':      m,
            'label':      date(year, m, 1).strftime('%B'),
            'short':      date(year, m, 1).strftime('%b'),
            'is_current': (year, m) == (today.year, today.month),
            'is_future':  (year, m) > (today.year, today.month),
            'gigs':       gig_counts.get(m, 0),
            'hours':      round(hours_by_m[m], 2),
            'no_hours':   no_hours_by_m[m],
            'paid':       float(st['my_earned']),
            'owed':       float(st['my_owed']),
            'upcoming':   float(st['my_upcoming']),
            'upcoming_est': float(st['my_upcoming_est']),
        }
        if st['is_finance']:
            row.update({
                'biz_paid':     float(st['biz_earned']),
                'biz_owed':     float(st['biz_owed']),
                'biz_upcoming': float(st['biz_upcoming']),
            })
        months.append(row)

    totals = {k: sum(r.get(k, 0) for r in months)
              for k in ('gigs', 'paid', 'owed', 'upcoming', 'upcoming_est',
                        'biz_paid', 'biz_owed', 'biz_upcoming')}

    # Bar heights (percent of the tallest month: paid + still to come)
    peak = max([r['paid'] + r['owed'] + r['upcoming'] for r in months] + [0])
    for r in months:
        r['to_come'] = r['owed'] + r['upcoming']
        r['paid_pct']    = round(r['paid'] / peak * 100, 1) if peak else 0
        r['to_come_pct'] = round(r['to_come'] / peak * 100, 1) if peak else 0
        r['total']       = r['paid'] + r['to_come']

    totals['to_come'] = totals['owed'] + totals['upcoming']
    totals['hours']   = round(sum(hours_by_m.values()), 2)
    totals['no_hours'] = sum(no_hours_by_m.values())

    # Averages over finished months only: a past year counts all 12, this
    # year counts the months already over (the current one is still filling up).
    if year < today.year:
        done = 12
    elif year == today.year:
        done = max(today.month - 1, 1)
    else:
        done = 0
    done_rows = months[:done]
    averages = {
        'months':  done,
        'through': date(year, done, 1).strftime('%B') if done else '',
        'hours':   round(sum(r['hours'] for r in done_rows) / done, 1) if done else 0,
        'earned':  round(sum(r['paid'] + r['owed'] for r in done_rows) / done, 2) if done else 0,
        'gigs':    round(sum(r['gigs'] for r in done_rows) / done, 1) if done else 0,
        'hours_per_gig': round(hours_known / gigs_with_hours, 1) if gigs_with_hours else 0,
        'pay_per_hour':  round(pay_with_hours / hours_known, 2) if hours_known else 0,
    }

    # Goal planner defaults — today's roster, the same split as Auto-Calculate:
    # musicians earn their hourly rate, leads/admins share whatever is left.
    # Guests (subs like a one-off violinist) are left out — they aren't the usual lineup.
    User = get_user_model()
    active_now = ((Q(active_from__isnull=True) | Q(active_from__lte=today))
                  & (Q(active_until__isnull=True) | Q(active_until__gte=today)))
    roster = User.objects.filter(active_now, is_test_account=False, is_guest=False)
    paid_by_hour = list(roster.filter(role='musician', default_hourly_rate__isnull=False)
                        .order_by('first_name', 'username'))
    planner = {
        'goal':          2000,
        'rate':          750,
        'rates':         [700, 750, 800],
        'musician_cost': float(sum(m.default_hourly_rate for m in paid_by_hour)),
        'leads':         roster.filter(role__in=['admin', 'lead']).count() or 1,
        'is_lead':       request.user.role in ('admin', 'lead'),
        'my_rate':       float(request.user.default_hourly_rate or 0),
        'pay_per_hour':  averages['pay_per_hour'],
        'avg_hours':     averages['hours'],
        'hours_per_gig': averages['hours_per_gig'] or 3,
        'year':          year,
    }
    best = max(months, key=lambda r: r['paid'])
    context = {
        'page_title': 'My Pay by Month',
        'year':       year,
        'year_list':  year_list,
        'months':     months,
        'totals':     totals,
        'peak':       peak,
        'best_month': best if best['paid'] > 0 else None,
        'is_finance': _is_finance_user(request.user),
        'averages':   averages,
        'planner':    planner,
        'roster_musicians': paid_by_hour,
        'chart_data': [{'m': r['short'], 'paid': r['paid'], 'come': r['to_come'],
                        'hours': r['hours']} for r in months],
    }
    return render(request, 'musicians_portal/my_pay.html', context)


@login_required
def pay_summary(request):
    """Consolidated pay summary — pivot table of events × musicians."""
    _require_portal(request)
    if not _is_finance_user(request.user):
        raise PermissionDenied

    from decimal import Decimal
    from collections import defaultdict
    from django.contrib.auth import get_user_model
    User = get_user_model()

    selected_year         = int(request.GET.get('year', date.today().year))
    selected_musician_ids = request.GET.getlist('musician')   # multi-value list
    date_from             = request.GET.get('date_from', '').strip()
    date_to               = request.GET.get('date_to', '').strip()
    paid_filter           = request.GET.get('paid', '')        # '' | 'paid' | 'unpaid'

    # Year dropdown
    available_years = (
        MusicianPay.objects
        .filter(event__date__isnull=False)
        .dates('event__date', 'year')
    )
    year_list = sorted({d.year for d in available_years}, reverse=True)
    if selected_year not in year_list:
        year_list = [selected_year] + year_list

    # Base queryset for selected year
    pays_qs = (
        MusicianPay.objects
        .filter(event__date__year=selected_year)
        .select_related('musician', 'event')
        .order_by('event__date', 'event__start_time', 'musician__first_name')
    )

    # Date range
    if date_from:
        pays_qs = pays_qs.filter(event__date__gte=date_from)
    if date_to:
        pays_qs = pays_qs.filter(event__date__lte=date_to)

    # Paid / unpaid (based on Event.is_paid — whether client paid the band)
    if paid_filter == 'paid':
        pays_qs = pays_qs.filter(event__is_paid=True)
    elif paid_filter == 'unpaid':
        pays_qs = pays_qs.filter(event__is_paid=False)

    # All musicians who have pay records this year (for filter UI)
    musician_list = list(
        User.objects.filter(
            id__in=MusicianPay.objects
            .filter(event__date__year=selected_year)
            .values_list('musician_id', flat=True)
        ).order_by('first_name', 'username')
    )

    # Build pivot: event_id → {musician_id → MusicianPay}
    event_pay_map = defaultdict(dict)
    events_map    = {}
    for pay in pays_qs:
        event_pay_map[pay.event_id][pay.musician_id] = pay
        events_map[pay.event_id] = pay.event

    # Musician columns — respect multi-select filter
    if selected_musician_ids:
        col_ids          = set(selected_musician_ids)
        musician_columns = [m for m in musician_list if str(m.id) in col_ids]
    else:
        present_ids      = set()
        for pays in event_pay_map.values():
            present_ids.update(pays.keys())
        musician_columns = [m for m in musician_list if m.id in present_ids]

    # Build ordered event rows (date asc)
    sorted_events = sorted(events_map.values(), key=lambda e: (e.date, e.start_time or date.min))
    event_rows = []
    for event in sorted_events:
        row_pays = event_pay_map[event.id]
        event_rows.append({
            'event':         event,
            'musician_pays': [row_pays.get(m.id) for m in musician_columns],
        })

    # Per-musician column totals
    musician_totals = [
        sum(
            (row['musician_pays'][i].amount for row in event_rows if row['musician_pays'][i]),
            Decimal('0')
        )
        for i, _ in enumerate(musician_columns)
    ]

    context = {
        'page_title':             f'Pay Summary {selected_year}',
        'event_rows':             event_rows,
        'musician_columns':       musician_columns,
        'musician_totals':        musician_totals,
        'musician_list':          musician_list,
        'selected_year':          selected_year,
        'year_list':              year_list,
        'selected_musician_ids':  selected_musician_ids,
        'date_from':              date_from,
        'date_to':                date_to,
        'paid_filter':            paid_filter,
    }
    return render(request, 'musicians_portal/pay_summary.html', context)
