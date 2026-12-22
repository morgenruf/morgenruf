-- Local time mode for standups (#333).
--
-- `fixed` DMs everyone at schedule_time in schedule_tz, as before. `local` DMs
-- each person at schedule_time in their own members.tz, with schedule_tz as
-- the reference zone for the report and for anyone with no timezone.
-- Additive with a default, so existing standups are unchanged.

ALTER TABLE standup_schedules ADD COLUMN IF NOT EXISTS time_mode TEXT NOT NULL DEFAULT 'fixed';

DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'standup_schedules_time_mode_check') THEN
        ALTER TABLE standup_schedules ADD CONSTRAINT standup_schedules_time_mode_check
            CHECK (time_mode IN ('fixed', 'local'));
    END IF;
END $$;
