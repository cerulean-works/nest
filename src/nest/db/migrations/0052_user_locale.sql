-- 0052: Each User's Console language (#466).
--
-- Applied migrations are immutable: never edit this file. Change the schema by
-- adding the next numbered file (see "Database migrations" in the docs).
--
-- locale is the language the User chose in the Console's account menu, such as
-- 'zh-TW', so it follows them to every browser; NULL (every existing User) means
-- no choice, and the Console follows the browser. It is a preference only: the
-- Console applies it when the deployment offers that language
-- (NEST_CONSOLE_LANGUAGES) and ignores it otherwise. The form check keeps it a
-- short language tag; the listener accepts only the languages it offers.

ALTER TABLE users
    ADD COLUMN locale text
        CHECK (locale IS NULL OR locale ~ '^[a-z]{2,3}(-[A-Za-z0-9]{2,8}){0,2}$');
