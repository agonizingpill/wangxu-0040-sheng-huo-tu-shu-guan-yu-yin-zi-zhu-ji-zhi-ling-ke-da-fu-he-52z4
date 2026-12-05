-- 分麦子系统：一场试读只有一支指向麦。
-- 旧 training_trials 没有麦型字段，只作风险参考，不进入换麦收益估计。

CREATE TABLE mic_sessions (
    code text PRIMARY KEY CHECK (code ~ '^[A-Z0-9-]{3,28}$'),
    kiosk text REFERENCES kiosks(code),
    title text,
    status text NOT NULL DEFAULT 'open'
        CHECK (status IN ('open', 'arranged', 'closed')),
    directional_mics integer NOT NULL DEFAULT 1 CHECK (directional_mics = 1),
    policy_version text NOT NULL DEFAULT 'mic-uplift-explore-v3',
    seed bigint NOT NULL,
    cutoff_at timestamptz,
    created_by text,
    created_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE mic_candidates (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    session text NOT NULL REFERENCES mic_sessions(code) ON DELETE CASCADE,
    reader text NOT NULL CHECK (reader ~ '^[A-Z0-9-]{3,28}$'),
    label text,
    intent text NOT NULL CHECK (intent ~ '^[a-z][a-z0-9_-]{2,32}$'),
    locale text NOT NULL CHECK (locale ~ '^[a-z]{2}-[A-Z]{2}$'),
    words_per_min real CHECK (words_per_min BETWEEN 60 AND 260),
    noise_db real CHECK (noise_db BETWEEN 15 AND 80),
    onset_ms real CHECK (onset_ms BETWEEN 0 AND 1500),
    repeat_prompt boolean,
    UNIQUE (session, reader)
);
CREATE INDEX mic_candidates_session ON mic_candidates(session);

-- 馆员提交的同场分麦申请；两位馆员同时提交也只对应同一份 mic_arrangements。
CREATE TABLE mic_applications (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    session text NOT NULL REFERENCES mic_sessions(code) ON DELETE CASCADE,
    applicant text NOT NULL,
    reused boolean NOT NULL DEFAULT false,
    created_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX mic_applications_session ON mic_applications(session, id);

-- 每场唯一、冻结的分麦安排（含每人领指向麦的概率与本轮实领读者）。
CREATE TABLE mic_arrangements (
    session text PRIMARY KEY REFERENCES mic_sessions(code) ON DELETE CASCADE,
    plan jsonb NOT NULL,
    checksum char(64) NOT NULL,
    created_by text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now()
);

-- 带麦型的试读记录：换麦收益估计的唯一证据来源。
-- mic_type 是实际用麦（处理臂）；assigned_mic 是本场安排分派的麦，用于识别“用错麦”。
CREATE TABLE mic_reading_samples (
    ref text PRIMARY KEY CHECK (ref ~ '^[A-Z0-9-]{3,28}$'),
    session text NOT NULL REFERENCES mic_sessions(code),
    reader text NOT NULL CHECK (reader ~ '^[A-Z0-9-]{3,28}$'),
    intent text NOT NULL CHECK (intent ~ '^[a-z][a-z0-9_-]{2,32}$'),
    locale text NOT NULL CHECK (locale ~ '^[a-z]{2}-[A-Z]{2}$'),
    mic_type text NOT NULL CHECK (mic_type IN ('directional', 'original')),
    assigned_mic text CHECK (assigned_mic IN ('directional', 'original')),
    responded boolean NOT NULL,
    understood boolean,
    words_per_min real CHECK (words_per_min BETWEEN 60 AND 260),
    noise_db real CHECK (noise_db BETWEEN 15 AND 80),
    onset_ms real CHECK (onset_ms BETWEEN 0 AND 1500),
    repeat_prompt boolean,
    arrived_at timestamptz NOT NULL DEFAULT now(),
    event_at timestamptz,
    recovered boolean NOT NULL DEFAULT false,
    recovered_at timestamptz,
    gain_eligible boolean NOT NULL DEFAULT false,
    exclude_reason text NOT NULL DEFAULT ''
        CHECK (exclude_reason IN ('', 'wrong_mic', 'no_response', 'missing_outcome')),
    created_at timestamptz NOT NULL DEFAULT now(),
    CHECK (responded = false OR understood IS NOT NULL)
);
CREATE INDEX mic_samples_session ON mic_reading_samples(session);
CREATE INDEX mic_samples_gain ON mic_reading_samples(locale, intent, mic_type)
    WHERE gain_eligible AND recovered;
