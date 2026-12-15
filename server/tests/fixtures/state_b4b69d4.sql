-- State database of the relay at b4b69d4 (before the pools), made by that commit's Store with revoked and quick rows.
-- Loaded by test_pools_state.py; regenerate only to add rows (the file is a frozen pin).
-- Ticket expiries are fixed in the year 2100: the open tickets stay open whenever the tests run.
BEGIN TRANSACTION;
CREATE TABLE installer_tickets (
  ticket_hash TEXT PRIMARY KEY, expires_at REAL NOT NULL, used_at REAL, key_version INTEGER NOT NULL
);
INSERT INTO "installer_tickets" VALUES('3306ef808120fa65e8b6a6f1cb574fd36da94d5d596093510c7ca01b11d1cabb',4.1024448e+09,NULL,2);
CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
INSERT INTO "meta" VALUES('install_key','834e7973ffa1a3916c3136ee8e2821daa414d491ed1c57d583891b532fa14732');
INSERT INTO "meta" VALUES('key_version','2');
CREATE TABLE pcs (
  pc_id TEXT PRIMARY KEY, machine_id TEXT NOT NULL UNIQUE, name TEXT NOT NULL, hostname TEXT NOT NULL,
  os_json TEXT NOT NULL DEFAULT '{}', pubkey TEXT NOT NULL, daemon_version TEXT NOT NULL DEFAULT '',
  state TEXT NOT NULL DEFAULT 'active', revoked_key_version INTEGER, created_at REAL NOT NULL,
  last_seen REAL, user_name TEXT, ip TEXT
);
INSERT INTO "pcs" VALUES('pc_a6tfbkmcno3o3ogwnd4dbl6bcq','M-A','PC-ALPHA','PC-ALPHA','{"os": "win"}','AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA=','1.0','active',NULL,1.79683637702290773e+09,1.79683637702290773e+09,NULL,'10.0.0.1');
INSERT INTO "pcs" VALUES('pc_hs4amhud75dggm6txyqou7cy24','M-B','PC-BRAVO','PC-BRAVO','{}','AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA=','1.0','active',NULL,1.79683637702358722e+09,1.79683637702358722e+09,NULL,'10.0.0.2');
INSERT INTO "pcs" VALUES('pc_ljtutbwudg5xe6532fzpmwdibe','M-C','PC-CHARLIE','PC-CHARLIE','{}','AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA=','1.0','revoked',2,1.79683637702378773e+09,1.79683637702378773e+09,NULL,'10.0.0.3');
INSERT INTO "pcs" VALUES('pc_s3kq6bckfxmv7mi5l3otzxkk2i','quick:9d89ae9512c62d5936689b4f72589cef','quick-QUICKHOST','QUICKHOST','{}','AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA=','1.0','active',NULL,1.79683637702527403e+09,1.79683637702527403e+09,NULL,'10.0.0.9');
CREATE TABLE quick_tickets (
  ticket_hash TEXT PRIMARY KEY, issuer_id TEXT NOT NULL, issuer_name TEXT NOT NULL,
  kind TEXT NOT NULL, purpose TEXT NOT NULL, created_at REAL NOT NULL, expires_at REAL NOT NULL,
  downloads INTEGER NOT NULL DEFAULT 0, used_at REAL, pc_id TEXT,
  issuer_token_id TEXT, issuer_grant_id TEXT, issuer_source_token_id TEXT
);
INSERT INTO "quick_tickets" VALUES('7a8e2bd1775f8b0c26d88f55a2ff785ba4b959baad0ea2d999e54db924b4e394','op-1','Op One','manual','why not',1.79683637702465987e+09,4.1024448e+09,0,NULL,NULL,NULL,NULL,NULL);
INSERT INTO "quick_tickets" VALUES('9d89ae9512c62d5936689b4f72589cef25ef37b7ccdb403911d7306320a884a6','op-1','Op One','manual','used one',1.79683637702497911e+09,4.1024448e+09,0,1.79683637702510905e+09,'pc_s3kq6bckfxmv7mi5l3otzxkk2i',NULL,NULL,NULL);
CREATE TABLE session_participants (
  session_id TEXT NOT NULL, pid TEXT NOT NULL, operator_id TEXT NOT NULL, operator_name TEXT NOT NULL,
  kind TEXT NOT NULL, mode TEXT NOT NULL, state TEXT NOT NULL, joined_at REAL NOT NULL, left_at REAL, leave_reason TEXT,
  PRIMARY KEY (session_id, pid)
);
CREATE TABLE sessions (
  session_id TEXT PRIMARY KEY, pc_id TEXT NOT NULL, operator_id TEXT NOT NULL, operator_name TEXT NOT NULL,
  mode TEXT NOT NULL, kind TEXT NOT NULL, purpose TEXT NOT NULL, state TEXT NOT NULL,
  created_at REAL NOT NULL, ended_at REAL, end_reason TEXT
);
CREATE TABLE support_bot_replies (
  reply_id TEXT PRIMARY KEY, conversation_id TEXT NOT NULL, user_id TEXT NOT NULL, text_sha TEXT NOT NULL,
  request_id TEXT NOT NULL, msg_id INTEGER NOT NULL, result_json TEXT NOT NULL, at REAL NOT NULL
);
INSERT INTO "support_bot_replies" VALUES('rep-1','conv1','tg:1','sha','rq_aaaaaaaaaaaaaaaaaaaa',1,'{}',1.79683637702550172e+09);
CREATE TABLE support_request_cmids (
  pc_id TEXT NOT NULL, user_sid TEXT NOT NULL, cmid TEXT NOT NULL, at REAL NOT NULL, ack_json TEXT NOT NULL,
  PRIMARY KEY (pc_id, user_sid, cmid)
);
CREATE TABLE support_request_convs (
  request_id TEXT NOT NULL, conversation_id TEXT NOT NULL, last_at REAL NOT NULL,
  PRIMARY KEY (request_id, conversation_id)
);
CREATE TABLE support_request_messages (
  request_id TEXT NOT NULL, id INTEGER NOT NULL, sender TEXT NOT NULL, text TEXT NOT NULL, at REAL NOT NULL,
  full_name TEXT, operator TEXT, kind TEXT, cmid TEXT, shown INTEGER NOT NULL DEFAULT 0, company TEXT, bot_state TEXT, bot_at REAL, author_id TEXT, reply_id TEXT, conversation_id TEXT, bot_backlog INTEGER, bot_delivery_id TEXT, bot_first_at REAL, bot_next_at REAL, bot_attempts INTEGER, bot_meta TEXT, bot_accepted INTEGER,
  PRIMARY KEY (request_id, id)
);
CREATE TABLE support_requests (
  request_id TEXT PRIMARY KEY, pc_id TEXT NOT NULL, pc_name TEXT NOT NULL, user_sid TEXT NOT NULL, windows_login TEXT NOT NULL,
  full_name TEXT NOT NULL, state TEXT NOT NULL DEFAULT 'open', created_at REAL NOT NULL, updated_at REAL NOT NULL,
  closed_at REAL, close_reason TEXT, closed_by TEXT, last_msg_id INTEGER NOT NULL DEFAULT 0, last_from TEXT,
  seen_upto INTEGER NOT NULL DEFAULT 0, shown_upto INTEGER NOT NULL DEFAULT 0
, company TEXT NOT NULL DEFAULT '', conversation_id TEXT);
INSERT INTO "support_requests" VALUES('rq_aaaaaaaaaaaaaaaaaaaa','pc_a6tfbkmcno3o3ogwnd4dbl6bcq','PC-ALPHA','S-1-5-21','CORP\\u','Ivan','open',1.79683637702550172e+09,1.79683637702550172e+09,NULL,NULL,NULL,0,NULL,0,0,'Acme','conv1');
CREATE TABLE support_responsibles (
  user_id TEXT PRIMARY KEY, name TEXT NOT NULL DEFAULT '', added_at REAL NOT NULL, added_by TEXT NOT NULL
);
INSERT INTO "support_responsibles" VALUES('tg:1','Resp One',1.79683637702550172e+09,'op-1');
INSERT INTO "support_responsibles" VALUES('tg:2','Resp Two',1.79683637702550172e+09,'op-1');
CREATE INDEX sessions_open ON sessions(state);
CREATE INDEX session_participants_open ON session_participants(state);
CREATE UNIQUE INDEX support_requests_one_open ON support_requests(pc_id, user_sid) WHERE state='open';
CREATE INDEX support_requests_state ON support_requests(state, updated_at);
CREATE INDEX support_request_convs_conv ON support_request_convs(conversation_id);
CREATE INDEX support_requests_conv ON support_requests(conversation_id, updated_at);
CREATE INDEX support_request_messages_conv ON support_request_messages(conversation_id) WHERE sender='user';
CREATE INDEX support_request_messages_bot ON support_request_messages(bot_state) WHERE bot_state IN ('hold','queued','sending');
CREATE INDEX support_request_messages_bot2 ON support_request_messages(request_id, id) WHERE bot_state IN ('queued','sending','retrying','failed');
COMMIT;
