"""Account registry and server-side sessions for optional Cognito account mode."""
import hashlib
import json
import secrets
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

from flask.sessions import SessionInterface, SessionMixin

UTC = timezone.utc
SESSION_HOURS = 12

def now():
    return datetime.now(UTC)

def iso(value):
    return value.isoformat(timespec='seconds')

def registry(path):
    db = sqlite3.connect(path, timeout=8, isolation_level=None)
    db.row_factory = sqlite3.Row
    db.execute('PRAGMA foreign_keys=ON')
    db.execute('PRAGMA busy_timeout=8000')
    return db

def init_registry(path):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    db = registry(path)
    try:
        db.executescript('''
        CREATE TABLE IF NOT EXISTS users(
            sub TEXT PRIMARY KEY, email TEXT NOT NULL, name TEXT NOT NULL,
            verified_at TEXT NOT NULL, last_seen_at TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS platform_admins(
            sub TEXT PRIMARY KEY, email TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS drives(
            id INTEGER PRIMARY KEY, name TEXT NOT NULL, created_by TEXT NOT NULL REFERENCES users(sub),
            created_at TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS memberships(
            drive_id INTEGER NOT NULL REFERENCES drives(id), user_sub TEXT NOT NULL REFERENCES users(sub),
            role TEXT NOT NULL CHECK(role IN ('admin','volunteer')),
            joined_at TEXT NOT NULL, revoked_at TEXT,
            PRIMARY KEY(drive_id,user_sub));
        CREATE TABLE IF NOT EXISTS invitations(
            token_hash TEXT PRIMARY KEY, drive_id INTEGER NOT NULL REFERENCES drives(id),
            email TEXT NOT NULL, role TEXT NOT NULL CHECK(role IN ('admin','volunteer')),
            expires_at TEXT NOT NULL, created_by TEXT NOT NULL REFERENCES users(sub),
            created_at TEXT NOT NULL, used_by TEXT REFERENCES users(sub), used_at TEXT);
        CREATE TABLE IF NOT EXISTS web_sessions(
            sid_hash TEXT PRIMARY KEY, payload TEXT NOT NULL, expires_at TEXT NOT NULL);
        CREATE INDEX IF NOT EXISTS membership_by_user ON memberships(user_sub,revoked_at);
        CREATE INDEX IF NOT EXISTS invitation_by_drive ON invitations(drive_id,used_at);
        ''')
    finally:
        db.close()
    path.chmod(0o600)

def bootstrap_admin(db, sub, email):
    sub = (sub or '').strip()
    email = (email or '').strip().casefold()
    if not sub or not email or '@' not in email:
        raise ValueError('Provide the Cognito subject and verified email of the intended admin.')
    db.execute('INSERT INTO platform_admins(sub,email) VALUES(?,?)', (sub,email))

def upsert_verified_user(db, claims):
    if claims.get('token_use') not in (None,'id'):
        raise ValueError('Cognito did not return an ID token.')
    if claims.get('email_verified') is not True:
        raise ValueError('Verify your email in Cognito before entering a drive.')
    sub = claims.get('sub')
    email = (claims.get('email') or '').strip().casefold()
    if not isinstance(sub,str) or not sub or not email or '@' not in email:
        raise ValueError('Cognito did not provide a verified subject and email.')
    name = (claims.get('name') or email.split('@')[0]).strip()[:80]
    stamp = iso(now())
    db.execute('''INSERT INTO users(sub,email,name,verified_at,last_seen_at) VALUES(?,?,?,?,?)
                  ON CONFLICT(sub) DO UPDATE SET email=excluded.email,name=excluded.name,
                  verified_at=excluded.verified_at,last_seen_at=excluded.last_seen_at''',
               (sub,email,name,stamp,stamp))
    return sub

def is_platform_admin(db, sub):
    user = db.execute('SELECT email FROM users WHERE sub=?',(sub,)).fetchone()
    admin = db.execute('SELECT email FROM platform_admins WHERE sub=?',(sub,)).fetchone()
    return bool(user and admin and user['email']==admin['email'])

def membership(db, drive_id, sub):
    return db.execute('''SELECT m.*,d.name AS drive_name FROM memberships m
                         JOIN drives d ON d.id=m.drive_id
                         WHERE m.drive_id=? AND m.user_sub=? AND m.revoked_at IS NULL''',
                      (drive_id,sub)).fetchone()

def memberships(db, sub):
    return db.execute('''SELECT m.*,d.name AS drive_name FROM memberships m
                         JOIN drives d ON d.id=m.drive_id
                         WHERE m.user_sub=? AND m.revoked_at IS NULL ORDER BY d.id''',(sub,)).fetchall()

def people_for_drive(db, drive_id):
    return {row['user_sub']: f"{row['name']} · {row['role']}" for row in db.execute('''
        SELECT m.user_sub,m.role,u.name FROM memberships m JOIN users u ON u.sub=m.user_sub
        WHERE m.drive_id=?''',(drive_id,))}

def active_volunteers(db, drive_id):
    return {row['user_sub'] for row in db.execute('''SELECT user_sub FROM memberships
        WHERE drive_id=? AND role='volunteer' AND revoked_at IS NULL''',(drive_id,))}

def drive_file(root, drive_id):
    return Path(root) / f'drive-{int(drive_id)}.db'

def create_invite(db, drive_id, admin_sub, email, hours=72):
    email = (email or '').strip().casefold()
    if not email or '@' not in email or len(email)>254:
        raise ValueError('Enter the volunteer’s email address.')
    token = secrets.token_urlsafe(32)
    db.execute('''INSERT INTO invitations(token_hash,drive_id,email,role,expires_at,created_by,created_at)
                  VALUES(?,?,?,?,?,?,?)''',
               (hashlib.sha256(token.encode()).hexdigest(),drive_id,email,'volunteer',
                iso(now()+timedelta(hours=hours)),admin_sub,iso(now())))
    return token

def invite_status(db, drive_id):
    return db.execute('''SELECT email,role,expires_at,used_at FROM invitations
                         WHERE drive_id=? ORDER BY created_at DESC LIMIT 30''',(drive_id,)).fetchall()

def accept_invite(db, token, sub, drive_root, make_volunteer):
    token_hash = hashlib.sha256((token or '').encode()).hexdigest()
    db.execute('BEGIN IMMEDIATE')
    try:
        invite = db.execute('SELECT * FROM invitations WHERE token_hash=?',(token_hash,)).fetchone()
        user = db.execute('SELECT * FROM users WHERE sub=?',(sub,)).fetchone()
        if not invite or not user or invite['used_at'] or invite['expires_at']<=iso(now()):
            raise ValueError('This invitation is invalid, expired, or already used.')
        if invite['email']!=user['email']:
            raise ValueError('Sign in with the verified email named on this invitation.')
        drive_path = drive_file(drive_root,invite['drive_id'])
        if not drive_path.is_file():
            raise ValueError('The drive is unavailable. Ask its admin to check the drive.')
        if invite['role']=='volunteer':
            make_volunteer(drive_path,sub)
        db.execute('''INSERT INTO memberships(drive_id,user_sub,role,joined_at,revoked_at)
                      VALUES(?,?,?,?,NULL) ON CONFLICT(drive_id,user_sub)
                      DO UPDATE SET role=excluded.role,joined_at=excluded.joined_at,revoked_at=NULL''',
                   (invite['drive_id'],sub,invite['role'],iso(now())))
        db.execute('UPDATE invitations SET used_by=?,used_at=? WHERE token_hash=?',(sub,iso(now()),token_hash))
        db.commit()
        return invite['drive_id']
    except Exception:
        db.rollback()
        raise

class ServerSession(dict, SessionMixin):
    def __init__(self, values=None, sid=None):
        super().__init__(values or {})
        self.sid = sid or secrets.token_urlsafe(32)

class SQLiteSessionInterface(SessionInterface):
    """An opaque browser cookie; auth, CSRF, OAuth state, and drive selection stay in SQLite."""
    def __init__(self, path):
        self.path = path

    def open_session(self, app, request):
        sid = request.cookies.get('relay_session')
        if sid:
            db = registry(self.path)
            try:
                row = db.execute('SELECT payload,expires_at FROM web_sessions WHERE sid_hash=?',
                                 (hashlib.sha256(sid.encode()).hexdigest(),)).fetchone()
                if row and row['expires_at']>iso(now()):
                    return ServerSession(json.loads(row['payload']),sid)
            finally:
                db.close()
        return ServerSession()

    def save_session(self, app, session, response):
        if not session:
            db = registry(self.path)
            try:
                db.execute('DELETE FROM web_sessions WHERE sid_hash=?',
                           (hashlib.sha256(session.sid.encode()).hexdigest(),))
            finally:
                db.close()
            response.delete_cookie('relay_session',path='/')
            return
        db = registry(self.path)
        try:
            db.execute('''INSERT INTO web_sessions(sid_hash,payload,expires_at) VALUES(?,?,?)
                          ON CONFLICT(sid_hash) DO UPDATE SET payload=excluded.payload,
                          expires_at=excluded.expires_at''',
                       (hashlib.sha256(session.sid.encode()).hexdigest(),
                        json.dumps(dict(session),separators=(',',':')),iso(now()+timedelta(hours=SESSION_HOURS))))
        finally:
            db.close()
        response.set_cookie('relay_session',session.sid,max_age=SESSION_HOURS*3600,
                            httponly=True,samesite='Lax',secure=app.config.get('SESSION_COOKIE_SECURE',False),path='/')
