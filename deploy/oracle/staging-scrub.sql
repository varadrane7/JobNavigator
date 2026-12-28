-- Run by migrate.sh on every staging copy of the live data, before it takes the place of the database.
-- Staging must not message anyone, read the mailbox, use the LinkedIn accounts or spend AI credit.
UPDATE settings SET value = '' WHERE key IN (
  'telegram_chat_id', 'telegram_webhook_secret', 'telegram_own_webhook_secret', 'gmail_refresh_token',
  'linkedin_password', 'linkedin_mock_password', 'jobright_password', 'proxy_url', 'account_cookie_secret',
  'claude_code_oauth_token', 'llm_api_key', 'llm_local_api_key');
UPDATE settings SET value = 'false' WHERE key IN ('scrape_workers_enabled', 'telegram_enabled');

-- The check: anything that still looks like a secret, or a switch still on, fails the copy.
-- dashboard_api_key stays, it is the sign-in.
DO $$
DECLARE bad text;
BEGIN
  SELECT string_agg(DISTINCT key, ', ') INTO bad FROM settings
   WHERE (value <> '' AND key ~ '(token|secret|password|_api_key|chat_id)$|^proxy_url$' AND key <> 'dashboard_api_key')
      OR (value <> 'false' AND key IN ('scrape_workers_enabled', 'telegram_enabled'));
  IF bad IS NOT NULL THEN RAISE EXCEPTION 'still set after the scrub: %', bad; END IF;
END $$;
