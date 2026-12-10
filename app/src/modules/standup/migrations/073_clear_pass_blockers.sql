-- Clear has_blockers for standups answered `pass` in the Slack form.
--
-- The bot tells people to send `pass` to leave a question blank. The chat flow
-- stored that as an empty answer, but the "Fill in form" modal stored the word
-- itself, and `pass` was not in the list of ways to say "nothing", so those
-- standups were flagged as blocked. blockers.py now knows the word and the form
-- stores it as blank; this cleans up the rows written before that.
--
-- Like 024 and 027, this only ever clears a flag and never sets one.

UPDATE standups
SET has_blockers = FALSE
WHERE has_blockers
  AND lower(btrim(blockers, E' \t\r\n.!')) IN ('pass', 'skip');
