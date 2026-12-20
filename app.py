"""Blanket Relay: verified-account drives with Cedar authorization."""
import csv
import click
import hashlib
import io
import json
import os
import secrets
import shutil
import sqlite3
import subprocess
import tempfile
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo
from flask import Flask, Response, abort, flash, g, redirect, render_template, request, session, url_for
from accounts import (SQLiteSessionInterface, accept_invite, active_volunteers, bootstrap_admin,
                      create_invite, drive_file, init_registry, invite_status, is_platform_admin,
                      membership, memberships, people_for_drive, registry, upsert_verified_user)

ROOT = Path(__file__).resolve().parent
TIMEZONE_NAME = os.environ.get('BLANKET_TIMEZONE', 'Asia/Muscat')
APP_TZ = ZoneInfo(TIMEZONE_NAME)

def tomorrow_at(hour):
    date = datetime.now(APP_TZ).date() + timedelta(days=1)
    return datetime(date.year, date.month, date.day, hour, tzinfo=APP_TZ).isoformat()

def parse_local_datetime(value, label):
    try:
        parsed = datetime.fromisoformat(value)
    except (TypeError, ValueError) as exc:
        raise WorkflowError(f'Enter a valid {label}.') from exc
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=APP_TZ)
    return parsed.astimezone(APP_TZ).isoformat()

def display_time(value):
    return datetime.fromisoformat(value).strftime('%d %b, %-I:%M %p')

class WorkflowError(Exception):
    pass

class AuthorizationError(WorkflowError):
    pass

class StalePreviewError(WorkflowError):
    pass

def connect(path):
    db = sqlite3.connect(path, timeout=8, isolation_level=None)
    db.row_factory = sqlite3.Row
    db.execute('PRAGMA foreign_keys=ON')
    db.execute('PRAGMA busy_timeout=8000')
    return db

@contextmanager
def transaction(db):
    db.execute('BEGIN IMMEDIATE')
    try:
        yield
        db.commit()
    except Exception:
        db.rollback()
        raise

def event(db, actor, action, target, summary, reason, before=None, after=None):
    db.execute('''INSERT INTO history(actor,action,target,summary,reason,before_json,after_json)
                  VALUES(?,?,?,?,?,?,?)''', (actor, action, target, summary, reason,
                  json.dumps(before or {}, sort_keys=True), json.dumps(after or {}, sort_keys=True)))

def create_drive_database(path, point_name):
    """Create an empty drive database with its first collection point."""
    db = connect(path)
    try:
        db.executescript('''
        DROP TABLE IF EXISTS history;
        DROP TABLE IF EXISTS pickups;
        DROP TABLE IF EXISTS requests;
        DROP TABLE IF EXISTS travel_estimates;
        DROP TABLE IF EXISTS volunteers;
        DROP TABLE IF EXISTS donations;
        DROP TABLE IF EXISTS collection_points;
        CREATE TABLE collection_points(id INTEGER PRIMARY KEY, name TEXT NOT NULL);
        CREATE TABLE donations(id INTEGER PRIMARY KEY, point_id INTEGER NOT NULL REFERENCES collection_points(id),
            source TEXT NOT NULL,
            quantity INTEGER NOT NULL CHECK(quantity>0), actor TEXT NOT NULL,
            created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')));
        CREATE TABLE requests(id INTEGER PRIMARY KEY, shelter TEXT NOT NULL,
            needed INTEGER NOT NULL CHECK(needed>0), deadline_at TEXT NOT NULL);
        CREATE TABLE volunteers(id TEXT PRIMARY KEY, capacity INTEGER NOT NULL CHECK(capacity>0),
            available_at TEXT NOT NULL, available_until TEXT NOT NULL,
            is_available INTEGER NOT NULL DEFAULT 1 CHECK(is_available IN (0,1)));
        CREATE TABLE travel_estimates(point_id INTEGER NOT NULL REFERENCES collection_points(id),
            volunteer_id TEXT NOT NULL REFERENCES volunteers(id),
            minutes INTEGER NOT NULL CHECK(minutes>0),
            PRIMARY KEY(point_id,volunteer_id));
        CREATE TABLE pickups(id INTEGER PRIMARY KEY, request_id INTEGER NOT NULL REFERENCES requests(id),
            collection_point_id INTEGER NOT NULL REFERENCES collection_points(id),
            assignee TEXT NOT NULL, planned_qty INTEGER NOT NULL CHECK(planned_qty>0),
            is_rescue INTEGER NOT NULL DEFAULT 0 CHECK(is_rescue IN (0,1)),
            picked_up_qty INTEGER NOT NULL DEFAULT 0 CHECK(picked_up_qty>=0),
            delivered_qty INTEGER NOT NULL DEFAULT 0 CHECK(delivered_qty>=0),
            returned_qty INTEGER NOT NULL DEFAULT 0 CHECK(returned_qty>=0),
            status TEXT NOT NULL CHECK(status IN ('reserved','in_transit','awaiting_return','delivered','closed','cancelled')),
            CHECK(picked_up_qty<=planned_qty), CHECK(delivered_qty+returned_qty<=picked_up_qty));
        CREATE TABLE history(id INTEGER PRIMARY KEY,
            created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
            actor TEXT NOT NULL, action TEXT NOT NULL, target TEXT NOT NULL,
            summary TEXT NOT NULL, reason TEXT NOT NULL, before_json TEXT NOT NULL, after_json TEXT NOT NULL);
        CREATE TRIGGER history_no_update BEFORE UPDATE ON history
            BEGIN SELECT RAISE(ABORT,'History is append only'); END;
        CREATE TRIGGER history_no_delete BEFORE DELETE ON history
            BEGIN SELECT RAISE(ABORT,'History is append only'); END;
        ''')
        db.execute('INSERT INTO collection_points(id,name) VALUES(1,?)',(point_name,))
    finally:
        db.close()

def text_value(value, label, limit=120):
    value = (value or '').strip()
    if not value:
        raise WorkflowError(f'Enter {label}.')
    if len(value)>limit:
        raise WorkflowError(f'{label.capitalize()} must be {limit} characters or fewer.')
    return value

def number(value, label, allow_zero=False):
    try:
        result = int(value)
    except (TypeError, ValueError) as exc:
        raise WorkflowError(f'Enter a whole number for {label}.') from exc
    if result < 0 or (result == 0 and not allow_zero):
        raise WorkflowError(f'{label.capitalize()} must be {"zero or greater" if allow_zero else "greater than zero"}.')
    return result

def coordinator(person):
    if g.get('role')!='admin': raise WorkflowError('Only a drive admin can do that.')
    if not cedar_decision(person,'manage_drive','Board',g.drive_id):
        raise AuthorizationError('Cedar DENY: only a drive admin can change this drive.')

def person_label(db, person):
    return g.get('people',{}).get(person,person)

def volunteer_exists(db, person):
    return person in g.get('active_volunteer_ids',set()) and bool(db.execute('SELECT 1 FROM volunteers WHERE id=?',(person,)).fetchone())

def inventory_by_point(db):
    points=[dict(row) for row in db.execute('SELECT * FROM collection_points ORDER BY id')]
    donations=db.execute('SELECT point_id,quantity FROM donations').fetchall()
    pickups=db.execute('SELECT * FROM pickups').fetchall()
    for point in points:
        related=[p for p in pickups if p['collection_point_id']==point['id']]
        point['total']=sum(d['quantity'] for d in donations if d['point_id']==point['id'])
        point['reserved']=sum(p['planned_qty'] for p in related if p['status']=='reserved')
        point['picked_up']=sum(p['picked_up_qty']-p['delivered_qty']-p['returned_qty']
                               for p in related if p['status']=='in_transit')
        point['awaiting_return']=sum(p['picked_up_qty']-p['delivered_qty']-p['returned_qty']
                                    for p in related if p['status']=='awaiting_return')
        point['delivered']=sum(p['delivered_qty'] for p in related)
        point['available']=point['total']-point['reserved']-point['picked_up']-point['awaiting_return']-point['delivered']
        if point['available']<0:
            raise RuntimeError(f'Inventory invariant broken at {point["name"]}')
    return points

def inventory(db):
    points=inventory_by_point(db)
    return {key:sum(point[key] for point in points)
            for key in ('total','available','reserved','picked_up','awaiting_return','delivered')}

def request_state(db):
    requests = [dict(r) for r in db.execute('SELECT * FROM requests ORDER BY id')]
    pickups = [dict(p) for p in db.execute('''SELECT p.*,c.name AS point_name FROM pickups p
        JOIN collection_points c ON c.id=p.collection_point_id ORDER BY p.id DESC''')]
    for r in requests:
        related = [p for p in pickups if p['request_id']==r['id']]
        r['delivered'] = sum(p['delivered_qty'] for p in related)
        r['committed'] = sum(p['planned_qty'] if p['status']=='reserved' else p['picked_up_qty']
                             for p in related if p['status'] in ('reserved','in_transit'))
        r['on_way'] = sum(p['picked_up_qty'] for p in related if p['status']=='in_transit')
        r['still_needed'] = max(0,r['needed']-r['delivered'])
        r['unassigned'] = max(0,r['still_needed']-r['committed'])
        r['deadline_label'] = display_time(r['deadline_at'])
    return requests,pickups

def volunteer_state(db):
    rows=[dict(row) for row in db.execute('SELECT * FROM volunteers ORDER BY id')]
    rows=[row for row in rows if row['id'] in g.get('active_volunteer_ids',set())]
    for row in rows:
        row['name']=person_label(db,row['id']).split(' · ')[0]
        row['available_label']=display_time(row['available_at'])
        row['until_label']=display_time(row['available_until'])
    return rows

def intake(db, quantity, source, person, point_id=1):
    coordinator(person)
    quantity, source = number(quantity,'donation quantity'), text_value(source,'a donation source')
    with transaction(db):
        point=db.execute('SELECT name FROM collection_points WHERE id=?',(point_id,)).fetchone()
        if point is None: raise WorkflowError('Collection point not found.')
        db.execute('INSERT INTO donations(point_id,source,quantity,actor) VALUES(?,?,?,?)',
                   (point_id,source,quantity,person))
        event(db,person,'intake',f'point:{point_id}',
              f'Received {quantity} blankets from {source} at {point["name"]}',source,
              after={'quantity':quantity,'source':source,'point_id':point_id})

def add_request(db, shelter, needed, person, deadline_at=None):
    coordinator(person)
    shelter,needed = text_value(shelter,'a shelter name'), number(needed,'shelter need')
    deadline_at=parse_local_datetime(deadline_at or tomorrow_at(19),'shelter deadline')
    with transaction(db):
        cur=db.execute('INSERT INTO requests(shelter,needed,deadline_at) VALUES(?,?,?)',(shelter,needed,deadline_at))
        event(db,person,'request',f'request:{cur.lastrowid}',f'Opened {shelter} request for {needed}',
              'New shelter request',after={'shelter':shelter,'needed':needed,'deadline_at':deadline_at})

def update_need(db, request_id, needed, reason, person):
    coordinator(person)
    needed,reason=number(needed,'shelter need'),text_value(reason,'a reason')
    with transaction(db):
        row=db.execute('SELECT * FROM requests WHERE id=?',(request_id,)).fetchone()
        if row is None: raise WorkflowError('Shelter request not found.')
        db.execute('UPDATE requests SET needed=? WHERE id=?',(needed,request_id))
        event(db,person,'need',f'request:{request_id}',
              f'Changed {row["shelter"]} need from {row["needed"]} to {needed}',reason,
              before={'needed':row['needed']},after={'needed':needed})

def update_deadline(db, request_id, deadline_at, reason, person):
    coordinator(person)
    deadline_at=parse_local_datetime(deadline_at,'shelter deadline')
    reason=text_value(reason,'a reason')
    with transaction(db):
        row=db.execute('SELECT * FROM requests WHERE id=?',(request_id,)).fetchone()
        if row is None: raise WorkflowError('Shelter request not found.')
        db.execute('UPDATE requests SET deadline_at=? WHERE id=?',(deadline_at,request_id))
        event(db,person,'deadline',f'request:{request_id}',
              f'Changed {row["shelter"]} deadline to {display_time(deadline_at)}',reason,
              before={'deadline_at':row['deadline_at']},after={'deadline_at':deadline_at})

def update_volunteer(db, volunteer_id, capacity, available_at, available_until, reason, person):
    coordinator(person)
    if not volunteer_exists(db,volunteer_id): raise WorkflowError('Volunteer not found.')
    capacity=number(capacity,'volunteer capacity')
    available_at=parse_local_datetime(available_at,'availability start')
    available_until=parse_local_datetime(available_until,'availability end')
    if datetime.fromisoformat(available_until)<=datetime.fromisoformat(available_at):
        raise WorkflowError('Availability end must be after the start.')
    reason=text_value(reason,'a reason')
    with transaction(db):
        row=db.execute('SELECT * FROM volunteers WHERE id=?',(volunteer_id,)).fetchone()
        db.execute('UPDATE volunteers SET capacity=?,available_at=?,available_until=? WHERE id=?',
                   (capacity,available_at,available_until,volunteer_id))
        event(db,person,'availability',f'volunteer:{volunteer_id}',
              f'Updated {person_label(db,volunteer_id)} capacity and availability',reason,
              before=dict(row),after={'capacity':capacity,'available_at':available_at,'available_until':available_until})

def set_volunteer_available(db, volunteer_id, is_available, reason, person):
    coordinator(person)
    if not volunteer_exists(db,volunteer_id): raise WorkflowError('Volunteer not found.')
    if is_available not in ('0','1'): raise WorkflowError('Choose an availability state.')
    reason=text_value(reason,'a reason')
    with transaction(db):
        row=db.execute('SELECT is_available FROM volunteers WHERE id=?',(volunteer_id,)).fetchone()
        db.execute('UPDATE volunteers SET is_available=? WHERE id=?',(int(is_available),volunteer_id))
        event(db,person,'availability',f'volunteer:{volunteer_id}',
              f'Marked {person_label(db,volunteer_id)} {"available" if is_available=="1" else "unavailable"}',
              reason,before={'is_available':row['is_available']},after={'is_available':int(is_available)})

def update_travel_estimate(db, point_id, volunteer_id, minutes, reason, person):
    coordinator(person)
    if not volunteer_exists(db,volunteer_id): raise WorkflowError('Volunteer not found.')
    minutes=number(minutes,'travel estimate')
    reason=text_value(reason,'a reason')
    with transaction(db):
        row=db.execute('''SELECT t.minutes,c.name FROM travel_estimates t
            JOIN collection_points c ON c.id=t.point_id
            WHERE t.point_id=? AND t.volunteer_id=?''',(point_id,volunteer_id)).fetchone()
        if row is None: raise WorkflowError('Travel estimate not found.')
        db.execute('UPDATE travel_estimates SET minutes=? WHERE point_id=? AND volunteer_id=?',
                   (minutes,point_id,volunteer_id))
        event(db,person,'travel',f'point:{point_id}',
              f'Set {person_label(db,volunteer_id)} travel estimate from {row["name"]} to {minutes} minutes',
              reason,before={'minutes':row['minutes']},after={'minutes':minutes})

def claim(db, request_id, person):
    if not volunteer_exists(db,person): raise WorkflowError('Sign in as a drive volunteer to claim a pickup.')
    with transaction(db):
        if not cedar_decision(person,'claim','Request',request_id):
            raise AuthorizationError('Cedar DENY: you cannot claim this request.')
        requests,_=request_state(db)
        r=next((r for r in requests if r['id']==request_id),None)
        if r is None: raise WorkflowError('Shelter request not found.')
        qty=r['unassigned']
        if qty<=0: raise WorkflowError('This need is already covered by a pickup or delivery.')
        available=inventory(db)['available']
        if qty>available: raise WorkflowError(f'Only {available} blankets are available; this pickup needs {qty}.')
        point=next((point for point in sorted(inventory_by_point(db),
                   key=lambda item:(-item['available'],item['id'])) if point['available']>=qty),None)
        if point is None:
            raise WorkflowError(f'No single collection point has {qty} available blankets.')
        volunteer=db.execute('SELECT * FROM volunteers WHERE id=?',(person,)).fetchone()
        if qty>volunteer['capacity']:
            raise WorkflowError(f'Your carrying capacity is {volunteer["capacity"]}; this pickup needs {qty}.')
        if db.execute("SELECT 1 FROM pickups WHERE assignee=? AND status IN ('reserved','in_transit','awaiting_return')",
                      (person,)).fetchone():
            raise WorkflowError('Finish your current pickup or return task before claiming another.')
        cur=db.execute('''INSERT INTO pickups(request_id,collection_point_id,assignee,planned_qty,status)
                          VALUES(?,?,?,?,?)''',(request_id,point['id'],person,qty,'reserved'))
        event(db,person,'claim',f'pickup:{cur.lastrowid}',
              f'Claimed {qty} from {point["name"]} for {r["shelter"]}',
              'Volunteer claimed open request',after={'assignee':person,'planned_qty':qty,
              'collection_point_id':point['id'],'status':'reserved'})
        return qty

def assign(db, request_id, assignee, person):
    """Admin reservation with the same transactional stock and capacity checks as a claim."""
    with transaction(db):
        if not cedar_decision(person,'assign','Request',request_id):
            raise AuthorizationError('Cedar DENY: only a drive admin can assign a pickup.')
        coordinator(person)
        if not volunteer_exists(db,assignee): raise WorkflowError('Choose an active drive volunteer.')
        requests,_=request_state(db)
        r=next((item for item in requests if item['id']==request_id),None)
        if r is None: raise WorkflowError('Shelter request not found.')
        qty=r['unassigned']
        if qty<=0: raise WorkflowError('This need is already covered by a pickup or delivery.')
        available=inventory(db)['available']
        if qty>available: raise WorkflowError(f'Only {available} blankets are available; this pickup needs {qty}.')
        point=next((point for point in sorted(inventory_by_point(db),
                   key=lambda item:(-item['available'],item['id'])) if point['available']>=qty),None)
        if point is None: raise WorkflowError(f'No single collection point has {qty} available blankets.')
        volunteer=db.execute('SELECT * FROM volunteers WHERE id=?',(assignee,)).fetchone()
        if qty>volunteer['capacity']:
            raise WorkflowError(f'{person_label(db,assignee)} can carry only {volunteer["capacity"]} blankets.')
        if db.execute("SELECT 1 FROM pickups WHERE assignee=? AND status IN ('reserved','in_transit','awaiting_return')",
                      (assignee,)).fetchone():
            raise WorkflowError(f'{person_label(db,assignee)} already has an active pickup or return task.')
        cur=db.execute('''INSERT INTO pickups(request_id,collection_point_id,assignee,planned_qty,status)
                          VALUES(?,?,?,?,?)''',(request_id,point['id'],assignee,qty,'reserved'))
        event(db,person,'assign',f'pickup:{cur.lastrowid}',
              f'Assigned {qty} from {point["name"]} for {r["shelter"]} to {person_label(db,assignee)}',
              'Admin assigned open request',after={'assignee':assignee,'planned_qty':qty,
              'collection_point_id':point['id'],'status':'reserved'})
        return qty

def cedar_binary():
    configured=os.environ.get('CEDAR_BIN')
    local=ROOT/'.local'/'bin'/'cedar'
    return configured or (str(local) if local.exists() else shutil.which('cedar'))

def cedar_decision(person, action, resource_type, resource_id, assignee=None):
    if person!=g.get('account_id') or g.get('role') not in ('admin','volunteer'):
        raise AuthorizationError('Drive membership is required. Action denied.')
    role='coordinator' if g.role=='admin' else 'volunteer'
    binary=cedar_binary()
    if not binary: raise AuthorizationError('Cedar is unavailable. Action denied. Install the CLI and try again.')
    entities=[{'uid':{'type':'Role','id':'coordinator'},'attrs':{},'parents':[]},
              {'uid':{'type':'Role','id':'volunteer'},'attrs':{},'parents':[]},
              {'uid':{'type':'User','id':person},'attrs':{},
               'parents':[{'type':'Role','id':role}]},
              {'uid':{'type':resource_type,'id':str(resource_id)},
               'attrs':{'assignee':{'__entity':{'type':'User','id':assignee}}} if assignee else {},'parents':[]}]
    if assignee and assignee!=person:
        entities.append({'uid':{'type':'User','id':assignee},'attrs':{},'parents':[]})
    with tempfile.TemporaryDirectory(prefix='blanket-cedar-') as temp:
        entity_file=Path(temp)/'entities.json'
        entity_file.write_text(json.dumps(entities))
        try:
            result=subprocess.run([binary,'authorize','--policies',str(ROOT/'policies.cedar'),
                '--entities',str(entity_file),'--principal',f'User::"{person}"',
                '--action',f'Action::"{action}"','--resource',f'{resource_type}::"{resource_id}"'],
                capture_output=True,text=True,timeout=5,check=False)
        except (OSError,subprocess.TimeoutExpired) as exc:
            raise AuthorizationError('Cedar is unavailable. Action denied.') from exc
    output=result.stdout.strip()
    if (result.returncode,output) not in ((0,'ALLOW'),(2,'DENY')):
        raise AuthorizationError('Cedar could not decide. Action denied. '+(result.stderr.strip()[:160] or output[:160]))
    return output=='ALLOW'

def rescue_preview(db, request_id, now=None):
    """Compare every store and volunteer using live stock and manual travel estimates."""
    requests,pickups=request_state(db)
    r=next((item for item in requests if item['id']==request_id),None)
    if r is None: raise WorkflowError('Shelter request not found.')
    related=[p for p in pickups if p['request_id']==request_id]
    if not any(p['status'] in ('awaiting_return','closed','delivered') for p in related) or r['unassigned']==0:
        return None
    pending=sum(p['picked_up_qty']-p['delivered_qty']-p['returned_qty']
                for p in related if p['status']=='awaiting_return')
    current=(now or datetime.now(APP_TZ)).astimezone(APP_TZ).replace(second=0,microsecond=0)
    deadline=datetime.fromisoformat(r['deadline_at'])
    points=inventory_by_point(db)
    volunteers=volunteer_state(db)
    travel={(row['point_id'],row['volunteer_id']):row['minutes']
            for row in db.execute('SELECT * FROM travel_estimates')}
    gap=r['unassigned']
    options=[]
    for point in points:
        for volunteer in volunteers:
            minutes=travel[(point['id'],volunteer['id'])]
            departure=max(current,datetime.fromisoformat(volunteer['available_at']))
            arrival=departure+timedelta(minutes=minutes)
            busy=any(p['assignee']==volunteer['id'] and p['status'] in ('reserved','in_transit','awaiting_return')
                     for p in pickups)
            problems=[]
            if point['available']<gap:
                problems.append(f'Only {point["available"]} blankets at {point["name"]}; need {gap}.')
            if not volunteer['is_available']:
                problems.append(f'{volunteer["name"]} is marked unavailable.')
            if volunteer['capacity']<gap:
                problems.append(f'{volunteer["name"]} can carry only {volunteer["capacity"]}; need {gap}.')
            if arrival>deadline:
                problems.append(f'Estimated arrival {arrival.strftime("%-I:%M %p")} is after the {deadline.strftime("%-I:%M %p")} deadline.')
            if arrival>datetime.fromisoformat(volunteer['available_until']):
                problems.append(f'{volunteer["name"]}’s shift ends before arrival.')
            if busy:
                problems.append(f'{volunteer["name"]} already has a pickup or return task.')
            options.append(dict(point_id=point['id'],point=point['name'],stock=point['available'],
                volunteer_id=volunteer['id'],volunteer=volunteer['name'],capacity=volunteer['capacity'],
                travel_minutes=minutes,arrival=arrival.isoformat(),arrival_label=display_time(arrival.isoformat()),
                feasible=not problems,reasons=problems,
                partial_qty=min(gap,point['available'],volunteer['capacity']),
                partial_feasible=bool(point['available'] and volunteer['is_available'] and not busy
                                      and arrival<=deadline and arrival<=datetime.fromisoformat(volunteer['available_until']))))
    feasible=sorted((option for option in options if option['feasible']),
                    key=lambda option:(option['arrival'],option['point_id'],option['volunteer_id']))
    chosen=feasible[0] if feasible else None
    rejected=[option for option in options if option is not chosen]
    # Show distinct explanations when available: a stock limit and a late arrival.
    if chosen:
        display_rejected=[]
        for predicate in (lambda o:o['stock']<gap and o['volunteer_id']==chosen['volunteer_id'],
                          lambda o:datetime.fromisoformat(o['arrival'])>deadline
                                    and o['point_id']==chosen['point_id'],
                          lambda o:True):
            match=next((option for option in rejected if option not in display_rejected and predicate(option)),None)
            if match: display_rejected.append(match)
            if len(display_rejected)==2: break
    else:
        display_rejected=sorted(rejected,key=lambda o:(-o['stock'],o['arrival'],o['volunteer_id']))[:2]
    counts=inventory(db)
    base=dict(request_id=request_id,shelter=r['shelter'],needed=r['needed'],delivered=r['delivered'],
        gap=gap,awaiting_return=pending,available=counts['available'],
        deadline=r['deadline_at'],deadline_label=r['deadline_label'],
        deadline_clock=deadline.strftime('%-I:%M %p'),feasible=bool(chosen),
        rejected=display_rejected,options=options)
    if chosen:
        version=db.execute('SELECT COALESCE(MAX(id),0) FROM history').fetchone()[0]
        token_data=dict(version=version,request_id=request_id,qty=gap,point_id=chosen['point_id'],
                        point_stock=chosen['stock'],assignee=chosen['volunteer_id'],
                        arrival=chosen['arrival'],deadline=r['deadline_at'])
        base.update(place=chosen['point'],point_id=chosen['point_id'],assignee=chosen['volunteer_id'],
            assignee_name=chosen['volunteer'],arrival=chosen['arrival'],arrival_label=chosen['arrival_label'],
            travel_minutes=chosen['travel_minutes'],source_available=chosen['stock'],
            source_remaining=chosen['stock']-gap,remaining=counts['available']-gap,
            explanation=f'{chosen["point"]} has all {gap}. {chosen["volunteer"]} can carry them and the manually entered {chosen["travel_minutes"]}-minute trip estimates arrival at {chosen["arrival_label"]}, before the deadline.',
            token=hashlib.sha256(json.dumps(token_data,sort_keys=True).encode()).hexdigest())
    else:
        base['headline']=f'No plan can deliver all {gap} before {base["deadline_clock"]}.'
        if not any(point['available']>=gap for point in points):
            base['reason']=f'Only {counts["available"]} blankets are available across stores; no single store has {gap}.'
        elif not any(v['capacity']>=gap for v in volunteers):
            base['reason']=f'No volunteer can carry {gap} blankets with current capacity settings.'
        elif not any(v['is_available'] for v in volunteers):
            base['reason']='All volunteers are marked unavailable.'
        else:
            base['reason']=f'No free volunteer can arrive before {base["deadline_clock"]} with the current manually entered travel estimates.'
        partial=sorted((o for o in options if o['partial_feasible'] and o['partial_qty']>0),
                       key=lambda o:(-o['partial_qty'],o['arrival'],o['point_id']))
        if partial:
            option=partial[0]
            base['possible']=f'{option["volunteer"]} could bring {option["partial_qty"]} from {option["point"]} by {option["arrival_label"]}; {gap-option["partial_qty"]} would still be needed.'
        else:
            base['possible']='No partial delivery can be promised before this deadline. Change availability or the deadline, or confirm new intake.'
    return base

def approve_rescue(db, request_id, token, person):
    with transaction(db):
        if not cedar_decision(person,'approve_rescue','Request',request_id):
            raise AuthorizationError('Cedar DENY: only the coordinator can approve a Rescue plan.')
        fresh=rescue_preview(db,request_id)
        if not fresh or not fresh['feasible'] or fresh['token']!=token:
            raise StalePreviewError('Rescue plan changed. Review the refreshed preview before approving; no stock was reserved.')
        cur=db.execute('''INSERT INTO pickups(request_id,collection_point_id,assignee,planned_qty,is_rescue,status)
                          VALUES(?,?,?,?,?,?)''',(request_id,fresh['point_id'],fresh['assignee'],fresh['gap'],1,'reserved'))
        event(db,person,'rescue',f'pickup:{cur.lastrowid}',
              f'Reserved {fresh["gap"]} from {fresh["place"]} for {fresh["shelter"]} with {fresh["assignee_name"]}',
              f'Finish {fresh["delivered"]}/{fresh["needed"]} delivery before {fresh["deadline_label"]}',
              after={'request_id':request_id,'collection_point_id':fresh['point_id'],
                     'assignee':fresh['assignee'],'planned_qty':fresh['gap'],
                     'available_after':fresh['remaining'],'estimated_arrival':fresh['arrival']})
        return cur.lastrowid

def authorize_pickup(person, action, row):
    if not cedar_decision(person,action,'Pickup',row['id'],row['assignee']):
        raise AuthorizationError('Cedar DENY: you cannot '+action.replace('_',' ')+' this pickup.')

def pickup_row(db, pickup_id):
    row=db.execute('''SELECT p.*,r.shelter,r.needed,c.name AS point_name FROM pickups p
                      JOIN requests r ON r.id=p.request_id
                      JOIN collection_points c ON c.id=p.collection_point_id
                      WHERE p.id=?''',(pickup_id,)).fetchone()
    if row is None: raise WorkflowError('Pickup not found.')
    return row

def release(db,pickup_id,quantity,reason,person):
    quantity,reason=number(quantity,'release quantity'),text_value(reason,'a reason')
    with transaction(db):
        p=pickup_row(db,pickup_id); authorize_pickup(person,'release',p)
        if p['status']!='reserved': raise WorkflowError('Only a reservation at the collection point can be released.')
        if quantity>p['planned_qty']: raise WorkflowError('Cannot release more than the reservation.')
        remaining=p['planned_qty']-quantity
        if remaining: db.execute('UPDATE pickups SET planned_qty=? WHERE id=?',(remaining,pickup_id))
        else: db.execute("UPDATE pickups SET status='cancelled' WHERE id=?",(pickup_id,))
        event(db,person,'release',f'pickup:{pickup_id}',f'Released {quantity} from {p["shelter"]} reservation',
              reason,before={'planned_qty':p['planned_qty']},after={'planned_qty':remaining})

def reassign(db,pickup_id,new_assignee,reason,person):
    if not volunteer_exists(db,new_assignee): raise WorkflowError('Choose a drive volunteer to receive the pickup.')
    reason=text_value(reason,'a reassignment reason')
    with transaction(db):
        p=pickup_row(db,pickup_id); authorize_pickup(person,'reassign',p)
        if p['status'] not in ('reserved','awaiting_return'):
            raise WorkflowError('Only a reservation or return task can be reassigned.')
        if new_assignee==p['assignee']: raise WorkflowError('Choose a different volunteer.')
        load=p['planned_qty'] if p['status']=='reserved' else p['picked_up_qty']-p['delivered_qty']-p['returned_qty']
        capacity=db.execute('SELECT capacity FROM volunteers WHERE id=?',(new_assignee,)).fetchone()['capacity']
        if load>capacity: raise WorkflowError(f'{person_label(db,new_assignee)} can carry only {capacity} blankets.')
        if db.execute("SELECT 1 FROM pickups WHERE assignee=? AND id<>? AND status IN ('reserved','in_transit','awaiting_return')",
                      (new_assignee,pickup_id)).fetchone():
            raise WorkflowError(f'{person_label(db,new_assignee)} already has an active pickup or return task.')
        db.execute('UPDATE pickups SET assignee=? WHERE id=?',(new_assignee,pickup_id))
        event(db,person,'reassign',f'pickup:{pickup_id}',
              f'Reassigned {p["shelter"]} pickup from {p["assignee"]} to {new_assignee}',reason,
              before={'assignee':p['assignee']},after={'assignee':new_assignee})

def confirm_pickup(db,pickup_id,actual,reason,person):
    actual=number(actual,'actual pickup',allow_zero=True)
    with transaction(db):
        p=pickup_row(db,pickup_id); authorize_pickup(person,'confirm_pickup',p)
        if p['status']!='reserved': raise WorkflowError('This pickup was already confirmed or cancelled.')
        if actual>p['planned_qty']: raise WorkflowError('Actual pickup cannot exceed the reservation.')
        reason=text_value(reason,'a shortage or cancellation reason') if actual<p['planned_qty'] else ((reason or '').strip() or 'Collected as planned')
        status='in_transit' if actual else 'cancelled'
        db.execute('UPDATE pickups SET picked_up_qty=?,status=? WHERE id=?',(actual,status,pickup_id))
        event(db,person,'pickup',f'pickup:{pickup_id}',
              f'Picked up {actual} of {p["planned_qty"]} for {p["shelter"]}',reason,
              before={'status':'reserved','planned_qty':p['planned_qty']},
              after={'status':status,'picked_up_qty':actual})

def report_delivery(db,pickup_id,accepted,reason,person):
    accepted=number(accepted,'delivered quantity',allow_zero=True)
    with transaction(db):
        p=pickup_row(db,pickup_id); authorize_pickup(person,'report_delivery',p)
        if p['status']!='in_transit': raise WorkflowError('This delivery was already reported or is not in transit.')
        if accepted>p['picked_up_qty']: raise WorkflowError('Delivered quantity cannot exceed what was picked up.')
        reason=text_value(reason,'a partial-delivery reason') if accepted<p['picked_up_qty'] else ((reason or '').strip() or 'Shelter accepted full pickup')
        pending=p['picked_up_qty']-accepted
        status='awaiting_return' if pending else 'delivered'
        db.execute('UPDATE pickups SET delivered_qty=?,status=? WHERE id=?',(accepted,status,pickup_id))
        summary=f'{p["shelter"]} accepted {accepted}; {pending} awaiting return' if pending else f'{p["shelter"]} accepted all {accepted}'
        event(db,person,'delivery',f'pickup:{pickup_id}',summary,reason,
              before={'status':'in_transit','picked_up_qty':p['picked_up_qty']},
              after={'status':status,'delivered_qty':accepted,'awaiting_return':pending})

def confirm_return(db,pickup_id,quantity,reason,person):
    quantity,reason=number(quantity,'return quantity'),text_value(reason,'a return note')
    with transaction(db):
        p=pickup_row(db,pickup_id); authorize_pickup(person,'confirm_return',p)
        if p['status']!='awaiting_return': raise WorkflowError('No unreturned blankets remain on this pickup.')
        pending=p['picked_up_qty']-p['delivered_qty']-p['returned_qty']
        if quantity>pending: raise WorkflowError('Cannot return more than the outstanding quantity.')
        returned=p['returned_qty']+quantity
        status='closed' if returned==p['picked_up_qty']-p['delivered_qty'] else 'awaiting_return'
        db.execute('UPDATE pickups SET returned_qty=?,status=? WHERE id=?',(returned,status,pickup_id))
        event(db,person,'return',f'pickup:{pickup_id}',f'Confirmed {quantity} returned from {p["shelter"]} pickup',
              reason,before={'returned_qty':p['returned_qty'],'status':p['status']},
              after={'returned_qty':returned,'status':status})

def cancel(db,pickup_id,reason,person):
    reason=text_value(reason,'a cancellation reason')
    with transaction(db):
        p=pickup_row(db,pickup_id); authorize_pickup(person,'cancel',p)
        if p['status']!='reserved': raise WorkflowError('Only an uncollected pickup can be cancelled.')
        db.execute("UPDATE pickups SET status='cancelled' WHERE id=?",(pickup_id,))
        event(db,person,'cancel',f'pickup:{pickup_id}',f'Cancelled {p["planned_qty"]} reservation for {p["shelter"]}',
              reason,before={'status':'reserved'},after={'status':'cancelled'})

def export_csv(db,person):
    if not cedar_decision(person,'export','Board','drive'):
        raise AuthorizationError('Cedar DENY: only the coordinator can export the drive.')
    with transaction(db):
        counts=inventory(db); requests,pickups=request_state(db)
        out=io.StringIO(); writer=csv.writer(out)
        writer.writerow(['section','id','shelter_or_target','owner_or_actor','status_or_action','quantity','picked_up','delivered','returned','time','reason_or_source'])
        for key,qty in counts.items(): writer.writerow(['inventory','',key,'','',qty,'','','','',''])
        for point in inventory_by_point(db):
            writer.writerow(['store',point['id'],point['name'],'','available',point['available'],
                             '','','','',''])
        for r in requests: writer.writerow(['request',r['id'],r['shelter'],'','open',r['needed'],'',r['delivered'],'','',''])
        for p in pickups:
            shelter=next(r['shelter'] for r in requests if r['id']==p['request_id'])
            writer.writerow(['pickup',p['id'],shelter,p['assignee'],p['status'],p['planned_qty'],
                             p['picked_up_qty'],p['delivered_qty'],p['returned_qty'],'',p['point_name']])
        for h in db.execute('SELECT * FROM history ORDER BY id'):
            writer.writerow(['history',h['id'],h['target'],h['actor'],h['action'],'','','','',h['created_at'],
                             h['summary']+' — '+h['reason']])
        return out.getvalue()

def current_actor():
    return g.account_id

def add_account_volunteer(path, subject):
    db=connect(path)
    try:
        with transaction(db):
            db.execute('''INSERT OR IGNORE INTO volunteers(id,capacity,available_at,available_until,is_available)
                          VALUES(?,?,?,?,1)''',(subject,12,datetime.now(APP_TZ).isoformat(),
                                                (datetime.now(APP_TZ)+timedelta(days=365)).isoformat()))
            db.execute('UPDATE volunteers SET is_available=1 WHERE id=?',(subject,))
            for point in db.execute('SELECT id FROM collection_points'):
                db.execute('''INSERT OR IGNORE INTO travel_estimates(point_id,volunteer_id,minutes)
                              VALUES(?,?,20)''',(point['id'],subject))
    finally:
        db.close()

def create_app(test_config=None):
    app=Flask(__name__)
    app.config.update(SECRET_KEY=os.environ.get('SECRET_KEY'),
                      ACCOUNT_DB=os.environ.get('BLANKET_ACCOUNT_DB',str(ROOT/'.local'/'accounts.db')),
                      DRIVE_DIR=os.environ.get('BLANKET_DRIVE_DIR',str(ROOT/'.local'/'drives')),
                      OIDC_METADATA_URL=os.environ.get('COGNITO_METADATA_URL',''),
                      OIDC_CLIENT_ID=os.environ.get('COGNITO_CLIENT_ID',''),
                      OIDC_CLIENT_SECRET=os.environ.get('COGNITO_CLIENT_SECRET',''),
                      OIDC_REDIRECT_URI=os.environ.get('COGNITO_REDIRECT_URI',''),
                      SESSION_COOKIE_SECURE=os.environ.get('BLANKET_COOKIE_SECURE','0')=='1')
    if test_config: app.config.update(test_config)
    if not app.config['SECRET_KEY']:
        raise RuntimeError('Set a unique SECRET_KEY before starting Blanket Relay.')
    from authlib.integrations.flask_client import OAuth
    init_registry(app.config['ACCOUNT_DB'])
    Path(app.config['DRIVE_DIR']).mkdir(parents=True,exist_ok=True)
    app.session_interface=SQLiteSessionInterface(app.config['ACCOUNT_DB'])
    oauth=OAuth(app)
    if app.config['OIDC_METADATA_URL'] and app.config['OIDC_CLIENT_ID']:
        oauth.register('cognito',client_id=app.config['OIDC_CLIENT_ID'],
                       client_secret=app.config['OIDC_CLIENT_SECRET'] or None,
                       server_metadata_url=app.config['OIDC_METADATA_URL'],
                       client_kwargs={'scope':'openid email','code_challenge_method':'S256',
                                      'token_endpoint_auth_method':'client_secret_basic' if app.config['OIDC_CLIENT_SECRET'] else 'none'})
    else:
        oauth=None
    @app.before_request
    def before():
        g.db=None
        g.accounts=registry(app.config['ACCOUNT_DB'])
        g.account_id=session.get('account_id')
        g.role=None; g.drive_id=None; g.people={}; g.active_volunteer_ids=set()
        g.user=g.accounts.execute('SELECT * FROM users WHERE sub=?',(g.account_id,)).fetchone() if g.account_id else None
        if not g.user: g.account_id=None
        if g.account_id:
            available=memberships(g.accounts,g.account_id)
            selected=session.get('drive_id')
            member=next((m for m in available if m['drive_id']==selected),None)
            if member is None and selected is None and available:
                member=available[0]; session['drive_id']=member['drive_id']
                session['csrf']=secrets.token_urlsafe(24)
            if member:
                g.drive_id=member['drive_id']; g.role=member['role']
                g.people=people_for_drive(g.accounts,g.drive_id)
                g.active_volunteer_ids=active_volunteers(g.accounts,g.drive_id)
                path=drive_file(app.config['DRIVE_DIR'],g.drive_id)
                if path.is_file(): g.db=connect(path)
        public={'board','login','auth_callback','logout','accept_invite_route','drives_route',
                'create_drive_route','open_drive_route','static'}
        if request.endpoint not in public:
            if not g.account_id: return redirect(url_for('login'))
            if g.db is None: abort(403)
        if request.endpoint in {'create_drive_route','open_drive_route','accept_invite_route'} and not g.account_id:
            return redirect(url_for('login'))
        if 'csrf' not in session: session['csrf']=secrets.token_urlsafe(24)
        if request.method=='POST' and request.form.get('csrf')!=session['csrf']:
            raise WorkflowError('Form expired. Refresh the board and try again.')
    @app.teardown_request
    def close(_error):
        if g.get('db') is not None: g.db.close()
        if g.get('accounts') is not None: g.accounts.close()
    @app.errorhandler(WorkflowError)
    def workflow_error(error):
        flash(str(error),'error'); return redirect(url_for('board'))
    @app.route('/')
    def board():
        if g.db is None:
            return render_template('account_home.html',user=g.get('user'),
                                   can_create=bool(g.account_id and is_platform_admin(g.accounts,g.account_id)),
                                   drives=memberships(g.accounts,g.account_id) if g.account_id else [],csrf=session['csrf'])
        person='coordinator' if g.role=='admin' else g.account_id
        actor=current_actor()
        try:
            allowed=cedar_decision(actor,'view_board','Board',g.drive_id)
        except AuthorizationError as exc:
            return render_template('account_home.html',user=g.user,can_create=False,drives=[],
                                   error=str(exc)),503
        if not allowed: abort(403)
        counts=inventory(g.db); requests,pickups=request_state(g.db)
        visible=[]; auth_error=None
        try:
            for p in pickups:
                if cedar_decision(actor,'view','Pickup',p['id'],p['assignee']):
                    p['shelter']=next(r['shelter'] for r in requests if r['id']==p['request_id'])
                    p['pending_return']=p['picked_up_qty']-p['delivered_qty']-p['returned_qty']
                    visible.append(p)
        except AuthorizationError as exc:
            visible=[]; auth_error=str(exc)
        if person=='coordinator':
            visible.sort(key=lambda p:(p['status']!='awaiting_return',p['status']!='in_transit',-p['id']))
            history=g.db.execute('SELECT * FROM history ORDER BY id DESC LIMIT 40').fetchall()
        else:
            ids={f'pickup:{p["id"]}' for p in visible}
            history=[h for h in g.db.execute('SELECT * FROM history ORDER BY id DESC LIMIT 80') if h['target'] in ids][:20]
        alerts=[]
        if counts['awaiting_return']: alerts.append(f'{counts["awaiting_return"]} blankets awaiting confirmed return')
        unassigned_total=sum(r['unassigned'] for r in requests)
        if unassigned_total>counts['available']:
            alerts.append(f'Drive needs {unassigned_total-counts["available"]} more blankets than are available')
        for r in requests:
            if r['unassigned']>counts['available']:
                alerts.append(f'{r["shelter"]} short by {r["unassigned"]-counts["available"]} available blankets')
        spotlights=[]
        if person=='coordinator' and not auth_error:
            for r in requests:
                related=[p for p in visible if p['request_id']==r['id']]
                active=next((p for p in related if p['status'] in ('reserved','in_transit')),None)
                if not r['delivered'] and not active: continue
                pending=sum(p['picked_up_qty']-p['delivered_qty']-p['returned_qty']
                            for p in related if p['status']=='awaiting_return')
                if active and active['status']=='in_transit':
                    next_step=f'{active["picked_up_qty"]} on the way with {person_label(g.db,active["assignee"]).split(" · ")[0]}'
                elif active:
                    next_step=f'{active["planned_qty"]} assigned to {person_label(g.db,active["assignee"]).split(" · ")[0]}; pickup pending'
                elif r['still_needed']:
                    next_step='no pickup assigned'
                else:
                    next_step='goal met'
                spotlights.append(dict(shelter=r['shelter'],delivered=r['delivered'],needed=r['needed'],
                                       on_way=r['on_way'],
                                       still_unassigned=max(0,r['needed']-r['delivered']-r['on_way']),
                                       next_step=next_step,pending=pending))
        rescues=[]
        if person=='coordinator':
            for r in requests:
                preview=rescue_preview(g.db,r['id'])
                if preview:
                    try:
                        if cedar_decision(actor,'view_rescue','Request',r['id']):
                            rescues.append(preview)
                    except AuthorizationError as exc:
                        auth_error=str(exc)
                        rescues=[]
                        break
        if auth_error:
            visible=[]
            history=[]
            spotlights=[]
            rescues=[]
        people=g.people
        featured=next((rescue['assignee'] for rescue in rescues if rescue['feasible']),None)
        if featured is None: featured=next(iter(sorted(g.active_volunteer_ids)),None)
        featured_row=g.db.execute('SELECT is_available FROM volunteers WHERE id=?',(featured,)).fetchone() if featured else None
        return render_template('board.html',person=person,people=people,counts=counts,requests=requests,
                               pickups=visible,history=history,alerts=alerts,auth_error=auth_error,
                               rescues=rescues,volunteers=volunteer_state(g.db),
                               featured_available=bool(featured_row and featured_row['is_available']),
                               featured_volunteer_id=featured,featured_volunteer_name=person_label(g.db,featured).split(' · ')[0] if featured else '',
                               account_name=g.user['name'],
                               drive_name=g.accounts.execute('SELECT name FROM drives WHERE id=?',(g.drive_id,)).fetchone()['name'],
                               timezone_label=TIMEZONE_NAME,
                               points=inventory_by_point(g.db),
                               travel_rows=[dict(row) for row in g.db.execute('''SELECT t.*,c.name AS point_name
                                   FROM travel_estimates t JOIN collection_points c ON c.id=t.point_id
                                   ORDER BY t.point_id,t.volunteer_id''')],
                               spotlights=spotlights,
                               default_deadline=tomorrow_at(19)[:16],
                               place=g.db.execute('SELECT name FROM collection_points WHERE id=1').fetchone()['name'])
    @app.post('/intake')
    def intake_route():
        intake(g.db,request.form.get('quantity'),request.form.get('source'),
               current_actor(),request.form.get('point_id',type=int,default=1))
        flash('Donation added to available stock.','success'); return redirect(url_for('board'))
    @app.post('/requests')
    def request_route():
        add_request(g.db,request.form.get('shelter'),request.form.get('needed'),
                    current_actor(),request.form.get('deadline_at'))
        flash('Shelter request added.','success'); return redirect(url_for('board'))
    @app.post('/requests/<int:rid>/need')
    def need_route(rid):
        update_need(g.db,rid,request.form.get('needed'),request.form.get('reason'),current_actor())
        flash('Shelter need updated. Release any excess reservation separately.','success')
        return redirect(url_for('board'))
    @app.post('/requests/<int:rid>/deadline')
    def deadline_route(rid):
        update_deadline(g.db,rid,request.form.get('deadline_at'),request.form.get('reason'),
                        current_actor())
        flash('Shelter deadline updated. Rescue suggestions were recalculated.','success')
        return redirect(url_for('board'))
    @app.post('/volunteers/<volunteer_id>/availability')
    def availability_route(volunteer_id):
        update_volunteer(g.db,volunteer_id,request.form.get('capacity'),
                         request.form.get('available_at'),request.form.get('available_until'),
                         request.form.get('reason'),current_actor())
        flash('Volunteer capacity and availability updated.','success')
        return redirect(url_for('board'))
    @app.post('/volunteers/<volunteer_id>/toggle')
    def volunteer_toggle_route(volunteer_id):
        set_volunteer_available(g.db,volunteer_id,request.form.get('is_available'),
                                request.form.get('reason'),current_actor())
        flash('Volunteer availability updated. Rescue options were recalculated.','success')
        return redirect(url_for('board'))
    @app.post('/travel/<int:point_id>/<volunteer_id>')
    def travel_route(point_id,volunteer_id):
        update_travel_estimate(g.db,point_id,volunteer_id,request.form.get('minutes'),
                               request.form.get('reason'),current_actor())
        flash('Manual travel estimate updated. Rescue options were recalculated.','success')
        return redirect(url_for('board'))
    @app.post('/requests/<int:rid>/rescue/approve')
    def approve_rescue_route(rid):
        approve_rescue(g.db,rid,request.form.get('preview_token',''),current_actor())
        flash('Cedar ALLOW: Rescue approved. Stock is reserved; the volunteer must confirm pickup.','success')
        return redirect(url_for('board'))
    @app.post('/requests/<int:rid>/claim')
    def claim_route(rid):
        qty=claim(g.db,rid,current_actor())
        flash(f'Claimed {qty} blankets. Confirm the actual pickup next.','success')
        return redirect(url_for('board'))
    @app.post('/requests/<int:rid>/assign')
    def assign_route(rid):
        qty=assign(g.db,rid,request.form.get('assignee'),current_actor())
        flash(f'Cedar ALLOW: assigned {qty} blankets. Stock is reserved until pickup.','success')
        return redirect(url_for('board'))
    @app.post('/pickups/<int:pid>/release')
    def release_route(pid):
        release(g.db,pid,request.form.get('quantity'),request.form.get('reason'),current_actor())
        flash('Cedar ALLOW: reservation released to available stock.','success'); return redirect(url_for('board'))
    @app.post('/pickups/<int:pid>/reassign')
    def reassign_route(pid):
        reassign(g.db,pid,request.form.get('assignee'),request.form.get('reason'),current_actor())
        flash('Cedar ALLOW: assignment changed.','success'); return redirect(url_for('board'))
    @app.post('/pickups/<int:pid>/pickup')
    def pickup_route(pid):
        confirm_pickup(g.db,pid,request.form.get('actual'),request.form.get('reason'),current_actor())
        flash('Cedar ALLOW: actual pickup recorded.','success'); return redirect(url_for('board'))
    @app.post('/pickups/<int:pid>/delivery')
    def delivery_route(pid):
        report_delivery(g.db,pid,request.form.get('accepted'),request.form.get('reason'),current_actor())
        flash('Cedar ALLOW: delivery recorded. Any remainder awaits a confirmed return.','success')
        return redirect(url_for('board'))
    @app.post('/pickups/<int:pid>/return')
    def return_route(pid):
        confirm_return(g.db,pid,request.form.get('quantity'),request.form.get('reason'),current_actor())
        flash('Cedar ALLOW: return confirmed and available stock updated.','success')
        return redirect(url_for('board'))
    @app.post('/pickups/<int:pid>/cancel')
    def cancel_route(pid):
        cancel(g.db,pid,request.form.get('reason'),current_actor())
        flash('Cedar ALLOW: reservation cancelled and stock released.','success')
        return redirect(url_for('board'))
    @app.get('/export.csv')
    def export_route():
        content=export_csv(g.db,current_actor())
        return Response(content,mimetype='text/csv',headers={
            'Content-Disposition':'attachment; filename=blanket-relay-reconciliation.csv'})

    @app.after_request
    def account_headers(response):
        response.headers['Cache-Control']='no-store'
        response.headers['Referrer-Policy']='no-referrer'
        response.headers['X-Content-Type-Options']='nosniff'
        response.headers['Content-Security-Policy']="default-src 'self'; style-src 'self'; script-src 'self'; img-src 'self'; form-action 'self'"
        return response

    @app.get('/login')
    def login():
        if oauth is None:
            return render_template('account_home.html',user=None,can_create=False,drives=[],
                                   error='Cognito is not configured. Set the metadata URL and client ID.'),503
        callback=app.config.get('OIDC_REDIRECT_URI') or url_for('auth_callback',_external=True)
        try:
            return oauth.cognito.authorize_redirect(callback)
        except Exception:
            return render_template('account_home.html',user=None,can_create=False,drives=[],
                                   error='Cognito sign-in is unavailable. Check the discovery URL and client settings.'),503

    @app.get('/auth/callback')
    def auth_callback():
        if oauth is None: abort(503)
        try:
            token=oauth.cognito.authorize_access_token()
            claims=token.get('userinfo')
            if not claims: raise ValueError('Cognito did not return a verified ID token.')
            subject=upsert_verified_user(g.accounts,claims)
        except Exception:
            return render_template('account_home.html',user=None,can_create=False,drives=[],
                                   error='Sign-in could not be verified. Check email verification and Cognito setup.'),403
        pending=session.get('pending_invite')
        session.clear()
        session.sid=secrets.token_urlsafe(32)
        session['account_id']=subject
        session['csrf']=secrets.token_urlsafe(24)
        if pending: return redirect(url_for('accept_invite_route',token=pending))
        return redirect(url_for('board'))

    @app.post('/logout')
    def logout():
        session.clear()
        return redirect(url_for('board'))

    @app.post('/drives')
    def create_drive_route():
        if not is_platform_admin(g.accounts,g.account_id): abort(403)
        raw_name=request.form.get('name','')
        raw_point=request.form.get('point_name','')
        field_errors={}
        try: name=text_value(raw_name,'a drive name',80)
        except WorkflowError as exc: field_errors['name']=str(exc)
        try: point=text_value(raw_point,'a collection point name',80)
        except WorkflowError as exc: field_errors['point_name']=str(exc)
        if field_errors:
            return render_template('account_home.html',user=g.user,can_create=True,
                drives=memberships(g.accounts,g.account_id),csrf=session['csrf'],
                field_errors=field_errors,drive_name_value=raw_name[:120],
                point_name_value=raw_point[:120]),400
        g.accounts.execute('BEGIN IMMEDIATE')
        path=None
        try:
            cur=g.accounts.execute('INSERT INTO drives(name,created_by,created_at) VALUES(?,?,?)',
                                   (name,g.account_id,datetime.now(timezone.utc).isoformat()))
            drive_id=cur.lastrowid
            path=drive_file(app.config['DRIVE_DIR'],drive_id)
            create_drive_database(path,point)
            path.chmod(0o600)
            g.accounts.execute('''INSERT INTO memberships(drive_id,user_sub,role,joined_at)
                                  VALUES(?,?,?,?)''',(drive_id,g.account_id,'admin',datetime.now(timezone.utc).isoformat()))
            g.accounts.commit()
        except Exception:
            g.accounts.rollback()
            if path and path.exists(): path.unlink()
            raise
        session['drive_id']=drive_id
        session['csrf']=secrets.token_urlsafe(24)
        flash('Drive created. Record the first blankets and shelter request next.','success')
        return redirect(url_for('board'))

    @app.get('/drives')
    def drives_route():
        if not g.account_id: return redirect(url_for('login'))
        return render_template('account_home.html',user=g.user,
            can_create=is_platform_admin(g.accounts,g.account_id),
            drives=memberships(g.accounts,g.account_id),csrf=session['csrf'])

    @app.post('/drives/<int:drive_id>/open')
    def open_drive_route(drive_id):
        if not membership(g.accounts,drive_id,g.account_id): abort(403)
        session['drive_id']=drive_id
        session['csrf']=secrets.token_urlsafe(24)
        return redirect(url_for('board'))

    @app.get('/people')
    def people_route():
        if g.role!='admin': abort(403)
        if not cedar_decision(g.account_id,'manage_people','Board',g.drive_id): abort(403)
        return render_template('people.html',drive_name=g.accounts.execute('SELECT name FROM drives WHERE id=?',(g.drive_id,)).fetchone()['name'],
            members=g.accounts.execute('''SELECT m.*,u.name,u.email FROM memberships m
                JOIN users u ON u.sub=m.user_sub WHERE m.drive_id=? ORDER BY m.joined_at''',(g.drive_id,)).fetchall(),
            invitations=invite_status(g.accounts,g.drive_id),invite_link=None,
            utc_now=datetime.now(timezone.utc).isoformat(timespec='seconds'))

    @app.post('/people/invite')
    def invite_route():
        if g.role!='admin': abort(403)
        if not cedar_decision(g.account_id,'manage_people','Board',g.drive_id): abort(403)
        try:
            token=create_invite(g.accounts,g.drive_id,g.account_id,request.form.get('email'))
        except ValueError as exc:
            raise WorkflowError(str(exc)) from exc
        event(g.db,g.account_id,'invite','drive',f'Created volunteer invitation for {request.form.get("email","").strip().casefold()}',
              'Admin invited a volunteer')
        return render_template('people.html',drive_name=g.accounts.execute('SELECT name FROM drives WHERE id=?',(g.drive_id,)).fetchone()['name'],
            members=g.accounts.execute('''SELECT m.*,u.name,u.email FROM memberships m
                JOIN users u ON u.sub=m.user_sub WHERE m.drive_id=? ORDER BY m.joined_at''',(g.drive_id,)).fetchall(),
            invitations=invite_status(g.accounts,g.drive_id),
            invite_link=url_for('accept_invite_route',token=token,_external=True),
            utc_now=datetime.now(timezone.utc).isoformat(timespec='seconds'))

    @app.route('/invites/<token>',methods=['GET','POST'])
    def accept_invite_route(token):
        if not g.account_id:
            session['pending_invite']=token
            return redirect(url_for('login'))
        token_hash=hashlib.sha256(token.encode()).hexdigest()
        invite=g.accounts.execute('''SELECT i.*,d.name AS drive_name FROM invitations i
                                     JOIN drives d ON d.id=i.drive_id WHERE i.token_hash=?''',(token_hash,)).fetchone()
        if not invite: abort(404)
        if request.method=='POST':
            try:
                drive_id=accept_invite(g.accounts,token,g.account_id,app.config['DRIVE_DIR'],add_account_volunteer)
            except ValueError as exc:
                return render_template('invite.html',invite=invite,user=g.user,error=str(exc)),403
            session.pop('pending_invite',None)
            session['drive_id']=drive_id
            session['csrf']=secrets.token_urlsafe(24)
            return redirect(url_for('board'))
        return render_template('invite.html',invite=invite,user=g.user,error=None)

    @app.post('/people/<path:subject>/revoke')
    def revoke_route(subject):
        if g.role!='admin': abort(403)
        if not cedar_decision(g.account_id,'manage_people','Board',g.drive_id): abort(403)
        if subject==g.account_id: abort(403)
        member=g.accounts.execute('''SELECT * FROM memberships WHERE drive_id=? AND user_sub=?
                                     AND revoked_at IS NULL AND role='volunteer' ''',(g.drive_id,subject)).fetchone()
        if not member: abort(404)
        g.accounts.execute('UPDATE memberships SET revoked_at=? WHERE drive_id=? AND user_sub=?',
                           (datetime.now(timezone.utc).isoformat(),g.drive_id,subject))
        with transaction(g.db):
            g.db.execute('UPDATE volunteers SET is_available=0 WHERE id=?',(subject,))
            event(g.db,g.account_id,'revoke',f'volunteer:{subject}',
                  f'Revoked {person_label(g.db,subject)} from this drive','Admin revoked access')
        flash('Volunteer access revoked. Reassign any open pickup in Pickups.','success')
        return redirect(url_for('people_route'))

    @app.cli.command('bootstrap-admin')
    @click.option('--sub',required=True,help='Verified Cognito subject (sub).')
    @click.option('--email',required=True,help='Verified email for that subject.')
    def bootstrap_admin_command(sub,email):
        db=registry(app.config['ACCOUNT_DB'])
        try: bootstrap_admin(db,sub,email)
        finally: db.close()
        print('Admin bootstrap recorded. Only this verified Cognito subject and email can create drives.')
    return app

app=create_app()
if __name__=='__main__':
    app.run(host='127.0.0.1',port=5000,debug=False)
