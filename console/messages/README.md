# Console messages

Every word the Console shows comes from here (#466): `en.json` is the source and the fallback,
`zh-TW.json` its Traditional Chinese (Taiwan) translation, following [GLOSSARY.md](GLOSSARY.md).
[Paraglide](https://inlang.com/m/gerre34r/library-inlang-paraglideJs) compiles them into one typed
function per message (`m.key(...)` from `#lib/paraglide/messages.js`) when the Console is checked,
tested or built; the compiled files are not committed.

- **Add a message:** add the key to every language, then use `m.key()`. Inputs are `{name}`, and
  every language has the same ones. Code inside a sentence (a command, a decorator) is an input that
  `Rich.svelte` shows as `<code>`, so a translation can move it.
- **Error codes:** `ERRORS` and `REASONS` in `src/lib/messages.ts` map the server's stable codes to
  `error_*` and `reason_*` messages. A code the Console doesn't know shows the server's own English
  `message`; the server's free text is never translated.
- **Dates and numbers:** `Intl`, in the page's language (`formatLocale` in `src/lib/i18n.ts`).
- **Add a language:** add `messages/<locale>.json` and the locale to `project.inlang/settings.json`
  and `CONSOLE_LOCALES` in `src/nest/config.py` (a test keeps them equal); operators offer it with
  `NEST_CONSOLE_LANGUAGES`.

`pnpm run check:messages` (CI runs it) fails on a key missing from a language or with other inputs,
on an unused key, and on English written straight into a translated file: markup text, the text of
attributes people read (`aria-label`, `title`, `label`, ...) and string literals that read as
words. [i18n-files.json](i18n-files.json) lists the files not translated yet (`pending`), names that
stay as written and identifiers that are code. A literal that must stay says why with
`i18n-ignore` on its line or the line before.
