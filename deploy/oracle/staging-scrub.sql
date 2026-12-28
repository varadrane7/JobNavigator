-- Run on every staging copy of the live data, before its backend starts.
-- Staging must not message anyone, read the mailbox or use the LinkedIn accounts.
UPDATE settings SET value = '' WHERE key IN (
  'telegram_chat_id', 'telegram_webhook_secret', 'telegram_own_webhook_secret', 'gmail_refresh_token',
  'linkedin_password', 'linkedin_mock_password', 'jobright_password', 'proxy_url', 'account_cookie_secret');
UPDATE settings SET value = 'false' WHERE key = 'scrape_workers_enabled';
