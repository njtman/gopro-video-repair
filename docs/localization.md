# UI translations

macOS and web share offline catalogs in `apps/ui/locales/`, with English as the
source/fallback and French, Spanish and German translations. **Settings → Language**
uses System by default or saves an explicit local choice. Translation itself makes
no network requests; optional reporting is described separately in [privacy](sentry.md).

## Change copy

1. Add/update the exact English phrase in `en.mjs`. Dynamic UI text calls `t()`;
   static HTML and common attributes translate when they match a catalog key.
2. Update the same key in `fr.mjs`, `es.mjs` and `de.mjs`. Preserve `{placeholder}`
   names and supply plural forms (`one`/`other`, plus any required by a new locale).
3. Leave filenames, paths, protocol values and raw diagnostics untranslated.
4. Run `node --test tests/ui/localization.test.mjs` and check the rendered UI.
   Have a fluent reviewer check materially changed translations before release.

To add a language, create its catalog and wire it into `i18n.mjs` and the selector
in `index.html`; extend the locale coverage test. English fallback keeps the UI usable,
but missing translated user-facing keys should be resolved before release.
