"""A four-week view over the committed schedule and an index-backed history of each season."""
from urllib.parse import quote, urlencode
from html import escape


def archive_rows(archive, year):
    """Read one published year. Multi-site heats do not have one overall winner."""
    if archive.index:
        idx = archive.index
        sql = """SELECT e.event_id,e.series,e.name,e.week,e.tour,e.tier,e.category,e.winner,
                        count(s.site),min(s.city)
                 FROM editions e LEFT JOIN sites s USING(eid)
                 WHERE e.year=?""" + idx.upto('e.year') + ' GROUP BY e.eid ORDER BY e.week,e.tier,e.name'
        for eid, sid, name, week, tour, tier, category, winner, n, city in idx.db.execute(sql, (year,)):
            yield dict(id=eid, series=sid, name=name or sid, week=week, tour=tour, tier=tier,
                       category=category, winner=winner if n <= 1 else None, status='played',
                       city=f'{n} sites' if n > 1 else city, multiple=n > 1)
    else:
        for _, e in archive.events([year]):
            sites = e.get('sites', [])
            many = len(sites) > 1
            winner = next((g for field in e['finish'] for g, pos, _ in field if pos == 1), None)
            yield dict(e, status='played', winner=None if many else winner, multiple=many,
                       city=f'{len(sites)} sites' if many else sites[0][2] if sites else '')


def offer_status(v, entry):
    if entry['status'] != 'offered':
        return entry['status_text']
    for d in reversed(v.get('resolved', [])):
        if (d['kind'] == 'invitation' and d['status'] == 'resolved' and d.get('resolved')
                and d['payload']['event_id'] == entry['event_id']):
            answer = d['resolved']['text']
            label = {'standby':'join alternate list', 'accept':'accept', 'decline':'decline'}.get(answer, answer)
            return f'Answer saved · {label} · applied at deadline'
    if any(d['kind'] == 'invitation' and d['payload']['event_id'] == entry['event_id']
           for d in v.get('pending', [])):
        return 'Awaiting your decision'
    return 'Pending deadline'


def period_strip(v, year, start, compact=False):
    from observer_career import current_recaps
    played = {x['week']: x for r in current_recaps(v) if r.get('year') == year for x in r.get('weeks', [])}
    plans = {x['week']: x['text'] for b in v.get('blocks', []) if b['block'][0] == year for x in b['weeks']}
    upcoming = v.get('context', {}).get('upcoming', [])
    invitations = v.get('entries', [])
    cells = []
    for week in range(start, start + 4):
        date = [year, week]
        items = []
        for decision in ([] if compact else v.get('pending', [])):
            if list(decision.get('deadline') or ()) == date:
                items.append('<a class="deadline" href="/career#career-inbox">Decision due · ' +
                             escape(decision['kind'].replace('_', ' ')) + '</a>')
        for row in invitations:
            if row['event_week'] == date:
                items.append(escape(row['name']) + ' · ' + escape(offer_status(v, row)))
        for event in ([] if compact else upcoming):
            if event['week'] == week and event.get('target'):
                items.append(f'<a href="/event/{quote(event["event_id"])}">{escape(event["name"])}</a>'
                             f' → {escape(event["target"]["label"])} · W{event["target"]["week"]}')
        saved = plans.get(week)
        label = ('' if compact else 'Saved plan · ') + escape(str(saved)) if saved else 'No saved plan shown'
        if week in played:
            record = played[week]
            label = 'Completed · ' + escape(record.get('activity', 'Recorded').title())
            items = [f'<a href="/event/{quote(str(e["id"]))}">{escape(e["name"])}</a>'
                     for e in record.get('events', [])]
        cells.append(f'<div><strong>Week {week}</strong><span>{label}</span>' +
                     ''.join(f'<span>{item}</span>' for item in items) + '</div>')
    return '<div class="period-strip">' + ''.join(cells) + '</div>'


def calendar(w, q):
    from observer import one, filters, table, paged, tour_link, esc, _winner
    years = list(w.a.years) if w.a else []
    current = w.live.cursor['year'] if w.live else None
    choices = sorted(set(years + ([current] if current else [])), reverse=True)
    if not choices:
        return 'Calendar', '<p>No published season yet.</p>'
    year = next((y for y in choices if str(y) == one(q, 'year')), choices[0])
    live = current == year
    active = (w.live.cursor['week'] - 1) // 4 + 1 if live else 0
    if live and 1 <= active <= 13 and not any(k in q for k in ('period','scope','tour','status','page','year')):
        q = dict(q, period=[str(active)])
    selected = one(q, 'period', '')
    period = next((n for n in range(14) if str(n) == selected), 0)
    start = period * 4 - 3
    rows = w.live.schedule if live else list(archive_rows(w.a, year))
    tour, status = one(q, 'tour'), one(q, 'status')
    scope = one(q, 'scope')
    if not live:
        status = None
    def keep(e):
        if period and not start <= e['week'] < start + 4:
            return False
        if tour and e['tour'] != tour or status and e['status'] != status:
            return False
        if scope == 'majors':
            return e['tier'] == 0
        if scope == 'qualifying':
            return e.get('category') in ('qualifier', 'q_school') or e.get('kind') == 'qualifying'
        return True
    visible = [e for e in rows if keep(e)]
    context = {'year':year, 'tour':tour or '', 'status':status or '', 'scope':scope or ''}
    def link(n, label):
        url = urlencode({**context, 'period':n})
        flag = ' aria-current="page"' if period == n else ''
        return f'<a href="/calendar?{escape(url)}"{flag}>{label}</a>'
    out = ['<div class="period-nav">' + link(0,'All weeks')]
    for n in range(1,14):
        out.append(link(n, ('Now · ' if n == active else '') + f'{n*4-3}–{n*4}'))
    out.append('</div>')
    if live:
        v = getattr(w.live,'career',None)
        if v and v.get('status') == 'active' and period in (active,active+1):
            out.append(period_strip(v, year, start))
            if [year,start] in v['plannable']:
                out.append(f'<a class="button" href="/career/plan?block={year}-{start}">Plan weeks {start}–{start+3}</a>')
    else:
        out.append(f'<p>Completed events only · <a href="/season/{year}">{year} season review →</a></p>')
    fields = [('year','Season',[(y,y) for y in choices]),
              ('scope','Show',[('','All events'),('majors','Majors'),('qualifying','Qualifying')]),
              ('tour','Tour',[('','All tours')] + sorted(((k,t.get('name',k)) for k,t in w.tours().items()),key=lambda x:x[1]))]
    if live:
        fields.append(('status','Status',[('','All'),('played','Played'),('scheduled','Scheduled'),('not held','Not held')]))
    out.append(filters('/calendar',q,fields,carry=('period',)))
    chunk, pager = paged(visible,q,'/calendar',size=200)
    prior = {e['series']:e for e in archive_rows(w.a, year-1)} if year-1 in years else {}
    data = []
    for e in chunk:
        edition = w.live.editions.get(e['id']) if live else None
        multiple = len(edition.get('finish',[])) > 1 if edition else e.get('multiple')
        winner = _winner(edition) if edition else e.get('winner')
        previous = prior.get(e['series'])
        last = previous.get('winner') if previous else None
        location = ', '.join(str(s) for s in (e.get('city'),e.get('country')) if s)
        event = f'<a href="/event/{quote(e["id"])}">{esc(e["name"])}</a>'
        if e.get('rounds') and not e.get('match_play'):
            event += f' <small class="tag">{18*e["rounds"]} holes</small>'
        elif e.get('match_play'):
            event += ' <small class="tag">Match play</small>'
        data.append([str(e['week']),event,tour_link(w,e['tour']),esc(e['tier']),esc(location),f'<span style="white-space:nowrap">{esc(e["status"])}</span>',
                     'Multiple sites' if multiple else w.person_link(winner) if winner else '—',
                     w.person_link(last) if last else '—',
                     f'<a href="/series/{quote(e["series"])}">Editions</a>'])
    if data:
        out.append(table(['Week','Event','Tour','Tier','Where','Status','Winner',f'{year-1} winner','History'],data,numeric=(0,3)) + pager)
    else:
        out.append('<p>No events match this selection. <a href="/calendar?default=1&amp;period=0">Show the full current schedule</a></p>')
    return f'{year} calendar', ''.join(out)
