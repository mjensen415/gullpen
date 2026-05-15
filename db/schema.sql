-- ============================================================
-- BirdBox — Supabase Schema
-- Source: statsapi.mlb.com
-- ============================================================

-- Enable UUID generation
create extension if not exists "pgcrypto";


-- ------------------------------------------------------------
-- GAMES
-- One row per completed MLB game. Linescore stored as JSONB
-- so inning-by-inning data is queryable without a join.
-- ------------------------------------------------------------
create table if not exists games (
  id              uuid primary key default gen_random_uuid(),
  game_pk         integer unique not null,        -- MLB's canonical game ID
  game_date       date not null,
  season          integer not null,
  status          text not null,                  -- 'Final', 'Postponed', etc.

  away_team_id    integer not null,
  away_team_name  text not null,
  away_team_abbr  text not null,
  home_team_id    integer not null,
  home_team_name  text not null,
  home_team_abbr  text not null,

  away_score      integer,
  home_score      integer,
  away_hits       integer,
  home_hits       integer,
  away_errors     integer,
  home_errors     integer,

  innings         jsonb,   -- [{num,home:{R,H,E},away:{R,H,E}}, ...]
  game_info       jsonb,   -- WP, LP, SV, attendance, duration, umpires, etc.
  venue_name      text,

  created_at      timestamptz default now()
);

create index if not exists games_date_idx on games (game_date);
create index if not exists games_away_team_idx on games (away_team_id);
create index if not exists games_home_team_idx on games (home_team_id);


-- ------------------------------------------------------------
-- BOX SCORE — BATTING
-- One row per batter appearance per game.
-- season_avg/season_ops reflect the player's season stats
-- at game time (from seasonStats in the API response).
-- ------------------------------------------------------------
create table if not exists box_score_batting (
  id              uuid primary key default gen_random_uuid(),
  game_pk         integer not null references games (game_pk) on delete cascade,
  game_date       date not null,

  team_id         integer not null,
  team_name       text not null,
  team_side       text not null check (team_side in ('home','away')),

  player_id       integer not null,
  player_name     text not null,
  player_name_box text,                           -- e.g. "Judge, A"
  position        text,                           -- RF, DH, PH, etc.
  batting_order   integer,                        -- 100=leadoff, 200=2nd, etc.

  -- game stats
  at_bats         integer default 0,
  runs            integer default 0,
  hits            integer default 0,
  rbi             integer default 0,
  walks           integer default 0,
  strikeouts      integer default 0,
  doubles         integer default 0,
  triples         integer default 0,
  home_runs       integer default 0,
  stolen_bases    integer default 0,
  caught_stealing integer default 0,
  hit_by_pitch    integer default 0,
  sac_flies       integer default 0,
  sac_bunts       integer default 0,
  plate_appearances integer default 0,
  left_on_base    integer default 0,

  -- season-to-date (snapshot at game time)
  season_avg      text,
  season_obp      text,
  season_ops      text,
  season_hr       integer,
  season_rbi      integer,

  unique (game_pk, player_id)
);

create index if not exists bsb_game_idx  on box_score_batting (game_pk);
create index if not exists bsb_player_idx on box_score_batting (player_id);
create index if not exists bsb_team_idx  on box_score_batting (team_id);
create index if not exists bsb_date_idx  on box_score_batting (game_date);


-- ------------------------------------------------------------
-- BOX SCORE — PITCHING
-- One row per pitcher appearance per game.
-- ------------------------------------------------------------
create table if not exists box_score_pitching (
  id              uuid primary key default gen_random_uuid(),
  game_pk         integer not null references games (game_pk) on delete cascade,
  game_date       date not null,

  team_id         integer not null,
  team_name       text not null,
  team_side       text not null check (team_side in ('home','away')),

  player_id       integer not null,
  player_name     text not null,
  player_name_box text,
  pitch_order     integer,                        -- appearance order in game

  -- game stats
  innings_pitched text,                           -- "6.2" etc.
  hits            integer default 0,
  runs            integer default 0,
  earned_runs     integer default 0,
  walks           integer default 0,
  strikeouts      integer default 0,
  home_runs       integer default 0,
  pitches_thrown  integer,
  strikes         integer,

  -- decisions
  win             boolean default false,
  loss            boolean default false,
  save            boolean default false,
  hold            boolean default false,
  blown_save      boolean default false,

  -- season-to-date snapshot
  season_era      text,
  season_wins     integer,
  season_losses   integer,
  season_saves    integer,
  season_whip     text,
  season_ip       text,

  unique (game_pk, player_id)
);

create index if not exists bsp_game_idx   on box_score_pitching (game_pk);
create index if not exists bsp_player_idx on box_score_pitching (player_id);
create index if not exists bsp_date_idx   on box_score_pitching (game_date);


-- ------------------------------------------------------------
-- STANDINGS
-- One row per team per day we fetch. Allows historical trend
-- queries; latest row = current standings.
-- ------------------------------------------------------------
create table if not exists standings (
  id                  uuid primary key default gen_random_uuid(),
  fetch_date          date not null,
  season              integer not null,

  team_id             integer not null,
  team_name           text not null,
  team_abbr           text not null,

  league_id           integer not null,
  league_name         text not null,
  division_id         integer not null,
  division_name       text not null,
  division_rank       integer,

  wins                integer not null,
  losses              integer not null,
  pct                 text,
  games_back          text,
  wildcard_games_back text,
  streak              text,

  last10_wins         integer,
  last10_losses       integer,
  home_wins           integer,
  home_losses         integer,
  away_wins           integer,
  away_losses         integer,

  unique (fetch_date, team_id)
);

create index if not exists standings_date_idx on standings (fetch_date);
create index if not exists standings_team_idx on standings (team_id);


-- ------------------------------------------------------------
-- LEAGUE LEADERS
-- Snapshot per category per day. Supports both hitting and
-- pitching categories, and AL/NL splits.
-- ------------------------------------------------------------
create table if not exists league_leaders (
  id          uuid primary key default gen_random_uuid(),
  fetch_date  date not null,
  season      integer not null,

  league_id   integer not null,       -- 103=AL, 104=NL
  league_name text not null,
  category    text not null,          -- 'battingAverage', 'homeRuns', etc.
  stat_group  text not null,          -- 'hitting' or 'pitching'

  rank        integer not null,
  player_id   integer not null,
  player_name text not null,
  team_id     integer,
  team_name   text,
  value       text not null,

  unique (fetch_date, league_id, category, rank)
);

create index if not exists leaders_date_idx     on league_leaders (fetch_date);
create index if not exists leaders_player_idx   on league_leaders (player_id);
create index if not exists leaders_category_idx on league_leaders (category);


-- ------------------------------------------------------------
-- SUBSCRIBERS
-- Managed via account page. team_ids is an array so a user
-- can follow multiple teams (Fan/Superfan tier).
-- ------------------------------------------------------------
create table if not exists subscribers (
  id              uuid primary key default gen_random_uuid(),
  email           text unique not null,
  name            text,

  tier            text not null default 'free'
                  check (tier in ('free','fan','superfan')),

  -- preferences
  team_ids        integer[] not null default '{}',  -- empty = full slate
  full_slate      boolean default false,

  -- add-on toggles
  include_standings   boolean default true,
  include_leaders     boolean default false,
  include_tomorrow    boolean default false,
  include_leaders_top integer default 5,             -- how many leaders to show

  -- delivery
  send_hour_et    integer default 7,                 -- hour to receive email (ET)
  is_active       boolean default true,
  confirmed       boolean default false,             -- email confirmation flag
  unsubscribe_token text unique default encode(gen_random_bytes(16), 'hex'),

  created_at      timestamptz default now(),
  updated_at      timestamptz default now()
);


-- ------------------------------------------------------------
-- SEND LOG
-- Tracks every email sent. Prevents duplicates on retries
-- and gives delivery audit trail.
-- ------------------------------------------------------------
create table if not exists send_log (
  id              uuid primary key default gen_random_uuid(),
  subscriber_id   uuid not null references subscribers (id) on delete cascade,
  send_date       date not null,
  sent_at         timestamptz default now(),
  status          text not null default 'sent'
                  check (status in ('sent','failed','skipped')),
  brevo_message_id text,
  error_msg       text,

  unique (subscriber_id, send_date)
);

create index if not exists send_log_date_idx on send_log (send_date);
create index if not exists send_log_sub_idx  on send_log (subscriber_id);
