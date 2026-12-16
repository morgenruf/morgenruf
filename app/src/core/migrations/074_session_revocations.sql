/* When a person last signed out, so every dashboard session issued before
   then stops working, not only the cookie in the browser that signed out.

   Dashboard sessions are signed cookies with nothing stored server side, so
   without this a copied cookie stayed valid however often its owner signed
   out. A table rather than a members column: a person with no members row
   yet can still sign in, and must be able to sign out everywhere too. */
CREATE TABLE IF NOT EXISTS session_revocations (
    team_id TEXT NOT NULL REFERENCES installations(team_id) ON DELETE CASCADE,
    user_id TEXT NOT NULL,
    revoked_at BIGINT NOT NULL,
    PRIMARY KEY (team_id, user_id)
);
