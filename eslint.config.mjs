import js from '@eslint/js';
import globals from 'globals';

const rules = {
  ...js.configs.recommended.rules,
  'no-unused-vars': ['error', { args: 'none', caughtErrors: 'none', ignoreRestSiblings: true }],
};

export default [
  { ignores: ['**/node_modules/**', '**/target/**', '**/gen/**', '**/.local-build/**',
    'apps/ui/sentry-sdk.js'] },
  { files: ['apps/ui/**/*.{js,mjs}'], languageOptions: { globals: globals.browser }, rules },
  { files: ['apps/desktop/scripts/*.cjs'],
    languageOptions: { sourceType: 'commonjs', globals: globals.node }, rules },
  { files: ['*.mjs', 'tests/ui/*.mjs', 'apps/desktop/src-tauri/tests/*.mjs'],
    languageOptions: { globals: { ...globals.node, document: 'readonly', window: 'readonly' } }, rules },
  // Browser suites contain both Node test drivers and functions evaluated in the page.
  { files: ['tests/browser/*.mjs'],
    languageOptions: { globals: { ...globals.node, ...globals.browser } }, rules },
];
